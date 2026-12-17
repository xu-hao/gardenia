"""Hermetic behavioral tests for ``gardenia host setup``."""

from __future__ import annotations

import json
from pathlib import Path
import subprocess
import tomllib
from typing import Any

from conftest import (
    install_agcoord_pair,
    install_healthy_host_shims,
    make_isolated_env,
    make_python_shim,
    run_cli,
)
import pytest

from gardenia.cli import main as cli_main
import gardenia.host as host_mod
from gardenia.host import setup_host
from gardenia.models import GardeniaError


def _install_logging_installer(bin_dir: Path, name: str, log_path: Path) -> None:
    make_python_shim(
        bin_dir,
        name,
        f"""
        import json, sys
        with open({str(log_path)!r}, 'a', encoding='utf-8') as fh:
            fh.write(json.dumps({{'argv': sys.argv}}) + '\\n')
        sys.exit(0)
        """,
    )


def _read_logged_commands(log_path: Path) -> list[list[str]]:
    if not log_path.exists():
        return []
    out: list[list[str]] = []
    for line in log_path.read_text(encoding="utf-8").splitlines():
        argv = json.loads(line)["argv"]
        out.append([Path(argv[0]).name, *argv[1:]])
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
        if sys.argv[1:] == ["plugin", "list", "--json"]:
            print("[]")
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
    )
    assert proc.returncode == 0, proc.stderr
    data = json.loads(proc.stdout)
    assert data["dry_run"] is True
    assert data["ok"] is True
    commands = [a["command"] for a in data["actions"] if a["kind"] == "command"]
    assert ["uv", "tool", "install", "agrein"] in commands
    assert ["uv", "tool", "install", "howhard"] in commands
    assert ["uv", "tool", "install", "agroute"] in commands
    assert ["uv", "tool", "install", "agcoord"] in commands
    assert ["agc", "host", "install", "--user"] in commands
    assert ["agy", "plugin", "install", "https://github.com/xu-hao/agrein"] in commands
    assert any(a["kind"] == "write_file" and a["component"] == "agroute-config" for a in data["actions"])
    assert not (home / ".config" / "agroute" / "config.toml").exists()
    assert _read_logged_commands(log_path) == []


def test_host_setup_preserves_enforced_cgroup_v2_broker_and_refuses_user_downgrade(tmp_path: Path) -> None:
    env, home, bin_dir = make_isolated_env(tmp_path)
    log_path = tmp_path / "calls.jsonl"
    _install_logging_installer(bin_dir, "uv", log_path)
    install_healthy_host_shims(bin_dir, home, broker_mode="cgroup-v2", log_path=log_path)

    # --broker auto (even with --upgrade) must NEVER call agc host install --user!
    proc_auto = run_cli(["host", "setup", "--broker", "auto", "--upgrade", "--json"], cwd=tmp_path, env=env)
    assert proc_auto.returncode == 0, proc_auto.stderr
    cmds = _read_logged_commands(log_path)
    assert not any(c[:3] == ["agc", "host", "install"] for c in cmds)
    assert any(c == ["uv", "tool", "install", "--upgrade", "agrein"] for c in cmds)
    assert any(c == ["agy", "plugin", "uninstall", "agrein"] for c in cmds)
    assert any(c == ["claude", "plugin", "update", "agrein@agrein", "--scope", "user"] for c in cmds)
    assert any(c == ["codex", "plugin", "marketplace", "upgrade", "agrein"] for c in cmds)
    assert any(c == ["uv", "tool", "install", "--upgrade", "howhard"] for c in cmds)
    assert any(c == ["agy", "plugin", "uninstall", "howhard"] for c in cmds)
    assert any(c == ["claude", "plugin", "update", "howhard@howhard", "--scope", "user"] for c in cmds)
    assert any(c == ["codex", "plugin", "marketplace", "upgrade", "howhard"] for c in cmds)

    # --broker user must refuse with exit 2 BEFORE executing any mutations!
    log_path.unlink()
    proc_refuse = run_cli(["host", "setup", "--broker", "user", "--upgrade", "--json"], cwd=tmp_path, env=env)
    assert proc_refuse.returncode == 2
    refused_payload = json.loads(proc_refuse.stdout)
    assert refused_payload["ok"] is False
    assert "cgroup-v2" in refused_payload["error"]
    # Confirm uv was never called because refusal happened before mutation.
    post_refusal_cmds = _read_logged_commands(log_path)
    assert not any(c[0] == "uv" for c in post_refusal_cmds)

    # --broker enforced --upgrade runs agc host upgrade --download.
    log_path.unlink()
    proc_enf = run_cli(["host", "setup", "--broker", "enforced", "--upgrade", "--clients", "agy", "--json"], cwd=tmp_path, env=env)
    assert proc_enf.returncode == 0, proc_enf.stderr
    enf_cmds = _read_logged_commands(log_path)
    assert ["agc", "host", "upgrade", "--download"] in enf_cmds


