"""Native Windows and cross-platform simulated tests for ``gardenia host check`` and ``gardenia host setup``."""

from __future__ import annotations

import json
import os
from pathlib import Path
import shutil
import subprocess
import sys
import tomllib
from typing import Any

from conftest import (
    add_codex_plugin,
    install_healthy_host_shims,
    install_installer_shim,
    logged_calls,
    make_isolated_env,
    make_python_shim,
    remove_shim,
    run_cli,
)
import pytest

from gardenia.clients import ADAPTERS, absolute_client_homes
from gardenia.host import (
    HostInventory,
    _commands_left,
    _resolve_local_source,
    _which,
    check_host,
    effective_agroute_config_path,
    effective_host_config_path,
    load_host_config,
    release_checkouts,
    setup_host,
)
from gardenia.models import (
    PlannedAction,
    config_root,
    data_root,
    effective_home,
    state_root,
    temp_root,
)

_CLI_WIN_PLATFORM: str | None = None if sys.platform == "win32" else "win32"


def _win_env_base(tmp_path: Path) -> tuple[dict[str, str], Path, Path]:
    """Build an isolated Windows-style env without XDG overrides so APPDATA/LOCALAPPDATA/USERPROFILE apply."""

    env, home, bin_dir = make_isolated_env(tmp_path)
    env.pop("XDG_CONFIG_HOME", None)
    env.pop("XDG_DATA_HOME", None)
    env.pop("XDG_STATE_HOME", None)
    appdata = home / "AppData" / "Roaming"
    localappdata = home / "AppData" / "Local"
    temp_dir = tmp_path / "tmp"
    for directory in (appdata, localappdata, temp_dir):
        directory.mkdir(parents=True, exist_ok=True)
    env.update(
        {
            "USERPROFILE": str(home),
            "APPDATA": str(appdata),
            "LOCALAPPDATA": str(localappdata),
            "TEMP": str(temp_dir),
            "TMP": str(temp_dir),
            "TMPDIR": str(temp_dir),
        }
    )
    return env, home, bin_dir


def test_windows_host_root_and_client_home_precedence(tmp_path: Path) -> None:
    win_home = tmp_path / "win-home"
    posix_home = tmp_path / "posix-home"
    appdata = tmp_path / "roaming"
    localappdata = tmp_path / "local"
    xdg_cfg = tmp_path / "xdg-cfg"
    xdg_data = tmp_path / "xdg-data"

    base = {"USERPROFILE": str(win_home), "HOME": str(posix_home)}

    # Default fallbacks under USERPROFILE (preferring USERPROFILE over conflicting HOME).
    assert effective_host_config_path(base, platform="win32") == win_home / "AppData" / "Roaming" / "gardenia" / "config.toml"
    assert effective_agroute_config_path(base, platform="win32") == win_home / "AppData" / "Roaming" / "agroute" / "config.toml"
    assert release_checkouts(base, platform="win32") == win_home / "AppData" / "Local" / "gardenia" / "releases"

    # APPDATA and LOCALAPPDATA override USERPROFILE AppData defaults.
    with_app = {**base, "APPDATA": str(appdata), "LOCALAPPDATA": str(localappdata)}
    assert effective_host_config_path(with_app, platform="win32") == appdata / "gardenia" / "config.toml"
    assert effective_agroute_config_path(with_app, platform="win32") == appdata / "agroute" / "config.toml"
    assert release_checkouts(with_app, platform="win32") == localappdata / "gardenia" / "releases"

    # XDG_CONFIG_HOME overrides APPDATA; absolute XDG_DATA_HOME overrides LOCALAPPDATA; relative XDG_DATA_HOME is ignored.
    with_xdg = {**with_app, "XDG_CONFIG_HOME": str(xdg_cfg), "XDG_DATA_HOME": str(xdg_data)}
    assert effective_host_config_path(with_xdg, platform="win32") == xdg_cfg / "gardenia" / "config.toml"
    assert effective_agroute_config_path(with_xdg, platform="win32") == xdg_cfg / "agroute" / "config.toml"
    assert release_checkouts(with_xdg, platform="win32") == xdg_data / "gardenia" / "releases"

    rel_xdg_data = {**with_app, "XDG_DATA_HOME": r"relative\data"}
    assert release_checkouts(rel_xdg_data, platform="win32") == localappdata / "gardenia" / "releases"

    # Explicit overrides beat XDG_* and expand ~\... against USERPROFILE (not HOME).
    with_explicit = {
        **with_xdg,
        "GARDENIA_HOST_CONFIG": r"~\custom\gardenia.toml",
        "AGROUTE_USER_CONFIG": r"~\custom\agroute.toml",
    }
    assert effective_host_config_path(with_explicit, platform="win32") == win_home / "custom" / "gardenia.toml"
    assert effective_agroute_config_path(with_explicit, platform="win32") == win_home / "custom" / "agroute.toml"

    # Local source resolution handles Windows drive, UNC, tilde, and relative backslash paths cleanly.
    cfg_dir = tmp_path / "cfg" / "gardenia"
    assert _resolve_local_source(r"C:\dev\my-tool", config_dir=cfg_dir, env=base, platform="win32") == r"C:\dev\my-tool"
    assert _resolve_local_source(r"\\server\share\plugin", config_dir=cfg_dir, env=base, platform="win32") == r"\\server\share\plugin"
    assert _resolve_local_source(r"~\src\tool", config_dir=cfg_dir, env=base, platform="win32") == str(win_home / "src" / "tool")
    assert _resolve_local_source(r".\vendor\tool", config_dir=cfg_dir, env=base, platform="win32") == str(cfg_dir / "vendor" / "tool")
    assert _resolve_local_source(r"..\checkout", config_dir=cfg_dir, env=base, platform="win32") == str(tmp_path / "cfg" / "checkout")

    # absolute_client_homes preserves Windows drive paths and expands ~\... against USERPROFILE.
    abs_drive = absolute_client_homes(
        {**base, "CODEX_HOME": r"C:\Users\alice\.codex", "CLAUDE_CONFIG_DIR": r"~\.claude-alt"},
        platform="win32",
    )
    assert abs_drive["CODEX_HOME"] == r"C:\Users\alice\.codex"
    assert abs_drive["CLAUDE_CONFIG_DIR"] == str(win_home / ".claude-alt")


