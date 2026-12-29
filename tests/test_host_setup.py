"""Hermetic behavioral tests for ``gardenia host setup``."""

from __future__ import annotations

import json
from pathlib import Path
import subprocess
import sys
import tomllib
from typing import Any

from conftest import (
    add_codex_plugin,
    break_plugin_list,
    codex_listing_path,
    empty_plugin_list,
    identifier_entry,
    IDENTIFIER_ROWS,
    install_agcoord_pair,
    install_healthy_host_shims,
    install_installer_shim,
    logged_calls,
    make_isolated_env,
    make_python_shim,
    remove_shim,
    run_cli,
    shim_command_name,
    UNREADABLE_PLUGIN_LISTS,
    unreadable_plugin_list_command,
)
import pytest

from gardenia import clients as clients_mod
from gardenia.cli import main as cli_main
import gardenia.host as host_mod
from gardenia.host import setup_host
from gardenia.models import SUPPORTED_CLIENTS, GardeniaError, which_executable


# A fake codex whose plugin list is readable and empty: a fresh host, with no plugin installed yet.
_EMPTY_CODEX_LIST = """
import sys
if sys.argv[1:4] == ["plugin", "list", "--json"]:
    print('{"installed": [], "available": []}')
"""


def _install_logging_installer(
    bin_dir: Path, name: str, log_path: Path, tools: dict[str, str] | None = None
) -> None:
    """Install a fake ``uv`` or ``pipx`` that logs every call and lists ``tools`` as installed."""

    install_installer_shim(bin_dir, name, tools=tools, log_path=log_path)


def _read_logged_commands(log_path: Path) -> list[list[str]]:
    if not log_path.exists():
        return []
    out: list[list[str]] = []
    for line in log_path.read_text(encoding="utf-8").splitlines():
        argv = json.loads(line)["argv"]
        out.append([shim_command_name(argv[0]), *argv[1:]])
    return out


def test_host_setup_dry_run_plans_without_mutating(tmp_path: Path) -> None:
    env, home, bin_dir = make_isolated_env(tmp_path)
    log_path = tmp_path / "setup.jsonl"
    _install_logging_installer(bin_dir, "uv", log_path)
    make_python_shim(
        bin_dir,
        "agy",
        f"""
        import json, sys
        if sys.argv[1:4] == ["plugin", "list", "--json"]:
            print("[]")
            sys.exit(0)
        if sys.argv[1:] == ["--version"]:
            print("1.6.1")
            sys.exit(0)
        with open({str(log_path)!r}, 'a', encoding='utf-8') as fh:
            fh.write(json.dumps({{'argv': sys.argv}}) + '\\n')
        """,
    )

    proc = run_cli(
        [
            "host",
            "setup",
            "--clients",
            "agy",
            "--reserve-pct",
            "5",
            "--host-reserve-credit",
            "20",
            "--min-remaining-credit",
            "5",
            "--dry-run",
            "--json",
        ],
        cwd=tmp_path,
        env=env,
        platform="linux",
    )
    assert proc.returncode == 0, proc.stderr
    data = json.loads(proc.stdout)
    assert data["dry_run"] is True
    assert data["ok"] is True
    commands = [a["command"] for a in data["actions"] if a["kind"] == "command"]
    # agrein is plugin-only: its plugin is installed, but there is no agrein CLI to install.
    assert not any("agrein" in command and command[0] == "uv" for command in commands)
    assert ["uv", "tool", "install", "howhard"] in commands
    assert ["uv", "tool", "install", "agroute"] in commands
    assert ["uv", "tool", "install", "agcoord"] in commands
    assert ["uv", "tool", "install", "portula"] in commands
    assert ["agc", "host", "install", "--user"] in commands
    assert ["agy", "plugin", "install", "https://github.com/xu-hao/agrein"] in commands
    assert ["agy", "plugin", "install", "https://github.com/xu-hao/portula"] in commands
    assert any(a["kind"] == "write_file" and a["component"] == "agroute-config" for a in data["actions"])
    assert not (home / ".config" / "agroute" / "config.toml").exists()
    assert _read_logged_commands(log_path) == []


def test_host_setup_preserves_enforced_cgroup_v2_broker_and_refuses_user_downgrade(tmp_path: Path) -> None:
    env, home, bin_dir = make_isolated_env(tmp_path)
    log_path = tmp_path / "calls.jsonl"
    _install_logging_installer(bin_dir, "uv", log_path)
    install_healthy_host_shims(bin_dir, home, broker_mode="cgroup-v2", log_path=log_path)

    # --broker auto (even with --upgrade) must NEVER call agc host install --user!
    proc_auto = run_cli(["host", "setup", "--broker", "auto", "--upgrade", "--json"], cwd=tmp_path, env=env, platform="linux")
    assert proc_auto.returncode == 0, proc_auto.stderr
    cmds = _read_logged_commands(log_path)
    assert not any(c[:3] == ["agc", "host", "install"] for c in cmds)
    # --upgrade refreshes the plugin-only agrein plugin, and there is no agrein CLI to upgrade.
    assert ["uv", "tool", "install", "--upgrade", "agrein"] not in cmds
    assert any(c == ["uv", "tool", "install", "--upgrade", "portula"] for c in cmds)
    assert any(c == ["agy", "plugin", "uninstall", "agrein"] for c in cmds)
    assert any(c == ["claude", "plugin", "update", "agrein@agrein", "--scope", "user"] for c in cmds)
    assert any(c == ["codex", "plugin", "marketplace", "upgrade", "agrein"] for c in cmds)
    assert any(c == ["uv", "tool", "install", "--upgrade", "howhard"] for c in cmds)
    assert any(c == ["agy", "plugin", "uninstall", "howhard"] for c in cmds)
    assert any(c == ["claude", "plugin", "update", "howhard@howhard", "--scope", "user"] for c in cmds)
    assert any(c == ["codex", "plugin", "marketplace", "upgrade", "howhard"] for c in cmds)

    # --broker user must refuse with exit 2 BEFORE executing any mutations!
    log_path.unlink()
    proc_refuse = run_cli(["host", "setup", "--broker", "user", "--upgrade", "--json"], cwd=tmp_path, env=env, platform="linux")
    assert proc_refuse.returncode == 2
    refused_payload = json.loads(proc_refuse.stdout)
    assert refused_payload["ok"] is False
    assert "cgroup-v2" in refused_payload["error"]
    # Confirm uv was never called because refusal happened before mutation.
    post_refusal_cmds = _read_logged_commands(log_path)
    assert not any(c[0] == "uv" for c in post_refusal_cmds)

    # --broker enforced --upgrade runs agc host upgrade --download.
    log_path.unlink()
    proc_enf = run_cli(
        ["host", "setup", "--broker", "enforced", "--upgrade", "--clients", "agy", "--json"],
        cwd=tmp_path,
        env=env,
        platform="linux",
    )
    assert proc_enf.returncode == 0, proc_enf.stderr
    enf_cmds = _read_logged_commands(log_path)
    assert ["agc", "host", "upgrade", "--download"] in enf_cmds


def test_host_setup_pipx_fallback_and_reserve_config_overwrite_safety(tmp_path: Path) -> None:
    env, home, bin_dir = make_isolated_env(tmp_path)
    log_path = tmp_path / "calls.jsonl"
    _install_logging_installer(bin_dir, "pipx", log_path)
    install_healthy_host_shims(bin_dir, home, broker_mode="unreachable", log_path=log_path)
    # Remove howhard so pipx install howhard is triggered.
    remove_shim(bin_dir, "howhard")

    proc = run_cli(
        [
            "host",
            "setup",
            "--clients",
            "agy",
            "--reserve-pct",
            "5",
            "--host-reserve-credit",
            "20",
            "--min-remaining-credit",
            "5",
            "--json",
        ],
        cwd=tmp_path,
        env=env,
        platform="linux",
    )
    assert proc.returncode == 0, proc.stderr
    data = json.loads(proc.stdout)
    assert data["installer"] == "pipx"
    cmds = _read_logged_commands(log_path)
    assert ["pipx", "install", "howhard"] in cmds
    assert ["agc", "host", "install", "--user"] in cmds

    cfg_path = home / ".config" / "agroute" / "config.toml"
    assert cfg_path.is_file()
    parsed = tomllib.loads(cfg_path.read_text(encoding="utf-8"))
    for agent in ("codex", "claude", "agy"):
        assert parsed["agents"][agent]["host_reserve_pct"] == 5
        assert parsed["agents"][agent]["host_reserve_credit_usd"] == 20
        assert parsed["agents"][agent]["min_remaining_credit_usd"] == 5

    # Refuses to overwrite existing config without --overwrite-config.
    proc_refuse = run_cli(
        ["host", "setup", "--clients", "agy", "--reserve-pct", "10", "--json"],
        cwd=tmp_path,
        env=env,
        platform="linux",
    )
    assert proc_refuse.returncode == 2
    assert tomllib.loads(cfg_path.read_text(encoding="utf-8"))["agents"]["agy"]["host_reserve_pct"] == 5

    # Overwrites cleanly with --overwrite-config.
    proc_overwrite = run_cli(
        ["host", "setup", "--clients", "agy", "--reserve-pct", "10", "--overwrite-config", "--json"],
        cwd=tmp_path,
        env=env,
        platform="linux",
    )
    assert proc_overwrite.returncode == 0, proc_overwrite.stderr
    assert tomllib.loads(cfg_path.read_text(encoding="utf-8"))["agents"]["agy"]["host_reserve_pct"] == 10