def test_host_setup_pipx_fallback_and_reserve_config_overwrite_safety(tmp_path: Path) -> None:
    env, home, bin_dir = make_isolated_env(tmp_path)
    log_path = tmp_path / "calls.jsonl"
    _install_logging_installer(bin_dir, "pipx", log_path)
    install_healthy_host_shims(bin_dir, home, broker_mode="unreachable", log_path=log_path)
    # Remove howhard so pipx install howhard is triggered.
    (bin_dir / "howhard").unlink()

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
    )
    assert proc_refuse.returncode == 2
    assert tomllib.loads(cfg_path.read_text(encoding="utf-8"))["agents"]["agy"]["host_reserve_pct"] == 5

    # Overwrites cleanly with --overwrite-config.
    proc_overwrite = run_cli(
        ["host", "setup", "--clients", "agy", "--reserve-pct", "10", "--overwrite-config", "--json"],
        cwd=tmp_path,
        env=env,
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

    monkeypatch.setattr(host_mod, "BROKER_PROBE_TIMEOUT_SECONDS", 0.05)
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


def test_host_setup_installs_or_upgrades_agrein_cli_and_refreshes_drifted_agrein_plugin(tmp_path: Path) -> None:
    # 1. Missing agrein CLI is installed even when other CLIs are healthy.
    env_missing, home_missing, bin_missing = make_isolated_env(tmp_path / "missing")
    missing_log = tmp_path / "missing.jsonl"
    _install_logging_installer(bin_missing, "uv", missing_log)
    install_healthy_host_shims(bin_missing, home_missing, log_path=missing_log)
    (bin_missing / "agrein").unlink()

    res_missing = run_cli(["host", "setup", "--clients", "agy", "--json"], cwd=tmp_path, env=env_missing)
    assert res_missing.returncode == 0, res_missing.stderr
    missing_cmds = _read_logged_commands(missing_log)
    assert ["uv", "tool", "install", "agrein"] in missing_cmds
    assert not any(c == ["uv", "tool", "install", "howhard"] for c in missing_cmds)

    # 2. A drifted agrein plugin (0.6.0) is refreshed to match a healthy agrein CLI (0.7.0) without --upgrade.
    env_drift, home_drift, bin_drift = make_isolated_env(tmp_path / "drift")
    drift_log = tmp_path / "drift.jsonl"
    _install_logging_installer(bin_drift, "uv", drift_log)
    install_healthy_host_shims(
        bin_drift,
        home_drift,
        agrein_ver="0.7.0",
        agy_plugins=[
            {"name": "agrein", "enabled": True, "version": "0.6.0"},
            {"name": "agcoord", "enabled": True, "version": "0.10.1"},
            {"name": "howhard", "enabled": True, "version": "6.0.0"},
            {"name": "agroute", "enabled": True, "version": "0.7.0"},
        ],
        log_path=drift_log,
    )
    res_drift = run_cli(["host", "setup", "--clients", "agy", "--json"], cwd=tmp_path, env=env_drift)
    assert res_drift.returncode == 0, res_drift.stderr
    drift_cmds = _read_logged_commands(drift_log)
    assert ["agy", "plugin", "uninstall", "agrein"] in drift_cmds
    assert ["agy", "plugin", "install", "https://github.com/xu-hao/agrein"] in drift_cmds

    # 3. An outdated agrein CLI (0.6.0 < 0.7.0) is upgraded without --upgrade.
    env_outdated, home_outdated, bin_outdated = make_isolated_env(tmp_path / "outdated")
    outdated_log = tmp_path / "outdated.jsonl"
    _install_logging_installer(bin_outdated, "uv", outdated_log)
    install_healthy_host_shims(bin_outdated, home_outdated, agrein_ver="0.6.0", log_path=outdated_log)
    res_outdated = run_cli(["host", "setup", "--clients", "agy", "--json"], cwd=tmp_path, env=env_outdated)
    assert res_outdated.returncode == 0, res_outdated.stderr
    outdated_cmds = _read_logged_commands(outdated_log)
    assert ["uv", "tool", "install", "--upgrade", "agrein"] in outdated_cmds


_AGREIN_REFRESH_COMMANDS = [
    ["agy", "plugin", "uninstall", "agrein"],
    ["agy", "plugin", "install", "https://github.com/xu-hao/agrein"],
    ["claude", "plugin", "marketplace", "update", "agrein"],
    ["claude", "plugin", "update", "agrein@agrein", "--scope", "user"],
    ["codex", "plugin", "marketplace", "upgrade", "agrein"],
    ["codex", "plugin", "add", "agrein@agrein"],
]


@pytest.mark.parametrize(
    ("cli_present", "cli_command"),
    [
        pytest.param(False, ["uv", "tool", "install", "agrein"], id="missing-cli"),
        pytest.param(True, ["uv", "tool", "install", "--upgrade", "agrein"], id="outdated-cli"),
    ],
)
def test_host_setup_refreshes_installed_plugins_when_linked_cli_changes(
    tmp_path: Path, cli_present: bool, cli_command: list[str]
) -> None:
    env, home, bin_dir = make_isolated_env(tmp_path)
    log_path = tmp_path / "calls.jsonl"
    _install_logging_installer(bin_dir, "uv", log_path)
    # Every client has the agrein plugin at 0.6.0, so it never drifts from the pre-setup CLI.
    install_healthy_host_shims(bin_dir, home, agrein_ver="0.6.0", log_path=log_path)
    if not cli_present:
        (bin_dir / "agrein").unlink()
    args = ["host", "setup", "--clients", "agy,claude,codex", "--json"]

    planned = run_cli([*args, "--dry-run"], cwd=tmp_path, env=env)
    assert planned.returncode == 0, planned.stderr
    planned_cmds = [a["command"] for a in json.loads(planned.stdout)["actions"] if a["kind"] == "command"]
    # The CLI change comes first; plugins linked to unchanged CLIs are left alone.
    assert planned_cmds == [cli_command, *_AGREIN_REFRESH_COMMANDS]
    assert not any(c in planned_cmds for c in _read_logged_commands(log_path))

    log_path.unlink()
    live = run_cli(args, cwd=tmp_path, env=env)
    assert live.returncode == 0, live.stderr
    assert [c for c in _read_logged_commands(log_path) if c in planned_cmds] == planned_cmds


def test_host_setup_enables_disabled_claude_plugin_when_linked_cli_changes(tmp_path: Path) -> None:
    env, home, bin_dir = make_isolated_env(tmp_path)
    log_path = tmp_path / "calls.jsonl"
    _install_logging_installer(bin_dir, "uv", log_path)
    install_healthy_host_shims(
        bin_dir,
        home,
        claude_plugins=[
            {"id": "agrein@agrein", "version": "0.6.0", "scope": "user", "enabled": False},
            {"id": "agcoord@agcoord", "version": "0.10.1", "scope": "user", "enabled": True},
            {"id": "howhard@howhard", "version": "6.0.0", "scope": "user", "enabled": True},
            {"id": "agroute@agroute", "version": "0.7.0", "scope": "user", "enabled": True},
        ],
        log_path=log_path,
    )
    (bin_dir / "agrein").unlink()

    proc = run_cli(["host", "setup", "--clients", "claude", "--json"], cwd=tmp_path, env=env)
    assert proc.returncode == 0, proc.stderr
    plugin_cmds = [
        c for c in _read_logged_commands(log_path) if c[:2] == ["claude", "plugin"] and c[2] != "list"
    ]
    assert plugin_cmds == [
        ["claude", "plugin", "marketplace", "update", "agrein"],
        ["claude", "plugin", "update", "agrein@agrein", "--scope", "user"],
        ["claude", "plugin", "enable", "agrein@agrein"],
    ]


_DISABLED_AGREIN_REFRESH_AND_ENABLE = [
    ["claude", "plugin", "marketplace", "update", "agrein"],
    ["claude", "plugin", "update", "agrein@agrein", "--scope", "user"],
    ["claude", "plugin", "enable", "agrein@agrein"],
]


@pytest.mark.parametrize(
    ("plugin_ver", "extra_args"),
    [
        # The disabled plugin matches the healthy 0.7.0 CLI, so only --upgrade refreshes it.
        pytest.param("0.7.0", ["--upgrade"], id="upgrade"),
        # The disabled plugin drifted from the healthy 0.7.0 CLI, so a plain run refreshes it.
        pytest.param("0.6.0", [], id="version-drift"),
    ],
)
def test_host_setup_enables_disabled_claude_plugin_after_refresh(
    tmp_path: Path, plugin_ver: str, extra_args: list[str]
) -> None:
    env, home, bin_dir = make_isolated_env(tmp_path)
    log_path = tmp_path / "calls.jsonl"
    _install_logging_installer(bin_dir, "uv", log_path)
    install_healthy_host_shims(
        bin_dir,
        home,
        claude_plugins=[
            {"id": "agrein@agrein", "version": plugin_ver, "scope": "user", "enabled": False},
            {"id": "agcoord@agcoord", "version": "0.10.1", "scope": "user", "enabled": True},
            {"id": "howhard@howhard", "version": "6.0.0", "scope": "user", "enabled": True},
            {"id": "agroute@agroute", "version": "0.7.0", "scope": "user", "enabled": True},
        ],
        log_path=log_path,
    )
    args = ["host", "setup", "--clients", "claude", *extra_args, "--json"]

    def agrein_plugin_cmds(cmds: list[list[str]]) -> list[list[str]]:
        return [c for c in cmds if c[:2] == ["claude", "plugin"] and any("agrein" in part for part in c)]

    planned = run_cli([*args, "--dry-run"], cwd=tmp_path, env=env)
    assert planned.returncode == 0, planned.stderr
    planned_cmds = [a["command"] for a in json.loads(planned.stdout)["actions"] if a["kind"] == "command"]
    # The dry run plans the refresh followed by the re-enable, and executes none of it.
    assert agrein_plugin_cmds(planned_cmds) == _DISABLED_AGREIN_REFRESH_AND_ENABLE
    assert not any(c in planned_cmds for c in _read_logged_commands(log_path))

    log_path.unlink()
    live = run_cli(args, cwd=tmp_path, env=env)
    assert live.returncode == 0, live.stderr
    assert agrein_plugin_cmds(_read_logged_commands(log_path)) == _DISABLED_AGREIN_REFRESH_AND_ENABLE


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
    proc = subprocess.run(
        [str(bin_dir / "agc"), "--json", "list", "--limit", "1"], env=env, capture_output=True, text=True, check=False
    )
    return proc.returncode == 0


def _broker_errors(tmp_path: Path, env: dict[str, str]) -> list[dict[str, str]]:
    check = json.loads(run_cli(["host", "check", "--json"], cwd=tmp_path, env=env).stdout)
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
        ["host", "setup", "--upgrade", "--installer", installer, "--clients", "agy", "--json"], cwd=tmp_path, env=env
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
        ["host", "setup", "--upgrade", "--broker", "enforced", "--clients", "agy", "--json"], cwd=tmp_path, env=env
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

    proc = run_cli(["host", "setup", "--clients", "agy", "--json"], cwd=tmp_path, env=env)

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

    proc = run_cli(["host", "setup", "--upgrade", "--clients", "agy", "--json"], cwd=tmp_path, env=env)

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

    proc = run_cli(["host", "setup", "--upgrade", "--clients", "agy", "--json"], cwd=tmp_path, env=env)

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

    proc = run_cli(["host", "setup", "--upgrade", "--clients", "agy", "--json"], cwd=tmp_path, env=env)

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
        ["host", "setup", "--upgrade", "--broker", "skip", "--clients", "agy", "--json"], cwd=tmp_path, env=env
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
        ["host", "setup", "--upgrade", "--broker", "skip", "--clients", "agy", "--json"], cwd=tmp_path, env=env
    )

    assert proc.returncode == 2, proc.stdout + proc.stderr
    error = json.loads(proc.stdout)["error"]
    assert "could not be determined" in error
    assert "gardenia host setup --upgrade --broker enforced" in error
    assert not any(c[0] in ("uv", "pipx") for c in _read_logged_commands(log_path))