def test_windows_check_and_setup_prefer_userprofile_over_conflicting_home(tmp_path: Path) -> None:
    env, win_home, bin_dir = _win_env_base(tmp_path)
    posix_home = tmp_path / "posix-home"
    posix_home.mkdir()
    # Set conflicting HOME and drop APPDATA/LOCALAPPDATA so defaults derive from USERPROFILE.
    env["HOME"] = str(posix_home)
    env.pop("APPDATA", None)
    env.pop("LOCALAPPDATA", None)

    install_healthy_host_shims(bin_dir, win_home)
    remove_shim(bin_dir, "agc")
    install_installer_shim(bin_dir, "uv")

    # Plant a decoy broken config and stale cache under POSIX HOME; Windows must ignore it.
    decoy_cfg = posix_home / ".config" / "gardenia" / "config.toml"
    decoy_cfg.parent.mkdir(parents=True, exist_ok=True)
    decoy_cfg.write_text("broken = [\n", encoding="utf-8")

    # Configure a host_snippet plugin under %USERPROFILE%\AppData\Roaming\gardenia\config.toml.
    plugin_src = tmp_path / "local-rules"
    plugin_src.mkdir()
    (plugin_src / "AGENTS.snippet.md").write_text("- Windows standing rule.\n", encoding="utf-8")

    win_cfg = win_home / "AppData" / "Roaming" / "gardenia" / "config.toml"
    win_cfg.parent.mkdir(parents=True, exist_ok=True)
    win_cfg.write_text(
        f'[[plugins]]\nname = "rules"\nsource = {json.dumps(str(plugin_src))}\n'
        'clients = ["codex", "claude"]\nhost_snippet = true\n',
        encoding="utf-8",
    )

    # Register the plugin in Codex (with cache under USERPROFILE\.codex) and Claude Code.
    add_codex_plugin(win_home, "rules@rules", version="1.0.0")
    codex_cache = win_home / ".codex" / "plugins" / "cache" / "rules" / "rules" / "1.0.0"
    (codex_cache / "AGENTS.snippet.md").write_text("- Windows standing rule.\n", encoding="utf-8")
    claude_state = win_home / "fake-claude-plugin-list.json"
    claude_data = json.loads(claude_state.read_text(encoding="utf-8"))
    claude_data["plugins"].append(
        {"id": "rules@rules", "version": "1.0.0", "scope": "user", "enabled": True, "installPath": str(plugin_src)}
    )
    claude_state.write_text(json.dumps(claude_data), encoding="utf-8")

    checked = check_host(clients=["codex", "claude"], env=env, platform="win32")
    assert checked["host"]["home"] == str(win_home)
    assert checked["host"]["config"]["path"] == str(win_cfg)
    assert checked["host"]["config"]["exists"] is True
    assert checked["host"]["clients"]["codex"]["plugins"]["rules"]["install_path"] == str(codex_cache)
    snippet_paths = {item["client"]: item["path"] for item in checked["host"]["host_snippets"]}
    assert snippet_paths == {
        "codex": str(win_home / ".codex" / "AGENTS.md"),
        "claude": str(win_home / ".claude" / "CLAUDE.md"),
    }

    # HostInventory resolves Codex cache via USERPROFILE\.codex too.
    inv = HostInventory(env, platform="win32")
    res = inv.resolve_snippet("rules")
    assert res.origin == "codex"
    assert res.path == str(codex_cache / "AGENTS.snippet.md")

    # setup_host writes host snippets under USERPROFILE and agroute reserve config under USERPROFILE\AppData\Roaming.
    setup = setup_host(
        clients=["codex", "claude"],
        broker="skip",
        reserve_pct=5.0,
        env=env,
        platform="win32",
    )
    assert setup["ok"] is True, setup["actions"]
    assert (win_home / ".codex" / "AGENTS.md").is_file()
    assert (win_home / ".claude" / "CLAUDE.md").is_file()
    assert not (posix_home / ".codex" / "AGENTS.md").exists()
    assert not (posix_home / ".claude" / "CLAUDE.md").exists()

    agroute_cfg = win_home / "AppData" / "Roaming" / "agroute" / "config.toml"
    assert agroute_cfg.is_file()
    assert not (posix_home / ".config" / "agroute" / "config.toml").exists()
    assert tomllib.loads(agroute_cfg.read_text(encoding="utf-8"))["agents"]["codex"]["host_reserve_pct"] == 5

    after = check_host(clients=["codex", "claude"], strict=True, env=env, platform="win32")
    assert after["ok"] is True, after["findings"]
    assert after["findings"] == []

    # CODEX_HOME with ~\... expands against USERPROFILE (not conflicting HOME) through check_host and CodexAdapter.
    alt_codex = win_home / "alt-codex"
    shutil.copytree(win_home / ".codex", alt_codex)
    alt_env = {**env, "CODEX_HOME": r"~\alt-codex"}
    alt_checked = check_host(clients=["codex"], env=alt_env, platform="win32")
    expected_alt_cache = alt_codex / "plugins" / "cache" / "rules" / "rules" / "1.0.0"
    assert alt_checked["host"]["clients"]["codex"]["plugins"]["rules"]["install_path"] == str(expected_alt_cache)
    assert alt_checked["host"]["host_snippets"][0]["path"] == str(alt_codex / "AGENTS.md")