def test_host_setup_refuses_broker_mutation_on_probe_timeout_unless_skip_or_force(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    env, home, bin_dir = make_isolated_env(tmp_path)
    log_path = tmp_path / "calls.jsonl"
    _install_logging_installer(bin_dir, "uv", log_path)
    install_healthy_host_shims(bin_dir, home, broker_mode="timeout", log_path=log_path)

    monkeypatch.setattr(sys, "platform", "linux")
    monkeypatch.setattr(host_mod, "BROKER_PROBE_TIMEOUT_SECONDS", 3.0)
    monkeypatch.setattr("os.environ", dict(env))

    for mode in ("auto", "user", "enforced"):
        if log_path.exists():
            log_path.unlink()
        with pytest.raises(GardeniaError) as exc_info:
            setup_host(
                broker=mode,
                clients=["agy"],
                upgrade=True,
                reserve_pct=5.0,
                env=env,
                platform="linux",
            )
        assert exc_info.value.exit_code == 2
        assert "timed out" in exc_info.value.message
        assert "--broker skip" in exc_info.value.message
        assert "--force-broker" in exc_info.value.message

        # Confirm refusal happened before executing any CLI/plugin/broker/config mutations.
        logged = _read_logged_commands(log_path)
        assert not any(c[0] == "uv" for c in logged)
        assert not any(c[:2] == ["agc", "host"] for c in logged)
        assert not any(c[:2] == ["agy", "plugin"] and c[2] != "list" for c in logged)
        assert not (home / ".config" / "agroute" / "config.toml").exists()

        # Also verify CLI boundary exit code and JSON error envelope.
        rc = cli_main(["host", "setup", "--broker", mode, "--clients", "agy", "--json"])
        out = capsys.readouterr().out
        assert rc == 2
        err_payload = json.loads(out)
        assert err_payload["ok"] is False
        assert err_payload["exit_code"] == 2
        assert "timed out" in err_payload["error"]

    # --broker skip succeeds cleanly even when the broker probe times out.
    if log_path.exists():
        log_path.unlink()
    res_skip = setup_host(
        broker="skip",
        clients=["agy"],
        upgrade=True,
        env=env,
        platform="linux",
    )
    assert res_skip["ok"] is True
    broker_actions = [a for a in res_skip["actions"] if a["component"] == "agcoord-broker"]
    assert len(broker_actions) == 1
    assert broker_actions[0]["kind"] == "skip"
    assert broker_actions[0]["status"] == "skipped"
    skip_cmds = _read_logged_commands(log_path)
    assert not any(c[:2] == ["agc", "host"] for c in skip_cmds)
    assert ["uv", "tool", "install", "--upgrade", "howhard"] in skip_cmds

    # --force-broker explicitly overrides the timeout refusal across broker modes.
    rc_force_auto = cli_main(
        ["host", "setup", "--broker", "auto", "--force-broker", "--clients", "agy", "--dry-run", "--json"]
    )
    force_auto_payload = json.loads(capsys.readouterr().out)
    assert rc_force_auto == 0
    force_auto_cmds = [a["command"] for a in force_auto_payload["actions"] if a["kind"] == "command"]
    assert ["agc", "host", "install", "--user"] in force_auto_cmds

    if log_path.exists():
        log_path.unlink()
    res_force_user = setup_host(
        broker="user",
        force_broker=True,
        clients=["agy"],
        env=env,
        platform="linux",
    )
    assert res_force_user["ok"] is True
    assert ["agc", "host", "install", "--user"] in _read_logged_commands(log_path)

    res_force_enf = setup_host(
        broker="enforced",
        force_broker=True,
        clients=["agy"],
        dry_run=True,
        env=env,
        platform="linux",
    )
    assert res_force_enf["ok"] is True
    force_enf_cmds = [a["command"] for a in res_force_enf["actions"] if a["kind"] == "command"]
    assert ["agc", "host", "install", "--download"] in force_enf_cmds


def test_host_setup_dry_run_plans_portula_cli_and_plugins_on_a_fresh_host(tmp_path: Path) -> None:
    env, _home, bin_dir = make_isolated_env(tmp_path)
    log_path = tmp_path / "calls.jsonl"
    _install_logging_installer(bin_dir, "uv", log_path)
    for client in ("agy", "claude"):
        make_python_shim(
            bin_dir,
            client,
            """
            import sys
            if sys.argv[1:4] == ["plugin", "list", "--json"]:
                print("[]")
            """,
            log_path=log_path,
        )
    make_python_shim(bin_dir, "codex", _EMPTY_CODEX_LIST, log_path=log_path)
    args = ["host", "setup", "--clients", "agy,claude,codex", "--broker", "skip", "--json"]

    def portula_commands(commands: list[list[str]]) -> list[list[str]]:
        return [c for c in commands if any("portula" in part for part in c)]

    planned = run_cli([*args, "--dry-run"], cwd=tmp_path, env=env)
    assert planned.returncode == 0, planned.stderr
    planned_cmds = [a["command"] for a in json.loads(planned.stdout)["actions"] if a["kind"] == "command"]
    # The CLI comes first, then the plugin on each client: the portula marketplace for Codex and
    # Claude Code (portula@portula), and the GitHub repository itself for Antigravity.
    assert portula_commands(planned_cmds) == _PORTULA_INSTALL_COMMANDS
    assert not [c for c in _read_logged_commands(log_path) if c in planned_cmds]

    log_path.unlink()
    live = run_cli(args, cwd=tmp_path, env=env)
    assert live.returncode == 0, live.stderr
    assert portula_commands(_read_logged_commands(log_path)) == _PORTULA_INSTALL_COMMANDS


_PORTULA_INSTALL_COMMANDS = [
    ["uv", "tool", "install", "portula"],
    ["agy", "plugin", "install", "https://github.com/xu-hao/portula"],
    ["claude", "plugin", "marketplace", "add", "xu-hao/portula"],
    ["claude", "plugin", "install", "portula@portula", "--scope", "user"],
    ["codex", "plugin", "marketplace", "add", "xu-hao/portula"],
    ["codex", "plugin", "add", "portula@portula"],
]


_PORTULA_REFRESH_COMMANDS = [
    ["agy", "plugin", "uninstall", "portula"],
    ["agy", "plugin", "install", "https://github.com/xu-hao/portula"],
    ["claude", "plugin", "marketplace", "update", "portula"],
    ["claude", "plugin", "update", "portula@portula", "--scope", "user"],
    ["codex", "plugin", "marketplace", "upgrade", "portula"],
    ["codex", "plugin", "add", "portula@portula"],
]


@pytest.mark.parametrize("with_agcoord", [False, True])
def test_host_setup_skips_portula_plugins_where_the_portula_cli_is_skipped_as_platform_unsupported(
    tmp_path: Path, with_agcoord: bool
) -> None:
    env, _home, bin_dir = make_isolated_env(tmp_path)
    log_path = tmp_path / "calls.jsonl"
    _install_logging_installer(bin_dir, "uv", log_path)
    for client in ("agy", "claude"):
        make_python_shim(
            bin_dir,
            client,
            """
            import sys
            if sys.argv[1:4] == ["plugin", "list", "--json"]:
                print("[]")
            """,
            log_path=log_path,
        )
    make_python_shim(bin_dir, "codex", _EMPTY_CODEX_LIST, log_path=log_path)
    args = ["host", "setup", "--clients", "agy,claude,codex", "--broker", "skip", "--json"]
    if with_agcoord:
        args.append("--with-agcoord")

    planned = run_cli([*args, "--dry-run"], cwd=tmp_path, env=env, platform="darwin")

    assert planned.returncode == 0, planned.stdout + planned.stderr
    actions = json.loads(planned.stdout)["actions"]
    # The portula CLI is skipped on this platform, and its plugin runs it, so no client gets the plugin.
    portula = [a for a in actions if a["component"].split(":")[-1] == "portula"]
    assert [(a["component"], a["kind"], a["status"]) for a in portula] == [
        ("agy:portula", "skip", "skipped"),
        ("claude:portula", "skip", "skipped"),
        ("codex:portula", "skip", "skipped"),
    ]
    assert all("platform-unsupported" in a["description"] and "portula CLI" in a["description"] for a in portula)
    commands = [a["command"] for a in actions if a["kind"] == "command"]
    assert not [c for c in commands if any("portula" in part for part in c)]
    # Every other plugin is installed as usual, including the agcoord plugin, which has no CLI requirement.
    for name in ("agrein", "agcoord", "howhard", "agroute"):
        assert ["agy", "plugin", "install", f"https://github.com/xu-hao/{name}"] in commands
        assert ["claude", "plugin", "install", f"{name}@{name}", "--scope", "user"] in commands
        assert ["codex", "plugin", "add", f"{name}@{name}"] in commands

    live = run_cli(args, cwd=tmp_path, env=env, platform="darwin")
    assert live.returncode == 0, live.stdout + live.stderr
    assert not [c for c in _read_logged_commands(log_path) if any("portula" in part for part in c)]


def test_host_setup_adopts_existing_portula_install_and_refreshes_it_under_upgrade(tmp_path: Path) -> None:
    env, home, bin_dir = make_isolated_env(tmp_path)
    log_path = tmp_path / "calls.jsonl"
    _install_logging_installer(bin_dir, "uv", log_path)
    # portula 0.4.0 and its plugins were installed by hand with the commands gardenia generates.
    install_healthy_host_shims(bin_dir, home, log_path=log_path)
    args = ["host", "setup", "--clients", "agy,claude,codex", "--broker", "skip", "--dry-run", "--json"]

    current = json.loads(run_cli(args, cwd=tmp_path, env=env).stdout)
    portula_actions = [a for a in current["actions"] if a["component"].split(":")[-1] == "portula"]
    assert [(a["component"], a["kind"], a["status"]) for a in portula_actions] == [
        ("portula", "skip", "skipped"),
        ("agy:portula", "skip", "skipped"),
        ("claude:portula", "skip", "skipped"),
        ("codex:portula", "skip", "skipped"),
    ]
    assert "portula 0.4.0 already satisfies >= 0.4.0" in portula_actions[0]["description"]

    upgraded = json.loads(run_cli([*args, "--upgrade"], cwd=tmp_path, env=env).stdout)
    upgraded_cmds = [a["command"] for a in upgraded["actions"] if a["kind"] == "command"]
    assert [c for c in upgraded_cmds if any("portula" in part for part in c)] == [
        ["uv", "tool", "install", "--upgrade", "portula"],
        *_PORTULA_REFRESH_COMMANDS,
    ]


def test_host_setup_installs_or_upgrades_portula_cli_and_refreshes_drifted_portula_plugin(tmp_path: Path) -> None:
    # 1. Missing portula CLI is installed even when other CLIs are healthy.
    env_missing, home_missing, bin_missing = make_isolated_env(tmp_path / "missing")
    missing_log = tmp_path / "missing.jsonl"
    _install_logging_installer(bin_missing, "uv", missing_log)
    install_healthy_host_shims(bin_missing, home_missing, log_path=missing_log)
    remove_shim(bin_missing, "portula")

    res_missing = run_cli(["host", "setup", "--clients", "agy", "--json"], cwd=tmp_path, env=env_missing)
    assert res_missing.returncode == 0, res_missing.stderr
    missing_cmds = _read_logged_commands(missing_log)
    assert ["uv", "tool", "install", "portula"] in missing_cmds
    assert not any(c == ["uv", "tool", "install", "howhard"] for c in missing_cmds)

    # 2. A drifted portula plugin (0.1.0) is refreshed to match a healthy portula CLI (0.4.0) without --upgrade.
    env_drift, home_drift, bin_drift = make_isolated_env(tmp_path / "drift")
    drift_log = tmp_path / "drift.jsonl"
    _install_logging_installer(bin_drift, "uv", drift_log)
    install_healthy_host_shims(
        bin_drift,
        home_drift,
        agy_plugins=[
            {"name": "agrein", "enabled": True, "version": "0.9.0"},
            {"name": "agcoord", "enabled": True, "version": "0.10.1"},
            {"name": "howhard", "enabled": True, "version": "7.3.3"},
            {"name": "agroute", "enabled": True, "version": "0.18.1"},
            {"name": "portula", "enabled": True, "version": "0.1.0"},
        ],
        log_path=drift_log,
    )
    res_drift = run_cli(["host", "setup", "--clients", "agy", "--json"], cwd=tmp_path, env=env_drift)
    assert res_drift.returncode == 0, res_drift.stderr
    drift_cmds = _read_logged_commands(drift_log)
    assert ["agy", "plugin", "uninstall", "portula"] in drift_cmds
    assert ["agy", "plugin", "install", "https://github.com/xu-hao/portula"] in drift_cmds

    # 3. An outdated portula CLI (0.1.0 < 0.4.0) is upgraded without --upgrade.
    env_outdated, home_outdated, bin_outdated = make_isolated_env(tmp_path / "outdated")
    outdated_log = tmp_path / "outdated.jsonl"
    _install_logging_installer(bin_outdated, "uv", outdated_log)
    install_healthy_host_shims(bin_outdated, home_outdated, portula_ver="0.1.0", log_path=outdated_log)
    res_outdated = run_cli(["host", "setup", "--clients", "agy", "--json"], cwd=tmp_path, env=env_outdated)
    assert res_outdated.returncode == 0, res_outdated.stderr
    outdated_cmds = _read_logged_commands(outdated_log)
    assert ["uv", "tool", "install", "--upgrade", "portula"] in outdated_cmds


@pytest.mark.parametrize(
    ("cli_present", "cli_command"),
    [
        pytest.param(False, ["uv", "tool", "install", "portula"], id="missing-cli"),
        pytest.param(True, ["uv", "tool", "install", "--upgrade", "portula"], id="outdated-cli"),
    ],
)
def test_host_setup_refreshes_installed_plugins_when_linked_cli_changes(
    tmp_path: Path, cli_present: bool, cli_command: list[str]
) -> None:
    env, home, bin_dir = make_isolated_env(tmp_path)
    log_path = tmp_path / "calls.jsonl"
    _install_logging_installer(bin_dir, "uv", log_path)
    # Every client has the portula plugin at 0.1.0, so it never drifts from the pre-setup CLI.
    install_healthy_host_shims(bin_dir, home, portula_ver="0.1.0", log_path=log_path)
    if not cli_present:
        remove_shim(bin_dir, "portula")
    args = ["host", "setup", "--clients", "agy,claude,codex", "--json"]

    planned = run_cli([*args, "--dry-run"], cwd=tmp_path, env=env)
    assert planned.returncode == 0, planned.stderr
    planned_cmds = [a["command"] for a in json.loads(planned.stdout)["actions"] if a["kind"] == "command"]
    # The CLI change comes first; plugins linked to unchanged CLIs are left alone.
    assert planned_cmds == [cli_command, *_PORTULA_REFRESH_COMMANDS]
    assert not any(c in planned_cmds for c in _read_logged_commands(log_path))

    log_path.unlink()
    live = run_cli(args, cwd=tmp_path, env=env)
    assert live.returncode == 0, live.stderr
    assert [c for c in _read_logged_commands(log_path) if c in planned_cmds] == planned_cmds


def test_host_setup_keeps_disabled_claude_plugin_disabled_when_linked_cli_changes(tmp_path: Path) -> None:
    env, home, bin_dir = make_isolated_env(tmp_path)
    log_path = tmp_path / "calls.jsonl"
    _install_logging_installer(bin_dir, "uv", log_path)
    install_healthy_host_shims(
        bin_dir,
        home,
        claude_plugins=[
            {"id": "agrein@agrein", "version": "0.9.0", "scope": "user", "enabled": True},
            {"id": "agcoord@agcoord", "version": "0.10.1", "scope": "user", "enabled": True},
            {"id": "howhard@howhard", "version": "7.3.3", "scope": "user", "enabled": True},
            {"id": "agroute@agroute", "version": "0.18.1", "scope": "user", "enabled": True},
            {"id": "portula@portula", "version": "0.1.0", "scope": "user", "enabled": False},
        ],
        log_path=log_path,
    )
    remove_shim(bin_dir, "portula")

    proc = run_cli(["host", "setup", "--clients", "claude", "--json"], cwd=tmp_path, env=env)
    assert proc.returncode == 0, proc.stderr
    plugin_cmds = [
        c for c in _read_logged_commands(log_path) if c[:2] == ["claude", "plugin"] and c[2] != "list"
    ]
    assert plugin_cmds == [
        ["claude", "plugin", "marketplace", "update", "portula"],
        ["claude", "plugin", "update", "portula@portula", "--scope", "user"],
    ]


_DISABLED_PORTULA_REFRESH = [
    ["claude", "plugin", "marketplace", "update", "portula"],
    ["claude", "plugin", "update", "portula@portula", "--scope", "user"],
]


@pytest.mark.parametrize(
    ("plugin_ver", "extra_args"),
    [
        # The disabled plugin matches the healthy 0.4.0 CLI, so only --upgrade refreshes it.
        pytest.param("0.4.0", ["--upgrade"], id="upgrade"),
        # The disabled plugin drifted from the healthy 0.4.0 CLI, so a plain run refreshes it.
        pytest.param("0.1.0", [], id="version-drift"),
    ],
)
def test_host_setup_keeps_disabled_claude_plugin_disabled_after_refresh(
    tmp_path: Path, plugin_ver: str, extra_args: list[str]
) -> None:
    env, home, bin_dir = make_isolated_env(tmp_path)
    log_path = tmp_path / "calls.jsonl"
    _install_logging_installer(bin_dir, "uv", log_path)
    install_healthy_host_shims(
        bin_dir,
        home,
        claude_plugins=[
            {"id": "agrein@agrein", "version": "0.9.0", "scope": "user", "enabled": True},
            {"id": "agcoord@agcoord", "version": "0.10.1", "scope": "user", "enabled": True},
            {"id": "howhard@howhard", "version": "7.3.3", "scope": "user", "enabled": True},
            {"id": "agroute@agroute", "version": "0.18.1", "scope": "user", "enabled": True},
            {"id": "portula@portula", "version": plugin_ver, "scope": "user", "enabled": False},
        ],
        log_path=log_path,
    )
    args = ["host", "setup", "--clients", "claude", *extra_args, "--json"]

    def portula_plugin_cmds(cmds: list[list[str]]) -> list[list[str]]:
        return [c for c in cmds if c[:2] == ["claude", "plugin"] and any("portula" in part for part in c)]

    planned = run_cli([*args, "--dry-run"], cwd=tmp_path, env=env)
    assert planned.returncode == 0, planned.stderr
    planned_cmds = [a["command"] for a in json.loads(planned.stdout)["actions"] if a["kind"] == "command"]
    # The dry run plans the refresh and executes none of it.
    assert portula_plugin_cmds(planned_cmds) == _DISABLED_PORTULA_REFRESH
    assert not any(c in planned_cmds for c in _read_logged_commands(log_path))

    log_path.unlink()
    live = run_cli(args, cwd=tmp_path, env=env)
    assert live.returncode == 0, live.stderr
    assert portula_plugin_cmds(_read_logged_commands(log_path)) == _DISABLED_PORTULA_REFRESH


_AGREIN_REFRESH_COMMANDS = [
    ["agy", "plugin", "uninstall", "agrein"],
    ["agy", "plugin", "install", "https://github.com/xu-hao/agrein"],
    ["claude", "plugin", "marketplace", "update", "agrein"],
    ["claude", "plugin", "update", "agrein@agrein", "--scope", "user"],
    ["codex", "plugin", "marketplace", "upgrade", "agrein"],
    ["codex", "plugin", "add", "agrein@agrein"],
]


def _leftover_agrein_host(
    tmp_path: Path, *, installers: dict[str, dict[str, str]], **shim_options: Any
) -> tuple[dict[str, str], Path, Path]:
    """A healthy host that still has the agrein 0.8.0 CLI and, unless overridden, its plugin on every client.

    Each fake installer lists its tools. The shim options reach install_healthy_host_shims, for example
    agrein_client_vers to give one client another plugin version.
    """

    env, home, bin_dir = make_isolated_env(tmp_path)
    log_path = tmp_path / "calls.jsonl"
    for installer, tools in installers.items():
        _install_logging_installer(bin_dir, installer, log_path, tools=tools)
    shim_options = {"agrein_ver": "0.8.0", **shim_options}
    install_healthy_host_shims(bin_dir, home, agrein_cli_ver="0.8.0", log_path=log_path, **shim_options)
    return env, bin_dir, log_path


def _write_host_config(tmp_path: Path, text: str) -> None:
    config_path = tmp_path / "home" / ".config" / "gardenia" / "config.toml"
    config_path.parent.mkdir(parents=True, exist_ok=True)
    config_path.write_text(text, encoding="utf-8")


def _planned_commands(stdout: str) -> list[list[str]]:
    return [a["command"] for a in json.loads(stdout)["actions"] if a["kind"] == "command"]


def _agrein_commands(commands: list[list[str]]) -> list[list[str]]:
    """The commands that touch the agrein plugin or CLI (not the agrein --version probe), in order."""

    return [c for c in commands if c[0] != "agrein" and any("agrein" in part for part in c)]


_AGY_AGREIN_REFRESH = _AGREIN_REFRESH_COMMANDS[:2]
_UNINSTALL_AGREIN = ["uv", "tool", "uninstall", "agrein"]


_LEFTOVER_ARGS = ["host", "setup", "--clients", "agy,claude,codex", "--json"]


@pytest.mark.parametrize(
    ("installer", "uninstall"),
    [
        pytest.param("uv", ["uv", "tool", "uninstall", "agrein"], id="uv"),
        pytest.param("pipx", ["pipx", "uninstall", "agrein"], id="pipx"),
    ],
)
def test_host_setup_refreshes_agrein_plugin_then_uninstalls_leftover_agrein_cli(
    tmp_path: Path, installer: str, uninstall: list[str]
) -> None:
    env, bin_dir, log_path = _leftover_agrein_host(tmp_path, installers={installer: {"agrein": "0.8.0"}})

    planned = run_cli([*_LEFTOVER_ARGS, "--dry-run"], cwd=tmp_path, env=env)
    assert planned.returncode == 0, planned.stderr
    actions = json.loads(planned.stdout)["actions"]
    planned_cmds = [a["command"] for a in actions if a["kind"] == "command"]
    # The old plugin still runs ``agrein hook`` on every session start, so it is refreshed on every
    # client before the CLI is removed.
    assert planned_cmds == [*_AGREIN_REFRESH_COMMANDS, uninstall]
    assert (actions[-1]["component"], actions[-1]["command"], actions[-1]["status"]) == ("agrein", uninstall, "planned")
    assert "leftover agrein CLI 0.8.0" in actions[-1]["description"]
    assert not any(c in planned_cmds for c in _read_logged_commands(log_path))
    assert which_executable("agrein", env) is not None

    log_path.unlink()
    live = run_cli(_LEFTOVER_ARGS, cwd=tmp_path, env=env)
    assert live.returncode == 0, live.stderr
    assert [c for c in _read_logged_commands(log_path) if c in planned_cmds] == planned_cmds
    assert [a["status"] for a in json.loads(live.stdout)["actions"] if a["kind"] == "command"] == ["executed"] * 7


def test_host_setup_uninstalls_leftover_agrein_cli_from_every_installer_that_lists_it(tmp_path: Path) -> None:
    env, _bin_dir, _log_path = _leftover_agrein_host(
        tmp_path, installers={"uv": {"agrein": "0.8.0"}, "pipx": {"agrein": "0.8.0"}}
    )

    planned = run_cli([*_LEFTOVER_ARGS, "--dry-run"], cwd=tmp_path, env=env)

    assert planned.returncode == 0, planned.stderr
    planned_cmds = [a["command"] for a in json.loads(planned.stdout)["actions"] if a["kind"] == "command"]
    assert planned_cmds == [
        *_AGREIN_REFRESH_COMMANDS,
        ["uv", "tool", "uninstall", "agrein"],
        ["pipx", "uninstall", "agrein"],
    ]


def test_host_setup_refreshes_agrein_plugin_but_leaves_leftover_cli_that_no_installer_manages(
    tmp_path: Path,
) -> None:
    # uv is present and lists other tools, but not agrein: something else installed this CLI.
    env, bin_dir, log_path = _leftover_agrein_host(tmp_path, installers={"uv": {"howhard": "7.3.3"}})
    agrein_path = which_executable("agrein", env)
    assert agrein_path is not None

    planned = run_cli([*_LEFTOVER_ARGS, "--dry-run"], cwd=tmp_path, env=env)
    assert planned.returncode == 0, planned.stderr
    actions = json.loads(planned.stdout)["actions"]
    assert [a["command"] for a in actions if a["kind"] == "command"] == _AGREIN_REFRESH_COMMANDS
    assert (actions[-1]["component"], actions[-1]["kind"], actions[-1]["status"]) == ("agrein", "skip", "skipped")
    assert agrein_path in actions[-1]["description"]
    assert "neither uv nor pipx lists it" in actions[-1]["description"]

    live = run_cli(_LEFTOVER_ARGS, cwd=tmp_path, env=env)
    assert live.returncode == 0, live.stderr
    assert not any(c[1:3] == ["tool", "uninstall"] or c[:2] == ["pipx", "uninstall"] for c in _read_logged_commands(log_path))
    assert which_executable("agrein", env) is not None


def test_host_setup_keeps_leftover_agrein_cli_when_the_plugin_refresh_fails(tmp_path: Path) -> None:
    env, bin_dir, log_path = _leftover_agrein_host(tmp_path, installers={"uv": {"agrein": "0.8.0"}})
    # The very first refresh command fails; every other call reaches the healthy fake.
    real_agy_script = bin_dir / ("agy.py" if (bin_dir / "agy.py").exists() else "agy")
    saved_agy = bin_dir / "agy-real.py"
    real_agy_script.rename(saved_agy)
    remove_shim(bin_dir, "agy")
    make_python_shim(
        bin_dir,
        "agy",
        f"""
        import subprocess, sys
        if sys.argv[1:] == ["plugin", "uninstall", "agrein"]:
            sys.stderr.write("agy: plugin is in use\\n")
            sys.exit(1)
        sys.exit(subprocess.call([sys.executable, {str(saved_agy)!r}, *sys.argv[1:]]))
        """,
        log_path=log_path,
    )

    proc = run_cli(_LEFTOVER_ARGS, cwd=tmp_path, env=env)

    # Setup stops at the failed refresh, so the CLI that the old plugin's hooks still call stays.
    assert proc.returncode == 1, proc.stdout + proc.stderr
    data = json.loads(proc.stdout)
    assert data["ok"] is False
    removal = data["actions"][-1]
    assert (removal["component"], removal["command"], removal["status"]) == (
        "agrein",
        ["uv", "tool", "uninstall", "agrein"],
        "planned",
    )
    assert [a["status"] for a in data["actions"] if a["status"] == "failed"] == ["failed"]
    assert ["uv", "tool", "uninstall", "agrein"] not in _read_logged_commands(log_path)
    assert which_executable("agrein", env) is not None


def test_host_setup_keeps_leftover_agrein_cli_while_a_client_outside_clients_runs_the_old_plugin(
    tmp_path: Path,
) -> None:
    # The Claude Code copy is disabled, which still counts: enabling it again would run the missing CLI.
    env, bin_dir, log_path = _leftover_agrein_host(
        tmp_path, installers={"uv": {"agrein": "0.8.0"}}, agrein_disabled=("claude",)
    )
    agrein_path = which_executable("agrein", env)
    assert agrein_path is not None
    args = ["host", "setup", "--clients", "agy", "--json"]

    planned = run_cli([*args, "--dry-run"], cwd=tmp_path, env=env)

    assert planned.returncode == 0, planned.stdout + planned.stderr
    actions = json.loads(planned.stdout)["actions"]
    # Only Antigravity is refreshed, so the CLI stays, and the plan says what the other clients still need.
    assert [a["command"] for a in actions if a["kind"] == "command"] == _AGY_AGREIN_REFRESH
    keep = actions[-1]
    assert (keep["component"], keep["kind"], keep["status"]) == ("agrein", "skip", "skipped")
    assert agrein_path in keep["description"]
    assert "the installed agrein plugin on codex (0.8.0), claude (0.8.0) still runs it" in keep["description"]
    assert "'gardenia host setup --upgrade --clients codex,claude'" in keep["description"]

    log_path.unlink()
    live = run_cli(args, cwd=tmp_path, env=env)
    assert live.returncode == 0, live.stdout + live.stderr
    assert _agrein_commands(_read_logged_commands(log_path)) == _AGY_AGREIN_REFRESH
    assert which_executable("agrein", env) is not None


def test_host_setup_removes_leftover_agrein_cli_in_the_run_that_refreshes_the_left_out_clients(tmp_path: Path) -> None:
    # An earlier run refreshed Antigravity, so only Codex and a disabled Claude Code copy still run 0.8.0.
    env, _bin_dir, log_path = _leftover_agrein_host(
        tmp_path,
        installers={"uv": {"agrein": "0.8.0"}},
        agrein_client_vers={"agy": "0.9.0"},
        agrein_disabled=("claude",),
    )
    args = ["host", "setup", "--upgrade", "--clients", "codex,claude", "--json"]
    expected = [
        ["codex", "plugin", "marketplace", "upgrade", "agrein"],
        ["codex", "plugin", "add", "agrein@agrein"],
        ["claude", "plugin", "marketplace", "update", "agrein"],
        ["claude", "plugin", "update", "agrein@agrein", "--scope", "user"],
        _UNINSTALL_AGREIN,
    ]

    planned = run_cli([*args, "--dry-run"], cwd=tmp_path, env=env)
    assert planned.returncode == 0, planned.stdout + planned.stderr
    assert _agrein_commands(_planned_commands(planned.stdout)) == expected

    live = run_cli(args, cwd=tmp_path, env=env)
    assert live.returncode == 0, live.stdout + live.stderr
    assert _agrein_commands(_read_logged_commands(log_path)) == expected


@pytest.mark.parametrize(
    "left_out",
    [
        pytest.param({"codex": "0.9.0", "claude": "0.9.1"}, id="plugin-only"),
        pytest.param({"codex": "0.10.0", "claude": "1.0.0"}, id="later-lines"),
        pytest.param({"codex": None, "claude": None}, id="not-installed"),
        pytest.param({"codex": None, "claude": "0.9.0"}, id="not-installed-and-plugin-only"),
    ],
)
def test_host_setup_removes_leftover_agrein_cli_when_clients_outside_clients_run_no_old_agrein_plugin(
    tmp_path: Path, left_out: dict[str, str | None]
) -> None:
    env, _bin_dir, log_path = _leftover_agrein_host(
        tmp_path, installers={"uv": {"agrein": "0.8.0"}}, agrein_client_vers=left_out
    )
    args = ["host", "setup", "--clients", "agy", "--json"]
    expected = [*_AGY_AGREIN_REFRESH, _UNINSTALL_AGREIN]

    planned = run_cli([*args, "--dry-run"], cwd=tmp_path, env=env)
    assert planned.returncode == 0, planned.stdout + planned.stderr
    assert _planned_commands(planned.stdout) == expected

    live = run_cli(args, cwd=tmp_path, env=env)
    assert live.returncode == 0, live.stdout + live.stderr
    assert _agrein_commands(_read_logged_commands(log_path)) == expected


@pytest.mark.parametrize(
    ("version", "label"),
    [
        pytest.param("0.8.9", "0.8.9", id="older"),
        pytest.param(None, "unknown version", id="unversioned"),
    ],
)
def test_host_setup_keeps_leftover_agrein_cli_when_a_left_out_agrein_plugin_is_older_or_unversioned(
    tmp_path: Path, version: str | None, label: str
) -> None:
    others = {"agcoord": "0.10.1", "howhard": "7.3.3", "agroute": "0.18.1", "portula": "0.4.0"}
    claude = [{"id": f"{name}@{name}", "version": ver, "scope": "user", "enabled": True} for name, ver in others.items()]
    claude.append({"id": "agrein@agrein", "version": version, "scope": "user", "enabled": True})
    env, bin_dir, log_path = _leftover_agrein_host(
        tmp_path,
        installers={"uv": {"agrein": "0.8.0"}},
        agrein_client_vers={"codex": None},
        claude_plugins=claude,
    )

    proc = run_cli(["host", "setup", "--clients", "agy", "--json"], cwd=tmp_path, env=env)

    assert proc.returncode == 0, proc.stdout + proc.stderr
    actions = json.loads(proc.stdout)["actions"]
    assert actions[-1]["kind"] == "skip"
    assert f"the installed agrein plugin on claude ({label}) still runs it" in actions[-1]["description"]
    assert "'gardenia host setup --upgrade --clients claude'" in actions[-1]["description"]
    assert _UNINSTALL_AGREIN not in _read_logged_commands(log_path)
    assert which_executable("agrein", env) is not None


@pytest.mark.parametrize("scope", ["project", "local"])
def test_host_setup_keeps_leftover_agrein_cli_while_a_project_or_local_scoped_agrein_plugin_still_runs_it(
    tmp_path: Path, scope: str
) -> None:
    # The user-scoped copy is plugin-only, but the project's own copy still runs ``agrein hook session-start``.
    project = tmp_path / "app"
    env, bin_dir, log_path = _leftover_agrein_host(
        tmp_path,
        installers={"uv": {"agrein": "0.8.0"}},
        agrein_client_vers={"agy": "0.9.0", "codex": "0.9.0"},
        agrein_claude_entries=[
            {"version": "0.9.0", "scope": "user"},
            {"version": "0.8.0", "scope": scope, "projectPath": str(project)},
        ],
    )
    agrein_path = which_executable("agrein", env)
    assert agrein_path is not None

    planned = run_cli([*_LEFTOVER_ARGS, "--dry-run"], cwd=tmp_path, env=env)

    assert planned.returncode == 0, planned.stdout + planned.stderr
    actions = json.loads(planned.stdout)["actions"]
    # Setup refreshes only the user scope, so there is nothing for it to do here and the CLI stays.
    assert _agrein_commands([a["command"] for a in actions if a["kind"] == "command"]) == []
    keep = actions[-1]
    assert (keep["component"], keep["kind"], keep["status"]) == ("agrein", "skip", "skipped")
    assert keep["description"] == (
        f"Keeping agrein CLI 0.8.0 at {agrein_path}: the installed agrein plugin on claude "
        f"({scope} 0.8.0 in {project}) still runs it. To remove it, run "
        f"'claude plugin update agrein@agrein --scope {scope}' "
        f"(or 'claude plugin uninstall agrein@agrein --scope {scope}') in {project}; then run "
        "'gardenia host setup'. Setup removes the CLI once no installed agrein plugin runs it."
    )

    live = run_cli(_LEFTOVER_ARGS, cwd=tmp_path, env=env)
    assert live.returncode == 0, live.stdout + live.stderr
    assert _agrein_commands(_read_logged_commands(log_path)) == []
    assert which_executable("agrein", env) is not None


def test_host_setup_refreshes_the_user_scoped_agrein_plugin_but_keeps_the_cli_for_a_project_copy_it_cannot_refresh(
    tmp_path: Path,
) -> None:
    project = tmp_path / "app"
    env, bin_dir, log_path = _leftover_agrein_host(
        tmp_path,
        installers={"uv": {"agrein": "0.8.0"}},
        agrein_client_vers={"agy": "0.9.0", "codex": "0.9.0"},
        agrein_claude_entries=[
            {"version": "0.8.0", "scope": "user"},
            {"version": "0.8.0", "scope": "project", "projectPath": str(project)},
        ],
    )

    planned = run_cli([*_LEFTOVER_ARGS, "--dry-run"], cwd=tmp_path, env=env)

    assert planned.returncode == 0, planned.stdout + planned.stderr
    actions = json.loads(planned.stdout)["actions"]
    # The user-scoped copy is refreshed (the part setup can do); the project copy is named, and the CLI stays.
    assert _agrein_commands([a["command"] for a in actions if a["kind"] == "command"]) == _AGREIN_REFRESH_COMMANDS[2:4]
    keep = actions[-1]
    assert (keep["component"], keep["kind"], keep["status"]) == ("agrein", "skip", "skipped")
    assert f"the installed agrein plugin on claude (project 0.8.0 in {project}) still runs it." in keep["description"]
    assert "user 0.8.0" not in keep["description"]
    assert f"in {project}; then run 'gardenia host setup'." in keep["description"]

    live = run_cli(_LEFTOVER_ARGS, cwd=tmp_path, env=env)
    assert live.returncode == 0, live.stdout + live.stderr
    assert _agrein_commands(_read_logged_commands(log_path)) == _AGREIN_REFRESH_COMMANDS[2:4]
    assert which_executable("agrein", env) is not None


def test_host_setup_names_every_project_and_local_agrein_copy_it_cannot_refresh(tmp_path: Path) -> None:
    app, other = tmp_path / "app", tmp_path / "other"
    env, bin_dir, _log_path = _leftover_agrein_host(
        tmp_path,
        installers={"uv": {"agrein": "0.8.0"}},
        agrein_client_vers={"agy": "0.9.0", "codex": "0.9.0"},
        agrein_claude_entries=[
            {"version": "0.9.0", "scope": "user"},
            {"version": "0.8.0", "scope": "local", "projectPath": str(app)},
            {"version": None, "scope": "project", "projectPath": str(other)},
            {"version": "0.9.0", "scope": "project", "projectPath": str(tmp_path / "spare")},
        ],
    )

    planned = run_cli([*_LEFTOVER_ARGS, "--dry-run"], cwd=tmp_path, env=env)

    assert planned.returncode == 0, planned.stdout + planned.stderr
    keep = json.loads(planned.stdout)["actions"][-1]
    assert keep["kind"] == "skip"
    assert (
        f"the installed agrein plugin on claude (local 0.8.0 in {app}, project unknown version in {other}) "
        "still runs it."
    ) in keep["description"]
    assert (
        f"run 'claude plugin update agrein@agrein --scope local' (or 'claude plugin uninstall agrein@agrein --scope local') in {app}; "
        f"run 'claude plugin update agrein@agrein --scope project' (or 'claude plugin uninstall agrein@agrein --scope project') in {other}; "
        "then run 'gardenia host setup'."
    ) in keep["description"]
    assert "spare" not in keep["description"]


@pytest.mark.parametrize("scope", ["project", "local"])
def test_host_setup_removes_leftover_agrein_cli_when_every_scope_of_the_agrein_plugin_is_plugin_only(
    tmp_path: Path, scope: str
) -> None:
    env, bin_dir, log_path = _leftover_agrein_host(
        tmp_path,
        installers={"uv": {"agrein": "0.8.0"}},
        agrein_client_vers={"agy": "0.9.0", "codex": "0.9.0"},
        agrein_claude_entries=[
            {"version": "0.9.0", "scope": "user"},
            {"version": "0.9.0", "scope": scope, "projectPath": str(tmp_path / "app")},
        ],
    )

    planned = run_cli([*_LEFTOVER_ARGS, "--dry-run"], cwd=tmp_path, env=env)
    assert planned.returncode == 0, planned.stdout + planned.stderr
    assert _agrein_commands(_planned_commands(planned.stdout)) == [_UNINSTALL_AGREIN]

    live = run_cli(_LEFTOVER_ARGS, cwd=tmp_path, env=env)
    assert live.returncode == 0, live.stdout + live.stderr
    assert _agrein_commands(_read_logged_commands(log_path)) == [_UNINSTALL_AGREIN]


def test_host_setup_refreshes_the_user_scoped_agrein_plugin_then_removes_the_cli_when_the_project_copy_is_plugin_only(
    tmp_path: Path,
) -> None:
    env, _bin_dir, log_path = _leftover_agrein_host(
        tmp_path,
        installers={"uv": {"agrein": "0.8.0"}},
        agrein_client_vers={"agy": "0.9.0", "codex": "0.9.0"},
        agrein_claude_entries=[
            {"version": "0.8.0", "scope": "user"},
            {"version": "0.9.0", "scope": "project", "projectPath": str(tmp_path / "app")},
        ],
    )
    expected = [*_AGREIN_REFRESH_COMMANDS[2:4], _UNINSTALL_AGREIN]

    planned = run_cli([*_LEFTOVER_ARGS, "--dry-run"], cwd=tmp_path, env=env)
    assert planned.returncode == 0, planned.stdout + planned.stderr
    assert _agrein_commands(_planned_commands(planned.stdout)) == expected

    live = run_cli(_LEFTOVER_ARGS, cwd=tmp_path, env=env)
    assert live.returncode == 0, live.stdout + live.stderr
    assert _agrein_commands(_read_logged_commands(log_path)) == expected


def test_host_setup_keeps_leftover_agrein_cli_while_an_agrein_plugin_from_another_marketplace_still_runs_it(
    tmp_path: Path,
) -> None:
    # Setup updates ``agrein@agrein``, so a user-scoped copy installed from a fork's marketplace stays as it is.
    env, bin_dir, log_path = _leftover_agrein_host(
        tmp_path,
        installers={"uv": {"agrein": "0.8.0"}},
        agrein_client_vers={"agy": "0.9.0", "codex": "0.9.0"},
        agrein_claude_entries=[{"version": "0.9.0"}, {"id": "agrein@fork", "version": "0.8.0"}],
    )

    proc = run_cli(_LEFTOVER_ARGS, cwd=tmp_path, env=env)

    assert proc.returncode == 0, proc.stdout + proc.stderr
    actions = json.loads(proc.stdout)["actions"]
    keep = actions[-1]
    assert keep["kind"] == "skip"
    assert "the installed agrein plugin on claude (user 0.8.0 as agrein@fork) still runs it." in keep["description"]
    assert (
        "run 'claude plugin update agrein@fork --scope user' (or 'claude plugin uninstall agrein@fork --scope user'); "
        "then run 'gardenia host setup'."
    ) in keep["description"]
    assert _agrein_commands(_read_logged_commands(log_path)) == []
    assert which_executable("agrein", env) is not None


_CODEX_FORK_STEP = (
    "run 'codex plugin marketplace upgrade fork' and 'codex plugin add agrein@fork' "
    "(or 'codex plugin remove agrein@fork')"
)


def test_host_setup_keeps_leftover_agrein_cli_while_a_codex_agrein_plugin_from_another_marketplace_still_runs_it(
    tmp_path: Path,
) -> None:
    # Codex's only agrein plugin comes from a fork's marketplace: setup installs agrein@agrein beside it, and the
    # fork's copy, which setup never refreshes, still runs the CLI.
    env, bin_dir, log_path = _leftover_agrein_host(
        tmp_path,
        installers={"uv": {"agrein": "0.8.0"}},
        agrein_client_vers={"codex": None, "claude": "0.9.0", "agy": "0.9.0"},
    )
    agrein_path = which_executable("agrein", env)
    assert agrein_path is not None
    add_codex_plugin(tmp_path / "home", "agrein@fork", version="0.8.0")

    planned = run_cli([*_LEFTOVER_ARGS, "--dry-run"], cwd=tmp_path, env=env)

    assert planned.returncode == 0, planned.stdout + planned.stderr
    actions = json.loads(planned.stdout)["actions"]
    commands = [a["command"] for a in actions if a["kind"] == "command"]
    assert ["codex", "plugin", "add", "agrein@agrein"] in commands
    assert _UNINSTALL_AGREIN not in commands
    keep = actions[-1]
    assert (keep["component"], keep["kind"], keep["status"]) == ("agrein", "skip", "skipped")
    assert keep["description"] == (
        f"Keeping agrein CLI 0.8.0 at {agrein_path}: the installed agrein plugin on codex "
        f"(user 0.8.0 as agrein@fork) still runs it. To remove it, {_CODEX_FORK_STEP}; then run "
        "'gardenia host setup'. Setup removes the CLI once no installed agrein plugin runs it."
    )

    live = run_cli(_LEFTOVER_ARGS, cwd=tmp_path, env=env)
    assert live.returncode == 0, live.stdout + live.stderr
    assert _UNINSTALL_AGREIN not in _read_logged_commands(log_path)
    assert which_executable("agrein", env) is not None


def test_host_setup_refreshes_the_codex_agrein_plugin_but_keeps_the_cli_for_a_copy_from_another_marketplace(
    tmp_path: Path,
) -> None:
    env, bin_dir, log_path = _leftover_agrein_host(
        tmp_path,
        installers={"uv": {"agrein": "0.8.0"}},
        agrein_client_vers={"claude": "0.9.0", "agy": "0.9.0"},
    )
    add_codex_plugin(tmp_path / "home", "agrein@fork", version="0.8.0")

    planned = run_cli([*_LEFTOVER_ARGS, "--dry-run"], cwd=tmp_path, env=env)

    assert planned.returncode == 0, planned.stdout + planned.stderr
    actions = json.loads(planned.stdout)["actions"]
    # agrein@agrein is refreshed (the part setup can do), and only the fork's copy is named as still running the CLI.
    assert _agrein_commands([a["command"] for a in actions if a["kind"] == "command"]) == _AGREIN_REFRESH_COMMANDS[4:]
    keep = actions[-1]
    assert keep["kind"] == "skip"
    assert "the installed agrein plugin on codex (user 0.8.0 as agrein@fork) still runs it." in keep["description"]
    assert f"To remove it, {_CODEX_FORK_STEP}; then run 'gardenia host setup'." in keep["description"]

    live = run_cli(_LEFTOVER_ARGS, cwd=tmp_path, env=env)
    assert live.returncode == 0, live.stdout + live.stderr
    assert _agrein_commands(_read_logged_commands(log_path)) == _AGREIN_REFRESH_COMMANDS[4:]
    assert which_executable("agrein", env) is not None


@pytest.mark.parametrize(
    ("version", "clause"),
    [
        pytest.param("0.8.9", "the installed agrein plugin on codex (user 0.8.9 as agrein@fork) still runs it", id="older"),
        pytest.param(
            None,
            "the installed agrein plugin on codex (user unknown version as agrein@fork) still runs it",
            id="no-version",
        ),
        pytest.param(
            "0.9.0rc1",
            "the installed agrein plugin on codex (user 0.9.0rc1 as agrein@fork) reports a version gardenia does not "
            "recognize, so it may still run the CLI",
            id="unparseable-version",
        ),
    ],
)
def test_host_setup_keeps_leftover_agrein_cli_when_a_codex_agrein_plugin_from_another_marketplace_is_older_or_unreadable(
    tmp_path: Path, version: str | None, clause: str
) -> None:
    env, bin_dir, log_path = _leftover_agrein_host(
        tmp_path,
        installers={"uv": {"agrein": "0.8.0"}},
        agrein_client_vers={"codex": "0.9.0", "claude": "0.9.0", "agy": "0.9.0"},
    )
    # A disabled copy still counts: it can be enabled again.
    add_codex_plugin(tmp_path / "home", "agrein@fork", version=version, enabled=False)

    proc = run_cli(_LEFTOVER_ARGS, cwd=tmp_path, env=env)

    assert proc.returncode == 0, proc.stdout + proc.stderr
    keep = json.loads(proc.stdout)["actions"][-1]
    assert keep["kind"] == "skip"
    assert clause in keep["description"]
    assert _UNINSTALL_AGREIN not in _read_logged_commands(log_path)
    assert which_executable("agrein", env) is not None


def test_host_setup_keeps_leftover_agrein_cli_when_a_refresh_exits_zero_but_a_legacy_copy_stays_listed(
    tmp_path: Path,
) -> None:
    # The fake claude accepts the update and still lists agrein 0.8.0, so the refresh did not take.
    env, bin_dir, log_path = _leftover_agrein_host(
        tmp_path,
        installers={"uv": {"agrein": "0.8.0"}},
        agrein_client_vers={"claude": "0.8.0", "codex": "0.9.0", "agy": "0.9.0"},
        refresh_applies=False,
    )

    proc = run_cli(["host", "setup", "--upgrade", "--clients", "claude", "--json"], cwd=tmp_path, env=env)

    assert proc.returncode == 0, proc.stdout + proc.stderr
    actions = json.loads(proc.stdout)["actions"]
    update = next(a for a in actions if a["command"] == ["claude", "plugin", "update", "agrein@agrein", "--scope", "user"])
    assert update["status"] == "executed"
    keep = actions[-1]
    assert (keep["kind"], keep["status"]) == ("skip", "skipped")
    assert "after this run's refreshes, the installed agrein plugin on claude (0.8.0) still runs it" in keep["description"]
    assert _UNINSTALL_AGREIN not in _read_logged_commands(log_path)
    assert which_executable("agrein", env) is not None


def test_host_setup_removes_leftover_agrein_cli_when_a_codex_agrein_plugin_from_another_marketplace_is_plugin_only(
    tmp_path: Path,
) -> None:
    env, _bin_dir, log_path = _leftover_agrein_host(
        tmp_path,
        installers={"uv": {"agrein": "0.8.0"}},
        agrein_client_vers={"codex": "0.9.0", "claude": "0.9.0", "agy": "0.9.0"},
    )
    add_codex_plugin(tmp_path / "home", "agrein@fork", version="0.9.0")
    # A plugin with another name from the same marketplace is not an agrein copy.
    add_codex_plugin(tmp_path / "home", "other@fork", version="0.1.0")

    planned = run_cli([*_LEFTOVER_ARGS, "--dry-run"], cwd=tmp_path, env=env)
    assert planned.returncode == 0, planned.stdout + planned.stderr
    assert _agrein_commands(_planned_commands(planned.stdout)) == [_UNINSTALL_AGREIN]

    live = run_cli(_LEFTOVER_ARGS, cwd=tmp_path, env=env)
    assert live.returncode == 0, live.stdout + live.stderr
    assert _agrein_commands(_read_logged_commands(log_path)) == [_UNINSTALL_AGREIN]


@pytest.mark.parametrize(
    ("scope", "version", "cli_stays"),
    [
        pytest.param("project", "0.9.0", False, id="project"),
        pytest.param("local", "0.9.0", False, id="local"),
        pytest.param("project", "0.8.0", True, id="old-project-copy"),
    ],
)
def test_host_setup_plans_no_claude_command_for_an_agrein_copy_outside_the_user_scope(
    tmp_path: Path, scope: str, version: str, cli_stays: bool
) -> None:
    env, bin_dir, log_path = _leftover_agrein_host(
        tmp_path,
        installers={"uv": {"agrein": "0.8.0"}},
        agrein_client_vers={"agy": "0.9.0", "codex": "0.9.0"},
        agrein_claude_entries=[
            {"version": version, "scope": scope, "enabled": False, "projectPath": str(tmp_path / "app")}
        ],
    )
    args = ["host", "setup", "--clients", "claude", "--json"]

    planned = run_cli([*args, "--dry-run"], cwd=tmp_path, env=env)

    assert planned.returncode == 0, planned.stdout + planned.stderr
    actions = json.loads(planned.stdout)["actions"]
    commands = [a["command"] for a in actions if a["kind"] == "command"]
    # The only copy is outside the user scope: setup installs, updates and enables nothing for Claude Code.
    assert _claude_plugin_changes(commands) == []
    plugin_actions = [a for a in actions if a["component"] == "claude:agrein"]
    assert [a["kind"] for a in plugin_actions] == ["skip"]
    assert plugin_actions[-1]["description"] == (
        f"Claude Code copy 'agrein@agrein' (version {version}, disabled, {scope} scope) is left as it is: "
        "setup manages only 'agrein@agrein' in the user scope."
    )
    assert (_UNINSTALL_AGREIN in commands) is not cli_stays

    live = run_cli(args, cwd=tmp_path, env=env)
    assert live.returncode == 0, live.stdout + live.stderr
    logged = _read_logged_commands(log_path)
    assert _claude_plugin_changes(logged) == []
    assert (_UNINSTALL_AGREIN in logged) is not cli_stays


def test_host_setup_leaves_a_disabled_user_scoped_claude_agrein_plugin_beside_a_project_copy(
    tmp_path: Path,
) -> None:
    # The user-scoped copy stays disabled beside a project copy.
    env, _bin_dir, log_path = _leftover_agrein_host(
        tmp_path,
        installers={"uv": {"agrein": "0.8.0"}},
        agrein_client_vers={"agy": "0.9.0", "codex": "0.9.0"},
        agrein_claude_entries=[
            {"version": "0.9.0", "scope": "user", "enabled": False},
            {"version": "0.9.0", "scope": "project", "enabled": True, "projectPath": str(tmp_path / "app")},
        ],
    )
    args = ["host", "setup", "--clients", "claude", "--json"]

    planned = run_cli([*args, "--dry-run"], cwd=tmp_path, env=env)
    assert planned.returncode == 0, planned.stdout + planned.stderr
    assert _agrein_commands(_planned_commands(planned.stdout)) == [
        _UNINSTALL_AGREIN,
    ]

    live = run_cli(args, cwd=tmp_path, env=env)
    assert live.returncode == 0, live.stdout + live.stderr
    assert _agrein_commands(_read_logged_commands(log_path)) == [
        _UNINSTALL_AGREIN,
    ]


def test_host_setup_keeps_leftover_agrein_cli_while_a_claude_agrein_plugin_has_no_scope(tmp_path: Path) -> None:
    # Claude Code lists the only agrein copy without a scope. It is not the user-scoped copy that setup manages.
    env, bin_dir, log_path = _leftover_agrein_host(
        tmp_path,
        installers={"uv": {"agrein": "0.8.0"}},
        agrein_client_vers={"agy": "0.9.0", "codex": "0.9.0"},
        agrein_claude_entries=[{"version": "0.8.0", "scope": None}],
    )

    planned = run_cli([*_LEFTOVER_ARGS, "--dry-run"], cwd=tmp_path, env=env)

    assert planned.returncode == 0, planned.stdout + planned.stderr
    actions = json.loads(planned.stdout)["actions"]
    commands = [a["command"] for a in actions if a["kind"] == "command"]
    assert _claude_plugin_changes(commands) == []
    assert _UNINSTALL_AGREIN not in commands
    (note,) = [a["description"] for a in actions if a["component"] == "claude:agrein" and a["kind"] == "skip"]
    assert note == (
        "Claude Code copy 'agrein@agrein' (version 0.8.0, enabled, no scope reported) is left as it is: "
        "setup manages only 'agrein@agrein' in the user scope."
    )
    keep = actions[-1]
    assert (keep["component"], keep["kind"], keep["status"]) == ("agrein", "skip", "skipped")
    assert "the installed agrein plugin on claude (unscoped 0.8.0) still runs it." in keep["description"]
    assert (
        "To remove it, update or remove the copy of agrein@agrein that 'claude plugin list --json' reports without "
        "a scope yourself; then run 'gardenia host setup'."
    ) in keep["description"]

    live = run_cli(_LEFTOVER_ARGS, cwd=tmp_path, env=env)
    assert live.returncode == 0, live.stdout + live.stderr
    logged = _read_logged_commands(log_path)
    # Setup installs, updates and enables nothing for the unscoped copy, and keeps the CLI.
    assert _claude_plugin_changes(logged) == []
    assert _UNINSTALL_AGREIN not in logged
    assert which_executable("agrein", env) is not None


@pytest.mark.parametrize(
    ("entry", "label", "step"),
    [
        # A plugin synced from a claude.ai account has the scope synced, and an id that ends in @synced.
        pytest.param(
            {"id": "agrein@synced", "version": "0.8.0", "scope": "synced"},
            "synced 0.8.0 as agrein@synced",
            "update or remove the synced-scoped copy of agrein@synced yourself",
            id="synced",
        ),
        pytest.param(
            {"version": "0.8.0", "scope": "session"},
            "session 0.8.0",
            "update or remove the session-scoped copy of agrein@agrein yourself",
            id="session-with-the-plain-id",
        ),
        pytest.param(
            {"version": "0.8.0", "scope": ""},
            "unscoped 0.8.0",
            "update or remove the copy of agrein@agrein that 'claude plugin list --json' reports without a scope "
            "yourself",
            id="empty",
        ),
    ],
)
def test_host_setup_keeps_leftover_agrein_cli_while_a_claude_agrein_plugin_has_a_scope_it_does_not_know(
    tmp_path: Path, entry: dict[str, Any], label: str, step: str
) -> None:
    env, bin_dir, log_path = _leftover_agrein_host(
        tmp_path,
        installers={"uv": {"agrein": "0.8.0"}},
        agrein_client_vers={"agy": "0.9.0", "codex": "0.9.0"},
        agrein_claude_entries=[{"version": "0.9.0"}, entry],
    )

    proc = run_cli(_LEFTOVER_ARGS, cwd=tmp_path, env=env)

    assert proc.returncode == 0, proc.stdout + proc.stderr
    keep = json.loads(proc.stdout)["actions"][-1]
    assert keep["kind"] == "skip"
    assert f"the installed agrein plugin on claude ({label}) still runs it." in keep["description"]
    assert f"To remove it, {step}; then run 'gardenia host setup'." in keep["description"]
    assert _agrein_commands(_read_logged_commands(log_path)) == []
    assert which_executable("agrein", env) is not None


def test_host_setup_removes_leftover_agrein_cli_while_codex_is_off_path(tmp_path: Path) -> None:
    # Codex is not inspected while its binary is off PATH, so its old agrein plugin does not keep the CLI.
    env, bin_dir, log_path = _leftover_agrein_host(
        tmp_path,
        installers={"uv": {"agrein": "0.8.0"}},
        agrein_client_vers={"codex": "0.8.0", "claude": "0.9.0", "agy": "0.9.0"},
    )
    remove_shim(bin_dir, "codex")
    args = ["host", "setup", "--json"]

    planned = run_cli([*args, "--dry-run"], cwd=tmp_path, env=env)

    assert planned.returncode == 0, planned.stdout + planned.stderr
    actions = json.loads(planned.stdout)["actions"]
    assert _agrein_commands([a["command"] for a in actions if a["kind"] == "command"]) == [_UNINSTALL_AGREIN]

    live = run_cli(args, cwd=tmp_path, env=env)
    assert live.returncode == 0, live.stdout + live.stderr
    assert _UNINSTALL_AGREIN in _read_logged_commands(log_path)


@pytest.mark.parametrize(
    "codex_version",
    [pytest.param("0.9.0", id="plugin-only"), pytest.param(None, id="not-installed")],
)
def test_host_setup_removes_leftover_agrein_cli_when_codex_off_path_has_no_old_agrein_plugin(
    tmp_path: Path, codex_version: str | None
) -> None:
    env, bin_dir, log_path = _leftover_agrein_host(
        tmp_path,
        installers={"uv": {"agrein": "0.8.0"}},
        agrein_client_vers={"codex": codex_version, "claude": "0.9.0", "agy": "0.9.0"},
    )
    remove_shim(bin_dir, "codex")
    args = ["host", "setup", "--json"]

    planned = run_cli([*args, "--dry-run"], cwd=tmp_path, env=env)
    assert planned.returncode == 0, planned.stdout + planned.stderr
    assert _agrein_commands(_planned_commands(planned.stdout)) == [_UNINSTALL_AGREIN]

    live = run_cli(args, cwd=tmp_path, env=env)
    assert live.returncode == 0, live.stdout + live.stderr
    assert _agrein_commands(_read_logged_commands(log_path)) == [_UNINSTALL_AGREIN]


def test_host_setup_keeps_leftover_agrein_cli_while_the_host_config_leaves_an_old_agrein_plugin_unmanaged(
    tmp_path: Path,
) -> None:
    env, bin_dir, log_path = _leftover_agrein_host(tmp_path, installers={"uv": {"agrein": "0.8.0"}})
    # The agrein plugin is limited to Antigravity, so a plain run refreshes it there and nowhere else.
    _write_host_config(tmp_path, '[[plugins]]\nname = "agrein"\nclients = ["agy"]\n')
    args = ["host", "setup", "--json"]

    planned = run_cli([*args, "--dry-run"], cwd=tmp_path, env=env)

    assert planned.returncode == 0, planned.stdout + planned.stderr
    actions = json.loads(planned.stdout)["actions"]
    assert [a["command"] for a in actions if a["kind"] == "command"] == _AGY_AGREIN_REFRESH
    keep = actions[-1]
    assert (keep["component"], keep["kind"], keep["status"]) == ("agrein", "skip", "skipped")
    assert "the installed agrein plugin on codex (0.8.0), claude (0.8.0) still runs it" in keep["description"]
    config_path = tmp_path / "home" / ".config" / "gardenia" / "config.toml"
    assert (
        "update or uninstall the agrein plugin on codex and claude yourself, or add them to the 'clients' of its "
        f"[[plugins]] entry in {config_path}; then run 'gardenia host setup --upgrade --clients codex,claude'"
    ) in keep["description"]
    # Naming the clients is not enough here: setup never touches a plugin the host config does not manage.
    assert "This run does not refresh it there" not in keep["description"]

    live = run_cli(args, cwd=tmp_path, env=env)
    assert live.returncode == 0, live.stdout + live.stderr
    assert _agrein_commands(_read_logged_commands(log_path)) == _AGY_AGREIN_REFRESH
    assert which_executable("agrein", env) is not None


@pytest.mark.parametrize("clients", ["agy", "claude"])
def test_host_setup_keeps_leftover_agrein_cli_while_a_client_plugin_list_cannot_be_read(
    tmp_path: Path, clients: str
) -> None:
    # Claude Code cannot list its plugins, so its agrein plugin may be an old one, even when it is a target.
    env, bin_dir, log_path = _leftover_agrein_host(tmp_path, installers={"uv": {"agrein": "0.8.0"}}, agrein_ver="0.9.0")
    make_python_shim(bin_dir, "claude", "import sys\nsys.exit(1)\n", log_path=log_path)

    proc = run_cli(["host", "setup", "--clients", clients, "--dry-run", "--json"], cwd=tmp_path, env=env)

    assert proc.returncode == 0, proc.stdout + proc.stderr
    actions = json.loads(proc.stdout)["actions"]
    assert _UNINSTALL_AGREIN not in [a["command"] for a in actions if a["kind"] == "command"]
    keep = actions[-1]
    assert (keep["component"], keep["kind"], keep["status"]) == ("agrein", "skip", "skipped")
    assert "the agrein plugin on claude could not be read, so it may still run it" in keep["description"]
    assert "'gardenia host check --clients claude'" in keep["description"]
    assert "then run 'gardenia host setup --upgrade --clients claude'" in keep["description"]


@pytest.mark.parametrize(
    "unmanaged",
    [
        pytest.param({"codex": None, "claude": None}, id="not-installed"),
        pytest.param({"codex": "0.9.0", "claude": "0.9.0"}, id="plugin-only"),
    ],
)
def test_host_setup_removes_leftover_agrein_cli_when_the_host_config_leaves_no_old_agrein_plugin_unmanaged(
    tmp_path: Path, unmanaged: dict[str, str | None]
) -> None:
    env, _bin_dir, log_path = _leftover_agrein_host(
        tmp_path, installers={"uv": {"agrein": "0.8.0"}}, agrein_client_vers=unmanaged
    )
    _write_host_config(tmp_path, '[[plugins]]\nname = "agrein"\nclients = ["agy"]\n')

    planned = run_cli(["host", "setup", "--dry-run", "--json"], cwd=tmp_path, env=env)

    assert planned.returncode == 0, planned.stdout + planned.stderr
    assert _planned_commands(planned.stdout) == [*_AGY_AGREIN_REFRESH, _UNINSTALL_AGREIN]
    assert _agrein_commands(_read_logged_commands(log_path)) == []


def test_host_setup_uninstalls_leftover_agrein_cli_without_refreshing_plugin_only_agrein_plugins(
    tmp_path: Path,
) -> None:
    env, bin_dir, _log_path = _leftover_agrein_host(
        tmp_path, installers={"uv": {"agrein": "0.8.0"}}, agrein_ver="0.9.0"
    )

    planned = run_cli([*_LEFTOVER_ARGS, "--dry-run"], cwd=tmp_path, env=env)

    assert planned.returncode == 0, planned.stdout + planned.stderr
    actions = json.loads(planned.stdout)["actions"]
    # Nothing calls the CLI any more, so no plugin is refreshed before it goes.
    assert [a["command"] for a in actions if a["kind"] == "command"] == [_UNINSTALL_AGREIN]
    plugin_steps = [a for a in actions if a["component"] in ("agy:agrein", "claude:agrein", "codex:agrein")]
    assert [a["status"] for a in plugin_steps] == ["skipped"] * 3
    assert all("(0.9.0) is up to date" in a["description"] for a in plugin_steps)
    assert which_executable("agrein", env) is not None


def test_host_setup_leaves_agrein_cli_alone_when_host_config_defines_that_tool(tmp_path: Path) -> None:
    env, bin_dir, log_path = _leftover_agrein_host(tmp_path, installers={"uv": {"agrein": "0.8.0"}})
    config_path = tmp_path / "home" / ".config" / "gardenia" / "config.toml"
    config_path.parent.mkdir(parents=True, exist_ok=True)
    config_path.write_text(
        '[[tools]]\nname = "agrein"\ninstall_target = "git+https://example.invalid/agrein-fork.git"\n'
        'min_version = "0.8.0"\n',
        encoding="utf-8",
    )

    planned = run_cli([*_LEFTOVER_ARGS, "--dry-run"], cwd=tmp_path, env=env)

    assert planned.returncode == 0, planned.stdout + planned.stderr
    actions = json.loads(planned.stdout)["actions"]
    # The configured tool is the host's own: it is checked like any CLI, and nothing is retired.
    assert [a["command"] for a in actions if a["kind"] == "command"] == []
    assert any(a["component"] == "agrein" and "already satisfies >= 0.8.0" in a["description"] for a in actions)
    assert which_executable("agrein", env) is not None


def test_host_setup_does_not_compare_agrein_plugin_version_with_any_cli(tmp_path: Path) -> None:
    env, home, bin_dir = make_isolated_env(tmp_path)
    log_path = tmp_path / "calls.jsonl"
    _install_logging_installer(bin_dir, "uv", log_path)
    healthy = {"agcoord": "0.10.1", "howhard": "7.3.3", "agroute": "0.18.1", "portula": "0.4.0"}
    # No agrein CLI exists, and the agrein plugin is at a different version on every client.
    install_healthy_host_shims(
        bin_dir,
        home,
        agy_plugins=[{"name": name, "enabled": True, "version": version} for name, version in healthy.items()]
        + [{"name": "agrein", "enabled": True, "version": "0.8.0"}],
        claude_plugins=[
            {"id": f"{name}@{name}", "version": version, "scope": "user", "enabled": True}
            for name, version in {**healthy, "agrein": "0.9.0"}.items()
        ],
        codex_versions={**healthy, "agrein": "0.9.1"},
        log_path=log_path,
    )

    proc = run_cli(["host", "setup", "--clients", "agy,claude,codex", "--json"], cwd=tmp_path, env=env)

    assert proc.returncode == 0, proc.stdout + proc.stderr
    actions = json.loads(proc.stdout)["actions"]
    assert [a for a in actions if a["kind"] == "command" and a["component"].split(":")[-1] == "agrein"] == []
    agrein_skips = [a for a in actions if a["component"].split(":")[-1] == "agrein"]
    assert [a["component"] for a in agrein_skips] == ["agy:agrein", "claude:agrein", "codex:agrein"]
    assert all(a["status"] == "skipped" and "is up to date" in a["description"] for a in agrein_skips)


def _agcoord_pair_host(
    tmp_path: Path, *, client_ver: str, broker_ver: str = "0.14.0", **pair_options: Any
) -> tuple[dict[str, str], Path, Path]:
    env, home, bin_dir = make_isolated_env(tmp_path)
    log_path = tmp_path / "calls.jsonl"
    install_healthy_host_shims(bin_dir, home, agc_ver=client_ver, log_path=log_path)
    install_agcoord_pair(
        bin_dir, tmp_path, client_ver=client_ver, broker_ver=broker_ver, log_path=log_path, **pair_options
    )
    return env, bin_dir, log_path


def _agc_reaches_broker(bin_dir: Path, env: dict[str, str]) -> bool:
    agc_exe = which_executable("agc", env)
    assert agc_exe is not None
    proc = subprocess.run(
        [agc_exe, "--json", "list", "--limit", "1"], env=env, capture_output=True, text=True, check=False
    )
    return proc.returncode == 0


def _broker_errors(tmp_path: Path, env: dict[str, str]) -> list[dict[str, str]]:
    check = json.loads(run_cli(["host", "check", "--json"], cwd=tmp_path, env=env, platform="linux").stdout)
    return [f for f in check["findings"] if f["component"] == "agcoord-broker" and f["severity"] == "error"]


@pytest.mark.parametrize(
    ("installer", "expected_command"),
    [
        ("uv", ["uv", "tool", "install", "--upgrade", "agcoord>=0.14.0,<0.15.0"]),
        ("pipx", ["pipx", "install", "--force", "agcoord>=0.14.0,<0.15.0"]),
    ],
)
def test_host_setup_upgrade_keeps_agc_client_on_preserved_broker_minor_line(
    tmp_path: Path, installer: str, expected_command: list[str]
) -> None:
    env, bin_dir, log_path = _agcoord_pair_host(tmp_path, client_ver="0.14.1")

    proc = run_cli(
        ["host", "setup", "--upgrade", "--installer", installer, "--clients", "agy", "--json"],
        cwd=tmp_path,
        env=env,
        platform="linux",
    )

    assert proc.returncode == 0, proc.stdout + proc.stderr
    assert _agc_reaches_broker(bin_dir, env)
    assert _broker_errors(tmp_path, env) == []
    cmds = _read_logged_commands(log_path)
    assert expected_command in cmds
    assert not any(c[:2] == ["agc", "host"] for c in cmds)
    agcoord_action = next(a for a in json.loads(proc.stdout)["actions"] if a["component"] == "agcoord")
    assert "0.14.0" in agcoord_action["description"]
    assert "0.14.1" in agcoord_action["description"]
    assert "gardenia host setup --upgrade --broker enforced" in agcoord_action["description"]


def test_host_setup_upgrade_moves_agc_client_to_new_minor_when_same_run_upgrades_broker(tmp_path: Path) -> None:
    env, _bin_dir, log_path = _agcoord_pair_host(tmp_path, client_ver="0.14.1")

    proc = run_cli(
        ["host", "setup", "--upgrade", "--broker", "enforced", "--clients", "agy", "--json"],
        cwd=tmp_path,
        env=env,
        platform="linux",
    )

    assert proc.returncode == 0, proc.stdout + proc.stderr
    cmds = _read_logged_commands(log_path)
    assert ["uv", "tool", "install", "--upgrade", "agcoord"] in cmds
    assert cmds.index(["uv", "tool", "install", "--upgrade", "agcoord"]) < cmds.index(
        ["agc", "host", "upgrade", "--download"]
    )


def test_host_setup_returns_skewed_agc_client_to_running_broker_minor_line(tmp_path: Path) -> None:
    env, bin_dir, log_path = _agcoord_pair_host(tmp_path, client_ver="0.15.0")
    assert not _agc_reaches_broker(bin_dir, env)

    proc = run_cli(["host", "setup", "--clients", "agy", "--json"], cwd=tmp_path, env=env, platform="linux")

    assert proc.returncode == 0, proc.stdout + proc.stderr
    assert _agc_reaches_broker(bin_dir, env)
    assert _broker_errors(tmp_path, env) == []
    cmds = _read_logged_commands(log_path)
    assert ["uv", "tool", "install", "--upgrade", "agcoord>=0.14.0,<0.15.0"] in cmds
    assert not any(c[:2] == ["agc", "host"] for c in cmds)
    agcoord_action = next(a for a in json.loads(proc.stdout)["actions"] if a["component"] == "agcoord")
    assert agcoord_action["description"].startswith("Move agcoord CLI")
    assert "Upgrade" not in agcoord_action["description"]


@pytest.mark.parametrize(
    ("tool_override", "expected_in_error"),
    [
        ('min_version = "0.15.0"', ">= 0.15.0"),
        ('min_version = "0.14.5"\ninstall_target = "git+https://example.invalid/agcoord.git"', "git+https://example.invalid/agcoord.git"),
    ],
)
def test_host_setup_refuses_agc_client_change_it_cannot_keep_on_broker_minor_line(
    tmp_path: Path, tool_override: str, expected_in_error: str
) -> None:
    env, bin_dir, log_path = _agcoord_pair_host(tmp_path, client_ver="0.14.1")
    config_path = tmp_path / "home" / ".config" / "gardenia" / "config.toml"
    config_path.parent.mkdir(parents=True, exist_ok=True)
    config_path.write_text(f'[[tools]]\nname = "agcoord"\n{tool_override}\n', encoding="utf-8")

    proc = run_cli(
        ["host", "setup", "--upgrade", "--clients", "agy", "--json"], cwd=tmp_path, env=env, platform="linux"
    )

    assert proc.returncode == 2, proc.stdout + proc.stderr
    error = json.loads(proc.stdout)["error"]
    assert "0.14.0" in error
    assert "0.14.1" in error
    assert expected_in_error in error
    assert "gardenia host setup --upgrade --broker enforced" in error
    assert not any(c[0] in ("uv", "pipx") for c in _read_logged_commands(log_path))
    assert _agc_reaches_broker(bin_dir, env)


def test_host_setup_upgrade_leaves_unpinnable_agc_client_already_on_broker_minor_line(tmp_path: Path) -> None:
    env, bin_dir, log_path = _agcoord_pair_host(tmp_path, client_ver="0.14.1")
    config_path = tmp_path / "home" / ".config" / "gardenia" / "config.toml"
    config_path.parent.mkdir(parents=True, exist_ok=True)
    config_path.write_text(
        '[[tools]]\nname = "agcoord"\ninstall_target = "git+https://example.invalid/agcoord.git"\n', encoding="utf-8"
    )

    proc = run_cli(
        ["host", "setup", "--upgrade", "--clients", "agy", "--json"], cwd=tmp_path, env=env, platform="linux"
    )

    assert proc.returncode == 0, proc.stdout + proc.stderr
    assert _agc_reaches_broker(bin_dir, env)
    cmds = _read_logged_commands(log_path)
    assert not any(c[0] == "uv" and any("agcoord" in arg for arg in c) for c in cmds)
    agcoord_action = next(a for a in json.loads(proc.stdout)["actions"] if a["component"] == "agcoord")
    assert agcoord_action["kind"] == "skip"
    assert "0.14.0" in agcoord_action["description"]


_HELD_UV_UPGRADE = ["uv", "tool", "install", "--upgrade", "agcoord>=0.14.0,<0.15.0"]


@pytest.mark.parametrize("discovery", ["no-path", "config-fails", "identity-fails"])
def test_host_setup_upgrade_holds_agc_client_to_its_own_line_when_reachable_broker_version_is_unknown(
    tmp_path: Path, discovery: str
) -> None:
    env, bin_dir, log_path = _agcoord_pair_host(tmp_path, client_ver="0.14.1", discovery=discovery)

    proc = run_cli(
        ["host", "setup", "--upgrade", "--clients", "agy", "--json"], cwd=tmp_path, env=env, platform="linux"
    )

    assert proc.returncode == 0, proc.stdout + proc.stderr
    assert _agc_reaches_broker(bin_dir, env)
    cmds = _read_logged_commands(log_path)
    assert _HELD_UV_UPGRADE in cmds
    assert ["uv", "tool", "install", "--upgrade", "agcoord"] not in cmds


def test_host_setup_upgrade_holds_agc_client_to_its_own_line_when_skipped_broker_is_unidentified(
    tmp_path: Path,
) -> None:
    env, _bin_dir, log_path = _agcoord_pair_host(
        tmp_path, client_ver="0.14.1", discovery="config-fails", reachable=False
    )

    proc = run_cli(
        ["host", "setup", "--upgrade", "--broker", "skip", "--clients", "agy", "--json"],
        cwd=tmp_path,
        env=env,
        platform="linux",
    )

    assert proc.returncode == 0, proc.stdout + proc.stderr
    cmds = _read_logged_commands(log_path)
    assert _HELD_UV_UPGRADE in cmds
    assert ["uv", "tool", "install", "--upgrade", "agcoord"] not in cmds


def test_host_setup_refuses_agc_client_change_when_neither_client_nor_broker_line_is_known(tmp_path: Path) -> None:
    env, _bin_dir, log_path = _agcoord_pair_host(
        tmp_path, client_ver="unknown", discovery="config-fails", reachable=False
    )

    proc = run_cli(
        ["host", "setup", "--upgrade", "--broker", "skip", "--clients", "agy", "--json"],
        cwd=tmp_path,
        env=env,
        platform="linux",
    )

    assert proc.returncode == 2, proc.stdout + proc.stderr
    error = json.loads(proc.stdout)["error"]
    assert "could not be determined" in error
    assert "gardenia host setup --upgrade --broker enforced" in error
    assert not any(c[0] in ("uv", "pipx") for c in _read_logged_commands(log_path))


def test_host_setup_upgrade_with_broker_skip_keeps_agc_client_on_broker_minor_line(tmp_path: Path) -> None:
    env, bin_dir, log_path = _agcoord_pair_host(tmp_path, client_ver="0.14.1")

    proc = run_cli(
        ["host", "setup", "--upgrade", "--broker", "skip", "--clients", "agy", "--json"],
        cwd=tmp_path,
        env=env,
        platform="linux",
    )

    assert proc.returncode == 0, proc.stdout + proc.stderr
    assert _agc_reaches_broker(bin_dir, env)
    assert _HELD_UV_UPGRADE in _read_logged_commands(log_path)


def test_host_setup_upgrade_with_broker_user_moves_agc_client_and_user_broker_together(tmp_path: Path) -> None:
    env, _bin_dir, log_path = _agcoord_pair_host(tmp_path, client_ver="0.14.1", broker_mode="admission-only")

    proc = run_cli(
        ["host", "setup", "--upgrade", "--broker", "user", "--clients", "agy", "--json"],
        cwd=tmp_path,
        env=env,
        platform="linux",
    )

    assert proc.returncode == 0, proc.stdout + proc.stderr
    cmds = _read_logged_commands(log_path)
    assert cmds.index(["uv", "tool", "install", "--upgrade", "agcoord"]) < cmds.index(
        ["agc", "host", "install", "--user"]
    )


def test_host_setup_returns_skewed_agc_client_to_broker_minor_line_with_pipx(tmp_path: Path) -> None:
    env, bin_dir, log_path = _agcoord_pair_host(tmp_path, client_ver="0.15.0")

    proc = run_cli(
        ["host", "setup", "--installer", "pipx", "--clients", "agy", "--json"],
        cwd=tmp_path,
        env=env,
        platform="linux",
    )

    assert proc.returncode == 0, proc.stdout + proc.stderr
    assert _agc_reaches_broker(bin_dir, env)
    assert ["pipx", "install", "--force", "agcoord>=0.14.0,<0.15.0"] in _read_logged_commands(log_path)


def test_host_setup_moves_agc_client_older_than_broker_up_to_broker_minor_line(tmp_path: Path) -> None:
    env, bin_dir, log_path = _agcoord_pair_host(tmp_path, client_ver="0.13.2")
    assert not _agc_reaches_broker(bin_dir, env)

    proc = run_cli(["host", "setup", "--clients", "agy", "--json"], cwd=tmp_path, env=env, platform="linux")

    assert proc.returncode == 0, proc.stdout + proc.stderr
    assert _agc_reaches_broker(bin_dir, env)
    assert _broker_errors(tmp_path, env) == []
    cmds = _read_logged_commands(log_path)
    assert _HELD_UV_UPGRADE in cmds
    assert not any(c[:2] == ["agc", "host"] for c in cmds)


def test_host_setup_installs_missing_agc_client_unconstrained_because_no_broker_can_be_identified(
    tmp_path: Path,
) -> None:
    env, bin_dir, log_path = _agcoord_pair_host(tmp_path, client_ver="0.14.1")
    remove_shim(bin_dir, "agc")

    proc = run_cli(
        ["host", "setup", "--broker", "skip", "--clients", "agy", "--json"], cwd=tmp_path, env=env, platform="linux"
    )

    assert proc.returncode == 0, proc.stdout + proc.stderr
    assert ["uv", "tool", "install", "agcoord"] in _read_logged_commands(log_path)


def test_host_setup_upgrades_enforced_broker_and_skewed_agc_client_together(tmp_path: Path) -> None:
    env, _bin_dir, log_path = _agcoord_pair_host(tmp_path, client_ver="0.15.0")

    proc = run_cli(
        ["host", "setup", "--upgrade", "--broker", "enforced", "--clients", "agy", "--json"],
        cwd=tmp_path,
        env=env,
        platform="linux",
    )

    assert proc.returncode == 0, proc.stdout + proc.stderr
    cmds = _read_logged_commands(log_path)
    assert ["agc", "host", "upgrade", "--download"] in cmds
    assert ["agc", "host", "install", "--download"] not in cmds
    assert ["uv", "tool", "install", "--upgrade", "agcoord"] in cmds


@pytest.mark.parametrize(
    ("discovery", "expected_in_error"),
    [("ok", "cgroup-v2"), ("config-fails", "could not be determined")],
)
def test_host_setup_refuses_broker_user_over_broker_a_skewed_agc_client_cannot_reach(
    tmp_path: Path, discovery: str, expected_in_error: str
) -> None:
    env, _bin_dir, log_path = _agcoord_pair_host(tmp_path, client_ver="0.15.0", discovery=discovery)

    proc = run_cli(
        ["host", "setup", "--broker", "user", "--clients", "agy", "--json"], cwd=tmp_path, env=env, platform="linux"
    )

    assert proc.returncode == 2, proc.stdout + proc.stderr
    assert expected_in_error in json.loads(proc.stdout)["error"]
    cmds = _read_logged_commands(log_path)
    assert not any(c[0] in ("uv", "pipx") or c[:2] == ["agc", "host"] for c in cmds)


def test_host_setup_returns_skewed_agc_client_using_broker_version_from_client_refusal(tmp_path: Path) -> None:
    env, bin_dir, log_path = _agcoord_pair_host(tmp_path, client_ver="0.15.0", discovery="config-fails")

    proc = run_cli(["host", "setup", "--clients", "agy", "--json"], cwd=tmp_path, env=env, platform="linux")

    assert proc.returncode == 0, proc.stdout + proc.stderr
    assert _agc_reaches_broker(bin_dir, env)
    cmds = _read_logged_commands(log_path)
    assert _HELD_UV_UPGRADE in cmds
    assert not any(c[:2] == ["agc", "host"] for c in cmds)


# A fake codex whose refresh exits 0 and leaves the plugin list that __AFTER_ADD__ holds (a JSON text).
CODEX_LISTING_AFTER_ADD = """
import json
import sys
from pathlib import Path

LISTING = Path(__LISTING__)
args = sys.argv[1:]
if "--version" in sys.argv:
    print("codex-cli 0.177.4")
    sys.exit(0)
if args[:3] == ["plugin", "list", "--json"]:
    print(LISTING.read_text(encoding="utf-8"))
    sys.exit(0)
if args[:2] == ["plugin", "add"]:
    LISTING.write_text(__AFTER_ADD__, encoding="utf-8")
sys.exit(0)
"""


def test_host_setup_keeps_leftover_agrein_cli_while_a_nameless_codex_agrein_fork_plugin_still_runs_it(
    tmp_path: Path,
) -> None:
    # The fork's Codex entry has no name key. It is still a copy that runs the CLI, so setup keeps the CLI.
    env, bin_dir, _log_path = _leftover_agrein_host(
        tmp_path,
        installers={"uv": {"agrein": "0.8.0"}},
        agrein_client_vers={"codex": None, "claude": "0.9.0", "agy": "0.9.0"},
    )
    agrein_path = which_executable("agrein", env)
    assert agrein_path is not None
    add_codex_plugin(tmp_path / "home", "agrein@fork", version="0.8.0", named=False)

    planned = run_cli([*_LEFTOVER_ARGS, "--dry-run"], cwd=tmp_path, env=env)

    assert planned.returncode == 0, planned.stdout + planned.stderr
    assert _UNINSTALL_AGREIN not in _planned_commands(planned.stdout)
    keep = json.loads(planned.stdout)["actions"][-1]
    assert (keep["component"], keep["kind"], keep["status"]) == ("agrein", "skip", "skipped")
    assert keep["description"] == (
        f"Keeping agrein CLI 0.8.0 at {agrein_path}: the installed agrein plugin on codex "
        f"(user 0.8.0 as agrein@fork) still runs it. To remove it, {_CODEX_FORK_STEP}; then run "
        "'gardenia host setup'. Setup removes the CLI once no installed agrein plugin runs it."
    )


def test_host_setup_refreshes_a_codex_agrein_plugin_that_has_no_name_before_removing_the_cli(tmp_path: Path) -> None:
    # Codex lists the stack's own plugin with no name key. Setup must still see the 0.8.0 copy, refresh it, and only
    # then remove the CLI, rather than report it as up to date.
    env, _bin_dir, log_path = _leftover_agrein_host(
        tmp_path,
        installers={"uv": {"agrein": "0.8.0"}},
        agrein_client_vers={"codex": "0.8.0", "claude": "0.9.0", "agy": "0.9.0"},
    )
    add_codex_plugin(tmp_path / "home", "agrein@agrein", version="0.8.0", named=False)

    planned = run_cli([*_LEFTOVER_ARGS, "--dry-run"], cwd=tmp_path, env=env)

    assert planned.returncode == 0, planned.stdout + planned.stderr
    assert ["codex", "plugin", "add", "agrein@agrein"] in _planned_commands(planned.stdout)
    assert "Codex plugin 'agrein@agrein' (0.8.0) is up to date." not in planned.stdout

    log_path.unlink()
    live = run_cli(_LEFTOVER_ARGS, cwd=tmp_path, env=env)
    assert live.returncode == 0, live.stdout + live.stderr
    assert _UNINSTALL_AGREIN in _read_logged_commands(log_path)


def test_host_setup_keeps_leftover_agrein_cli_when_codex_lists_a_malformed_entry_only_after_the_refresh(
    tmp_path: Path,
) -> None:
    # Codex's list reads cleanly before the refresh, so setup refreshes the copy. Its re-list after the refresh has an
    # installed entry that names no plugin, so the listing is unreadable and the CLI stays.
    env, bin_dir, log_path = _leftover_agrein_host(
        tmp_path,
        installers={"uv": {"agrein": "0.8.0"}},
        agrein_client_vers={"codex": "0.8.0", "claude": "0.9.0", "agy": "0.9.0"},
    )
    listing = codex_listing_path(tmp_path / "home")
    make_python_shim(
        bin_dir,
        "codex",
        CODEX_LISTING_AFTER_ADD.replace("__LISTING__", repr(str(listing))).replace(
            "__AFTER_ADD__", repr(json.dumps({"installed": [{"version": "0.9.0", "enabled": True}], "available": []}))
        ),
        log_path=log_path,
    )

    live = run_cli(_LEFTOVER_ARGS, cwd=tmp_path, env=env)

    assert live.returncode == 0, live.stdout + live.stderr
    actions = json.loads(live.stdout)["actions"]
    assert ["codex", "plugin", "add", "agrein@agrein"] in [a["command"] for a in actions if a["kind"] == "command"]
    keep = actions[-1]
    assert (keep["component"], keep["kind"], keep["status"]) == ("agrein", "skip", "skipped")
    assert "the agrein plugin on codex could not be read, so it may still run it" in keep["description"]
    assert _UNINSTALL_AGREIN not in _read_logged_commands(log_path)
    assert which_executable("agrein", env) is not None


def _append_listed_entry(home: Path, client: str, entry: Any) -> None:
    """Add one installed entry to the fake client's plugin list, after the healthy shims have written it."""

    if client == "codex":
        path, key = codex_listing_path(home), "installed"
    else:
        path = home / ("fake-claude-plugin-list.json" if client == "claude" else "fake-agy-plugin-list.json")
        key = "plugins"
    payload = json.loads(path.read_text(encoding="utf-8"))
    payload[key].append(entry)
    path.write_text(json.dumps(payload), encoding="utf-8")


@pytest.mark.parametrize(
    ("client", "case", "value"),
    [
        pytest.param(client, case, value, id=f"{client}-{case}")
        for client, case, value, readable in IDENTIFIER_ROWS
        if not readable
    ],
)
def test_host_setup_keeps_the_leftover_cli_while_a_listed_identifier_is_unusable(
    tmp_path: Path, client: str, case: str, value: Any
) -> None:
    env, _bin_dir, _log_path = _leftover_agrein_host(tmp_path, installers={"uv": {"agrein": "0.8.0"}})
    _append_listed_entry(tmp_path / "home", client, identifier_entry(client, value))

    planned = run_cli([*_LEFTOVER_ARGS, "--dry-run"], cwd=tmp_path, env=env)

    assert planned.returncode == 0, planned.stdout + planned.stderr
    assert _UNINSTALL_AGREIN not in _planned_commands(planned.stdout)
    keep = json.loads(planned.stdout)["actions"][-1]
    assert (keep["component"], keep["kind"], keep["status"]) == ("agrein", "skip", "skipped")
    assert f"the agrein plugin on {client} could not be read, so it may still run it" in keep["description"]


_CODEX_UNREADABLE_ROWS = [
    pytest.param(case, value, id=case)
    for client, case, value, readable in IDENTIFIER_ROWS
    if client == "codex" and not readable
]


@pytest.mark.parametrize(("case", "value"), _CODEX_UNREADABLE_ROWS)
def test_host_setup_keeps_the_leftover_cli_when_codex_relists_an_unusable_identifier_after_the_refresh(
    tmp_path: Path, case: str, value: Any
) -> None:
    # Codex's list reads cleanly before the refresh, so setup refreshes the copy. The re-list after the refresh has an
    # entry without a usable identifier, so the listing is unreadable and the CLI stays.
    env, bin_dir, log_path = _leftover_agrein_host(
        tmp_path,
        installers={"uv": {"agrein": "0.8.0"}},
        agrein_client_vers={"codex": "0.8.0", "claude": "0.9.0", "agy": "0.9.0"},
    )
    listing = codex_listing_path(tmp_path / "home")
    after_add = json.dumps({"installed": [identifier_entry("codex", value)], "available": []})
    make_python_shim(
        bin_dir,
        "codex",
        CODEX_LISTING_AFTER_ADD.replace("__LISTING__", repr(str(listing))).replace("__AFTER_ADD__", repr(after_add)),
        log_path=log_path,
    )

    live = run_cli(_LEFTOVER_ARGS, cwd=tmp_path, env=env)

    assert live.returncode == 0, live.stdout + live.stderr
    actions = json.loads(live.stdout)["actions"]
    assert ["codex", "plugin", "add", "agrein@agrein"] in [a["command"] for a in actions if a["kind"] == "command"]
    keep = actions[-1]
    assert (keep["component"], keep["kind"], keep["status"]) == ("agrein", "skip", "skipped")
    assert "the agrein plugin on codex could not be read, so it may still run it" in keep["description"]
    assert _UNINSTALL_AGREIN not in _read_logged_commands(log_path)
    assert which_executable("agrein", env) is not None


@pytest.mark.parametrize("client", ["codex", "claude", "agy"])
def test_host_setup_keeps_the_cli_for_a_case_variant_copy_and_plans_no_refresh_for_it(tmp_path: Path, client: str) -> None:
    # A copy whose name differs only in case still runs the CLI, so the CLI stays. Refresh matches the plugin name
    # exactly, so setup plans nothing for that copy.
    env, _bin_dir, _log_path = _leftover_agrein_host(tmp_path, installers={"uv": {"agrein": "0.8.0"}})
    variant = "Agrein" if client == "agy" else "Agrein@agrein"
    _append_listed_entry(tmp_path / "home", client, identifier_entry(client, variant))

    planned = run_cli([*_LEFTOVER_ARGS, "--dry-run"], cwd=tmp_path, env=env)

    assert planned.returncode == 0, planned.stdout + planned.stderr
    commands = _planned_commands(planned.stdout)
    assert _UNINSTALL_AGREIN not in commands
    assert not any(variant in " ".join(command) for command in commands)
    keep = json.loads(planned.stdout)["actions"][-1]
    assert f"as {variant}) still runs it" in keep["description"]


_UNINSTALL_PIPX = ["pipx", "uninstall", "agrein"]

PIPX_VENV_CASES = [
    pytest.param("agrein", {"main_package": {"package": "agrein"}}, True, id="venv-and-package-agrein"),
    pytest.param("Agrein", {"main_package": {"package": "agrein"}}, True, id="names-agrein-in-another-case"),
    pytest.param("agrein", {"main_package": {"package": "howhard"}}, False, id="metadata-names-another-package"),
    pytest.param("agrein", {}, False, id="no-main-package"),
    pytest.param("agrein", {"main_package": None}, False, id="main-package-not-an-object"),
    pytest.param("agrein", {"main_package": {}}, False, id="package-missing"),
    pytest.param("agrein", {"main_package": {"package": 7}}, False, id="package-not-a-string"),
    pytest.param("agrein", "agrein", False, id="metadata-not-an-object"),
    pytest.param("agrein-old", {"main_package": {"package": "agrein"}}, False, id="venv-named-otherwise"),
]


@pytest.mark.parametrize(("venv_name", "metadata", "counted"), PIPX_VENV_CASES)
def test_pipx_counts_a_copy_only_when_its_venv_and_recorded_package_both_name_agrein(
    tmp_path: Path, venv_name: str, metadata: Any, counted: bool
) -> None:
    env, bin_dir, log_path = _leftover_agrein_host(tmp_path, installers={})
    snapshot = {"pipx_spec_version": "0.1", "venvs": {venv_name: {"metadata": metadata}}}
    make_python_shim(
        bin_dir,
        "pipx",
        f"import sys\nif sys.argv[1:] == ['list', '--json']:\n    print({json.dumps(snapshot)!r})\nsys.exit(0)\n",
        log_path=log_path,
    )

    planned = run_cli([*_LEFTOVER_ARGS, "--dry-run"], cwd=tmp_path, env=env)

    assert planned.returncode == 0, planned.stdout + planned.stderr
    assert (_UNINSTALL_PIPX in _planned_commands(planned.stdout)) is counted


def _write_list_shim(bin_dir: Path, installer: str, mode: str) -> None:
    """Install a fake uv or pipx whose list prints bytes that are not UTF-8, or exits 1."""

    argv = ["tool", "list"] if installer == "uv" else ["list", "--json"]
    reply = "sys.stdout.buffer.write(b'agrein v0.8.0\\n\\xff\\n')" if mode == "undecodable" else "sys.exit(1)"
    make_python_shim(bin_dir, installer, f"import sys\nif sys.argv[1:] == {argv!r}:\n    {reply}\nsys.exit(0)\n")


@pytest.mark.parametrize("installer", ["uv", "pipx"])
def test_a_list_whose_output_is_not_utf8_is_read_like_a_failed_list(tmp_path: Path, installer: str) -> None:
    env, bin_dir, _log_path = _leftover_agrein_host(tmp_path, installers={})
    _write_list_shim(bin_dir, installer, "undecodable")
    undecodable = run_cli([*_LEFTOVER_ARGS, "--dry-run"], cwd=tmp_path, env=env)
    _write_list_shim(bin_dir, installer, "failing")
    failing = run_cli([*_LEFTOVER_ARGS, "--dry-run"], cwd=tmp_path, env=env)

    assert undecodable.returncode == failing.returncode == 0, undecodable.stdout + undecodable.stderr
    assert "Traceback" not in undecodable.stderr
    assert json.loads(undecodable.stdout)["actions"] == json.loads(failing.stdout)["actions"]
    commands = _planned_commands(undecodable.stdout)
    assert _UNINSTALL_AGREIN not in commands
    assert _UNINSTALL_PIPX not in commands


# A plugin list that cannot be read: setup plans a skip, and no plugin command, for each managed plugin of that client.


@pytest.fixture
def short_plugin_list_timeout(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(clients_mod, "PLUGIN_LIST_TIMEOUT_SECONDS", 0.5)


def _unreadable_host(tmp_path: Path, client: str, mode: str) -> tuple[dict[str, str], Path]:
    env, home, bin_dir = make_isolated_env(tmp_path)
    log_path = tmp_path / "calls.jsonl"
    install_healthy_host_shims(bin_dir, home, log_path=log_path)
    _install_logging_installer(bin_dir, "uv", log_path)
    break_plugin_list(home, client, mode)
    return env, log_path


@pytest.mark.parametrize("upgrade", [False, True], ids=["plan", "upgrade"])
@pytest.mark.parametrize("mode", UNREADABLE_PLUGIN_LISTS)
@pytest.mark.parametrize("client", SUPPORTED_CLIENTS)
def test_an_unreadable_plugin_list_plans_a_skip_and_no_plugin_command(
    tmp_path: Path, short_plugin_list_timeout: None, client: str, mode: str, upgrade: bool
) -> None:
    env, _log_path = _unreadable_host(tmp_path, client, mode)

    res = setup_host(clients=[client], broker="skip", upgrade=upgrade, dry_run=True, env=env, platform="linux")

    assert res["ok"] is True
    skips = [action for action in res["actions"] if action["component"].startswith(f"{client}:")]
    assert skips
    assert {(action["kind"], action["status"]) for action in skips} == {("skip", "skipped")}
    command = unreadable_plugin_list_command(client, mode)
    for action in skips:
        assert "unknown" in action["description"]
        assert f"Run '{command}' to see why." in action["description"]
    client_commands = [a for a in res["actions"] if a["kind"] == "command" and a["command"][0] == client]
    assert client_commands == []


@pytest.mark.parametrize("client", SUPPORTED_CLIENTS)
def test_a_readable_plugin_list_with_no_plugins_still_plans_the_installs(tmp_path: Path, client: str) -> None:
    env, home, bin_dir = make_isolated_env(tmp_path)
    install_healthy_host_shims(bin_dir, home)
    empty_plugin_list(home, client)

    res = setup_host(clients=[client], broker="skip", dry_run=True, env=env, platform="linux")

    skips = [a for a in res["actions"] if a["kind"] == "skip" and a["component"].startswith(f"{client}:")]
    assert skips == []
    installs = [a["command"] for a in res["actions"] if a["kind"] == "command" and a["command"][0] == client]
    assert any("agrein" in " ".join(command) for command in installs)


@pytest.mark.parametrize("client", SUPPORTED_CLIENTS)
def test_an_unreadable_plugin_list_leaves_the_plan_of_the_other_clients_alone(
    tmp_path: Path, short_plugin_list_timeout: None, client: str
) -> None:
    env, _log_path = _unreadable_host(tmp_path, client, "garbage")
    others = [name for name in SUPPORTED_CLIENTS if name != client]

    untargeted = setup_host(clients=others, broker="skip", upgrade=True, dry_run=True, env=env, platform="linux")
    assert [a for a in untargeted["actions"] if a["component"].startswith(f"{client}:")] == []

    targeted = setup_host(
        clients=list(SUPPORTED_CLIENTS), broker="skip", upgrade=True, dry_run=True, env=env, platform="linux"
    )
    for other in others:
        commands = [a for a in targeted["actions"] if a["kind"] == "command" and a["command"][0] == other]
        assert commands, f"{other} still gets its plan"
    broken = [a for a in targeted["actions"] if a["component"].startswith(f"{client}:")]
    assert broken and {a["kind"] for a in broken} == {"skip"}


@pytest.mark.parametrize("client", SUPPORTED_CLIENTS)
def test_an_unreadable_plugin_list_keeps_the_leftover_agrein_cli(
    tmp_path: Path, short_plugin_list_timeout: None, client: str
) -> None:
    env, _bin_dir, _log_path = _leftover_agrein_host(tmp_path, installers={"uv": {"agrein": "0.8.0"}})
    break_plugin_list(tmp_path / "home", client, "garbage")

    res = setup_host(clients=list(SUPPORTED_CLIENTS), broker="skip", dry_run=True, env=env, platform="linux")

    commands = [a["command"] for a in res["actions"] if a["kind"] == "command"]
    assert _UNINSTALL_AGREIN not in commands
    assert [a for a in res["actions"] if a["component"] == "agrein" and a["kind"] == "skip"]


@pytest.mark.parametrize("mode", UNREADABLE_PLUGIN_LISTS)
@pytest.mark.parametrize("client", SUPPORTED_CLIENTS)
def test_host_check_exits_1_and_names_the_command_for_an_unreadable_plugin_list(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
    short_plugin_list_timeout: None,
    client: str,
    mode: str,
) -> None:
    env, _log_path = _unreadable_host(tmp_path, client, mode)
    monkeypatch.setattr("os.environ", dict(env))

    rc = cli_main(["host", "check", "--json"])

    data = json.loads(capsys.readouterr().out)
    command = unreadable_plugin_list_command(client, mode)
    assert rc == 1
    assert data["ok"] is False
    assert data["host"]["clients"][client]["error_command"] == command
    errors = [f for f in data["findings"] if f["component"] == client and f["severity"] == "error"]
    assert [finding["remediation"] for finding in errors] == [command]


@pytest.mark.parametrize("mode", UNREADABLE_PLUGIN_LISTS)
@pytest.mark.parametrize("client", SUPPORTED_CLIENTS)
def test_host_setup_exits_0_and_runs_no_plugin_command_for_an_unreadable_plugin_list(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
    short_plugin_list_timeout: None,
    client: str,
    mode: str,
) -> None:
    env, log_path = _unreadable_host(tmp_path, client, mode)
    monkeypatch.setattr("os.environ", dict(env))

    rc = cli_main(["host", "setup", "--broker", "skip", "--clients", client, "--json"])

    data = json.loads(capsys.readouterr().out)
    assert (rc, data["ok"]) == (0, True)
    skips = [action for action in data["actions"] if action["component"].startswith(f"{client}:")]
    assert skips and {action["kind"] for action in skips} == {"skip"}
    changes = [args for args in logged_calls(log_path, client) if args[:1] == ["plugin"] and args[1:2] != ["list"]]
    assert changes == []


def test_an_unusable_claude_entry_makes_the_whole_list_unreadable_so_setup_plans_no_install(tmp_path: Path) -> None:
    # The review's reproduction: a stack plugin is enabled at 0.15.0, and a second entry has no id. The listing is
    # unreadable, so setup plans only skips for claude and no install, and host check reports the listing.
    env, home, bin_dir = make_isolated_env(tmp_path)
    install_healthy_host_shims(
        bin_dir,
        home,
        claude_plugins=[
            {"id": "howhard@howhard", "version": "0.15.0", "scope": "user", "enabled": True},
            {"scope": "user", "version": "0.8.0", "enabled": True},
        ],
    )

    planned = run_cli(["host", "setup", "--clients", "claude", "--json", "--dry-run"], cwd=tmp_path, env=env)

    assert planned.returncode == 0, planned.stdout + planned.stderr
    actions = json.loads(planned.stdout)["actions"]
    claude = [a for a in actions if a["component"].startswith("claude:")]
    assert claude and {a["kind"] for a in claude} == {"skip"}
    assert all("Run 'claude plugin list --json' to see why." in a["description"] for a in claude)

    checked = run_cli(["host", "check", "--clients", "claude", "--json"], cwd=tmp_path, env=env)
    assert checked.returncode == 1, checked.stdout + checked.stderr
    assert json.loads(checked.stdout)["host"]["clients"]["claude"]["error_command"] == "claude plugin list --json"


def _claude_host(tmp_path: Path, agrein_claude_entries: list[dict[str, Any]]) -> tuple[dict[str, str], Path]:
    # Claude Code lists the given agrein entries, and the other stack plugins healthy. No agrein CLI is left behind.
    env, home, bin_dir = make_isolated_env(tmp_path)
    log_path = tmp_path / "calls.jsonl"
    install_healthy_host_shims(bin_dir, home, agrein_claude_entries=agrein_claude_entries, log_path=log_path)
    _install_logging_installer(bin_dir, "uv", log_path)
    return env, log_path


_CLAUDE_SCOPE_WORDS = {"user": "user scope", "project": "project scope", None: "no scope reported"}


def _claude_plugin_changes(commands: list[list[str]]) -> list[list[str]]:
    """The commands that change Claude Code plugins: every plugin command except a listing."""
    return [c for c in commands if c[:2] == ["claude", "plugin"] and c[2:3] != ["list"]]


@pytest.mark.parametrize("upgrade", [False, True], ids=["plan", "upgrade"])
@pytest.mark.parametrize("enabled", [True, False], ids=["enabled", "disabled"])
@pytest.mark.parametrize("scope", ["user", "project", None], ids=["user", "project", "no-scope"])
def test_host_setup_on_claude_leaves_a_fork_copy_alone_and_plans_nothing_for_claude(
    tmp_path: Path, scope: str | None, enabled: bool, upgrade: bool
) -> None:
    entry: dict[str, Any] = {"id": "agrein@fork", "version": "0.8.0", "scope": scope, "enabled": enabled}
    if scope == "project":
        entry["projectPath"] = str(tmp_path / "app")
    env, _log_path = _claude_host(tmp_path, [entry])
    args = ["host", "setup", "--clients", "claude", "--json", *(["--upgrade"] if upgrade else [])]

    planned = run_cli([*args, "--dry-run"], cwd=tmp_path, env=env)

    assert planned.returncode == 0, planned.stdout + planned.stderr
    claude = [a for a in json.loads(planned.stdout)["actions"] if a["component"] == "claude:agrein"]
    # The fork copy is the only copy: setup plans no install, no update and no enable, only the one skip.
    assert [a["kind"] for a in claude] == ["skip"]
    state = "enabled" if enabled else "disabled"
    assert claude[0]["description"] == (
        f"Claude Code copy 'agrein@fork' (version 0.8.0, {state}, {_CLAUDE_SCOPE_WORDS[scope]}) is left as it is: "
        "setup manages only 'agrein@agrein' in the user scope."
    )

    checked = run_cli(["host", "check", "--clients", "claude", "--json"], cwd=tmp_path, env=env)
    data = json.loads(checked.stdout)
    plugin = data["host"]["clients"]["claude"]["plugins"]["agrein"]
    assert {key: plugin[key] for key in ("installed", "id", "enabled", "version", "scope")} == {
        "installed": True,
        "id": "agrein@fork",
        "enabled": enabled,
        "version": "0.8.0",
        "scope": scope,
    }
    assert [f for f in data["findings"] if f["component"] == "claude:agrein" and "is not installed" in f["message"]] == []


@pytest.mark.parametrize("upgrade", [False, True], ids=["plan", "upgrade"])
@pytest.mark.parametrize("fork_enabled", [True, False], ids=["fork-enabled", "fork-disabled"])
@pytest.mark.parametrize("managed_enabled", [True, False], ids=["managed-enabled", "managed-disabled"])
def test_host_setup_on_claude_with_both_copies_manages_the_user_copy_and_ignores_the_fork(
    tmp_path: Path, managed_enabled: bool, fork_enabled: bool, upgrade: bool
) -> None:
    entries = [
        {"id": "agrein@agrein", "version": "0.9.0", "scope": "user", "enabled": managed_enabled},
        {"id": "agrein@fork", "version": "0.8.0", "scope": "user", "enabled": fork_enabled},
    ]
    env, _log_path = _claude_host(tmp_path, entries)
    args = ["host", "setup", "--clients", "claude", "--json", *(["--upgrade"] if upgrade else [])]

    planned = run_cli([*args, "--dry-run"], cwd=tmp_path, env=env)

    assert planned.returncode == 0, planned.stdout + planned.stderr
    claude = [a for a in json.loads(planned.stdout)["actions"] if a["component"] == "claude:agrein"]
    commands = [a["command"] for a in claude if a["kind"] == "command"]
    expected: list[list[str]] = []
    if upgrade:
        expected += [
            ["claude", "plugin", "marketplace", "update", "agrein"],
            ["claude", "plugin", "update", "agrein@agrein", "--scope", "user"],
        ]
    assert commands == expected
    # The managed copy is planned as usual. The fork gets neither an action nor a note beside it.
    state = "is up to date" if managed_enabled else "is disabled and is left as it is"
    up_to_date = [] if upgrade else [f"Claude Code plugin 'agrein@agrein' (0.9.0) {state}."]
    assert [a["description"] for a in claude if a["kind"] == "skip"] == up_to_date


def test_host_setup_on_claude_never_runs_a_command_on_the_fork_copy(tmp_path: Path) -> None:
    entries = [
        {"id": "agrein@agrein", "version": "0.9.0", "scope": "user", "enabled": False},
        {"id": "agrein@fork", "version": "0.8.0", "scope": "user", "enabled": True},
    ]
    env, log_path = _claude_host(tmp_path, entries)

    live = run_cli(["host", "setup", "--clients", "claude", "--json", "--upgrade"], cwd=tmp_path, env=env)

    assert live.returncode == 0, live.stdout + live.stderr
    logged = [c for c in _read_logged_commands(log_path) if c[:2] == ["claude", "plugin"]]
    assert ["claude", "plugin", "update", "agrein@agrein", "--scope", "user"] in logged
    assert ["claude", "plugin", "enable", "agrein@agrein", "--scope", "user"] not in logged
    assert not any("agrein@fork" in c for c in logged)


def test_host_setup_keeps_retired_cli_for_a_disabled_codex_copy(tmp_path: Path) -> None:
    env, bin_dir, log_path = _leftover_agrein_host(
        tmp_path,
        installers={"uv": {"agrein": "0.8.0"}},
        agrein_client_vers={"agy": "0.9.0", "claude": "0.9.0"},
        agrein_disabled=("codex",),
    )
    args = ["host", "setup", "--clients", "codex", "--upgrade", "--json"]
    planned = run_cli([*args, "--dry-run"], cwd=tmp_path, env=env)
    assert planned.returncode == 0, planned.stdout + planned.stderr
    assert _UNINSTALL_AGREIN not in _planned_commands(planned.stdout)
    live = run_cli(args, cwd=tmp_path, env=env)
    assert live.returncode == 0, live.stdout + live.stderr
    assert _agrein_commands(_read_logged_commands(log_path)) == []
    assert which_executable("agrein", env) is not None


def test_host_setup_windows_installs_portula_skips_agcoord_and_writes_appdata_reserves(tmp_path: Path) -> None:
    env, posix_home, bin_dir = make_isolated_env(tmp_path)
    win_home = tmp_path / "win-home"
    appdata = win_home / "AppData" / "Roaming"
    appdata.mkdir(parents=True)
    env.pop("XDG_CONFIG_HOME", None)
    env["USERPROFILE"] = str(win_home)
    env["APPDATA"] = str(appdata)
    env["HOME"] = str(posix_home)

    log_path = tmp_path / "calls.jsonl"
    _install_logging_installer(bin_dir, "uv", log_path)
    for client in ("agy", "claude"):
        make_python_shim(
            bin_dir,
            client,
            """
            import sys
            if sys.argv[1:4] == ["plugin", "list", "--json"]:
                print("[]")
            """,
            log_path=log_path,
        )
    make_python_shim(bin_dir, "codex", _EMPTY_CODEX_LIST, log_path=log_path)

    planned = run_cli(
        ["host", "setup", "--clients", "agy,claude,codex", "--reserve-pct", "7.5", "--dry-run", "--json"],
        cwd=tmp_path,
        env=env,
        platform="win32",
    )
    assert planned.returncode == 0, planned.stdout + planned.stderr
    planned_cmds = _planned_commands(planned.stdout)
    assert ["uv", "tool", "install", "portula"] in planned_cmds
    assert ["uv", "tool", "install", "agcoord"] not in planned_cmds
    assert ["agy", "plugin", "install", "https://github.com/xu-hao/portula"] in planned_cmds
    assert ["claude", "plugin", "install", "portula@portula", "--scope", "user"] in planned_cmds
    assert ["codex", "plugin", "add", "portula@portula"] in planned_cmds

    live = run_cli(
        ["host", "setup", "--clients", "agy,claude,codex", "--reserve-pct", "7.5", "--json"],
        cwd=tmp_path,
        env=env,
        platform="win32",
    )
    assert live.returncode == 0, live.stdout + live.stderr
    agroute_cfg = appdata / "agroute" / "config.toml"
    assert agroute_cfg.is_file()
    assert not (posix_home / ".config" / "agroute" / "config.toml").exists()
    assert tomllib.loads(agroute_cfg.read_text(encoding="utf-8"))["agents"]["agy"]["host_reserve_pct"] == 7.5


def test_host_setup_windows_failed_action_formats_powershell_recovery_via_cli(tmp_path: Path) -> None:
    env, home, bin_dir = make_isolated_env(tmp_path)
    env.pop("XDG_CONFIG_HOME", None)
    appdata = home / "AppData" / "Roaming"
    appdata.mkdir(parents=True, exist_ok=True)
    env["USERPROFILE"] = str(home)
    env["APPDATA"] = str(appdata)
    install_healthy_host_shims(bin_dir, home)
    install_installer_shim(bin_dir, "uv")
    remove_shim(bin_dir, "agc")

    plugin_dir = tmp_path / "O'Brien plugins" / "demo"
    plugin_dir.mkdir(parents=True)
    cfg = appdata / "gardenia" / "config.toml"
    cfg.parent.mkdir(parents=True, exist_ok=True)
    cfg.write_text(
        f'[[plugins]]\nname = "demo"\nsource = {json.dumps(str(plugin_dir))}\nclients = ["agy"]\n',
        encoding="utf-8",
    )

    agy_state = home / "fake-agy-plugin-list.json"
    make_python_shim(
        bin_dir,
        "agy",
        f"""
        import json, sys
        from pathlib import Path
        args = sys.argv[1:]
        if "--version" in args:
            print("1.6.1")
            sys.exit(0)
        if args[:2] == ["plugin", "list"]:
            state = json.loads(Path({str(agy_state)!r}).read_text(encoding="utf-8"))
            print(json.dumps(state["plugins"]))
            sys.exit(0)
        if args[:2] == ["plugin", "install"]:
            print("simulated install failure", file=sys.stderr)
            sys.exit(1)
        sys.exit(0)
        """,
    )

    proc = run_cli(["host", "setup", "--clients", "agy", "--broker", "skip"], cwd=tmp_path, env=env, platform="win32")
    assert proc.returncode == 1, proc.stdout + proc.stderr
    expected = str(plugin_dir).replace("'", "''")
    assert f"$ agy plugin install '{expected}'" in proc.stdout
    assert "This step failed. Run 'gardenia host setup' again, or run what is left:" in proc.stdout
    assert "'\"'\"'" not in proc.stdout
