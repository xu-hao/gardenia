"""Hermetic behavioral tests for ``gardenia host check``."""

from __future__ import annotations

import json
from pathlib import Path
import sys
from typing import Any

from conftest import (
    add_codex_plugin,
    codex_listing_path,
    install_agcoord_pair,
    install_healthy_host_shims,
    install_installer_shim,
    make_isolated_env,
    make_python_shim,
    remove_shim,
    run_cli,
    shim_command_name,
)
import pytest

from gardenia.cli import main as cli_main
import gardenia.host as host_mod
from gardenia.host import check_host
from gardenia.models import which_executable


def test_host_check_clean_enforced_linux_host(tmp_path: Path) -> None:
    env, home, bin_dir = make_isolated_env(tmp_path)
    install_healthy_host_shims(bin_dir, home, broker_mode="cgroup-v2")

    cfg_path = home / ".config" / "agroute" / "config.toml"
    cfg_path.parent.mkdir(parents=True, exist_ok=True)
    cfg_path.write_text(
        '[agents.agy]\nplan = "ultra-200"\nhost_reserve_pct = 5.0\nhost_reserve_credit_usd = 20.0\nmin_remaining_credit_usd = 5.0\nmax_session_used_pct = 90.0\nmax_weekly_used_pct = 95.0\n',
        encoding="utf-8",
    )

    proc = run_cli(["host", "check", "--strict", "--json"], cwd=tmp_path, env=env, platform="linux")
    assert proc.returncode == 0, proc.stderr
    data = json.loads(proc.stdout)
    assert data["format"] == "gardenia-check-v1"
    assert data["ok"] is True
    assert data["findings"] == []
    # agrein is plugin-only: it has no CLI entry, and no leftover CLI is installed.
    assert "agrein" not in data["host"]["clis"]
    assert data["host"]["leftover_clis"] == {}
    assert data["host"]["clis"]["portula"]["binary"] == "portula"
    assert data["host"]["clis"]["portula"]["min_version"] == "0.4.0"
    assert data["host"]["clis"]["portula"]["version"] == "0.4.0"
    assert data["host"]["clis"]["portula"]["status"] == "ok"
    assert data["host"]["clis"]["howhard"]["min_version"] == "7.3.3"
    assert data["host"]["clis"]["howhard"]["version"] == "7.3.3"
    assert data["host"]["clis"]["howhard"]["status"] == "ok"
    assert data["host"]["clis"]["agroute"]["min_version"] == "0.18.1"
    assert data["host"]["clis"]["agroute"]["version"] == "0.18.1"
    assert data["host"]["clis"]["agroute"]["status"] == "ok"
    assert data["host"]["broker"]["mode"] == "cgroup-v2"
    assert data["host"]["broker"]["enforced"] is True
    assert data["host"]["multiplexer"] == {
        "binary": "tmux",
        "min_version": None,
        "installed": True,
        "path": which_executable("tmux", env),
        "version": None,
        "status": "ok",
        "reason": None,
    }
    assert data["host"]["agroute_config"]["valid"] is True
    assert data["host"]["agroute_config"]["agents"]["agy"]["host_reserve_credit_usd"] == 20.0
    assert data["host"]["agroute_config"]["agents"]["agy"]["plan"] == "ultra-200"


def test_host_check_takes_codex_versions_from_plugin_list_not_the_cache(tmp_path: Path) -> None:
    env, home, bin_dir = make_isolated_env(tmp_path)
    log_file = tmp_path / "calls.jsonl"
    install_healthy_host_shims(bin_dir, home, agr_ver="0.18.1", log_path=log_file)

    # Cached copies of agroute at other versions, including a higher one, do not change the version codex lists.
    for ver in ("0.5.2", "0.9.1", "0.19.0"):
        manifest = home / ".codex" / "plugins" / "cache" / "agroute" / "agroute" / ver / "plugin.json"
        manifest.parent.mkdir(parents=True, exist_ok=True)
        manifest.write_text(json.dumps({"name": "agroute", "version": ver}), encoding="utf-8")

    proc = run_cli(["host", "check", "--clients", "codex", "--strict", "--json"], cwd=tmp_path, env=env)
    assert proc.returncode == 0, proc.stdout + proc.stderr
    codex_plugins = json.loads(proc.stdout)["host"]["clients"]["codex"]["plugins"]
    assert codex_plugins["agroute"]["version"] == "0.18.1"
    assert codex_plugins["howhard"]["version"] == "7.3.3"

    # Codex is asked for its plugin list and its version, and for nothing else.
    calls = [json.loads(line)["argv"] for line in log_file.read_text(encoding="utf-8").splitlines()]
    codex_calls = {tuple(argv[1:]) for argv in calls if shim_command_name(argv[0]) == "codex"}
    assert codex_calls == {("plugin", "list", "--json", "--disable", "remote_plugin"), ("--version",)}


def test_host_check_detects_cli_vs_plugin_version_drift_and_strict_mode(tmp_path: Path) -> None:
    env, home, bin_dir = make_isolated_env(tmp_path)
    install_healthy_host_shims(
        bin_dir,
        home,
        howhard_ver="7.3.3",
        agr_ver="0.18.1",
        agc_ver="0.10.1",
        # The agrein plugin has no CLI, so its three different versions never count as drift.
        agy_plugins=[
            {"name": "agrein", "enabled": True, "version": "0.8.0"},
            {"name": "agcoord", "enabled": True, "version": "0.9.1"},
            {"name": "howhard", "enabled": True, "version": "7.3.3"},
            {"name": "agroute", "enabled": True, "version": "0.18.1"},
            {"name": "portula", "enabled": True, "version": "0.4.0"},
        ],
        claude_plugins=[
            {"id": "agrein@agrein", "version": "0.6.0", "scope": "user", "enabled": True},
            {"id": "agcoord@agcoord", "version": "0.10.1", "scope": "user", "enabled": True},
            {"id": "howhard@howhard", "version": "7.3.3", "scope": "user", "enabled": True},
            {"id": "agroute@agroute", "version": "0.18.1", "scope": "user", "enabled": True},
            {"id": "portula@portula", "version": "0.1.0", "scope": "user", "enabled": True},
        ],
        codex_versions={
            "agrein": "0.9.1",
            "agcoord": "0.10.1",
            "howhard": "7.3.3",
            "agroute": "0.5.2",
            "portula": "0.4.0",
        },
    )

    non_strict = run_cli(["host", "check", "--json"], cwd=tmp_path, env=env, platform="linux")
    assert non_strict.returncode == 0
    payload = json.loads(non_strict.stdout)
    warnings = [f for f in payload["findings"] if f["severity"] == "warning"]
    assert len(warnings) == 3
    assert all(f["scope"] == "host" for f in warnings)
    components = {f["component"] for f in warnings}
    assert components == {"agy:agcoord", "claude:portula", "codex:agroute"}
    assert any("agy plugin uninstall agcoord" in f["remediation"] for f in warnings)
    assert any("claude plugin marketplace update portula" in f["remediation"] for f in warnings)
    assert any("codex plugin marketplace upgrade agroute" in f["remediation"] for f in warnings)

    strict = run_cli(["host", "check", "--strict", "--json"], cwd=tmp_path, env=env, platform="linux")
    assert strict.returncode == 1
    assert json.loads(strict.stdout)["ok"] is False


def test_host_check_reports_missing_and_outdated_clis_and_invalid_agroute_config(tmp_path: Path) -> None:
    env, home, bin_dir = make_isolated_env(tmp_path)
    # Only install outdated howhard (5.0.0 < 7.3.3); omit agr and agc.
    make_python_shim(
        bin_dir,
        "howhard",
        """
        import sys
        print("howhard 5.0.0")
        """,
    )
    bad_cfg = home / ".config" / "agroute" / "config.toml"
    bad_cfg.parent.mkdir(parents=True, exist_ok=True)
    bad_cfg.write_text("[agents.agy\nbroken toml\n", encoding="utf-8")

    proc = run_cli(["host", "check", "--json"], cwd=tmp_path, env=env, platform="linux")
    assert proc.returncode == 1
    data = json.loads(proc.stdout)
    assert data["ok"] is False
    assert data["host"]["clis"]["howhard"]["min_version"] == "7.3.3"
    assert data["host"]["clis"]["howhard"]["version"] == "5.0.0"
    assert data["host"]["clis"]["howhard"]["status"] == "outdated"
    assert any(
        f["component"] == "howhard" and "version 5.0.0 is below minimum 7.3.3" in f["message"]
        for f in data["findings"]
    )
    assert "agrein" not in data["host"]["clis"]
    assert not any(f["component"] == "agrein" for f in data["findings"])
    assert data["host"]["clis"]["portula"]["status"] == "missing"
    assert any(
        f["component"] == "portula" and "portula >= 0.4.0" in f["message"]
        for f in data["findings"]
    )
    assert data["host"]["clis"]["agroute"]["status"] == "missing"
    assert data["host"]["clis"]["agcoord"]["status"] == "missing"
    assert data["host"]["agroute_config"]["valid"] is False
    assert all(f["scope"] == "host" for f in data["findings"])