def test_host_setup_upgrade_with_broker_skip_keeps_agc_client_on_broker_minor_line(tmp_path: Path) -> None:
    env, bin_dir, log_path = _agcoord_pair_host(tmp_path, client_ver="0.14.1")

    proc = run_cli(
        ["host", "setup", "--upgrade", "--broker", "skip", "--clients", "agy", "--json"], cwd=tmp_path, env=env
    )

    assert proc.returncode == 0, proc.stdout + proc.stderr
    assert _agc_reaches_broker(bin_dir, env)
    assert _HELD_UV_UPGRADE in _read_logged_commands(log_path)


def test_host_setup_upgrade_with_broker_user_moves_agc_client_and_user_broker_together(tmp_path: Path) -> None:
    env, _bin_dir, log_path = _agcoord_pair_host(tmp_path, client_ver="0.14.1", broker_mode="admission-only")

    proc = run_cli(
        ["host", "setup", "--upgrade", "--broker", "user", "--clients", "agy", "--json"], cwd=tmp_path, env=env
    )

    assert proc.returncode == 0, proc.stdout + proc.stderr
    cmds = _read_logged_commands(log_path)
    assert cmds.index(["uv", "tool", "install", "--upgrade", "agcoord"]) < cmds.index(
        ["agc", "host", "install", "--user"]
    )


