"""Hermetic behavioral tests for ``gardenia host check``."""

from __future__ import annotations

import json
from pathlib import Path

from conftest import (
    install_agcoord_pair,
    install_healthy_host_shims,
    install_installer_shim,
    make_isolated_env,
    make_python_shim,
    run_cli,
)
import pytest

from gardenia.cli import main as cli_main
import gardenia.host as host_mod
from gardenia.host import check_host


def test_host_check_clean_enforced_linux_host(tmp_path: Path) -> None:
    env, home, bin_dir = make_isolated_env(tmp_path)
    install_healthy_host_shims(bin_dir, home, broker_mode="cgroup-v2")

    cfg_path = home / ".config" / "agroute" / "config.toml"
    cfg_path.parent.mkdir(parents=True, exist_ok=True)
    cfg_path.write_text(
        '[agents.agy]\nplan = "ultra-200"\nhost_reserve_pct = 5.0\nhost_reserve_credit_usd = 20.0\nmin_remaining_credit_usd = 5.0\nmax_session_used_pct = 90.0\nmax_weekly_used_pct = 95.0\n',
        encoding="utf-8",
    )

    proc = run_cli(["host", "check", "--strict", "--json"], cwd=tmp_path, env=env)
    assert proc.returncode == 0, proc.stderr
    data = json.loads(proc.stdout)
    assert data["format"] == "gardenia-check-v1"
    assert data["ok"] is True
    assert data["findings"] == []
    # agrein is plugin-only: it has no CLI entry, and no leftover CLI is installed.
    assert "agrein" not in data["host"]["clis"]
    assert data["host"]["leftover_clis"] == {}
    assert data["host"]["clis"]["portula"]["binary"] == "portula"
    assert data["host"]["clis"]["portula"]["min_version"] == "0.1.0"
    assert data["host"]["clis"]["portula"]["version"] == "0.1.0"
    assert data["host"]["clis"]["portula"]["status"] == "ok"
    assert data["host"]["clis"]["howhard"]["min_version"] == "6.0.0"
    assert data["host"]["clis"]["howhard"]["version"] == "6.0.0"
    assert data["host"]["clis"]["howhard"]["status"] == "ok"
    assert data["host"]["clis"]["agroute"]["min_version"] == "0.7.0"
    assert data["host"]["clis"]["agroute"]["version"] == "0.7.0"
    assert data["host"]["clis"]["agroute"]["status"] == "ok"
    assert data["host"]["broker"]["mode"] == "cgroup-v2"
    assert data["host"]["broker"]["enforced"] is True
    assert data["host"]["agroute_config"]["valid"] is True
    assert data["host"]["agroute_config"]["agents"]["agy"]["host_reserve_credit_usd"] == 20.0
    assert data["host"]["agroute_config"]["agents"]["agy"]["plan"] == "ultra-200"


def test_host_check_never_invokes_codex_plugin_list_and_picks_highest_semver(tmp_path: Path) -> None:
    env, home, bin_dir = make_isolated_env(tmp_path)
    log_file = tmp_path / "calls.jsonl"
    install_healthy_host_shims(bin_dir, home, agr_ver="0.10.0", log_path=log_file)

    # Add multiple cached semvers for agroute (lexicographical '0.9.1' > '0.10.0' must lose to semver 0.10.0).
    for ver in ("0.5.2", "0.9.1", "0.10.0"):
        manifest = home / ".codex" / "plugins" / "cache" / "agroute" / "agroute" / ver / "plugin.json"
        manifest.parent.mkdir(parents=True, exist_ok=True)
        manifest.write_text(json.dumps({"name": "agroute", "version": ver}), encoding="utf-8")

    # Remove howhard cache to exercise fallback to ~/.codex/.tmp/marketplaces/howhard/plugin.json.
    hh_cache = home / ".codex" / "plugins" / "cache" / "howhard"
    for p in sorted(hh_cache.rglob("*"), reverse=True):
        if p.is_file():
            p.unlink()
        else:
            p.rmdir()
    hh_cache.rmdir()
    tmp_manifest = home / ".codex" / ".tmp" / "marketplaces" / "howhard" / "plugin.json"
    tmp_manifest.parent.mkdir(parents=True, exist_ok=True)
    tmp_manifest.write_text(json.dumps({"name": "howhard", "version": "6.0.0"}), encoding="utf-8")

    proc = run_cli(["host", "check", "--clients", "codex", "--strict", "--json"], cwd=tmp_path, env=env)
    assert proc.returncode == 0, proc.stdout + proc.stderr
    data = json.loads(proc.stdout)
    codex_plugins = data["host"]["clients"]["codex"]["plugins"]
    assert codex_plugins["agroute"]["version"] == "0.10.0"
    assert codex_plugins["howhard"]["version"] == "6.0.0"

    # Verify codex binary was never invoked at all during host check.
    if log_file.exists():
        calls = [json.loads(line)["argv"] for line in log_file.read_text(encoding="utf-8").splitlines()]
        assert not any(Path(argv[0]).name == "codex" for argv in calls)