@pytest.mark.parametrize(
    ("shim_kwarg", "component", "installed_version", "min_version"),
    [
        ("portula_ver", "portula", "0.1.0", "0.4.0"),
        ("howhard_ver", "howhard", "5.0.0", "7.3.3"),
        ("agr_ver", "agroute", "0.6.9", "0.18.1"),
    ],
)
def test_host_check_rejects_cli_just_below_required_minimum(
    tmp_path: Path,
    shim_kwarg: str,
    component: str,
    installed_version: str,
    min_version: str,
) -> None:
    env, home, bin_dir = make_isolated_env(tmp_path)
    # Every other CLI and plugin is healthy, so the single old CLI alone must fail the check.
    install_healthy_host_shims(bin_dir, home, **{shim_kwarg: installed_version})

    proc = run_cli(["host", "check", "--json"], cwd=tmp_path, env=env, platform="linux")
    assert proc.returncode == 1, proc.stdout + proc.stderr
    data = json.loads(proc.stdout)
    assert data["ok"] is False
    cli = data["host"]["clis"][component]
    assert cli["min_version"] == min_version
    assert cli["version"] == installed_version
    assert cli["status"] == "outdated"
    assert cli["reason"] == "below-min-version"
    errors = [f for f in data["findings"] if f["severity"] == "error"]
    assert [f["component"] for f in errors] == [component]
    assert f"version {installed_version} is below minimum {min_version}" in errors[0]["message"]
    if component != "portula":
        assert f"'portula' requires the '{component}' CLI" in errors[0]["message"]


def test_host_check_skips_agcoord_on_non_linux_unless_requested(tmp_path: Path) -> None:
    env, home, bin_dir = make_isolated_env(tmp_path)
    install_healthy_host_shims(bin_dir, home)
    remove_shim(bin_dir, "agc")

    mac = check_host(env=env, platform="darwin", strict=True)
    assert mac["ok"] is True
    assert mac["host"]["clis"]["howhard"]["status"] == "ok"
    assert mac["host"]["clis"]["agcoord"]["status"] == "skipped"
    assert mac["host"]["clis"]["agcoord"]["reason"] == "platform-unsupported"
    assert mac["host"]["broker"]["status"] == "skipped"
    # portula runs on Linux and Windows (not macOS), and --with-agcoord concerns AGCoord alone.
    assert mac["host"]["clis"]["portula"]["status"] == "skipped"
    assert mac["host"]["clis"]["portula"]["reason"] == "platform-unsupported"
    assert mac["host"]["multiplexer"] == {
        "binary": None,
        "min_version": None,
        "installed": False,
        "path": None,
        "version": None,
        "status": "skipped",
        "reason": "platform-unsupported",
    }

    mac_forced = check_host(env=env, platform="darwin", with_agcoord=True)
    assert mac_forced["ok"] is False
    assert mac_forced["host"]["clis"]["agcoord"]["status"] == "missing"
    assert mac_forced["host"]["clis"]["portula"]["status"] == "skipped"
    assert mac_forced["host"]["multiplexer"]["status"] == "skipped"

    # On Windows, agcoord stays skipped (unless --with-agcoord) while portula and zellij are active.
    win = check_host(env=env, platform="win32", strict=True)
    assert win["ok"] is True, win["findings"]
    assert win["host"]["clis"]["agcoord"]["status"] == "skipped"
    assert win["host"]["clis"]["agcoord"]["reason"] == "platform-unsupported"
    assert win["host"]["broker"]["status"] == "skipped"
    assert win["host"]["clis"]["portula"]["status"] == "ok"
    assert win["host"]["multiplexer"]["binary"] == "zellij"
    assert win["host"]["multiplexer"]["status"] == "ok"

    win_forced = check_host(env=env, platform="win32", with_agcoord=True)
    assert win_forced["ok"] is False
    assert win_forced["host"]["clis"]["agcoord"]["status"] == "missing"
    assert win_forced["host"]["clis"]["portula"]["status"] == "ok"


def test_host_check_skips_portula_plugins_wherever_the_portula_cli_is_skipped(tmp_path: Path) -> None:
    env, home, bin_dir = make_isolated_env(tmp_path)
    # No client has the portula plugin, and the portula CLI is gone too.
    healthy = {"agcoord": "0.10.1", "howhard": "7.3.3", "agroute": "0.18.1"}
    install_healthy_host_shims(
        bin_dir,
        home,
        agy_plugins=[{"name": name, "enabled": True, "version": ver} for name, ver in {"agrein": "0.9.0", **healthy}.items()],
        claude_plugins=[
            {"id": f"{name}@{name}", "version": ver, "scope": "user", "enabled": True}
            for name, ver in {"agrein": "0.9.0", **healthy}.items()
        ],
        codex_versions={"agrein": "0.9.0", **healthy},
    )
    remove_shim(bin_dir, "portula")

    for with_agcoord in (False, True):
        extra = ["--with-agcoord"] if with_agcoord else []
        mac = run_cli(["host", "check", "--json", *extra], cwd=tmp_path, env=env, platform="darwin")
        data = json.loads(mac.stdout)
        # The portula plugin runs the portula CLI, so it is not expected where that CLI is skipped.
        assert [f for f in data["findings"] if "portula" in f["component"]] == []
        for client in ("codex", "claude", "agy"):
            plugins = data["host"]["clients"][client]["plugins"]
            assert plugins["portula"]["installed"] is False
            assert plugins["portula"]["status"] == "skipped"
            assert plugins["portula"]["reason"] == "platform-unsupported"
            assert "reason" not in plugins["howhard"]

    human = run_cli(["host", "check"], cwd=tmp_path, env=env, platform="darwin").stdout
    assert "portula=skipped" in human
    assert "portula=missing" not in human

    # Where the portula CLI is expected, the same host is missing its plugins.
    linux = json.loads(run_cli(["host", "check", "--json"], cwd=tmp_path, env=env, platform="linux").stdout)
    missing = {f["component"] for f in linux["findings"] if f["severity"] == "error" and "is not installed" in f["message"]}
    assert {"codex:portula", "claude:portula", "agy:portula"} <= missing


def test_host_check_admission_only_broker_is_info_not_error(tmp_path: Path) -> None:
    env, home, bin_dir = make_isolated_env(tmp_path)
    install_healthy_host_shims(bin_dir, home, broker_mode="admission-only")

    proc = run_cli(["host", "check", "--strict", "--json"], cwd=tmp_path, env=env, platform="linux")
    assert proc.returncode == 0
    data = json.loads(proc.stdout)
    assert data["host"]["broker"]["mode"] == "admission-only"
    assert data["host"]["broker"]["enforced"] is False
    assert any(f["component"] == "agcoord-broker" and f["severity"] == "info" for f in data["findings"])


def test_host_check_bounds_agc_broker_probe_with_limit_1_and_30s_timeout(tmp_path: Path) -> None:
    env, home, bin_dir = make_isolated_env(tmp_path)
    log_file = tmp_path / "calls.jsonl"
    install_healthy_host_shims(bin_dir, home, broker_mode="cgroup-v2", log_path=log_file)

    proc = run_cli(["host", "check", "--strict", "--json"], cwd=tmp_path, env=env, platform="linux")
    assert proc.returncode == 0, proc.stdout + proc.stderr

    calls = [
        [shim_command_name(entry["argv"][0]), *entry["argv"][1:]]
        for line in log_file.read_text(encoding="utf-8").splitlines()
        for entry in (json.loads(line),)
    ]
    agc_calls = [c for c in calls if c[0] == "agc"]
    assert ["agc", "--json", "list", "--limit", "1"] in agc_calls
    assert ["agc", "--json", "list"] not in agc_calls
    assert host_mod.BROKER_PROBE_TIMEOUT_SECONDS == 30.0