def test_host_setup_returns_skewed_agc_client_to_broker_minor_line_with_pipx(tmp_path: Path) -> None:
    env, bin_dir, log_path = _agcoord_pair_host(tmp_path, client_ver="0.15.0")

    proc = run_cli(["host", "setup", "--installer", "pipx", "--clients", "agy", "--json"], cwd=tmp_path, env=env)

    assert proc.returncode == 0, proc.stdout + proc.stderr
    assert _agc_reaches_broker(bin_dir, env)
    assert ["pipx", "install", "--force", "agcoord>=0.14.0,<0.15.0"] in _read_logged_commands(log_path)


def test_host_setup_moves_agc_client_older_than_broker_up_to_broker_minor_line(tmp_path: Path) -> None:
    env, bin_dir, log_path = _agcoord_pair_host(tmp_path, client_ver="0.13.2")
    assert not _agc_reaches_broker(bin_dir, env)

    proc = run_cli(["host", "setup", "--clients", "agy", "--json"], cwd=tmp_path, env=env)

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
    (bin_dir / "agc").unlink()

    proc = run_cli(["host", "setup", "--broker", "skip", "--clients", "agy", "--json"], cwd=tmp_path, env=env)

    assert proc.returncode == 0, proc.stdout + proc.stderr
    assert ["uv", "tool", "install", "agcoord"] in _read_logged_commands(log_path)