def test_windows_host_check_portula_active_agcoord_skipped_and_zellij_mux_states(tmp_path: Path) -> None:
    env, home, bin_dir = _win_env_base(tmp_path)
    install_healthy_host_shims(bin_dir, home, zellij_ver="0.44.0")
    # Remove agc and tmux to prove Windows skips agcoord and checks zellij (not tmux).
    remove_shim(bin_dir, "agc")
    remove_shim(bin_dir, "tmux")

    healthy_proc = run_cli(["host", "check", "--strict", "--json"], cwd=tmp_path, env=env, platform=_CLI_WIN_PLATFORM)
    assert healthy_proc.returncode == 0, healthy_proc.stdout + healthy_proc.stderr
    data = json.loads(healthy_proc.stdout)
    assert data["ok"] is True
    assert data["findings"] == []
    assert data["host"]["clis"]["agcoord"]["status"] == "skipped"
    assert data["host"]["clis"]["agcoord"]["reason"] == "platform-unsupported"
    assert data["host"]["broker"]["status"] == "skipped"
    assert data["host"]["clis"]["portula"]["status"] == "ok"
    assert data["host"]["clis"]["portula"]["min_version"] == "0.4.0"
    assert data["host"]["multiplexer"]["binary"] == "zellij"
    assert data["host"]["multiplexer"]["min_version"] == "0.44.0"
    assert data["host"]["multiplexer"]["installed"] is True
    assert data["host"]["multiplexer"]["version"] == "0.44.0"
    assert data["host"]["multiplexer"]["status"] == "ok"
    assert data["host"]["multiplexer"]["reason"] is None
    for client in ("codex", "claude", "agy"):
        assert data["host"]["clients"][client]["plugins"]["portula"]["installed"] is True
        assert "status" not in data["host"]["clients"][client]["plugins"]["portula"]

    human = run_cli(["host", "check"], cwd=tmp_path, env=env, platform=_CLI_WIN_PLATFORM)
    assert human.returncode == 0, human.stderr
    assert "Multiplexer zellij: ok (0.44.0)" in human.stdout

    # --with-agcoord activates agcoord on Windows while leaving portula and zellij active.
    forced = run_cli(["host", "check", "--with-agcoord", "--json"], cwd=tmp_path, env=env, platform=_CLI_WIN_PLATFORM)
    assert forced.returncode == 1
    forced_data = json.loads(forced.stdout)
    assert forced_data["host"]["clis"]["agcoord"]["status"] == "missing"
    assert forced_data["host"]["clis"]["portula"]["status"] == "ok"
    assert forced_data["host"]["multiplexer"]["status"] == "ok"

    # Outdated zellij (0.43.9 < 0.44.0) fails with error finding.
    make_python_shim(bin_dir, "zellij", 'print("zellij 0.43.9")\n')
    outdated = run_cli(["host", "check", "--json"], cwd=tmp_path, env=env, platform=_CLI_WIN_PLATFORM)
    assert outdated.returncode == 1
    outdated_data = json.loads(outdated.stdout)
    assert outdated_data["ok"] is False
    assert outdated_data["host"]["multiplexer"]["status"] == "outdated"
    assert outdated_data["host"]["multiplexer"]["reason"] == "below-min-version"
    assert outdated_data["host"]["multiplexer"]["version"] == "0.43.9"
    mux_findings = [f for f in outdated_data["findings"] if f["component"] == "multiplexer"]
    assert len(mux_findings) == 1
    assert mux_findings[0]["scope"] == "host"
    assert mux_findings[0]["severity"] == "error"
    assert "0.43.9" in mux_findings[0]["message"] and "0.44.0" in mux_findings[0]["message"]

    # Probe failure (non-zero exit or unparseable version) fails with error finding.
    make_python_shim(bin_dir, "zellij", 'import sys\nprint("broken zellij", file=sys.stderr)\nsys.exit(1)\n')
    probe_err = run_cli(["host", "check", "--json"], cwd=tmp_path, env=env, platform=_CLI_WIN_PLATFORM)
    assert probe_err.returncode == 1
    probe_data = json.loads(probe_err.stdout)
    assert probe_data["host"]["multiplexer"]["status"] == "error"
    assert probe_data["host"]["multiplexer"]["reason"] == "version-probe-failed"
    assert any(f["component"] == "multiplexer" and f["severity"] == "error" for f in probe_data["findings"])

    make_python_shim(bin_dir, "zellij", 'print("zellij unknown-build")\n')
    unreadable = run_cli(["host", "check", "--json"], cwd=tmp_path, env=env, platform=_CLI_WIN_PLATFORM)
    assert unreadable.returncode == 1
    assert json.loads(unreadable.stdout)["host"]["multiplexer"]["reason"] == "version-probe-failed"

    # Missing zellij fails with error finding and actionable Windows remediation (even if tmux is present).
    remove_shim(bin_dir, "zellij")
    make_python_shim(bin_dir, "tmux", 'print("tmux 3.4")\n')
    missing = run_cli(["host", "check", "--json"], cwd=tmp_path, env=env, platform=_CLI_WIN_PLATFORM)
    assert missing.returncode == 1
    missing_data = json.loads(missing.stdout)
    assert missing_data["ok"] is False
    assert missing_data["host"]["multiplexer"]["status"] == "missing"
    assert missing_data["host"]["multiplexer"]["reason"] == "not-on-path"
    assert missing_data["host"]["multiplexer"]["binary"] == "zellij"
    mux_findings = [f for f in missing_data["findings"] if f["component"] == "multiplexer"]
    assert len(mux_findings) == 1
    assert mux_findings[0]["scope"] == "host"
    assert mux_findings[0]["severity"] == "error"
    assert "0.44.0" in mux_findings[0]["remediation"]
    missing_human = run_cli(["host", "check"], cwd=tmp_path, env=env, platform=_CLI_WIN_PLATFORM)
    assert "Multiplexer zellij: missing (not-on-path)" in missing_human.stdout

    # Overriding portula to linux_only = true skips portula CLI, plugins, and multiplexer on Windows.
    cfg = Path(env["APPDATA"]) / "gardenia" / "config.toml"
    cfg.parent.mkdir(parents=True, exist_ok=True)
    cfg.write_text('[[tools]]\nname = "portula"\nlinux_only = true\n', encoding="utf-8")
    skipped = run_cli(["host", "check", "--strict", "--json"], cwd=tmp_path, env=env, platform=_CLI_WIN_PLATFORM)
    assert skipped.returncode == 0, skipped.stdout + skipped.stderr
    skipped_data = json.loads(skipped.stdout)
    assert skipped_data["host"]["clis"]["portula"]["status"] == "skipped"
    assert skipped_data["host"]["multiplexer"]["status"] == "skipped"
    assert skipped_data["host"]["multiplexer"]["reason"] == "platform-unsupported"
    assert skipped_data["findings"] == []