def test_host_check_detects_cli_vs_plugin_version_drift_and_strict_mode(tmp_path: Path) -> None:
    env, home, bin_dir = make_isolated_env(tmp_path)
    install_healthy_host_shims(
        bin_dir,
        home,
        howhard_ver="6.0.0",
        agr_ver="0.7.0",
        agc_ver="0.10.1",
        # The agrein plugin has no CLI, so its three different versions never count as drift.
        agy_plugins=[
            {"name": "agrein", "enabled": True, "version": "0.8.0"},
            {"name": "agcoord", "enabled": True, "version": "0.9.1"},
            {"name": "howhard", "enabled": True, "version": "6.0.0"},
            {"name": "agroute", "enabled": True, "version": "0.7.0"},
            {"name": "portula", "enabled": True, "version": "0.1.0"},
        ],
        claude_plugins=[
            {"id": "agrein@agrein", "version": "0.6.0", "scope": "user", "enabled": True},
            {"id": "agcoord@agcoord", "version": "0.10.1", "scope": "user", "enabled": True},
            {"id": "howhard@howhard", "version": "6.0.0", "scope": "user", "enabled": True},
            {"id": "agroute@agroute", "version": "0.7.0", "scope": "user", "enabled": True},
            {"id": "portula@portula", "version": "0.0.9", "scope": "user", "enabled": True},
        ],
        codex_versions={
            "agrein": "0.9.1",
            "agcoord": "0.10.1",
            "howhard": "6.0.0",
            "agroute": "0.5.2",
            "portula": "0.1.0",
        },
    )

    non_strict = run_cli(["host", "check", "--json"], cwd=tmp_path, env=env)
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

    strict = run_cli(["host", "check", "--strict", "--json"], cwd=tmp_path, env=env)
    assert strict.returncode == 1
    assert json.loads(strict.stdout)["ok"] is False


def test_host_check_reports_missing_and_outdated_clis_and_invalid_agroute_config(tmp_path: Path) -> None:
    env, home, bin_dir = make_isolated_env(tmp_path)
    # Only install outdated howhard (5.0.0 < 6.0.0); omit agr and agc.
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

    proc = run_cli(["host", "check", "--json"], cwd=tmp_path, env=env)
    assert proc.returncode == 1
    data = json.loads(proc.stdout)
    assert data["ok"] is False
    assert data["host"]["clis"]["howhard"]["min_version"] == "6.0.0"
    assert data["host"]["clis"]["howhard"]["version"] == "5.0.0"
    assert data["host"]["clis"]["howhard"]["status"] == "outdated"
    assert any(
        f["component"] == "howhard" and "version 5.0.0 is below minimum 6.0.0" in f["message"]
        for f in data["findings"]
    )
    assert "agrein" not in data["host"]["clis"]
    assert not any(f["component"] == "agrein" for f in data["findings"])
    assert data["host"]["clis"]["portula"]["status"] == "missing"
    assert any(
        f["component"] == "portula" and "portula >= 0.1.0" in f["message"]
        for f in data["findings"]
    )
    assert data["host"]["clis"]["agroute"]["status"] == "missing"
    assert data["host"]["clis"]["agcoord"]["status"] == "missing"
    assert data["host"]["agroute_config"]["valid"] is False
    assert all(f["scope"] == "host" for f in data["findings"])