def test_host_setup_upgrades_enforced_broker_and_skewed_agc_client_together(tmp_path: Path) -> None:
    env, _bin_dir, log_path = _agcoord_pair_host(tmp_path, client_ver="0.15.0")

    proc = run_cli(
        ["host", "setup", "--upgrade", "--broker", "enforced", "--clients", "agy", "--json"], cwd=tmp_path, env=env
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

    proc = run_cli(["host", "setup", "--broker", "user", "--clients", "agy", "--json"], cwd=tmp_path, env=env)

    assert proc.returncode == 2, proc.stdout + proc.stderr
    assert expected_in_error in json.loads(proc.stdout)["error"]
    cmds = _read_logged_commands(log_path)
    assert not any(c[0] in ("uv", "pipx") or c[:2] == ["agc", "host"] for c in cmds)


def test_host_setup_returns_skewed_agc_client_using_broker_version_from_client_refusal(tmp_path: Path) -> None:
    env, bin_dir, log_path = _agcoord_pair_host(tmp_path, client_ver="0.15.0", discovery="config-fails")

    proc = run_cli(["host", "setup", "--clients", "agy", "--json"], cwd=tmp_path, env=env)

    assert proc.returncode == 0, proc.stdout + proc.stderr
    assert _agc_reaches_broker(bin_dir, env)
    cmds = _read_logged_commands(log_path)
    assert _HELD_UV_UPGRADE in cmds
    assert not any(c[:2] == ["agc", "host"] for c in cmds)