def test_windows_which_respects_explicit_pathext_without_ambient_leak(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("PATHEXT", ".COM;.EXE;.BAT;.CMD")
    bin_dir = tmp_path / "only-exe"
    bin_dir.mkdir()
    exe = bin_dir / "zellij.exe"
    if sys.platform == "win32":
        shutil.copy2(sys.executable, exe)
    else:
        exe.write_text("#!/bin/sh\necho zellij 0.44.0\n", encoding="utf-8")
        exe.chmod(0o755)

    # Restricting env["PATHEXT"] to .CMD must hide zellij.exe despite ambient .EXE.
    assert _which("zellij", {"PATH": str(bin_dir), "PATHEXT": ".CMD"}, platform="win32") is None
    found = _which("zellij", {"PATH": str(bin_dir), "PATHEXT": ".EXE;.CMD"}, platform="win32")
    assert found is not None and Path(found).name.lower() == "zellij.exe"


def test_windows_setup_failed_plugin_recovery_uses_powershell_syntax_through_cli(tmp_path: Path) -> None:
    env, home, bin_dir = _win_env_base(tmp_path)
    install_healthy_host_shims(bin_dir, home)
    install_installer_shim(bin_dir, "uv")
    remove_shim(bin_dir, "agc")

    # Local plugin path with both spaces and a single quote exercises PowerShell single-quote escaping.
    plugin_dir = tmp_path / "O'Brien plugins" / "demo"
    plugin_dir.mkdir(parents=True)

    cfg = Path(env["APPDATA"]) / "gardenia" / "config.toml"
    cfg.parent.mkdir(parents=True, exist_ok=True)
    cfg.write_text(
        f'[[plugins]]\nname = "demo"\nsource = {json.dumps(str(plugin_dir))}\nclients = ["claude"]\n',
        encoding="utf-8",
    )

    # Replace claude shim so plugin list succeeds (without demo) and marketplace add fails.
    claude_state = home / "fake-claude-plugin-list.json"
    make_python_shim(
        bin_dir,
        "claude",
        f"""
        import json, sys
        from pathlib import Path
        args = sys.argv[1:]
        if "--version" in args:
            print("2.1.353 (Claude Code)")
            sys.exit(0)
        if args[:2] == ["plugin", "list"]:
            state = json.loads(Path({str(claude_state)!r}).read_text(encoding="utf-8"))
            print(json.dumps(state["plugins"]))
            sys.exit(0)
        if args[:3] == ["plugin", "marketplace", "add"]:
            print("simulated marketplace failure", file=sys.stderr)
            sys.exit(1)
        sys.exit(0)
        """,
    )

    json_proc = run_cli(
        ["host", "setup", "--clients", "claude", "--broker", "skip", "--json"],
        cwd=tmp_path,
        env=env,
        platform=_CLI_WIN_PLATFORM,
    )
    assert json_proc.returncode == 1, json_proc.stdout + json_proc.stderr
    payload = json.loads(json_proc.stdout)
    assert payload["ok"] is False
    failed = next(a for a in payload["actions"] if a["status"] == "failed")
    assert failed["component"] == "claude:demo"
    expected_escaped = str(plugin_dir).replace("'", "''")
    assert failed["recovery"] == [
        f"claude plugin marketplace add '{expected_escaped}'",
        "claude plugin install demo@demo --scope user",
    ]
    assert all("'\"'\"'" not in line for line in failed["recovery"])

    human_proc = run_cli(
        ["host", "setup", "--clients", "claude", "--broker", "skip"],
        cwd=tmp_path,
        env=env,
        platform=_CLI_WIN_PLATFORM,
    )
    assert human_proc.returncode == 1, human_proc.stdout + human_proc.stderr
    assert f"$ claude plugin marketplace add '{expected_escaped}'" in human_proc.stdout
    assert "This step failed. Run 'gardenia host setup' again, or run what is left:" in human_proc.stdout
    assert "'\"'\"'" not in human_proc.stdout

    # Quoted executable paths in _commands_left get the PowerShell '&' call operator.
    quoted_exe_action = PlannedAction(
        kind="command",
        component="agy:demo",
        description="Install plugin.",
        command=[r"C:\Program Files\O'Brien\agy.exe", "plugin", "install", str(plugin_dir)],
        status="failed",
    )
    recovery_with_exe = _commands_left([quoted_exe_action], "agy:demo", [], platform="win32")
    assert recovery_with_exe == [
        f"& 'C:\\Program Files\\O''Brien\\agy.exe' plugin install '{expected_escaped}'"
    ]

    if sys.platform == "win32":
        ps = shutil.which("powershell.exe") or shutil.which("pwsh")
        assert ps is not None, "PowerShell must be available on Windows runners"
        for script in [*failed["recovery"], *recovery_with_exe]:
            checker = (
                "$errs = $null; "
                f"[void][System.Management.Automation.Language.Parser]::ParseInput({json.dumps(script)}, [ref]$null, [ref]$errs); "
                "if ($errs.Count -gt 0) { $errs | ForEach-Object { $_.Message }; exit 1 }"
            )
            parsed = subprocess.run([ps, "-NoProfile", "-Command", checker], capture_output=True, text=True, check=False)
            assert parsed.returncode == 0, f"{script!r} failed PowerShell parse: {parsed.stderr} {parsed.stdout}"


def test_windows_setup_plans_portula_skips_agcoord_and_honors_temp_staging(tmp_path: Path) -> None:
    env, home, bin_dir = _win_env_base(tmp_path)
    log_path = tmp_path / "calls.jsonl"
    install_installer_shim(bin_dir, "uv", log_path=log_path)
    install_installer_shim(bin_dir, "pipx", log_path=log_path)

    for client, empty in (("agy", "[]"), ("claude", "[]"), ("codex", '{"installed": [], "available": []}')):
        make_python_shim(
            bin_dir,
            client,
            f"""
            import sys
            if "--version" in sys.argv:
                print("1.0.0")
                sys.exit(0)
            if sys.argv[1:4] == ["plugin", "list", "--json"]:
                print({empty!r})
                sys.exit(0)
            sys.exit(0)
            """,
            log_path=log_path,
        )

    # Configure a Git SSH plugin for agy so staging temp directory precedence (TEMP -> TMP -> TMPDIR) is exercised.
    cfg = Path(env["APPDATA"]) / "gardenia" / "config.toml"
    cfg.parent.mkdir(parents=True, exist_ok=True)
    cfg.write_text(
        '[[plugins]]\nname = "hotgate"\nsource = "git@github.com:example-owner/hotgate.git"\nclients = ["agy"]\n',
        encoding="utf-8",
    )

    temp_pref = tmp_path / "pref-temp"
    tmp_pref = tmp_path / "pref-tmp"
    tmpdir_pref = tmp_path / "pref-tmpdir"
    for directory in (temp_pref, tmp_pref, tmpdir_pref):
        directory.mkdir()
    env["TEMP"] = str(temp_pref)
    env["TMP"] = str(tmp_pref)
    env["TMPDIR"] = str(tmpdir_pref)

    # Replace git with a recording shim so no network clone happens.
    remove_shim(bin_dir, "git")
    make_python_shim(bin_dir, "git", "import sys\nsys.exit(0)\n", log_path=log_path)

    planned = run_cli(
        ["host", "setup", "--clients", "agy,claude,codex", "--dry-run", "--json"],
        cwd=tmp_path,
        env=env,
        platform=_CLI_WIN_PLATFORM,
    )
    assert planned.returncode == 0, planned.stdout + planned.stderr
    plan_data = json.loads(planned.stdout)
    planned_cmds = [a["command"] for a in plan_data["actions"] if a["kind"] == "command"]
    assert ["uv", "tool", "install", "portula"] in planned_cmds
    assert ["uv", "tool", "install", "howhard"] in planned_cmds
    assert ["uv", "tool", "install", "agroute"] in planned_cmds
    assert ["uv", "tool", "install", "agcoord"] not in planned_cmds
    assert ["agy", "plugin", "install", "https://github.com/xu-hao/portula"] in planned_cmds
    assert ["claude", "plugin", "install", "portula@portula", "--scope", "user"] in planned_cmds
    assert ["codex", "plugin", "add", "portula@portula"] in planned_cmds
    broker_action = next(a for a in plan_data["actions"] if a["component"] == "agcoord-broker")
    assert broker_action["kind"] == "skip" and "platform-unsupported" in broker_action["description"]

    # Live setup stages hotgate under TEMP first, then cleans up the temporary directory.
    live = setup_host(clients=["agy"], env=env, platform="win32")
    assert live["ok"] is True, live["actions"]
    clone_action = next(
        a for a in live["actions"] if a["component"] == "agy:hotgate" and (a.get("command") or [])[:2] == ["git", "clone"]
    )
    stage_path = Path(clone_action["command"][-1])
    assert stage_path.parent.parent.resolve() == temp_pref.resolve()
    assert not stage_path.parent.exists()
    assert ["tool", "install", "portula"] in logged_calls(log_path, "uv")
    assert ["tool", "install", "agcoord"] not in logged_calls(log_path, "uv")

    # Dropping TEMP falls back to TMP.
    env.pop("TEMP")
    live_tmp = setup_host(clients=["agy"], env=env, platform="win32")
    clone_tmp = next(
        a for a in live_tmp["actions"] if a["component"] == "agy:hotgate" and (a.get("command") or [])[:2] == ["git", "clone"]
    )
    assert Path(clone_tmp["command"][-1]).parent.parent.resolve() == tmp_pref.resolve()


def test_windows_leftover_cli_and_plugin_remediations_use_powershell(tmp_path: Path) -> None:
    env, home, bin_dir = _win_env_base(tmp_path)
    install_installer_shim(bin_dir, "uv", tools={"agrein": "0.8.0"})
    install_installer_shim(bin_dir, "pipx", tools={"agrein": "0.8.0"})
    install_healthy_host_shims(
        bin_dir,
        home,
        agrein_cli_ver="0.8.0",
        agy_plugins=[
            {"name": "agrein", "enabled": True, "version": "0.9.0"},
            {"name": "agcoord", "enabled": True, "version": "0.10.1"},
            {"name": "howhard", "enabled": True, "version": "7.3.3"},
            {"name": "agroute", "enabled": True, "version": "0.18.1"},
            # portula missing on agy -> emits PowerShell remediation? No, simple URL; drift -> PowerShell $LASTEXITCODE
            {"name": "portula", "enabled": True, "version": "0.1.0"},
        ],
    )
    remove_shim(bin_dir, "agc")

    report = check_host(clients=["agy"], env=env, platform="win32")
    by_comp = {f["component"]: f for f in report["findings"]}

    # Leftover agrein managed by both uv and pipx uses PowerShell $LASTEXITCODE chaining, never &&.
    leftover_rem = by_comp["agrein"]["remediation"]
    assert "uv tool uninstall agrein; if ($LASTEXITCODE -eq 0) { pipx uninstall agrein }" in leftover_rem
    assert "&&" not in leftover_rem

    # Drifted agy plugin uses PowerShell $LASTEXITCODE chaining, never &&.
    drift_rem = by_comp["agy:portula"]["remediation"]
    assert "agy plugin uninstall portula; if ($LASTEXITCODE -eq 0) { agy plugin install https://github.com/xu-hao/portula }" == drift_rem
    assert "&&" not in drift_rem


def test_windows_zellij_launch_oserror_reports_host_error_without_crashing(tmp_path: Path) -> None:
    env, home, bin_dir = _win_env_base(tmp_path)
    install_healthy_host_shims(bin_dir, home, tmux_installed=False, zellij_ver=None)
    install_installer_shim(bin_dir, "uv")
    remove_shim(bin_dir, "agc")

    # Plant an existing corrupt/non-runnable zellij executable so process launch raises OSError (WinError 193 / ENOEXEC).
    if sys.platform == "win32":
        corrupt = bin_dir / "zellij.exe"
        corrupt.write_bytes(b"not a valid PE executable")
    else:
        corrupt = bin_dir / "zellij"
        corrupt.write_bytes(b"\x7fELF\x00corrupt-binary")
        corrupt.chmod(0o755)

    checked_proc = run_cli(["host", "check", "--json"], cwd=tmp_path, env=env, platform=_CLI_WIN_PLATFORM)
    assert checked_proc.returncode == 1, checked_proc.stdout + checked_proc.stderr
    data = json.loads(checked_proc.stdout)
    assert data["ok"] is False
    mux = data["host"]["multiplexer"]
    assert mux["binary"] == "zellij"
    assert mux["min_version"] == "0.44.0"
    assert mux["installed"] is True
    assert mux["version"] is None
    assert mux["status"] == "error"
    assert mux["reason"] == "version-probe-failed"
    mux_findings = [f for f in data["findings"] if f["component"] == "multiplexer"]
    assert len(mux_findings) == 1
    assert mux_findings[0]["scope"] == "host"
    assert mux_findings[0]["severity"] == "error"
    assert "0.44.0" in mux_findings[0]["remediation"]

    # setup_host performs an initial check_host and must also survive a corrupt zellij launch failure.
    planned = setup_host(clients=["codex"], broker="skip", dry_run=True, env=env, platform="win32")
    assert planned["ok"] is True


def test_windows_mixed_case_env_mappings_resolve_roots_executables_and_clients(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("PATHEXT", ".COM;.EXE;.BAT;.CMD")

    win_home = tmp_path / "win-home"
    appdata = tmp_path / "roaming"
    localappdata = tmp_path / "local"
    temp_dir = tmp_path / "temp-dir"
    for directory in (win_home, appdata, localappdata, temp_dir):
        directory.mkdir(parents=True)

    mixed_roots = {
        "UserProfile": str(win_home),
        "AppData": str(appdata),
        "LocalAppData": str(localappdata),
        "Temp": str(temp_dir),
    }
    assert effective_home(mixed_roots, platform="win32") == win_home
    assert config_root(mixed_roots, platform="win32") == appdata
    assert data_root(mixed_roots, platform="win32") == localappdata
    assert state_root(mixed_roots, platform="win32") == localappdata
    assert temp_root(mixed_roots, platform="win32") == temp_dir
    assert effective_host_config_path(mixed_roots, platform="win32") == appdata / "gardenia" / "config.toml"
    assert effective_agroute_config_path(mixed_roots, platform="win32") == appdata / "agroute" / "config.toml"
    assert release_checkouts(mixed_roots, platform="win32") == localappdata / "gardenia" / "releases"

    # Exact-case uppercase key takes precedence over a mixed-case variant on Windows.
    exact_home = tmp_path / "exact-home"
    exact_home.mkdir()
    assert effective_home({"UserProfile": str(win_home), "USERPROFILE": str(exact_home)}, platform="win32") == exact_home
    assert effective_home({"USERPROFILE": str(exact_home), "UserProfile": str(win_home)}, platform="win32") == exact_home

    # POSIX lookups stay strictly case-sensitive.
    assert effective_home({"Home": str(win_home)}, platform="linux") != win_home
    posix_homes = absolute_client_homes({"Codex_Home": "rel-codex"}, platform="linux")
    assert "CODEX_HOME" not in posix_homes and posix_homes["Codex_Home"] == "rel-codex"

    # Mixed-case Path and Pathext resolve executables without leaking ambient PATHEXT.
    only_exe = tmp_path / "only-exe"
    only_exe.mkdir()
    exe = only_exe / "zellij.exe"
    if sys.platform == "win32":
        shutil.copy2(sys.executable, exe)
    else:
        exe.write_text("#!/bin/sh\necho zellij 0.44.0\n", encoding="utf-8")
        exe.chmod(0o755)
    assert _which("zellij", {"Path": str(only_exe), "Pathext": ".CMD"}, platform="win32") is None
    found_mixed = _which("zellij", {"Path": str(only_exe), "Pathext": ".EXE;.CMD"}, platform="win32")
    assert found_mixed is not None and Path(found_mixed).name.lower() == "zellij.exe"
    # Exact uppercase PATHEXT beats mixed-case Pathext.
    assert _which("zellij", {"Path": str(only_exe), "Pathext": ".EXE", "PATHEXT": ".CMD"}, platform="win32") is None

    # End-to-end check_host + setup_host with an explicit mixed-case Windows env mapping.
    base_env, home, bin_dir = _win_env_base(tmp_path / "host")
    install_healthy_host_shims(bin_dir, home)
    install_installer_shim(bin_dir, "uv")
    remove_shim(bin_dir, "agc")

    codex_dir = tmp_path / "host" / "custom-codex"
    claude_dir = tmp_path / "host" / "custom-claude"
    shutil.copytree(home / ".codex", codex_dir)
    claude_dir.mkdir()

    plugin_src = tmp_path / "host" / "rules-src"
    plugin_src.mkdir()
    (plugin_src / "AGENTS.snippet.md").write_text("- Mixed-case env rule.\n", encoding="utf-8")

    host_appdata = home / "AppData" / "Roaming"
    host_cfg = host_appdata / "gardenia" / "config.toml"
    host_cfg.parent.mkdir(parents=True, exist_ok=True)
    host_cfg.write_text(
        f'[[plugins]]\nname = "rules"\nsource = {json.dumps(str(plugin_src))}\n'
        'clients = ["codex", "claude"]\nhost_snippet = true\n',
        encoding="utf-8",
    )
    add_codex_plugin(home, "rules@rules", version="1.0.0")
    codex_cache = codex_dir / "plugins" / "cache" / "rules" / "rules" / "1.0.0"
    codex_cache.mkdir(parents=True, exist_ok=True)
    (codex_cache / "AGENTS.snippet.md").write_text("- Mixed-case env rule.\n", encoding="utf-8")
    claude_state = home / "fake-claude-plugin-list.json"
    claude_data = json.loads(claude_state.read_text(encoding="utf-8"))
    claude_data["plugins"].append(
        {"id": "rules@rules", "version": "1.0.0", "scope": "user", "enabled": True, "installPath": str(plugin_src)}
    )
    claude_state.write_text(json.dumps(claude_data), encoding="utf-8")

    mixed_env: dict[str, str] = {
        "Path": base_env["PATH"],
        "UserProfile": str(home),
        "AppData": str(host_appdata),
        "LocalAppData": base_env["LOCALAPPDATA"],
        "Temp": base_env["TEMP"],
        "Codex_Home": str(codex_dir),
        "Claude_Config_Dir": str(claude_dir),
        "Git_Config_NoSystem": "1",
        "Git_Config_Global": base_env["GIT_CONFIG_GLOBAL"],
    }
    for key, mixed_key in (("SYSTEMROOT", "SystemRoot"), ("WINDIR", "WinDir"), ("COMSPEC", "ComSpec"), ("PATHEXT", "Pathext")):
        if key in base_env:
            mixed_env[mixed_key] = base_env[key]

    checked = check_host(clients=["codex", "claude"], env=mixed_env, platform="win32")
    normalized_env = absolute_client_homes({**mixed_env, "PATH": base_env["PATH"]}, platform="win32")
    assert "PATH" in normalized_env and "Path" not in normalized_env
    assert "CODEX_HOME" in normalized_env and "Codex_Home" not in normalized_env
    assert "CLAUDE_CONFIG_DIR" in normalized_env and "Claude_Config_Dir" not in normalized_env
    assert checked["host"]["config"]["path"] == str(host_cfg)
    assert checked["host"]["multiplexer"]["status"] == "ok"
    assert checked["host"]["clients"]["codex"]["plugins"]["rules"]["install_path"] == str(codex_cache)
    assert {item["client"]: item["path"] for item in checked["host"]["host_snippets"]} == {
        "codex": str(codex_dir / "AGENTS.md"),
        "claude": str(claude_dir / "CLAUDE.md"),
    }

    setup = setup_host(clients=["codex", "claude"], broker="skip", reserve_pct=5.0, env=mixed_env, platform="win32")
    assert setup["ok"] is True, setup["actions"]
    assert (codex_dir / "AGENTS.md").is_file()
    assert (claude_dir / "CLAUDE.md").is_file()
    assert (host_appdata / "agroute" / "config.toml").is_file()
    assert check_host(clients=["codex", "claude"], strict=True, env=mixed_env, platform="win32")["ok"] is True


def test_windows_relative_backslash_client_homes_in_check_setup_and_inventory(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    env, home, bin_dir = _win_env_base(tmp_path)
    install_healthy_host_shims(bin_dir, home)
    install_installer_shim(bin_dir, "uv")
    remove_shim(bin_dir, "agc")

    work_dir = tmp_path / "workspace" / "sub"
    work_dir.mkdir(parents=True)
    monkeypatch.chdir(work_dir)

    codex_dir = work_dir / "state" / "codex"
    claude_dir = tmp_path / "workspace" / "claude"
    shutil.copytree(home / ".codex", codex_dir)
    claude_dir.mkdir()

    plugin_src = tmp_path / "rules-src"
    plugin_src.mkdir()
    (plugin_src / "AGENTS.snippet.md").write_text("- Relative Windows client home rule.\n", encoding="utf-8")

    cfg = Path(env["APPDATA"]) / "gardenia" / "config.toml"
    cfg.parent.mkdir(parents=True, exist_ok=True)
    cfg.write_text(
        f'[[plugins]]\nname = "rules"\nsource = {json.dumps(str(plugin_src))}\n'
        'clients = ["codex", "claude"]\nhost_snippet = true\n',
        encoding="utf-8",
    )
    add_codex_plugin(home, "rules@rules", version="1.0.0")
    codex_cache = codex_dir / "plugins" / "cache" / "rules" / "rules" / "1.0.0"
    codex_cache.mkdir(parents=True, exist_ok=True)
    (codex_cache / "AGENTS.snippet.md").write_text("- Relative Windows client home rule.\n", encoding="utf-8")
    claude_state = home / "fake-claude-plugin-list.json"
    claude_data = json.loads(claude_state.read_text(encoding="utf-8"))
    claude_data["plugins"].append(
        {"id": "rules@rules", "version": "1.0.0", "scope": "user", "enabled": True, "installPath": str(plugin_src)}
    )
    claude_state.write_text(json.dumps(claude_data), encoding="utf-8")

    rel_env = {**env, "CODEX_HOME": r".\state\codex", "CLAUDE_CONFIG_DIR": r"..\claude"}

    normalized = absolute_client_homes(rel_env, platform="win32")
    assert Path(normalized["CODEX_HOME"]) == codex_dir
    assert Path(normalized["CLAUDE_CONFIG_DIR"]) == claude_dir
    assert ADAPTERS["codex"].instructions_file(rel_env, home, platform="win32") == codex_dir / "AGENTS.md"
    assert ADAPTERS["claude"].instructions_file(rel_env, home, platform="win32") == claude_dir / "CLAUDE.md"

    inv = HostInventory(rel_env, platform="win32")
    resolved = inv.resolve_snippet("rules")
    assert resolved.origin == "codex"
    assert resolved.path == str(codex_cache / "AGENTS.snippet.md")

    checked = check_host(clients=["codex", "claude"], env=rel_env, platform="win32")
    assert checked["host"]["clients"]["codex"]["plugins"]["rules"]["install_path"] == str(codex_cache)
    assert {item["client"]: item["path"] for item in checked["host"]["host_snippets"]} == {
        "codex": str(codex_dir / "AGENTS.md"),
        "claude": str(claude_dir / "CLAUDE.md"),
    }

    setup = setup_host(clients=["codex", "claude"], broker="skip", env=rel_env, platform="win32")
    assert setup["ok"] is True, setup["actions"]
    assert (codex_dir / "AGENTS.md").is_file()
    assert (claude_dir / "CLAUDE.md").is_file()
    assert check_host(clients=["codex", "claude"], strict=True, env=rel_env, platform="win32")["ok"] is True