def test_host_check_broker_probe_timeout_emits_non_destructive_remediation(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    env, home, bin_dir = make_isolated_env(tmp_path / "timeout_case")
    log_file = tmp_path / "timeout_calls.jsonl"
    install_healthy_host_shims(bin_dir, home, broker_mode="timeout", log_path=log_file)

    monkeypatch.setattr(sys, "platform", "linux")
    monkeypatch.setattr(host_mod, "BROKER_PROBE_TIMEOUT_SECONDS", 3.0)
    monkeypatch.setattr("os.environ", dict(env))

    rc = cli_main(["host", "check", "--json"])
    captured = capsys.readouterr()
    assert rc == 1
    data = json.loads(captured.out)
    assert data["ok"] is False
    assert data["host"]["broker"]["status"] == "unreachable"
    assert data["host"]["broker"]["reason"] == "timeout"
    assert data["host"]["broker"]["reachable"] is False

    broker_findings = [f for f in data["findings"] if f["component"] == "agcoord-broker"]
    assert len(broker_findings) == 1
    finding = broker_findings[0]
    assert finding["scope"] == "host"
    assert finding["severity"] == "error"
    assert "timed out" in finding["message"]
    assert "agc --json list --limit 1" in finding["message"]
    assert finding["remediation"] == "agc --json list --limit 1"
    assert "agc host install" not in finding["remediation"]

    calls = [
        [shim_command_name(entry["argv"][0]), *entry["argv"][1:]]
        for line in log_file.read_text(encoding="utf-8").splitlines()
        for entry in (json.loads(line),)
    ]
    assert ["agc", "--json", "list", "--limit", "1"] in calls

    # Non-timeout failure (e.g. missing/stopped broker) still recommends installing a broker.
    env_unreach, home_unreach, bin_unreach = make_isolated_env(tmp_path / "unreach_case")
    install_healthy_host_shims(bin_unreach, home_unreach, broker_mode="unreachable")
    res_unreach = check_host(env=env_unreach, platform="linux")
    assert res_unreach["host"]["broker"]["status"] == "unreachable"
    assert res_unreach["host"]["broker"]["reason"] == "command-failed"
    unreach_findings = [f for f in res_unreach["findings"] if f["component"] == "agcoord-broker"]
    assert len(unreach_findings) == 1
    assert "agc host install --user" in unreach_findings[0]["remediation"]


def test_host_check_reports_agc_client_and_broker_on_different_minor_lines_as_error(tmp_path: Path) -> None:
    env, home, bin_dir = make_isolated_env(tmp_path)
    install_healthy_host_shims(bin_dir, home, agc_ver="0.15.0")
    install_agcoord_pair(bin_dir, tmp_path, client_ver="0.15.0", broker_ver="0.14.0")

    proc = run_cli(["host", "check", "--json"], cwd=tmp_path, env=env, platform="linux")

    assert proc.returncode == 1, proc.stdout + proc.stderr
    data = json.loads(proc.stdout)
    assert data["ok"] is False
    assert data["host"]["broker"]["reason"] == "version-mismatch"
    assert data["host"]["broker"]["version"] == "0.14.0"
    broker_findings = [f for f in data["findings"] if f["component"] == "agcoord-broker"]
    assert len(broker_findings) == 1
    finding = broker_findings[0]
    assert finding["severity"] == "error"
    assert "0.15.0" in finding["message"]
    assert "0.14.0" in finding["message"]
    assert "agcoord>=0.14.0,<0.15.0" in finding["remediation"]
    assert "gardenia host setup --upgrade --broker enforced" in finding["remediation"]
    assert "agc host install --user" not in finding["remediation"]

    human = run_cli(["host", "check"], cwd=tmp_path, env=env, platform="linux")
    assert human.returncode == 1
    assert "version-mismatch" in human.stdout


def test_host_check_reports_broker_version_for_matching_agc_client(tmp_path: Path) -> None:
    env, home, bin_dir = make_isolated_env(tmp_path)
    install_healthy_host_shims(bin_dir, home, agc_ver="0.14.1")
    install_agcoord_pair(bin_dir, tmp_path, client_ver="0.14.1", broker_ver="0.14.0")

    proc = run_cli(["host", "check", "--json"], cwd=tmp_path, env=env, platform="linux")

    assert proc.returncode == 0, proc.stdout + proc.stderr
    data = json.loads(proc.stdout)
    assert data["host"]["broker"]["version"] == "0.14.0"
    assert data["host"]["broker"]["reachable"] is True
    assert not [f for f in data["findings"] if f["component"] == "agcoord-broker"]


def test_host_check_recovers_enforcement_mode_of_broker_a_skewed_agc_client_cannot_reach(tmp_path: Path) -> None:
    env, home, bin_dir = make_isolated_env(tmp_path)
    install_healthy_host_shims(bin_dir, home, agc_ver="0.15.0")
    install_agcoord_pair(bin_dir, tmp_path, client_ver="0.15.0", broker_ver="0.14.0")

    data = json.loads(run_cli(["host", "check", "--json"], cwd=tmp_path, env=env, platform="linux").stdout)

    assert data["host"]["broker"]["reason"] == "version-mismatch"
    assert data["host"]["broker"]["mode"] == "cgroup-v2"
    assert data["host"]["broker"]["enforced"] is True


def test_host_check_reads_broker_version_from_client_refusal_when_broker_cannot_be_identified(
    tmp_path: Path,
) -> None:
    env, home, bin_dir = make_isolated_env(tmp_path)
    install_healthy_host_shims(bin_dir, home, agc_ver="0.15.0")
    install_agcoord_pair(bin_dir, tmp_path, client_ver="0.15.0", broker_ver="0.14.0", discovery="config-fails")

    proc = run_cli(["host", "check", "--json"], cwd=tmp_path, env=env, platform="linux")

    assert proc.returncode == 1, proc.stdout + proc.stderr
    data = json.loads(proc.stdout)
    assert data["host"]["broker"]["reason"] == "version-mismatch"
    assert data["host"]["broker"]["version"] == "0.14.0"
    assert data["host"]["broker"]["mode"] is None


def test_host_check_names_pipx_remediation_for_version_mismatch_on_pipx_host(tmp_path: Path) -> None:
    env, home, bin_dir = make_isolated_env(tmp_path)
    install_healthy_host_shims(bin_dir, home, agc_ver="0.15.0")
    install_agcoord_pair(bin_dir, tmp_path, client_ver="0.15.0", broker_ver="0.14.0", installers=("pipx",))

    data = json.loads(run_cli(["host", "check", "--json"], cwd=tmp_path, env=env, platform="linux").stdout)

    finding = next(f for f in data["findings"] if f["component"] == "agcoord-broker")
    assert "pipx install --force 'agcoord>=0.14.0,<0.15.0'" in finding["remediation"]
    assert "uv tool install" not in finding["remediation"]


def _leftover_agrein_host(
    tmp_path: Path, *, installers: dict[str, dict[str, str]], log_path: Path | None = None, **shim_options: Any
) -> tuple[dict[str, str], Path]:
    """A healthy host that still has the agrein 0.8.0 CLI next to plugin-only (0.9.0) agrein plugins.

    The shim options reach install_healthy_host_shims, for example agrein_client_vers to give one client another
    plugin version or none.
    """

    env, home, bin_dir = make_isolated_env(tmp_path)
    for installer, tools in installers.items():
        install_installer_shim(bin_dir, installer, tools=tools, log_path=log_path)
    install_healthy_host_shims(bin_dir, home, agrein_cli_ver="0.8.0", **shim_options)
    return env, bin_dir


def _write_host_config(tmp_path: Path, text: str) -> Path:
    config_path = tmp_path / "home" / ".config" / "gardenia" / "config.toml"
    config_path.parent.mkdir(parents=True, exist_ok=True)
    config_path.write_text(text, encoding="utf-8")
    return config_path


_AGREIN_IDS = {"codex": "agrein@agrein", "claude": "agrein@agrein", "agy": "agrein"}


def _agrein_copy(
    client: str,
    status: str,
    version: str | None,
    *,
    scope: str | None = "user",
    project_path: str | None = None,
    identifier: str | None = None,
) -> dict[str, Any]:
    """One installed copy of the agrein plugin, as the leftover CLI report lists it."""

    return {
        "id": identifier or _AGREIN_IDS[client],
        "scope": scope,
        "version": version,
        "enabled": True,
        "project_path": project_path,
        "status": status,
    }


def _agrein_plugin_state(
    client: str, status: str, version: str | None = None, *, managed: bool = True, copies: list[dict[str, Any]] | None = None
) -> dict[str, Any]:
    """The reported state of the agrein plugin on one client: one user-scoped copy unless ``copies`` says otherwise."""

    if copies is None:
        copies = [] if version is None else [_agrein_copy(client, status, version)]
    return {"status": status, "managed": managed, "on_path": True, "entries": copies}


@pytest.mark.parametrize(
    ("installers", "owners", "remediation"),
    [
        pytest.param(
            {"uv": {"agrein": "0.8.0"}}, ["uv"], "gardenia host setup  # runs: uv tool uninstall agrein", id="uv"
        ),
        pytest.param(
            {"pipx": {"agrein": "0.8.0"}}, ["pipx"], "gardenia host setup  # runs: pipx uninstall agrein", id="pipx"
        ),
        pytest.param(
            {"uv": {"agrein": "0.8.0"}, "pipx": {"agrein": "0.8.0"}},
            ["uv", "pipx"],
            "gardenia host setup  # runs: uv tool uninstall agrein && pipx uninstall agrein",
            id="both",
        ),
        pytest.param(
            {"uv": {"howhard": "7.3.3"}},
            [],
            "remove {path} with the tool that installed it (neither uv nor pipx lists it)",
            id="unmanaged",
        ),
    ],
)
def test_host_check_reports_leftover_agrein_cli_with_the_removal_that_host_setup_runs(
    tmp_path: Path, installers: dict[str, dict[str, str]], owners: list[str], remediation: str
) -> None:
    log_path = tmp_path / "installers.jsonl"
    env, bin_dir = _leftover_agrein_host(tmp_path, installers=installers, log_path=log_path)
    path = which_executable("agrein", env)
    assert path is not None
    expected_remediation = (
        "gardenia host setup  # runs: uv tool uninstall agrein; if ($LASTEXITCODE -eq 0) { pipx uninstall agrein }"
        if sys.platform == "win32" and owners == ["uv", "pipx"]
        else remediation.format(path=path)
    )

    proc = run_cli(["host", "check", "--json"], cwd=tmp_path, env=env)

    # The leftover is a warning, so a plain check still passes: only the plan can remove it.
    assert proc.returncode == 0, proc.stdout + proc.stderr
    data = json.loads(proc.stdout)
    assert data["ok"] is True
    assert data["host"]["leftover_clis"] == {
        "agrein": {
            "package": "agrein",
            "binary": "agrein",
            "path": path,
            "version": "0.8.0",
            "installers": owners,
            # Every client already runs the plugin-only agrein plugin, so nothing calls the CLI.
            "plugins": {
                client: _agrein_plugin_state(client, "plugin-only", "0.9.0") for client in ("codex", "claude", "agy")
            },
        }
    }
    # The 0.9.0 plugin differs from the 0.8.0 CLI, which never counts as drift: agrein has no linked CLI.
    assert [(f["scope"], f["severity"], f["component"]) for f in data["findings"]] == [("host", "warning", "agrein")]
    finding = data["findings"][0]
    assert f"Leftover host CLI 'agrein' 0.8.0 found at {path}" in finding["message"]
    assert "plugin-only" in finding["message"]
    assert "still runs it" not in finding["message"]
    assert finding["remediation"] == expected_remediation
    # Reporting only asks the installers what they list; nothing is removed.
    assert which_executable("agrein", env) is not None
    logged = [json.loads(line)["argv"][1:] for line in log_path.read_text(encoding="utf-8").splitlines()]
    assert all(argv in (["tool", "list"], ["list", "--json"]) for argv in logged)

    assert run_cli(["host", "check", "--strict", "--json"], cwd=tmp_path, env=env).returncode == 1
    human = run_cli(["host", "check"], cwd=tmp_path, env=env).stdout
    owner_text = f"managed by {' and '.join(owners)}" if owners else "not managed by uv or pipx"
    assert f"Leftover CLI agrein (agrein): 0.8.0 at {path} ({owner_text})" in human
    assert "plugin still runs it on" not in human


def test_host_check_names_the_clients_whose_agrein_plugin_still_runs_the_leftover_cli(tmp_path: Path) -> None:
    env, bin_dir = _leftover_agrein_host(tmp_path, installers={"uv": {"agrein": "0.8.0"}}, agrein_ver="0.8.0")

    proc = run_cli(["host", "check", "--json"], cwd=tmp_path, env=env)

    assert proc.returncode == 0, proc.stdout + proc.stderr
    data = json.loads(proc.stdout)
    assert data["host"]["leftover_clis"]["agrein"]["plugins"] == {
        client: _agrein_plugin_state(client, "legacy", "0.8.0") for client in ("codex", "claude", "agy")
    }
    (finding,) = data["findings"]
    assert "The installed agrein plugin on codex (0.8.0), claude (0.8.0), agy (0.8.0) still runs it." in finding["message"]
    assert finding["remediation"] == (
        "gardenia host setup --upgrade --clients codex,claude,agy  "
        "# refreshes the agrein plugin there, then runs: uv tool uninstall agrein"
    )
    human = run_cli(["host", "check"], cwd=tmp_path, env=env).stdout
    assert "    agrein plugin still runs it on: codex (0.8.0), claude (0.8.0), agy (0.8.0)" in human
    assert which_executable("agrein", env) is not None


def test_host_check_keeps_the_leftover_cli_while_a_project_scoped_agrein_plugin_still_runs_it(
    tmp_path: Path,
) -> None:
    # The user-scoped copy is plugin-only, but the project's own copy still runs ``agrein hook session-start``.
    project = tmp_path / "app"
    env, bin_dir = _leftover_agrein_host(
        tmp_path,
        installers={"uv": {"agrein": "0.8.0"}},
        agrein_claude_entries=[
            {"version": "0.9.0", "scope": "user"},
            {"version": "0.8.0", "scope": "project", "projectPath": str(project)},
        ],
    )

    proc = run_cli(["host", "check", "--json"], cwd=tmp_path, env=env)

    assert proc.returncode == 0, proc.stdout + proc.stderr
    data = json.loads(proc.stdout)
    plugins = data["host"]["leftover_clis"]["agrein"]["plugins"]
    # Every installed copy is listed with its scope, and one old copy makes the client legacy.
    assert plugins["claude"] == _agrein_plugin_state(
        "claude",
        "legacy",
        copies=[
            _agrein_copy("claude", "plugin-only", "0.9.0"),
            _agrein_copy("claude", "legacy", "0.8.0", scope="project", project_path=str(project)),
        ],
    )
    assert plugins["codex"]["status"] == plugins["agy"]["status"] == "plugin-only"
    (finding,) = data["findings"]
    assert f"The installed agrein plugin on claude (project 0.8.0 in {project}) still runs it." in finding["message"]
    # Setup refreshes only the user scope, so the project copy is the user's to update or remove from that project.
    assert finding["remediation"] == (
        "run 'claude plugin update agrein@agrein --scope project' "
        f"(or 'claude plugin uninstall agrein@agrein --scope project') in {project}; "
        "then run: gardenia host setup  # setup keeps the CLI while an installed agrein plugin still runs it, "
        "then runs: uv tool uninstall agrein"
    )
    human = run_cli(["host", "check"], cwd=tmp_path, env=env).stdout
    assert f"    agrein plugin still runs it on: claude (project 0.8.0 in {project})" in human
    assert which_executable("agrein", env) is not None


def test_host_check_lists_every_scope_of_the_agrein_plugin_and_names_each_copy_setup_cannot_refresh(
    tmp_path: Path,
) -> None:
    app, other, spare = tmp_path / "app", tmp_path / "other", tmp_path / "spare"
    env, _bin_dir = _leftover_agrein_host(
        tmp_path,
        installers={"uv": {"agrein": "0.8.0"}},
        agrein_claude_entries=[
            {"version": "0.8.0", "scope": "user"},
            {"version": "0.8.1", "scope": "local", "projectPath": str(app), "enabled": False},
            {"version": None, "scope": "project", "projectPath": str(other)},
            {"version": "1.0.0", "scope": "project", "projectPath": str(spare)},
        ],
    )

    data = json.loads(run_cli(["host", "check", "--json"], cwd=tmp_path, env=env).stdout)

    claude = data["host"]["leftover_clis"]["agrein"]["plugins"]["claude"]
    assert claude["status"] == "legacy"
    assert [(e["scope"], e["version"], e["project_path"], e["enabled"], e["status"]) for e in claude["entries"]] == [
        ("user", "0.8.0", None, True, "legacy"),
        ("local", "0.8.1", str(app), False, "legacy"),
        ("project", None, str(other), True, "legacy"),
        ("project", "1.0.0", str(spare), True, "plugin-only"),
    ]
    (finding,) = data["findings"]
    # The plugin-only copy in the last project is not named, a disabled copy is (it can be enabled again).
    assert (
        f"The installed agrein plugin on claude (user 0.8.0, local 0.8.1 in {app}, "
        f"project unknown version in {other}) still runs it."
    ) in finding["message"]
    assert finding["remediation"] == (
        f"run 'claude plugin update agrein@agrein --scope local' (or 'claude plugin uninstall agrein@agrein --scope local') in {app}; "
        f"run 'claude plugin update agrein@agrein --scope project' (or 'claude plugin uninstall agrein@agrein --scope project') in {other}; "
        "then run: gardenia host setup --upgrade --clients claude  # setup keeps the CLI while an installed agrein "
        "plugin still runs it, then runs: uv tool uninstall agrein"
    )


def test_host_check_names_the_project_it_cannot_locate_when_claude_reports_no_project_path(tmp_path: Path) -> None:
    env, _bin_dir = _leftover_agrein_host(
        tmp_path,
        installers={"uv": {"agrein": "0.8.0"}},
        agrein_claude_entries=[{"version": "0.9.0"}, {"version": "0.8.0", "scope": "local"}],
    )

    (finding,) = json.loads(run_cli(["host", "check", "--json"], cwd=tmp_path, env=env).stdout)["findings"]

    assert "The installed agrein plugin on claude (local 0.8.0) still runs it." in finding["message"]
    assert finding["remediation"].startswith(
        "run 'claude plugin update agrein@agrein --scope local' "
        "(or 'claude plugin uninstall agrein@agrein --scope local') in the project that uses it; then run: "
    )


@pytest.mark.parametrize("scope", ["project", "local"])
def test_host_check_allows_removing_the_leftover_cli_when_every_scope_of_the_agrein_plugin_is_plugin_only(
    tmp_path: Path, scope: str
) -> None:
    env, _bin_dir = _leftover_agrein_host(
        tmp_path,
        installers={"uv": {"agrein": "0.8.0"}},
        agrein_claude_entries=[
            {"version": "0.9.0", "scope": "user"},
            {"version": "0.9.0", "scope": scope, "projectPath": str(tmp_path / "app")},
        ],
    )

    data = json.loads(run_cli(["host", "check", "--json"], cwd=tmp_path, env=env).stdout)

    plugins = data["host"]["leftover_clis"]["agrein"]["plugins"]
    assert {client: rec["status"] for client, rec in plugins.items()} == dict.fromkeys(("codex", "claude", "agy"), "plugin-only")
    assert [entry["scope"] for entry in plugins["claude"]["entries"]] == ["user", scope]
    (finding,) = data["findings"]
    assert "still runs it" not in finding["message"]
    assert finding["remediation"] == "gardenia host setup  # runs: uv tool uninstall agrein"


def test_host_check_keeps_the_leftover_cli_while_an_agrein_plugin_from_another_marketplace_still_runs_it(
    tmp_path: Path,
) -> None:
    # Setup updates ``agrein@agrein``; a copy installed under another marketplace name is never refreshed.
    env, _bin_dir = _leftover_agrein_host(
        tmp_path,
        installers={"uv": {"agrein": "0.8.0"}},
        agrein_claude_entries=[{"version": "0.9.0"}, {"id": "agrein@fork", "version": "0.8.0"}],
    )

    data = json.loads(run_cli(["host", "check", "--json"], cwd=tmp_path, env=env).stdout)

    (finding,) = data["findings"]
    assert "The installed agrein plugin on claude (user 0.8.0 as agrein@fork) still runs it." in finding["message"]
    assert finding["remediation"].startswith(
        "run 'claude plugin update agrein@fork --scope user' (or 'claude plugin uninstall agrein@fork --scope user'); "
        "then run: gardenia host setup  # "
    )


_CODEX_FORK_STEP = (
    "run 'codex plugin marketplace upgrade fork' and 'codex plugin add agrein@fork' "
    "(or 'codex plugin remove agrein@fork')"
)


def test_host_check_keeps_the_leftover_cli_while_a_codex_agrein_plugin_from_another_marketplace_still_runs_it(
    tmp_path: Path,
) -> None:
    # Setup refreshes agrein@agrein on Codex, so a copy from a fork's marketplace is never refreshed.
    env, bin_dir = _leftover_agrein_host(tmp_path, installers={"uv": {"agrein": "0.8.0"}})
    add_codex_plugin(tmp_path / "home", "agrein@fork", version="0.8.0")

    proc = run_cli(["host", "check", "--json"], cwd=tmp_path, env=env)

    assert proc.returncode == 0, proc.stdout + proc.stderr
    data = json.loads(proc.stdout)
    plugins = data["host"]["leftover_clis"]["agrein"]["plugins"]
    assert plugins["codex"] == _agrein_plugin_state(
        "codex",
        "legacy",
        copies=[
            _agrein_copy("codex", "plugin-only", "0.9.0"),
            _agrein_copy("codex", "legacy", "0.8.0", identifier="agrein@fork"),
        ],
    )
    assert plugins["claude"]["status"] == plugins["agy"]["status"] == "plugin-only"
    (finding,) = data["findings"]
    assert "The installed agrein plugin on codex (user 0.8.0 as agrein@fork) still runs it." in finding["message"]
    assert finding["remediation"] == (
        f"{_CODEX_FORK_STEP}; then run: gardenia host setup  # setup keeps the CLI while an installed agrein "
        "plugin still runs it, then runs: uv tool uninstall agrein"
    )
    human = run_cli(["host", "check"], cwd=tmp_path, env=env).stdout
    assert "    agrein plugin still runs it on: codex (user 0.8.0 as agrein@fork)" in human
    assert which_executable("agrein", env) is not None


def test_host_check_keeps_the_leftover_cli_when_the_only_codex_agrein_plugin_is_from_another_marketplace(
    tmp_path: Path,
) -> None:
    # Codex's only agrein plugin entry is a fork's: agrein@agrein is not installed there at all.
    env, _bin_dir = _leftover_agrein_host(
        tmp_path,
        installers={"uv": {"agrein": "0.8.0"}},
        agrein_client_vers={"codex": None, "claude": "0.9.0", "agy": "0.9.0"},
    )
    add_codex_plugin(tmp_path / "home", "agrein@fork", version="0.8.0")

    data = json.loads(run_cli(["host", "check", "--json"], cwd=tmp_path, env=env).stdout)

    codex = data["host"]["leftover_clis"]["agrein"]["plugins"]["codex"]
    assert codex == _agrein_plugin_state(
        "codex", "legacy", copies=[_agrein_copy("codex", "legacy", "0.8.0", identifier="agrein@fork")]
    )
    # The plugin missing from agrein@agrein is its own finding, apart from the leftover CLI.
    (finding,) = [f for f in data["findings"] if f["component"] == "agrein"]
    assert "The installed agrein plugin on codex (user 0.8.0 as agrein@fork) still runs it." in finding["message"]
    assert finding["remediation"].startswith(f"{_CODEX_FORK_STEP}; then run: gardenia host setup  # ")


@pytest.mark.parametrize(
    ("version", "clause"),
    [
        pytest.param("0.8.9", "The installed agrein plugin on codex (user 0.8.9 as agrein@fork) still runs it.", id="older"),
        pytest.param(
            None,
            "The installed agrein plugin on codex (user unknown version as agrein@fork) still runs it.",
            id="no-version",
        ),
        pytest.param(
            "0.9.0rc1",
            "The installed agrein plugin on codex (user 0.9.0rc1 as agrein@fork) reports a version gardenia does not "
            "recognize, so it may still run the CLI.",
            id="unparseable-version",
        ),
    ],
)
def test_host_check_counts_a_codex_agrein_plugin_from_another_marketplace_that_is_older_or_unreadable(
    tmp_path: Path, version: str | None, clause: str
) -> None:
    env, _bin_dir = _leftover_agrein_host(tmp_path, installers={"uv": {"agrein": "0.8.0"}})
    # A disabled copy still counts: it can be enabled again.
    add_codex_plugin(tmp_path / "home", "agrein@fork", version=version, enabled=False)

    data = json.loads(run_cli(["host", "check", "--json"], cwd=tmp_path, env=env).stdout)

    (finding,) = data["findings"]
    assert clause in finding["message"]
    assert finding["remediation"].startswith(f"{_CODEX_FORK_STEP}; then run: gardenia host setup  # ")


def test_host_check_reads_a_codex_agrein_copy_version_from_the_plugin_list(tmp_path: Path) -> None:
    env, _bin_dir = _leftover_agrein_host(tmp_path, installers={"uv": {"agrein": "0.8.0"}})
    # A marketplace name with path segments is only a name in the plugin list, and its version comes from the list.
    add_codex_plugin(tmp_path / "home", "agrein@../../elsewhere", version="0.8.0")

    data = json.loads(run_cli(["host", "check", "--json"], cwd=tmp_path, env=env).stdout)

    (finding,) = data["findings"]
    assert "(user 0.8.0 as agrein@../../elsewhere) still runs it." in finding["message"]


def test_host_check_allows_removing_the_leftover_cli_when_a_codex_agrein_plugin_from_another_marketplace_is_plugin_only(
    tmp_path: Path,
) -> None:
    env, _bin_dir = _leftover_agrein_host(tmp_path, installers={"uv": {"agrein": "0.8.0"}})
    add_codex_plugin(tmp_path / "home", "agrein@fork", version="0.9.0")
    # Another plugin from the same marketplace, and a plugin whose name only starts with agrein, are not copies.
    add_codex_plugin(tmp_path / "home", "other@fork", version="0.1.0")
    add_codex_plugin(tmp_path / "home", "agrein-extras@fork", version="0.1.0")

    data = json.loads(run_cli(["host", "check", "--json"], cwd=tmp_path, env=env).stdout)

    codex = data["host"]["leftover_clis"]["agrein"]["plugins"]["codex"]
    assert codex["status"] == "plugin-only"
    assert [(e["id"], e["version"]) for e in codex["entries"]] == [("agrein@agrein", "0.9.0"), ("agrein@fork", "0.9.0")]
    (finding,) = data["findings"]
    assert finding["remediation"] == "gardenia host setup  # runs: uv tool uninstall agrein"


def test_host_check_does_not_count_codex_copies_when_codex_is_not_on_path(tmp_path: Path) -> None:
    env, bin_dir = _leftover_agrein_host(tmp_path, installers={"uv": {"agrein": "0.8.0"}})
    add_codex_plugin(tmp_path / "home", "agrein@fork", version="0.8.0")
    remove_shim(bin_dir, "codex")

    data = json.loads(run_cli(["host", "check", "--json"], cwd=tmp_path, env=env).stdout)

    # Codex is not inspected without its binary, so its legacy copy does not keep the CLI from being removed.
    assert "codex" not in data["host"]["leftover_clis"]["agrein"]["plugins"]
    (finding,) = data["findings"]
    assert finding["remediation"] == "gardenia host setup  # runs: uv tool uninstall agrein"


def test_host_check_keeps_the_leftover_cli_while_a_claude_agrein_plugin_has_no_scope(tmp_path: Path) -> None:
    # Claude Code lists a copy without a scope: it is not known to be a user-scoped copy that setup refreshes.
    env, _bin_dir = _leftover_agrein_host(
        tmp_path,
        installers={"uv": {"agrein": "0.8.0"}},
        agrein_claude_entries=[{"version": "0.9.0"}, {"version": "0.8.0", "scope": None}],
    )

    data = json.loads(run_cli(["host", "check", "--json"], cwd=tmp_path, env=env).stdout)

    claude = data["host"]["leftover_clis"]["agrein"]["plugins"]["claude"]
    assert claude == _agrein_plugin_state(
        "claude",
        "legacy",
        copies=[
            _agrein_copy("claude", "plugin-only", "0.9.0"),
            _agrein_copy("claude", "legacy", "0.8.0", scope=None),
        ],
    )
    (finding,) = data["findings"]
    assert "The installed agrein plugin on claude (unscoped 0.8.0) still runs it." in finding["message"]
    assert finding["remediation"].startswith(
        "update or remove the copy of agrein@agrein that 'claude plugin list --json' reports without a scope "
        "yourself; then run: gardenia host setup  # "
    )


def test_host_check_reports_the_only_unscoped_claude_agrein_plugin_as_installed(tmp_path: Path) -> None:
    env, _bin_dir = _leftover_agrein_host(
        tmp_path,
        installers={"uv": {"agrein": "0.8.0"}},
        agrein_claude_entries=[{"version": "0.8.0", "scope": None}],
    )

    data = json.loads(run_cli(["host", "check", "--json"], cwd=tmp_path, env=env).stdout)

    # Claude Code reports the copy without a scope, and it is installed, as it is on main.
    plugin = data["host"]["clients"]["claude"]["plugins"]["agrein"]
    assert {key: plugin[key] for key in ("installed", "scope", "version")} == {
        "installed": True,
        "scope": None,
        "version": "0.8.0",
    }
    assert [f for f in data["findings"] if f["component"] == "claude:agrein" and "is not installed" in f["message"]] == []
    # The leftover CLI has its own finding. No gardenia host setup --upgrade --clients claude: setup would not refresh it.
    (finding,) = [
        f for f in data["findings"] if (f.get("remediation") or "").startswith("update or remove the copy of agrein@agrein")
    ]
    assert finding["remediation"].startswith(
        "update or remove the copy of agrein@agrein that 'claude plugin list --json' reports without a scope "
        "yourself; then run: gardenia host setup  # "
    )


@pytest.mark.parametrize(
    ("entry", "plugin"),
    [
        pytest.param(
            {"id": "agrein@agrein", "version": "0.9.0", "scope": "project", "enabled": True, "projectPath": "/app"},
            {"installed": True, "enabled": True, "version": "0.9.0", "scope": "project"},
            id="project-only",
        ),
        pytest.param(
            {"id": "agrein@fork", "version": "0.8.0", "scope": "user", "enabled": True},
            {"installed": True, "enabled": True, "version": "0.8.0", "scope": "user"},
            id="fork-only",
        ),
    ],
)
def test_host_check_reports_the_only_claude_agrein_copy_as_main_does(
    tmp_path: Path, entry: dict[str, Any], plugin: dict[str, Any]
) -> None:
    env, home, bin_dir = make_isolated_env(tmp_path)
    install_healthy_host_shims(bin_dir, home, agrein_claude_entries=[entry])

    data = json.loads(run_cli(["host", "check", "--json"], cwd=tmp_path, env=env).stdout)

    reported = data["host"]["clients"]["claude"]["plugins"]["agrein"]
    assert {key: reported[key] for key in plugin} == plugin
    assert [f for f in data["findings"] if f["component"] == "claude:agrein"] == []


def test_host_check_allows_removing_the_leftover_cli_when_an_unscoped_claude_agrein_plugin_is_plugin_only(
    tmp_path: Path,
) -> None:
    env, _bin_dir = _leftover_agrein_host(
        tmp_path,
        installers={"uv": {"agrein": "0.8.0"}},
        agrein_claude_entries=[{"version": "0.9.0"}, {"version": "0.9.0", "scope": None}],
    )

    data = json.loads(run_cli(["host", "check", "--json"], cwd=tmp_path, env=env).stdout)

    assert data["host"]["leftover_clis"]["agrein"]["plugins"]["claude"]["status"] == "plugin-only"
    (finding,) = data["findings"]
    assert finding["remediation"] == "gardenia host setup  # runs: uv tool uninstall agrein"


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
def test_host_check_keeps_the_leftover_cli_while_a_claude_agrein_plugin_has_a_scope_it_does_not_know(
    tmp_path: Path, entry: dict[str, Any], label: str, step: str
) -> None:
    env, _bin_dir = _leftover_agrein_host(
        tmp_path,
        installers={"uv": {"agrein": "0.8.0"}},
        agrein_claude_entries=[{"version": "0.9.0"}, entry],
    )

    data = json.loads(run_cli(["host", "check", "--json"], cwd=tmp_path, env=env).stdout)

    (finding,) = data["findings"]
    assert f"The installed agrein plugin on claude ({label}) still runs it." in finding["message"]
    assert finding["remediation"].startswith(f"{step}; then run: gardenia host setup  # ")


def test_host_check_names_who_can_remove_a_managed_agrein_plugin_that_still_runs_the_leftover_cli(
    tmp_path: Path,
) -> None:
    # An administrator installs a managed copy: ``claude plugin update`` takes that scope, but uninstall does not.
    env, _bin_dir = _leftover_agrein_host(
        tmp_path,
        installers={"uv": {"agrein": "0.8.0"}},
        agrein_claude_entries=[{"version": "0.9.0"}, {"version": "0.8.0", "scope": "managed"}],
    )

    (finding,) = json.loads(run_cli(["host", "check", "--json"], cwd=tmp_path, env=env).stdout)["findings"]

    assert "The installed agrein plugin on claude (managed 0.8.0) still runs it." in finding["message"]
    assert finding["remediation"].startswith(
        "run 'claude plugin update agrein@agrein --scope managed', or ask whoever manages it to remove it; "
        "then run: gardenia host setup  # "
    )


def test_host_check_does_not_inspect_codex_when_codex_is_not_on_path(tmp_path: Path) -> None:
    env, bin_dir = _leftover_agrein_host(
        tmp_path,
        installers={"uv": {"agrein": "0.8.0"}},
        agrein_client_vers={"codex": "0.8.0", "claude": "0.9.0", "agy": "0.9.0"},
    )
    remove_shim(bin_dir, "codex")

    data = json.loads(run_cli(["host", "check", "--json"], cwd=tmp_path, env=env).stdout)

    assert data["host"]["detected_clients"] == ["claude", "agy"]
    assert list(data["host"]["leftover_clis"]["agrein"]["plugins"]) == ["claude", "agy"]
    (finding,) = data["findings"]
    assert finding["remediation"] == "gardenia host setup  # runs: uv tool uninstall agrein"


@pytest.mark.parametrize("codex_version", ["0.8.0", "0.9.0", None], ids=["legacy", "plugin-only", "not-installed"])
def test_host_check_ignores_codex_copies_while_codex_is_off_path(tmp_path: Path, codex_version: str | None) -> None:
    env, bin_dir = _leftover_agrein_host(
        tmp_path,
        installers={"uv": {"agrein": "0.8.0"}},
        agrein_client_vers={"codex": codex_version, "claude": "0.9.0", "agy": "0.9.0"},
    )
    remove_shim(bin_dir, "codex")

    data = json.loads(run_cli(["host", "check", "--json"], cwd=tmp_path, env=env).stdout)

    assert list(data["host"]["leftover_clis"]["agrein"]["plugins"]) == ["claude", "agy"]
    (finding,) = data["findings"]
    assert finding["remediation"] == "gardenia host setup  # runs: uv tool uninstall agrein"


def test_host_check_lists_each_clients_plugins_once_for_the_plugin_check_and_the_leftover_cli(
    tmp_path: Path,
) -> None:
    env, home, bin_dir = make_isolated_env(tmp_path)
    log_path = tmp_path / "calls.jsonl"
    install_installer_shim(bin_dir, "uv", tools={"agrein": "0.8.0"})
    install_healthy_host_shims(bin_dir, home, agrein_cli_ver="0.8.0", log_path=log_path)

    proc = run_cli(["host", "check", "--json"], cwd=tmp_path, env=env)

    assert proc.returncode == 0, proc.stdout + proc.stderr
    logged = [json.loads(line)["argv"] for line in log_path.read_text(encoding="utf-8").splitlines()]
    listed = [shim_command_name(argv[0]) for argv in logged if argv[1:4] == ["plugin", "list", "--json"]]
    assert sorted(listed) == ["agy", "claude", "codex"]


def test_host_check_cannot_assess_a_claude_or_agy_that_is_not_on_path(tmp_path: Path) -> None:
    # Their plugin lists come from the client's own command, so without the binary there is nothing to read.
    env, bin_dir = _leftover_agrein_host(
        tmp_path,
        installers={"uv": {"agrein": "0.8.0"}},
        agrein_client_vers={"codex": "0.9.0", "claude": "0.8.0", "agy": "0.8.0"},
    )
    remove_shim(bin_dir, "claude")
    remove_shim(bin_dir, "agy")

    data = json.loads(run_cli(["host", "check", "--json"], cwd=tmp_path, env=env).stdout)

    assert list(data["host"]["leftover_clis"]["agrein"]["plugins"]) == ["codex"]
    (finding,) = data["findings"]
    assert finding["remediation"] == "gardenia host setup  # runs: uv tool uninstall agrein"


def test_host_check_treats_an_unreadable_codex_listing_as_possibly_running_the_leftover_cli(tmp_path: Path) -> None:
    env, _bin_dir = _leftover_agrein_host(tmp_path, installers={"uv": {"agrein": "0.8.0"}})
    codex_listing_path(tmp_path / "home").write_text("this is not json", encoding="utf-8")

    data = json.loads(run_cli(["host", "check", "--json"], cwd=tmp_path, env=env).stdout)

    codex = data["host"]["leftover_clis"]["agrein"]["plugins"]["codex"]
    assert (codex["status"], codex["on_path"]) == ("unknown", True)
    assert codex["error"]
    leftover = next(f for f in data["findings"] if "Leftover" in f["message"])
    assert "The agrein plugin on codex could not be read, so it may still run it." in leftover["message"]
    assert leftover["remediation"].startswith(
        "run 'gardenia host check --clients codex' to see why the agrein plugin there could not be read; then run: "
        "gardenia host setup --upgrade --clients codex  # "
    )


def test_host_check_with_clients_still_assesses_the_agrein_plugin_on_every_other_detected_client(
    tmp_path: Path,
) -> None:
    # Setup limited to Antigravity would leave Codex running agrein 0.8.0, so check must see it too.
    env, _bin_dir = _leftover_agrein_host(
        tmp_path,
        installers={"uv": {"agrein": "0.8.0"}},
        agrein_client_vers={"codex": "0.8.0", "claude": None, "agy": "0.9.0"},
    )

    proc = run_cli(["host", "check", "--clients", "agy", "--json"], cwd=tmp_path, env=env)

    assert proc.returncode == 0, proc.stdout + proc.stderr
    data = json.loads(proc.stdout)
    assert list(data["host"]["clients"]) == ["agy"]
    assert data["host"]["leftover_clis"]["agrein"]["plugins"] == {
        "codex": _agrein_plugin_state("codex", "legacy", "0.8.0"),
        "claude": _agrein_plugin_state("claude", "absent"),
        "agy": _agrein_plugin_state("agy", "plugin-only", "0.9.0"),
    }
    (finding,) = data["findings"]
    assert "The installed agrein plugin on codex (0.8.0) still runs it." in finding["message"]
    assert finding["remediation"] == (
        "gardenia host setup --upgrade --clients codex  # refreshes the agrein plugin there, then runs: uv tool uninstall agrein"
    )


def test_host_check_tells_the_host_config_to_manage_the_agrein_plugin_that_still_runs_the_leftover_cli(
    tmp_path: Path,
) -> None:
    env, _bin_dir = _leftover_agrein_host(
        tmp_path,
        installers={"uv": {"agrein": "0.8.0"}},
        agrein_client_vers={"codex": "0.8.0", "claude": "0.8.0", "agy": "0.9.0"},
    )
    config_path = _write_host_config(tmp_path, '[[plugins]]\nname = "agrein"\nclients = ["agy"]\n')

    proc = run_cli(["host", "check", "--json"], cwd=tmp_path, env=env)

    assert proc.returncode == 0, proc.stdout + proc.stderr
    data = json.loads(proc.stdout)
    assert data["host"]["leftover_clis"]["agrein"]["plugins"] == {
        "codex": _agrein_plugin_state("codex", "legacy", "0.8.0", managed=False),
        "claude": _agrein_plugin_state("claude", "legacy", "0.8.0", managed=False),
        "agy": _agrein_plugin_state("agy", "plugin-only", "0.9.0"),
    }
    (finding,) = data["findings"]
    assert finding["remediation"] == (
        "update or uninstall the agrein plugin on codex and claude yourself, or add them to the 'clients' of its "
        f"[[plugins]] entry in {config_path}; then run: gardenia host setup --upgrade --clients codex,claude  "
        "# setup keeps the CLI while an installed agrein plugin still runs it, then runs: uv tool uninstall agrein"
    )


def test_host_check_treats_an_unreadable_agrein_plugin_list_as_possibly_running_the_leftover_cli(
    tmp_path: Path,
) -> None:
    env, bin_dir = _leftover_agrein_host(tmp_path, installers={"uv": {"agrein": "0.8.0"}})
    make_python_shim(bin_dir, "claude", 'import sys\nprint("claude is broken", file=sys.stderr)\nsys.exit(1)\n')

    data = json.loads(run_cli(["host", "check", "--clients", "agy", "--json"], cwd=tmp_path, env=env).stdout)

    plugins = data["host"]["leftover_clis"]["agrein"]["plugins"]
    assert plugins["claude"]["status"] == "unknown"
    assert plugins["claude"]["error"]
    assert plugins["codex"]["status"] == plugins["agy"]["status"] == "plugin-only"
    (finding,) = data["findings"]
    assert "The agrein plugin on claude could not be read, so it may still run it." in finding["message"]
    assert finding["remediation"].startswith(
        "run 'gardenia host check --clients claude' to see why the agrein plugin there could not be read; "
        "then run: gardenia host setup --upgrade --clients claude  "
    )


@pytest.mark.parametrize(
    "plugin_versions",
    [
        pytest.param({"codex": None, "claude": None, "agy": None}, id="not-installed"),
        pytest.param({"codex": "0.9.0", "claude": None, "agy": "1.2.3"}, id="plugin-only-or-not-installed"),
    ],
)
def test_host_check_asks_for_no_agrein_plugin_refresh_when_no_installed_agrein_plugin_runs_the_leftover_cli(
    tmp_path: Path, plugin_versions: dict[str, str | None]
) -> None:
    env, _bin_dir = _leftover_agrein_host(
        tmp_path, installers={"uv": {"agrein": "0.8.0"}}, agrein_client_vers=plugin_versions
    )

    data = json.loads(run_cli(["host", "check", "--json"], cwd=tmp_path, env=env).stdout)

    states = data["host"]["leftover_clis"]["agrein"]["plugins"]
    assert {client: rec["status"] for client, rec in states.items()} == {
        client: ("absent" if version is None else "plugin-only") for client, version in plugin_versions.items()
    }
    findings = [f for f in data["findings"] if f["component"] == "agrein"]
    assert [f["severity"] for f in findings if "Leftover" in f["message"]] == ["warning"]
    leftover = next(f for f in findings if "Leftover" in f["message"])
    assert leftover["remediation"] == "gardenia host setup  # runs: uv tool uninstall agrein"


def test_host_check_leaves_agrein_cli_to_the_host_config_that_defines_that_tool(tmp_path: Path) -> None:
    env, bin_dir = _leftover_agrein_host(tmp_path, installers={"uv": {"agrein": "0.8.0"}})
    config_path = tmp_path / "home" / ".config" / "gardenia" / "config.toml"
    config_path.parent.mkdir(parents=True, exist_ok=True)
    config_path.write_text(
        '[[tools]]\nname = "agrein"\ninstall_target = "git+https://example.invalid/agrein-fork.git"\n'
        'min_version = "0.8.0"\n',
        encoding="utf-8",
    )

    data = json.loads(run_cli(["host", "check", "--strict", "--json"], cwd=tmp_path, env=env).stdout)

    assert data["ok"] is True
    assert data["findings"] == []
    assert data["host"]["leftover_clis"] == {}
    assert data["host"]["clis"]["agrein"]["status"] == "ok"
    assert data["host"]["clis"]["agrein"]["version"] == "0.8.0"


def test_host_check_does_not_compare_agrein_plugin_version_with_a_cli(tmp_path: Path) -> None:
    env, home, bin_dir = make_isolated_env(tmp_path)
    healthy = {"agcoord": "0.10.1", "howhard": "7.3.3", "agroute": "0.18.1", "portula": "0.4.0"}
    install_healthy_host_shims(
        bin_dir,
        home,
        agy_plugins=[{"name": "agrein", "enabled": True, "version": "0.8.0"}]
        + [{"name": name, "enabled": True, "version": version} for name, version in healthy.items()],
        claude_plugins=[
            {"id": f"{name}@{name}", "version": version, "scope": "user", "enabled": True}
            for name, version in {"agrein": "0.9.0", **healthy}.items()
        ],
        codex_versions={"agrein": "0.9.1", **healthy},
    )

    proc = run_cli(["host", "check", "--strict", "--json"], cwd=tmp_path, env=env)

    assert proc.returncode == 0, proc.stdout + proc.stderr
    data = json.loads(proc.stdout)
    assert data["findings"] == []
    versions = {client: info["plugins"]["agrein"]["version"] for client, info in data["host"]["clients"].items()}
    assert versions == {"codex": "0.9.1", "claude": "0.9.0", "agy": "0.8.0"}



def test_host_check_keeps_the_leftover_cli_while_a_nameless_codex_agrein_fork_plugin_still_runs_it(tmp_path: Path) -> None:
    env, _bin_dir = _leftover_agrein_host(
        tmp_path,
        installers={"uv": {"agrein": "0.8.0"}},
        agrein_client_vers={"codex": None, "claude": "0.9.0", "agy": "0.9.0"},
    )
    add_codex_plugin(tmp_path / "home", "agrein@fork", version="0.8.0", named=False)

    data = json.loads(run_cli(["host", "check", "--json"], cwd=tmp_path, env=env).stdout)

    codex = data["host"]["leftover_clis"]["agrein"]["plugins"]["codex"]
    assert codex == _agrein_plugin_state(
        "codex", "legacy", copies=[_agrein_copy("codex", "legacy", "0.8.0", identifier="agrein@fork")]
    )
    (finding,) = [f for f in data["findings"] if f["component"] == "agrein"]
    assert "The installed agrein plugin on codex (user 0.8.0 as agrein@fork) still runs it." in finding["message"]


@pytest.mark.parametrize(
    "platform, enabled",
    [("linux", True), ("linux", False), ("win32", True), ("win32", False), ("darwin", True)],
)
def test_portula_companion_findings(tmp_path: Path, platform: str, enabled: bool) -> None:
    env, home, bin_dir = make_isolated_env(tmp_path)
    install_healthy_host_shims(
        bin_dir, home,
        codex_versions={"agrein": "0.12.0", "agcoord": "0.10.1", "portula": "0.4.0", "howhard": "7.3.3"},
        codex_enabled={"portula": enabled, "howhard": False},
    )
    remove_shim(bin_dir, "agr")
    report = check_host(env=env, platform=platform, clients=["codex"])
    assert report["host"]["clis"]["portula"]["requires_tools"] == ["agroute", "howhard"]
    plugins = report["host"]["clients"]["codex"]["plugins"]
    assert plugins["portula"]["requires_plugins"] == ["agroute", "howhard"]
    findings = {f["component"]: f for f in report["findings"]}
    portula_active = platform in ("linux", "win32")
    assert ("'portula' requires the 'agroute' CLI" in findings["agroute"]["message"]) == portula_active
    for name in ("agroute", "howhard"):
        finding = findings[f"codex:{name}"]
        assert finding["remediation"]
        assert (f"'portula' requires the '{name}' plugin" in finding["message"]) == (portula_active and enabled)


def test_host_check_linux_tmux_present_vs_missing(tmp_path: Path) -> None:
    env, home, bin_dir = make_isolated_env(tmp_path)
    install_healthy_host_shims(bin_dir, home)

    ok_proc = run_cli(["host", "check", "--strict", "--json"], cwd=tmp_path, env=env, platform="linux")
    assert ok_proc.returncode == 0, ok_proc.stdout + ok_proc.stderr
    ok_data = json.loads(ok_proc.stdout)
    assert ok_data["ok"] is True
    assert ok_data["host"]["multiplexer"] == {
        "binary": "tmux",
        "min_version": None,
        "installed": True,
        "path": which_executable("tmux", env),
        "version": None,
        "status": "ok",
        "reason": None,
    }
    ok_human = run_cli(["host", "check"], cwd=tmp_path, env=env, platform="linux").stdout
    assert "Multiplexer tmux: ok (-)" in ok_human

    # Removing tmux fails Linux host check with an error finding.
    remove_shim(bin_dir, "tmux")
    missing_proc = run_cli(["host", "check", "--json"], cwd=tmp_path, env=env, platform="linux")
    assert missing_proc.returncode == 1, missing_proc.stdout + missing_proc.stderr
    missing_data = json.loads(missing_proc.stdout)
    assert missing_data["ok"] is False
    assert missing_data["host"]["multiplexer"] == {
        "binary": "tmux",
        "min_version": None,
        "installed": False,
        "path": None,
        "version": None,
        "status": "missing",
        "reason": "not-on-path",
    }
    assert [(f["scope"], f["severity"], f["component"]) for f in missing_data["findings"]] == [
        ("host", "error", "multiplexer")
    ]
    assert "tmux" in missing_data["findings"][0]["message"]
    assert "tmux" in missing_data["findings"][0]["remediation"]
    missing_human = run_cli(["host", "check"], cwd=tmp_path, env=env, platform="linux").stdout
    assert "Multiplexer tmux: missing (not-on-path)" in missing_human


def test_host_check_darwin_skips_portula_and_multiplexer_with_zero_findings(tmp_path: Path) -> None:
    env, home, bin_dir = make_isolated_env(tmp_path)
    healthy = {"agrein": "0.9.0", "agcoord": "0.10.1", "howhard": "7.3.3", "agroute": "0.18.1"}
    install_healthy_host_shims(
        bin_dir,
        home,
        tmux_installed=False,
        zellij_ver=None,
        agy_plugins=[{"name": name, "enabled": True, "version": ver} for name, ver in healthy.items()],
        claude_plugins=[
            {"id": f"{name}@{name}", "version": ver, "scope": "user", "enabled": True}
            for name, ver in healthy.items()
        ],
        codex_versions=healthy,
    )
    remove_shim(bin_dir, "agc")
    remove_shim(bin_dir, "portula")

    proc = run_cli(["host", "check", "--strict", "--json"], cwd=tmp_path, env=env, platform="darwin")
    assert proc.returncode == 0, proc.stdout + proc.stderr
    data = json.loads(proc.stdout)
    assert data["ok"] is True
    assert data["findings"] == []
    assert data["host"]["clis"]["portula"]["status"] == "skipped"
    assert data["host"]["multiplexer"]["status"] == "skipped"
    assert data["host"]["multiplexer"]["reason"] == "platform-unsupported"

    human = run_cli(["host", "check"], cwd=tmp_path, env=env, platform="darwin").stdout
    assert "Multiplexer: skipped (platform-unsupported)" in human


@pytest.mark.parametrize(
    ("zellij_body", "expected_status", "expected_reason", "expected_ok"),
    [
        pytest.param(None, "missing", "not-on-path", False, id="missing"),
        pytest.param('import sys\nprint("fail", file=sys.stderr)\nsys.exit(1)\n', "error", "version-probe-failed", False, id="probe-failed"),
        pytest.param('print("zellij dev")\n', "error", "version-probe-failed", False, id="unreadable"),
        pytest.param('print("zellij 0.43.9")\n', "outdated", "below-min-version", False, id="outdated"),
        pytest.param('print("zellij 0.44.0")\n', "ok", None, True, id="valid"),
    ],
)
def test_host_check_windows_zellij_multiplexer_matrix(
    tmp_path: Path,
    zellij_body: str | None,
    expected_status: str,
    expected_reason: str | None,
    expected_ok: bool,
) -> None:
    env, home, bin_dir = make_isolated_env(tmp_path)
    install_healthy_host_shims(bin_dir, home, tmux_installed=False, zellij_ver=None)
    remove_shim(bin_dir, "agc")
    if zellij_body is not None:
        make_python_shim(bin_dir, "zellij", zellij_body)

    report = check_host(env=env, platform="win32", strict=True)
    assert report["ok"] is expected_ok
    mux = report["host"]["multiplexer"]
    assert mux["binary"] == "zellij"
    assert mux["min_version"] == "0.44.0"
    assert mux["status"] == expected_status
    assert mux["reason"] == expected_reason
    mux_findings = [f for f in report["findings"] if f["component"] == "multiplexer"]
    if expected_ok:
        assert mux_findings == []
    else:
        assert len(mux_findings) == 1
        assert mux_findings[0]["scope"] == "host"
        assert mux_findings[0]["severity"] == "error"
        assert "0.44.0" in mux_findings[0]["remediation"]


def test_host_check_release_ls_remote_remediation_quotes_for_windows_powershell(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from gardenia.releases import Release

    env, home, bin_dir = make_isolated_env(tmp_path)
    install_healthy_host_shims(bin_dir, home)
    remove_shim(bin_dir, "agc")
    bad_url = r"file:///C:/O'Brien repos/agrein"
    cfg = tmp_path / "host.toml"
    cfg.write_text('plugin_channel = "release"\n', encoding="utf-8")
    env["GARDENIA_HOST_CONFIG"] = str(cfg)
    monkeypatch.setattr(
        host_mod,
        "read_release",
        lambda _src, _env: Release(bad_url, reason="could not read tags"),
    )

    report = check_host(clients=["codex"], env=env, platform="win32")
    finding = next(f for f in report["findings"] if f["component"] == "plugin:agrein")
    assert finding["remediation"] == "git ls-remote --tags 'file:///C:/O''Brien repos/agrein'"
    assert "'\"'\"'" not in finding["remediation"]