@pytest.mark.parametrize(
    ("shim_kwarg", "component", "installed_version", "min_version"),
    [
        ("portula_ver", "portula", "0.0.9", "0.1.0"),
        ("howhard_ver", "howhard", "5.0.0", "6.0.0"),
        ("agr_ver", "agroute", "0.6.9", "0.7.0"),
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

    proc = run_cli(["host", "check", "--json"], cwd=tmp_path, env=env)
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


def test_host_check_skips_agcoord_on_non_linux_unless_requested(tmp_path: Path) -> None:
    env, home, bin_dir = make_isolated_env(tmp_path)
    install_healthy_host_shims(bin_dir, home)
    (bin_dir / "agc").unlink()

    mac = check_host(env=env, platform="darwin", strict=True)
    assert mac["ok"] is True
    assert mac["host"]["clis"]["howhard"]["status"] == "ok"
    assert mac["host"]["clis"]["agcoord"]["status"] == "skipped"
    assert mac["host"]["clis"]["agcoord"]["reason"] == "platform-unsupported"
    assert mac["host"]["broker"]["status"] == "skipped"
    # portula runs on Linux only, and --with-agcoord concerns AGCoord alone.
    assert mac["host"]["clis"]["portula"]["status"] == "skipped"
    assert mac["host"]["clis"]["portula"]["reason"] == "platform-unsupported"

    mac_forced = check_host(env=env, platform="darwin", with_agcoord=True)
    assert mac_forced["ok"] is False
    assert mac_forced["host"]["clis"]["agcoord"]["status"] == "missing"
    assert mac_forced["host"]["clis"]["portula"]["status"] == "skipped"


def test_host_check_admission_only_broker_is_info_not_error(tmp_path: Path) -> None:
    env, home, bin_dir = make_isolated_env(tmp_path)
    install_healthy_host_shims(bin_dir, home, broker_mode="admission-only")

    proc = run_cli(["host", "check", "--strict", "--json"], cwd=tmp_path, env=env)
    assert proc.returncode == 0
    data = json.loads(proc.stdout)
    assert data["host"]["broker"]["mode"] == "admission-only"
    assert data["host"]["broker"]["enforced"] is False
    assert any(f["component"] == "agcoord-broker" and f["severity"] == "info" for f in data["findings"])


def test_host_check_bounds_agc_broker_probe_with_limit_1_and_30s_timeout(tmp_path: Path) -> None:
    env, home, bin_dir = make_isolated_env(tmp_path)
    log_file = tmp_path / "calls.jsonl"
    install_healthy_host_shims(bin_dir, home, broker_mode="cgroup-v2", log_path=log_file)

    proc = run_cli(["host", "check", "--strict", "--json"], cwd=tmp_path, env=env)
    assert proc.returncode == 0, proc.stdout + proc.stderr

    calls = [
        [Path(entry["argv"][0]).name, *entry["argv"][1:]]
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

    monkeypatch.setattr(host_mod, "BROKER_PROBE_TIMEOUT_SECONDS", 0.05)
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
        [Path(entry["argv"][0]).name, *entry["argv"][1:]]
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

    proc = run_cli(["host", "check", "--json"], cwd=tmp_path, env=env)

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

    human = run_cli(["host", "check"], cwd=tmp_path, env=env)
    assert human.returncode == 1
    assert "version-mismatch" in human.stdout


def test_host_check_reports_broker_version_for_matching_agc_client(tmp_path: Path) -> None:
    env, home, bin_dir = make_isolated_env(tmp_path)
    install_healthy_host_shims(bin_dir, home, agc_ver="0.14.1")
    install_agcoord_pair(bin_dir, tmp_path, client_ver="0.14.1", broker_ver="0.14.0")

    proc = run_cli(["host", "check", "--json"], cwd=tmp_path, env=env)

    assert proc.returncode == 0, proc.stdout + proc.stderr
    data = json.loads(proc.stdout)
    assert data["host"]["broker"]["version"] == "0.14.0"
    assert data["host"]["broker"]["reachable"] is True
    assert not [f for f in data["findings"] if f["component"] == "agcoord-broker"]


def test_host_check_recovers_enforcement_mode_of_broker_a_skewed_agc_client_cannot_reach(tmp_path: Path) -> None:
    env, home, bin_dir = make_isolated_env(tmp_path)
    install_healthy_host_shims(bin_dir, home, agc_ver="0.15.0")
    install_agcoord_pair(bin_dir, tmp_path, client_ver="0.15.0", broker_ver="0.14.0")

    data = json.loads(run_cli(["host", "check", "--json"], cwd=tmp_path, env=env).stdout)

    assert data["host"]["broker"]["reason"] == "version-mismatch"
    assert data["host"]["broker"]["mode"] == "cgroup-v2"
    assert data["host"]["broker"]["enforced"] is True


def test_host_check_reads_broker_version_from_client_refusal_when_broker_cannot_be_identified(
    tmp_path: Path,
) -> None:
    env, home, bin_dir = make_isolated_env(tmp_path)
    install_healthy_host_shims(bin_dir, home, agc_ver="0.15.0")
    install_agcoord_pair(bin_dir, tmp_path, client_ver="0.15.0", broker_ver="0.14.0", discovery="config-fails")

    proc = run_cli(["host", "check", "--json"], cwd=tmp_path, env=env)

    assert proc.returncode == 1, proc.stdout + proc.stderr
    data = json.loads(proc.stdout)
    assert data["host"]["broker"]["reason"] == "version-mismatch"
    assert data["host"]["broker"]["version"] == "0.14.0"
    assert data["host"]["broker"]["mode"] is None


def test_host_check_names_pipx_remediation_for_version_mismatch_on_pipx_host(tmp_path: Path) -> None:
    env, home, bin_dir = make_isolated_env(tmp_path)
    install_healthy_host_shims(bin_dir, home, agc_ver="0.15.0")
    install_agcoord_pair(bin_dir, tmp_path, client_ver="0.15.0", broker_ver="0.14.0", installers=("pipx",))

    data = json.loads(run_cli(["host", "check", "--json"], cwd=tmp_path, env=env).stdout)

    finding = next(f for f in data["findings"] if f["component"] == "agcoord-broker")
    assert "pipx install --force 'agcoord>=0.14.0,<0.15.0'" in finding["remediation"]
    assert "uv tool install" not in finding["remediation"]


def _leftover_agrein_host(
    tmp_path: Path, *, installers: dict[str, dict[str, str]], log_path: Path | None = None
) -> tuple[dict[str, str], Path]:
    """A healthy host that still has the agrein 0.8.0 CLI next to a 0.9.0 plugin-only agrein plugin."""

    env, home, bin_dir = make_isolated_env(tmp_path)
    for installer, tools in installers.items():
        install_installer_shim(bin_dir, installer, tools=tools, log_path=log_path)
    install_healthy_host_shims(bin_dir, home, agrein_cli_ver="0.8.0")
    return env, bin_dir


@pytest.mark.parametrize(
    ("installers", "owners", "removal"),
    [
        pytest.param({"uv": {"agrein": "0.8.0"}}, ["uv"], "runs: uv tool uninstall agrein", id="uv"),
        pytest.param({"pipx": {"agrein": "0.8.0"}}, ["pipx"], "runs: pipx uninstall agrein", id="pipx"),
        pytest.param(
            {"uv": {"agrein": "0.8.0"}, "pipx": {"agrein": "0.8.0"}},
            ["uv", "pipx"],
            "runs: uv tool uninstall agrein && pipx uninstall agrein",
            id="both",
        ),
        pytest.param(
            {"uv": {"howhard": "6.0.0"}},
            [],
            "remove {path} with the tool that installed it (neither uv nor pipx lists it)",
            id="unmanaged",
        ),
    ],
)
def test_host_check_reports_leftover_agrein_cli_with_the_removal_that_host_setup_runs(
    tmp_path: Path, installers: dict[str, dict[str, str]], owners: list[str], removal: str
) -> None:
    log_path = tmp_path / "installers.jsonl"
    env, bin_dir = _leftover_agrein_host(tmp_path, installers=installers, log_path=log_path)
    path = str(bin_dir / "agrein")

    proc = run_cli(["host", "check", "--json"], cwd=tmp_path, env=env)

    # The leftover is a warning, so a plain check still passes: only the plan can remove it.
    assert proc.returncode == 0, proc.stdout + proc.stderr
    data = json.loads(proc.stdout)
    assert data["ok"] is True
    assert data["host"]["leftover_clis"] == {
        "agrein": {"package": "agrein", "binary": "agrein", "path": path, "version": "0.8.0", "installers": owners}
    }
    # The 0.9.0 plugin differs from the 0.8.0 CLI, which never counts as drift: agrein has no linked CLI.
    assert [(f["scope"], f["severity"], f["component"]) for f in data["findings"]] == [("host", "warning", "agrein")]
    finding = data["findings"][0]
    assert f"Leftover host CLI 'agrein' 0.8.0 found at {path}" in finding["message"]
    assert "plugin-only" in finding["message"]
    assert finding["remediation"] == (
        "gardenia host setup  # refreshes the agrein plugin, then " + removal.format(path=path)
    )
    # Reporting only asks the installers what they list; nothing is removed.
    assert (bin_dir / "agrein").exists()
    logged = [json.loads(line)["argv"][1:] for line in log_path.read_text(encoding="utf-8").splitlines()]
    assert all(argv in (["tool", "list"], ["list", "--short"]) for argv in logged)

    assert run_cli(["host", "check", "--strict", "--json"], cwd=tmp_path, env=env).returncode == 1
    human = run_cli(["host", "check"], cwd=tmp_path, env=env).stdout
    owner_text = f"managed by {' and '.join(owners)}" if owners else "not managed by uv or pipx"
    assert f"Leftover CLI agrein (agrein): 0.8.0 at {path} ({owner_text})" in human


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
    healthy = {"agcoord": "0.10.1", "howhard": "6.0.0", "agroute": "0.7.0", "portula": "0.1.0"}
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
