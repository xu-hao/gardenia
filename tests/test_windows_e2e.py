"""End-to-end Windows CLI verification across all five top-level commands and portability regressions."""

from __future__ import annotations

import ctypes
import errno
import io
import json
import os
from pathlib import Path
import shutil
import signal
import stat
import subprocess
import sys
import threading
import time
import tomllib
from typing import Any

import pytest

from conftest import (
    add_codex_plugin,
    init_git_repo,
    install_healthy_host_shims,
    install_installer_shim,
    make_isolated_env,
    make_python_shim,
    remove_shim,
    run_cli,
)
from test_repo import DEFAULT_BLOCK
from test_unified_check import _copy_working_tree

from gardenia import __version__
from gardenia.cli import main as cli_main
from gardenia.host import _resolve_local_source, check_host, setup_host
from gardenia.host_snippets import inspect_host_snippets
import gardenia.models as models_mod
from gardenia.models import (
    CommandResult,
    PluginSpec,
    _decode_subprocess_stream,
    outside_repo_cwd,
    rmtree_force,
    run_cmd,
    run_subprocess_bounded,
    which_executable,
)
import gardenia.releases as releases_mod
from gardenia.repo import RepoProfile, check_repo, init_repo, render_managed_block, render_repo
from gardenia.repos import effective_log_dir, effective_repos_config_path, effective_worktree_root


def _make_windows_workstation(tmp_path: Path) -> tuple[dict[str, str], Path, Path, Path, Path, Path]:
    """Create a hermetic Windows workstation layout (APPDATA, LOCALAPPDATA, TEMP, healthy shims)."""

    base = tmp_path / "win host space"
    env, home, bin_dir = make_isolated_env(base)
    env.pop("XDG_CONFIG_HOME", None)
    env.pop("XDG_STATE_HOME", None)
    env.pop("XDG_DATA_HOME", None)

    appdata = home / "AppData" / "Roaming"
    localappdata = home / "AppData" / "Local"
    temp_dir = base / "Temp"
    for directory in (appdata, localappdata, temp_dir):
        directory.mkdir(parents=True, exist_ok=True)

    env.update(
        {
            "USERPROFILE": str(home),
            "APPDATA": str(appdata),
            "LOCALAPPDATA": str(localappdata),
            "TEMP": str(temp_dir),
            "TMP": str(temp_dir),
        }
    )
    install_installer_shim(bin_dir, "uv", tools={"howhard": "7.3.3", "agroute": "0.18.1", "portula": "0.4.0"})
    install_healthy_host_shims(bin_dir, home, tmux_installed=False, zellij_ver="0.44.0")
    remove_shim(bin_dir, "agc")
    return env, home, bin_dir, appdata, localappdata, temp_dir


def _win_cli_json(
    args: list[str], *, cwd: Path, env: dict[str, str], expect_exit: int = 0
) -> dict[str, Any]:
    proc = run_cli([*args, "--json"], cwd=cwd, env=env, platform="win32")
    assert proc.returncode == expect_exit, f"args={args}\nstdout={proc.stdout}\nstderr={proc.stderr}"
    return json.loads(proc.stdout)


def test_windows_e2e_all_five_top_level_commands_lifecycle(tmp_path: Path) -> None:
    """Exercise init, check, host, repo, and repos end-to-end under Windows workstation semantics."""

    env, home, bin_dir, appdata, localappdata, temp_dir = _make_windows_workstation(tmp_path)
    workspace = tmp_path / "projects with spaces"
    repo_a = init_git_repo(workspace / "service-a", env)
    (repo_a / "scripts").mkdir()
    (repo_a / "scripts" / "check.ps1").write_text("Write-Output 'ok'\n", encoding="utf-8")

    # 1. gardenia init: sets up Windows workstation reserves, native gate, tools=["agrein", "agroute"],
    #    CLAUDE.md link/import, and registers repo_a under %APPDATA%\gardenia\repos.toml.
    init_res = _win_cli_json(["init"], cwd=repo_a, env=env)
    assert init_res["format"] == "gardenia-init-v1"
    assert init_res["version"] == __version__
    assert init_res["ok"] is True
    assert init_res["warnings"] == []
    assert init_res["host"]["ok"] is True
    assert init_res["repo"]["ok"] is True
    assert init_res["repo"]["profile"]["tools"] == ["agrein", "agroute"]
    assert init_res["repo"]["profile"]["gate"] == "powershell -NoProfile -File scripts/check.ps1"

    saved_profile = tomllib.loads((repo_a / "gardenia.toml").read_text(encoding="utf-8"))
    assert saved_profile["tools"] == ["agrein", "agroute"]
    assert saved_profile["gate"] == "powershell -NoProfile -File scripts/check.ps1"

    agroute_cfg_path = appdata / "agroute" / "config.toml"
    assert agroute_cfg_path.is_file()
    agroute_cfg = tomllib.loads(agroute_cfg_path.read_text(encoding="utf-8"))
    for client in ("codex", "claude", "agy"):
        assert agroute_cfg["agents"][client]["host_reserve_pct"] == 5

    repos_toml_path = appdata / "gardenia" / "repos.toml"
    assert repos_toml_path.is_file()
    assert tomllib.loads(repos_toml_path.read_text(encoding="utf-8")) == {
        "format": "gardenia-repos-v1",
        "repos": [str(repo_a.resolve())],
    }

    agents_text = (repo_a / "AGENTS.md").read_text(encoding="utf-8")
    assert "<!-- gardenia:begin -->" in agents_text
    assert "<!-- agrein:begin -->" in agents_text
    assert "<!-- agroute:begin -->" in agents_text
    assert "<!-- agcoord:begin -->" not in agents_text
    assert "powershell -NoProfile -File scripts/check.ps1" in agents_text

    # 2. gardenia check --strict: passes cleanly with portula + zellij active and agcoord skipped.
    unified_chk = _win_cli_json(["check", "--strict"], cwd=repo_a, env=env)
    assert unified_chk["ok"] is True
    assert [f for f in unified_chk["findings"] if f["severity"] != "info"] == []
    assert unified_chk["host"]["clis"]["portula"]["status"] == "ok"
    assert unified_chk["host"]["clis"]["agcoord"]["status"] == "skipped"
    assert unified_chk["host"]["broker"]["status"] == "skipped"
    assert unified_chk["host"]["multiplexer"]["binary"] == "zellij"
    assert unified_chk["host"]["multiplexer"]["status"] == "ok"
    assert unified_chk["repo"]["tracked"]["agents_md"]["in_sync"] is True
    assert unified_chk["repo"]["tracked"]["claude_md"]["status"] in ("symlink_to_agents", "import_file")

    # 3. gardenia host setup & host check: dry-run, upgrade, and host-scoped standing rule snippets.
    plugin_root = tmp_path / "custom-plugin"
    plugin_root.mkdir()
    (plugin_root / "AGENTS.snippet.md").write_text("- Enforce Windows workstation rule.\n", encoding="utf-8")
    host_cfg = appdata / "gardenia" / "config.toml"
    host_cfg.parent.mkdir(parents=True, exist_ok=True)
    host_cfg.write_text(
        '[[plugins]]\n'
        'name = "winrules"\n'
        f"source = {json.dumps(str(plugin_root))}\n"
        'clients = ["codex", "claude"]\n'
        "host_snippet = true\n",
        encoding="utf-8",
    )
    add_codex_plugin(home, "winrules@winrules", version="0.1.0")
    codex_cache = home / ".codex" / "plugins" / "cache" / "winrules" / "winrules" / "0.1.0"
    codex_cache.mkdir(parents=True, exist_ok=True)
    (codex_cache / "AGENTS.snippet.md").write_text("- Enforce Windows workstation rule.\n", encoding="utf-8")
    claude_state_path = home / "fake-claude-plugin-list.json"
    claude_state = json.loads(claude_state_path.read_text(encoding="utf-8"))
    claude_state["plugins"].append(
        {
            "id": "winrules@winrules",
            "version": "0.1.0",
            "scope": "user",
            "enabled": True,
            "installPath": str(plugin_root),
        }
    )
    claude_state_path.write_text(json.dumps(claude_state), encoding="utf-8")

    host_dry = _win_cli_json(["host", "setup", "--clients", "codex,claude", "--dry-run"], cwd=tmp_path, env=env)
    assert host_dry["ok"] is True
    assert not (home / ".codex" / "AGENTS.md").exists()
    assert not (home / ".claude" / "CLAUDE.md").exists()

    host_live = _win_cli_json(["host", "setup", "--clients", "codex,claude"], cwd=tmp_path, env=env)
    assert host_live["ok"] is True
    assert "Enforce Windows workstation rule." in (home / ".codex" / "AGENTS.md").read_text(encoding="utf-8")
    assert "Enforce Windows workstation rule." in (home / ".claude" / "CLAUDE.md").read_text(encoding="utf-8")

    host_chk = _win_cli_json(["host", "check", "--strict"], cwd=tmp_path, env=env)
    assert host_chk["ok"] is True
    assert host_chk["findings"] == []

    # 4. gardenia repo render | init | check on a second fresh repository (pyproject.toml -> gate="pytest").
    repo_b = init_git_repo(workspace / "service-b", env)
    (repo_b / "pyproject.toml").write_text('[project]\nname = "svc-b"\nversion = "0.1.0"\n', encoding="utf-8")

    rendered_b = _win_cli_json(["repo", "render", "--repo", str(repo_b)], cwd=tmp_path, env=env)
    assert rendered_b["profile"]["tools"] == ["agrein", "agroute"]
    assert rendered_b["profile"]["gate"] == "pytest"
    assert "Run `pytest` before every merge" in rendered_b["managed_block"]

    repo_init_b = _win_cli_json(
        ["repo", "init", "--repo", str(repo_b), "--save-config", "--no-register"], cwd=tmp_path, env=env
    )
    assert repo_init_b["ok"] is True
    assert repo_init_b["managed_block"] == rendered_b["managed_block"]

    repo_chk_b = _win_cli_json(["repo", "check", "--repo", str(repo_b), "--strict"], cwd=tmp_path, env=env)
    assert repo_chk_b["ok"] is True
    assert repo_chk_b["findings"] == []

    # Commit tracked gardenia files in repo_a and repo_b before fleet operations.
    git_exe = shutil.which("git", path=env["PATH"]) or "git"
    for target_repo in (repo_a, repo_b):
        subprocess.run([git_exe, "add", "-A"], cwd=target_repo, env=env, check=True)
        subprocess.run(
            [git_exe, "commit", "-m", "Commit gardenia files"],
            cwd=target_repo,
            env=env,
            check=True,
            capture_output=True,
        )

    # 5. gardenia repos list | add | remove | scan | prune | check | upgrade.
    add_res = _win_cli_json(["repos", "add", str(repo_b)], cwd=tmp_path, env=env)
    assert str(repo_b.resolve()) in add_res["added"]

    list_res = _win_cli_json(["repos", "list", "--strict"], cwd=tmp_path, env=env)
    assert list_res["ok"] is True
    assert {item["name"] for item in list_res["repos"]} == {"service-a", "service-b"}

    rm_res = _win_cli_json(["repos", "remove", str(repo_b)], cwd=tmp_path, env=env)
    assert rm_res["removed"] == [str(repo_b.resolve())]

    scan_res = _win_cli_json(["repos", "scan", "--root", str(workspace)], cwd=tmp_path, env=env)
    assert str(repo_b.resolve()) in scan_res["added"]

    # Inject a vanished path and verify repos prune cleans it up.
    ghost_path = str((workspace / "vanished-service").resolve())
    repos_toml_path.write_text(
        'format = "gardenia-repos-v1"\n'
        f"repos = [\n  {json.dumps(str(repo_a.resolve()))},\n  {json.dumps(str(repo_b.resolve()))},\n  {json.dumps(ghost_path)},\n]\n",
        encoding="utf-8",
    )
    prune_res = _win_cli_json(["repos", "prune"], cwd=tmp_path, env=env)
    assert prune_res["removed"] == [ghost_path]
    assert len(prune_res["repos"]) == 2

    fleet_chk = _win_cli_json(["repos", "check", "--strict"], cwd=tmp_path, env=env)
    assert fleet_chk["ok"] is True
    assert fleet_chk["summary"] == {"total": 2, "ok": 2, "failed": 0, "errors": 0, "warnings": 0}

    # repos upgrade: run policy-sync sweep (--no-upgrade-locks) across drifted repo_b and clean repo_a.
    original_b_agents = (repo_b / "AGENTS.md").read_text(encoding="utf-8")
    (repo_b / "AGENTS.md").write_text(
        "# service-b\n\n<!-- gardenia:begin -->\n- stale rule\n<!-- gardenia:end -->\n",
        encoding="utf-8",
    )
    subprocess.run([git_exe, "add", "AGENTS.md"], cwd=repo_b, env=env, check=True)
    subprocess.run(
        [git_exe, "commit", "-m", "Drift AGENTS.md"], cwd=repo_b, env=env, check=True, capture_output=True
    )

    upgrade_dry = _win_cli_json(["repos", "upgrade", "--no-upgrade-locks", "--dry-run"], cwd=tmp_path, env=env)
    assert upgrade_dry["dry_run"] is True
    assert Path(upgrade_dry["options"]["worktree_root"]) == temp_dir

    upgrade_live = _win_cli_json(["repos", "upgrade", "--no-upgrade-locks"], cwd=tmp_path, env=env)
    assert upgrade_live["ok"] is True
    by_name = {entry["name"]: entry for entry in upgrade_live["repos"]}
    assert by_name["service-a"]["status"] == "up_to_date"
    assert by_name["service-b"]["status"] == "changes_verified"
    assert by_name["service-b"]["changed_files"] == ["AGENTS.md"]
    assert "skip_gate:policy_sync" in by_name["service-b"]["upgrade_actions"]
    assert not [p for p in temp_dir.iterdir() if p.name.startswith("gardenia-upgrade-")]
    # Primary checkout repo_b was never mutated without --land.
    assert (repo_b / "AGENTS.md").read_text(encoding="utf-8") != original_b_agents


def test_windows_e2e_init_and_strict_check_with_symlink_denial_fallback(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    """When Windows denies symlinks (WinError 1314), gardenia init writes @AGENTS.md and check --strict passes."""

    env, _home, _bin_dir, _appdata, _localappdata, _temp_dir = _make_windows_workstation(tmp_path)
    repo = init_git_repo(tmp_path / "no-symlink-repo", env)
    (repo / "scripts").mkdir()
    (repo / "scripts" / "check.cmd").write_text("@echo off\r\nexit /b 0\r\n", encoding="utf-8")

    claude_md = repo / "CLAUDE.md"
    real_symlink_to = Path.symlink_to

    def deny_symlink(self: Path, target: str | os.PathLike[str], target_is_directory: bool = False) -> None:
        if self == claude_md:
            err = OSError(errno.EPERM, "A required privilege is not held by the client")
            err.winerror = 1314  # type: ignore[attr-defined]
            raise err
        real_symlink_to(self, target, target_is_directory=target_is_directory)

    monkeypatch.setattr(Path, "symlink_to", deny_symlink)
    monkeypatch.setattr(sys, "platform", "win32")
    monkeypatch.setattr("os.environ", dict(env))
    monkeypatch.chdir(repo)

    rc_init = cli_main(["init", "--json"])
    init_payload = json.loads(capsys.readouterr().out)
    assert rc_init == 0, init_payload
    assert init_payload["ok"] is True
    assert init_payload["repo"]["profile"]["gate"] == r"scripts\check.cmd"
    assert not claude_md.is_symlink()
    assert claude_md.read_bytes() == b"@AGENTS.md\n"

    rc_chk = cli_main(["check", "--strict", "--json"])
    chk_payload = json.loads(capsys.readouterr().out)
    assert rc_chk == 0, chk_payload
    assert chk_payload["ok"] is True
    assert chk_payload["repo"]["tracked"]["claude_md"]["status"] == "import_file"
    assert [f for f in chk_payload["findings"] if f["severity"] != "info"] == []


def test_render_managed_block_default_and_own_repository_zero_drift(tmp_path: Path) -> None:
    """Confirm DEFAULT_BLOCK is byte-identical and xu-hao/gardenia's tracked files have zero drift."""

    assert render_managed_block(RepoProfile()) + "\n" == DEFAULT_BLOCK

    env, _, _ = make_isolated_env(tmp_path)
    out_of_repo = render_repo(env=env, platform="win32")
    assert out_of_repo["managed_block"] + "\n" == DEFAULT_BLOCK
    assert out_of_repo["sibling_blocks"] == ["agrein", "agroute", "agcoord"]

    source_root = Path(__file__).resolve().parents[1]
    copy_root = init_git_repo(tmp_path / "gardenia-copy", env)
    _copy_working_tree(source_root, copy_root, env)
    git_exe = shutil.which("git", path=env["PATH"]) or "git"
    subprocess.run([git_exe, "add", "--all"], cwd=copy_root, env=env, check=True)
    subprocess.run(
        [git_exe, "commit", "-m", "Copy working tree"],
        cwd=copy_root,
        env=env,
        check=True,
        capture_output=True,
    )

    for target_platform in ("linux", "win32"):
        res = check_repo(copy_root, strict=True, env=env, platform=target_platform)
        assert res["ok"] is True, (target_platform, res["findings"])
        assert res["repo"]["tracked"]["config"]["source"] == "gardenia.toml"
        assert res["repo"]["tracked"]["config"]["values"]["tools"] == ["agrein", "agroute", "agcoord"]
        assert res["repo"]["tracked"]["agents_md"]["in_sync"] is True
        assert [f for f in res["findings"] if f["severity"] != "info"] == []


def test_portability_regressions_rmtree_force_outside_cwd_hook_scrub_and_mixed_case_env(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Verify #124 portability fixes: read-only packfile cleanup, outside_repo_cwd, hook scrub, mixed-case env."""

    # 1. rmtree_force removes directories containing read-only files (0o444, like Windows .git/objects/pack/*).
    pack_dir = tmp_path / "readonly-git" / ".git" / "objects" / "pack"
    pack_dir.mkdir(parents=True)
    pack_file = pack_dir / "pack-deadbeef.pack"
    idx_file = pack_dir / "pack-deadbeef.idx"
    pack_file.write_bytes(b"PACK\x00\x00\x00\x02")
    idx_file.write_bytes(b"\xfftOc\x00\x00\x00\x02")
    pack_file.chmod(stat.S_IREAD)
    idx_file.chmod(stat.S_IREAD)

    rmtree_force(tmp_path / "readonly-git")
    assert not (tmp_path / "readonly-git").exists()
    # Second call on already-removed tree is a no-op.
    rmtree_force(tmp_path / "readonly-git")

    # 2. outside_repo_cwd returns "/" for simulated POSIX platforms even on Windows hosts.
    assert outside_repo_cwd(platform="linux") == "/"
    assert outside_repo_cwd(platform="darwin") == "/"
    win_root = outside_repo_cwd(platform="win32")
    assert win_root.endswith("\\")

    # 3. releases._git scrubs GIT_* hook variables case-insensitively and uses outside_repo_cwd().
    seen_calls: list[tuple[str | None, dict[str, str]]] = []

    def fake_run_cmd(argv: list[str], *, cwd: Any = None, env: Any = None, **_kw: Any) -> CommandResult:
        seen_calls.append((str(cwd) if cwd is not None else None, dict(env or {})))
        return CommandResult(ok=True, returncode=0, stdout="", stderr="")

    monkeypatch.setattr(releases_mod, "run_cmd", fake_run_cmd)
    releases_mod._git(
        ["ls-remote", "--tags", "https://example.com/demo.git"],
        env={
            "PATH": "/bin",
            "git_dir": "/leaked/.git",
            "Git_Index_File": "/leaked/.git/index",
            "GIT_WORK_TREE": "/leaked",
            "git_common_dir": "/leaked/.git",
            "Git_Object_Directory": "/leaked/.git/objects",
        },
        timeout=5.0,
    )
    assert len(seen_calls) == 1
    recorded_cwd, recorded_env = seen_calls[0]
    assert recorded_cwd == outside_repo_cwd()
    assert {k.upper() for k in recorded_env} == {"PATH", "GIT_TERMINAL_PROMPT"}

    # 4. Mixed-case GARDENIA_REPOS_CONFIG / GARDENIA_WORKTREE_ROOT / GARDENIA_LOG_DIR work on Windows.
    mixed_env = {
        "UserProfile": str(tmp_path / "winuser"),
        "Gardenia_Repos_Config": r"~\custom\repos.toml",
        "Gardenia_Worktree_Root": r"~\custom\wt",
        "Gardenia_Log_Dir": r"~\custom\logs",
    }
    assert effective_repos_config_path(mixed_env, platform="win32") == (
        tmp_path / "winuser" / "custom" / "repos.toml"
    )
    assert effective_worktree_root(env=mixed_env, platform="win32") == tmp_path / "winuser" / "custom" / "wt"
    assert effective_log_dir(env=mixed_env, platform="win32") == tmp_path / "winuser" / "custom" / "logs"

    # 5. host_snippets forwards platform="win32" to Claude's CLAUDE_CONFIG_DIR drive-letter & case-insensitive path resolution.
    win_claude_dir = tmp_path / "claude-win-cfg"
    win_claude_dir.mkdir(parents=True, exist_ok=True)
    snippet_spec = PluginSpec(name="portula", source="xu-hao/portula", clients=("claude",), host_snippet=True)
    snippets_env = {"USERPROFILE": str(tmp_path / "winuser"), "Claude_Config_Dir": str(win_claude_dir)}
    targets = inspect_host_snippets(
        [snippet_spec],
        clients={"claude": "claude"},
        env=snippets_env,
        home=tmp_path / "winuser",
        listings={("claude", "claude"): ([{"id": "portula@gardenia"}], None, "claude plugin list --json")},
        resolve=lambda _spec: ("Use portula.", None),
        platform="win32",
    )
    assert len(targets) == 1
    assert targets[0].path == win_claude_dir / "CLAUDE.md"
    assert targets[0].status == "missing"

    drive_targets = inspect_host_snippets(
        [snippet_spec],
        clients={"claude": "claude"},
        env={"USERPROFILE": r"C:\Users\alice", "Claude_Config_Dir": r"C:\Users\alice\claude-cfg"},
        home=Path(r"C:\Users\alice"),
        listings={("claude", "claude"): ([], None, "claude plugin list --json")},
        resolve=lambda _spec: ("Use portula.", None),
        platform="win32",
    )
    assert len(drive_targets) == 1
    assert drive_targets[0].path == Path(r"C:\Users\alice\claude-cfg") / "CLAUDE.md"
    assert drive_targets[0].status == "not-installed"

    # 6. which_executable resolves against explicit env["PATH"] and env["PATHEXT"] without ambient leakage
    #    (including when "PATH" is completely omitted from env on both POSIX and Windows).
    hermetic_bin = tmp_path / "hermetic-bin"
    hermetic_bin.mkdir()
    make_python_shim(hermetic_bin, "agr", 'print("agr 0.18.1")\n')
    assert which_executable("git", {}, platform="linux") is None
    assert which_executable("git", {}, platform="win32") is None
    empty_env = {"PATH": "", "PATHEXT": ".COM;.EXE;.BAT;.CMD"}
    assert which_executable("agr", empty_env, platform="linux") is None
    assert which_executable("agr", empty_env, platform="win32") is None
    populated_env = {"PATH": str(hermetic_bin), "PATHEXT": ".COM;.EXE;.BAT;.CMD"}
    resolved_agr = which_executable("agr", populated_env, platform="win32")
    assert resolved_agr is not None
    assert Path(resolved_agr).name.lower() == ("agr.cmd" if os.name == "nt" else "agr")

    # 7. run_cmd enforces UTF-8 decoding on the calling thread (even on Windows binary Popen pipes)
    #    and POSIX local sources stay POSIX.
    with pytest.raises(UnicodeDecodeError):
        _decode_subprocess_stream(b"ok\r\n\xff\n", errors="strict")
    assert _decode_subprocess_stream(b"ok\r\n\xff\n", errors="replace") == "ok\n\ufffd\n"
    make_python_shim(hermetic_bin, "bad-utf8", 'import sys\nsys.stdout.buffer.write(b"ok\\n\\xff\\n")\n')
    with pytest.raises(UnicodeDecodeError):
        run_cmd(["bad-utf8"], env=populated_env)
    assert _resolve_local_source("/srv/checkouts/p", config_dir=tmp_path, env=populated_env, platform="linux") == (
        "/srv/checkouts/p"
    )


def test_rmtree_force_preserves_external_symlink_and_junction_targets_and_cleans_mode000(
    tmp_path: Path,
) -> None:
    """Verify rmtree_force never chmods or traverses symlinks/junctions and handles mode-000 dirs."""

    ext_dir = tmp_path / "external-target-dir"
    ext_dir.mkdir()
    keep_file = ext_dir / "keep.txt"
    keep_file.write_text("untouched\n", encoding="utf-8")
    ro_ext_file = ext_dir / "readonly.txt"
    ro_ext_file.write_text("stay-readonly\n", encoding="utf-8")
    ro_ext_file.chmod(stat.S_IREAD)

    ext_bin = tmp_path / "external-script.sh"
    ext_bin.write_text("#!/bin/sh\necho hi\n", encoding="utf-8")
    if os.name != "nt":
        ext_dir.chmod(0o751)
        ext_bin.chmod(0o755)

    # 1. Root symlink and nested symlinks (including inside a read-only parent directory).
    can_symlink = True
    root_link = tmp_path / "root-dir-symlink"
    try:
        root_link.symlink_to(ext_dir, target_is_directory=True)
    except OSError as exc:
        if getattr(exc, "winerror", None) == 1314:
            can_symlink = False
        else:
            raise

    if can_symlink:
        rmtree_force(root_link)
        assert not root_link.exists() and not root_link.is_symlink()
        assert ext_dir.is_dir()
        assert keep_file.read_text(encoding="utf-8") == "untouched\n"
        if os.name != "nt":
            assert stat.S_IMODE(ext_dir.stat().st_mode) == 0o751

        nested_tree = tmp_path / "nested-links-tree"
        locked_parent = nested_tree / "locked-parent"
        locked_parent.mkdir(parents=True)
        (locked_parent / "dir-link").symlink_to(ext_dir, target_is_directory=True)
        (locked_parent / "file-link").symlink_to(ext_bin)
        if os.name != "nt":
            locked_parent.chmod(0o500)
        try:
            rmtree_force(nested_tree)
        finally:
            if locked_parent.exists() and os.name != "nt":
                locked_parent.chmod(0o700)
        assert not nested_tree.exists()
        assert ext_dir.is_dir()
        assert keep_file.read_text(encoding="utf-8") == "untouched\n"
        assert ext_bin.is_file()
        if os.name != "nt":
            assert stat.S_IMODE(ext_dir.stat().st_mode) == 0o751
            assert stat.S_IMODE(ext_bin.stat().st_mode) == 0o755

    # 2. Windows directory junctions (root junction and nested junction, critical on Python 3.11 & 3.12).
    if sys.platform == "win32":
        root_junc = tmp_path / "root-junction"
        subprocess.run(
            ["cmd.exe", "/d", "/c", "mklink", "/J", str(root_junc), str(ext_dir)],
            check=True,
            capture_output=True,
        )
        rmtree_force(root_junc)
        assert not root_junc.exists()
        assert ext_dir.is_dir()
        assert keep_file.read_text(encoding="utf-8") == "untouched\n"
        assert ro_ext_file.read_text(encoding="utf-8") == "stay-readonly\n"
        assert not (ro_ext_file.stat().st_mode & stat.S_IWRITE)

        junc_tree = tmp_path / "tree-with-junction"
        (junc_tree / "sub").mkdir(parents=True)
        nested_junc = junc_tree / "sub" / "nested-junction"
        subprocess.run(
            ["cmd.exe", "/d", "/c", "mklink", "/J", str(nested_junc), str(ext_dir)],
            check=True,
            capture_output=True,
        )
        rmtree_force(junc_tree)
        assert not junc_tree.exists()
        assert ext_dir.is_dir()
        assert keep_file.read_text(encoding="utf-8") == "untouched\n"
        assert ro_ext_file.read_text(encoding="utf-8") == "stay-readonly\n"
        assert not (ro_ext_file.stat().st_mode & stat.S_IWRITE)

    # 3. Simulated Windows reparse point (e.g. Python 3.11 junction where S_ISLNK is False) is never chmodded,
    #    and a synthetic stat_result whose st_file_attributes is None does not raise TypeError.
    fake_st = os.stat_result((stat.S_IFDIR | 0o555, 0, 0, 1, 0, 0, 0, 0, 0, 0))
    assert models_mod._is_st_link_or_reparse(fake_st, "plain-dir") is False

    class FakeNoneAttrsStat:
        st_mode = stat.S_IFDIR | 0o555
        st_file_attributes = None

    assert models_mod._is_st_link_or_reparse(FakeNoneAttrsStat(), "plain-dir") is False  # type: ignore[arg-type]

    class FakeReparseStat:
        st_mode = stat.S_IFDIR | 0o555
        st_file_attributes = 0x400  # FILE_ATTRIBUTE_REPARSE_POINT

    assert models_mod._is_st_link_or_reparse(FakeReparseStat(), "win-junction") is True  # type: ignore[arg-type]


def test_rmtree_force_cleans_unreadable_mode_000_directory_without_type_error(tmp_path: Path) -> None:
    """Verify non-root POSIX owned mode-000 directory cleanup never raises TypeError on os.open."""

    if os.name != "nt" and hasattr(os, "geteuid") and os.geteuid() != 0:
        unreadable_tree = tmp_path / "unreadable-tree"
        secret_dir = unreadable_tree / "mode000-dir"
        secret_dir.mkdir(parents=True)
        (secret_dir / "payload.txt").write_text("secret\n", encoding="utf-8")
        secret_dir.chmod(0o000)
        try:
            rmtree_force(unreadable_tree)
        finally:
            if secret_dir.exists():
                secret_dir.chmod(0o700)
        assert not unreadable_tree.exists()


def test_rmtree_force_cleans_mode_0400_and_0600_unsearchable_directories(tmp_path: Path) -> None:
    """Verify non-root POSIX owned mode-0400 and mode-0600 directories (readable without +x) are removed."""

    if os.name != "nt" and hasattr(os, "geteuid") and os.geteuid() != 0:
        unsearchable_tree = tmp_path / "unsearchable-tree"
        dir_400 = unsearchable_tree / "mode0400-dir"
        dir_600 = unsearchable_tree / "mode0600-dir"
        dir_400.mkdir(parents=True)
        dir_600.mkdir(parents=True)
        (dir_400 / "a.txt").write_text("a\n", encoding="utf-8")
        (dir_600 / "b.txt").write_text("b\n", encoding="utf-8")
        dir_400.chmod(0o400)
        dir_600.chmod(0o600)
        try:
            rmtree_force(unsearchable_tree)
        finally:
            for d in (dir_400, dir_600):
                if d.exists():
                    d.chmod(0o700)
        assert not unsearchable_tree.exists()

    # Also verify zero file-descriptor leaks across deep multi-directory removals.
    deep_root = tmp_path / "fd-leak-check"
    for idx in range(50):
        sub = deep_root / f"d-{idx}" / "inner"
        sub.mkdir(parents=True)
        (sub / "f.txt").write_text("x\n", encoding="utf-8")
    proc_fd = Path("/proc/self/fd")
    fds_before = len(list(proc_fd.iterdir())) if proc_fd.is_dir() else None
    rmtree_force(deep_root)
    assert not deep_root.exists()
    if fds_before is not None:
        assert len(list(proc_fd.iterdir())) == fds_before


def test_rmtree_force_trailing_separator_root_links_preserve_external_target(tmp_path: Path) -> None:
    """Verify trailing '/' or '/.' on a root symlink or Windows junction never traverses into the target."""

    ext_dir = tmp_path / "ext-trailing-target"
    ext_dir.mkdir()
    keep_file = ext_dir / "keep.txt"
    keep_file.write_text("untouched\n", encoding="utf-8")
    ro_file = ext_dir / "readonly.txt"
    ro_file.write_text("stay-readonly\n", encoding="utf-8")
    ro_file.chmod(stat.S_IREAD)
    if os.name != "nt":
        ext_dir.chmod(0o751)

    can_symlink = True
    probe = tmp_path / "probe-symlink"
    try:
        probe.symlink_to(ext_dir, target_is_directory=True)
        probe.unlink()
    except OSError as exc:
        if getattr(exc, "winerror", None) == 1314:
            can_symlink = False
        else:
            raise

    if can_symlink:
        sep = "\\" if os.name == "nt" else "/"
        for idx, suffix in enumerate((sep, f"{sep}.", "/", "/.")):
            link = tmp_path / f"root-trailing-link-{idx}"
            link.symlink_to(ext_dir, target_is_directory=True)
            rmtree_force(f"{link}{suffix}")
            assert ext_dir.is_dir()
            assert keep_file.read_text(encoding="utf-8") == "untouched\n"
            assert ro_file.read_text(encoding="utf-8") == "stay-readonly\n"
            if os.name != "nt":
                assert stat.S_IMODE(ext_dir.stat().st_mode) == 0o751
            assert not link.exists() and not link.is_symlink()

    if sys.platform == "win32":
        for idx, suffix in enumerate(("\\", "\\.", "/", "/.")):
            junc = tmp_path / f"root-trailing-junc-{idx}"
            subprocess.run(
                ["cmd.exe", "/d", "/c", "mklink", "/J", str(junc), str(ext_dir)],
                check=True,
                capture_output=True,
            )
            rmtree_force(f"{junc}{suffix}")
            assert not junc.exists()
            assert ext_dir.is_dir()
            assert keep_file.read_text(encoding="utf-8") == "untouched\n"
            assert ro_file.read_text(encoding="utf-8") == "stay-readonly\n"
            assert not (ro_file.stat().st_mode & stat.S_IWRITE)


def test_rmtree_force_concurrent_link_replacement_preserves_external_target(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Verify replacing an inspected directory/file with a symlink or junction before descent/chmod is safe."""

    ext_dir = tmp_path / "ext-race-target"
    ext_dir.mkdir()
    keep_file = ext_dir / "keep.txt"
    keep_file.write_text("untouched\n", encoding="utf-8")
    ro_ext = ext_dir / "readonly.txt"
    ro_ext.write_text("stay-readonly\n", encoding="utf-8")
    ro_ext.chmod(stat.S_IREAD)
    if os.name != "nt":
        ext_dir.chmod(0o751)

    tree = tmp_path / "race-tree"
    victim = tree / "victim-subdir"
    victim.mkdir(parents=True)
    (victim / "inside.txt").write_text("ephemeral\n", encoding="utf-8")

    def _swap_victim_to_link() -> None:
        if not victim.exists() or victim.is_symlink():
            return
        for child in victim.iterdir():
            child.unlink()
        victim.rmdir()
        if sys.platform == "win32":
            subprocess.run(
                ["cmd.exe", "/d", "/c", "mklink", "/J", str(victim), str(ext_dir)],
                check=True,
                capture_output=True,
            )
        else:
            victim.symlink_to(ext_dir, target_is_directory=True)

    # Intercept both os.scandir entry wrapper and os.stat so whichever inspection seam rmtree_force uses,
    # victim-subdir is replaced by a symlink/junction right after being classified as a real directory
    # and right before descent opens it.
    real_scandir = os.scandir
    real_stat = os.stat
    swapped = False

    class _SwappingEntry:
        def __init__(self, inner: os.DirEntry[str]) -> None:
            self._inner = inner

        @property
        def name(self) -> str:
            return self._inner.name

        @property
        def path(self) -> str:
            return self._inner.path

        def stat(self, *, follow_symlinks: bool = True) -> os.stat_result:
            nonlocal swapped
            res = self._inner.stat(follow_symlinks=follow_symlinks)
            if not swapped and self._inner.name == "victim-subdir":
                swapped = True
                _swap_victim_to_link()
            return res

    class _SwappingScandir:
        def __init__(self, it: Any) -> None:
            self._it = it
            self._entries: list[_SwappingEntry] = []

        def __enter__(self) -> _SwappingScandir:
            with self._it as entries:
                self._entries = [_SwappingEntry(e) for e in entries]
            return self

        def __iter__(self) -> Any:
            return iter(self._entries)

        def __exit__(self, *exc: Any) -> None:
            return None

    def wrapped_scandir(target: Any = ".") -> Any:
        return _SwappingScandir(real_scandir(target))

    def wrapped_stat(target: Any, *args: Any, **kwargs: Any) -> os.stat_result:
        nonlocal swapped
        res = real_stat(target, *args, **kwargs)
        if not swapped and os.fspath(target).endswith("victim-subdir"):
            swapped = True
            _swap_victim_to_link()
        return res

    with monkeypatch.context() as mp:
        mp.setattr(models_mod.os, "scandir", wrapped_scandir)
        mp.setattr(models_mod.os, "stat", wrapped_stat)
        rmtree_force(tree)

    assert swapped is True
    assert ext_dir.is_dir()
    assert keep_file.read_text(encoding="utf-8") == "untouched\n"
    assert ro_ext.read_text(encoding="utf-8") == "stay-readonly\n"
    if os.name != "nt":
        assert stat.S_IMODE(ext_dir.stat().st_mode) == 0o751
    else:
        assert not (ro_ext.stat().st_mode & stat.S_IWRITE)
    assert not tree.exists()

    # Windows-specific attribute-clear race: replace a read-only file with a symlink/junction right before
    # attribute repair runs, verifying the external read-only file's attributes remain untouched.
    if sys.platform == "win32":
        ro_tree = tmp_path / "win-ro-race"
        ro_tree.mkdir()
        ro_victim = ro_tree / "ro-victim"
        ro_victim.write_text("ro\n", encoding="utf-8")
        ro_victim.chmod(stat.S_IREAD)
        real_unlink = os.unlink
        ro_swapped = False

        def wrapped_unlink(p: Any, *args: Any, **kwargs: Any) -> None:
            nonlocal ro_swapped
            try:
                real_unlink(p, *args, **kwargs)
            except PermissionError:
                if not ro_swapped and str(p).endswith("ro-victim"):
                    ro_swapped = True
                    os.chmod(p, stat.S_IWRITE | stat.S_IREAD)
                    real_unlink(p)
                    subprocess.run(
                        ["cmd.exe", "/d", "/c", "mklink", "/J", str(p), str(ext_dir)],
                        check=True,
                        capture_output=True,
                    )
                raise

        with monkeypatch.context() as mp:
            mp.setattr(models_mod.os, "unlink", wrapped_unlink)
            rmtree_force(ro_tree)
        assert ro_swapped is True
        assert not ro_tree.exists()
        assert keep_file.read_text(encoding="utf-8") == "untouched\n"
        assert ro_ext.read_text(encoding="utf-8") == "stay-readonly\n"
        assert not (ro_ext.stat().st_mode & stat.S_IWRITE)

        # File-symlink swap right before attribute repair: ro_ext must remain read-only.
        file_link_tree = tmp_path / "win-ro-file-link-race"
        file_link_tree.mkdir()
        ro_file_victim = file_link_tree / "ro-file-victim"
        ro_file_victim.write_text("ro\n", encoding="utf-8")
        ro_file_victim.chmod(stat.S_IREAD)
        file_link_swapped = False

        def wrapped_unlink_file_link(p: Any, *args: Any, **kwargs: Any) -> None:
            nonlocal file_link_swapped
            try:
                real_unlink(p, *args, **kwargs)
            except PermissionError:
                if not file_link_swapped and str(p).endswith("ro-file-victim"):
                    file_link_swapped = True
                    os.chmod(p, stat.S_IWRITE | stat.S_IREAD)
                    real_unlink(p)
                    Path(p).symlink_to(ro_ext)
                raise

        with monkeypatch.context() as mp:
            mp.setattr(models_mod.os, "unlink", wrapped_unlink_file_link)
            rmtree_force(file_link_tree)
        assert file_link_swapped is True
        assert not file_link_tree.exists()
        assert ro_ext.read_text(encoding="utf-8") == "stay-readonly\n"
        assert not (ro_ext.stat().st_mode & stat.S_IWRITE)


def test_rmtree_force_post_open_directory_replacement_preserves_replacement(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Verify object-bound directory deletion preserves any directory swapped in after open/scan."""

    if os.name != "nt":
        # 1. Child directory replaced after being opened and emptied, before parent rmdir runs.
        tree = tmp_path / "post-open-child-tree"
        victim = tree / "victim-child"
        victim.mkdir(parents=True)
        (victim / "inside.txt").write_text("ephemeral\n", encoding="utf-8")
        moved_child = tmp_path / "moved-aside-child"
        real_unlink = os.unlink
        child_swapped = False

        def swap_child_after_unlink(target: Any, *args: Any, **kwargs: Any) -> None:
            nonlocal child_swapped
            real_unlink(target, *args, **kwargs)
            if not child_swapped and os.fspath(target) == "inside.txt":
                child_swapped = True
                os.rename(victim, moved_child)
                victim.mkdir()
                (victim / "keep-after-swap.txt").write_text("keep\n", encoding="utf-8")
                (victim / "keep-after-swap.txt").unlink()  # leave replacement empty so naive rmdir would succeed!

        with monkeypatch.context() as mp:
            mp.setattr(models_mod.os, "unlink", swap_child_after_unlink)
            rmtree_force(tree)

        assert child_swapped is True
        assert victim.is_dir(), "Replacement empty child directory was unlinked despite inode mismatch"
        assert moved_child.is_dir()

        # 2. Root directory replaced after being opened and emptied, before parent rmdir runs.
        root_tree = tmp_path / "post-open-root-tree"
        root_tree.mkdir()
        (root_tree / "inside-root.txt").write_text("ephemeral\n", encoding="utf-8")
        moved_root = tmp_path / "moved-aside-root"
        root_swapped = False

        def swap_root_after_unlink(target: Any, *args: Any, **kwargs: Any) -> None:
            nonlocal root_swapped
            real_unlink(target, *args, **kwargs)
            if not root_swapped and os.fspath(target) == "inside-root.txt":
                root_swapped = True
                os.rename(root_tree, moved_root)
                root_tree.mkdir()  # brand-new empty directory at root_tree path

        with monkeypatch.context() as mp:
            mp.setattr(models_mod.os, "unlink", swap_root_after_unlink)
            rmtree_force(root_tree)

        assert root_swapped is True
        assert root_tree.is_dir(), "Replacement empty root directory was unlinked despite inode mismatch"
        assert moved_root.is_dir()
    else:
        # On Windows, active directory handles omit FILE_SHARE_DELETE (preventing concurrent rename/swap)
        # and mark deletion directly via SetFileInformationByHandle prior to CloseHandle (zero os.rmdir window).
        win_tree = tmp_path / "post-open-win-tree"
        win_victim = win_tree / "win-victim"
        win_victim.mkdir(parents=True)
        (win_victim / "inside.txt").write_text("ephemeral\n", encoding="utf-8")
        ro_subdir = win_tree / "ro-subdir"
        ro_subdir.mkdir()
        ro_file = ro_subdir / "ro.txt"
        ro_file.write_text("ro\n", encoding="utf-8")
        ro_file.chmod(stat.S_IREAD)
        ro_subdir.chmod(stat.S_IREAD)
        ext_dir = tmp_path / "win-ext-keep"
        ext_dir.mkdir()
        (ext_dir / "keep.txt").write_text("untouched\n", encoding="utf-8")
        junc = win_tree / "junc"
        subprocess.run(
            ["cmd.exe", "/d", "/c", "mklink", "/J", str(junc), str(ext_dir)],
            check=True,
            capture_output=True,
        )

        moved_win = tmp_path / "moved-aside-win"
        real_unlink = os.unlink
        real_rmdir = os.rmdir
        rename_blocked = False
        rmdir_calls: list[str] = []

        def check_pinned_on_unlink(target: Any, *args: Any, **kwargs: Any) -> None:
            nonlocal rename_blocked
            real_unlink(target, *args, **kwargs)
            if not rename_blocked and str(target).endswith("inside.txt"):
                try:
                    os.rename(win_victim, moved_win)
                except PermissionError:
                    rename_blocked = True

        def spy_rmdir(target: Any, *args: Any, **kwargs: Any) -> None:
            rmdir_calls.append(os.fspath(target))
            real_rmdir(target, *args, **kwargs)

        with monkeypatch.context() as mp:
            mp.setattr(models_mod.os, "unlink", check_pinned_on_unlink)
            mp.setattr(models_mod.os, "rmdir", spy_rmdir)
            rmtree_force(win_tree)

        assert rename_blocked is True
        assert rmdir_calls == []
        assert not win_tree.exists()
        assert not moved_win.exists()
        assert (ext_dir / "keep.txt").read_text(encoding="utf-8") == "untouched\n"

    # Portable Win32 struct ABI and handle-lifecycle order check on all platforms:
    # SetFileInformationByHandle (FileBasicInfo=0 -> FileDispositionInfoEx=21 -> FileDispositionInfo=4)
    # runs strictly BEFORE CloseHandle, never touches FileBasicInfo on reparse points, and never calls os.rmdir.
    assert ctypes.sizeof(models_mod._FileDispositionInfo) == 1
    assert ctypes.sizeof(models_mod._FileDispositionInfoEx) == 4
    assert ctypes.sizeof(models_mod._FileBasicInfo) == 40

    win_events: list[tuple[str, int, int]] = []

    class FakeWinK32:
        def SetFileInformationByHandle(self, handle: int, cls_id: int, buf: Any, size: int) -> int:
            win_events.append(("set_info", handle, cls_id))
            if cls_id == 21:
                return 0  # exercise fallback from FileDispositionInfoEx (21) to FileDispositionInfo (4)
            return 1

        def CloseHandle(self, handle: int) -> int:
            win_events.append(("close", handle, 0))
            return 1

    class _EmptyScandir:
        def __enter__(self) -> _EmptyScandir:
            return self

        def __exit__(self, *exc: Any) -> None:
            return None

        def __iter__(self) -> Any:
            return iter(())

    fake_k32 = FakeWinK32()
    # Read-only directory (0x11 = DIRECTORY | READONLY): clears READONLY (0), tries Ex (21), sets Disposition (4), then closes.
    with monkeypatch.context() as mp:
        mp.setattr(
            models_mod,
            "_open_windows_delete_nofollow_handle",
            lambda target, *, share: (fake_k32, 777, 0x00000010 | 0x00000001),
        )
        mp.setattr(models_mod.os, "scandir", lambda p: _EmptyScandir())
        mp.setattr(
            models_mod.os,
            "rmdir",
            lambda *a, **kw: (_ for _ in ()).throw(AssertionError("os.rmdir must not be called")),
        )
        models_mod._rmtree_walk_windows("C:\\synthetic\\ro-dir")

    assert win_events == [
        ("set_info", 777, 0),
        ("set_info", 777, 21),
        ("set_info", 777, 4),
        ("close", 777, 0),
    ]

    # Reparse point with READONLY bit (0x411): must NOT call FileBasicInfo (0), only disposition before close.
    win_events.clear()
    with monkeypatch.context() as mp:
        mp.setattr(
            models_mod,
            "_open_windows_delete_nofollow_handle",
            lambda target, *, share: (fake_k32, 888, 0x00000400 | 0x00000010 | 0x00000001),
        )
        models_mod._rmtree_walk_windows("C:\\synthetic\\reparse-dir")

    assert win_events == [
        ("set_info", 888, 21),
        ("set_info", 888, 4),
        ("close", 888, 0),
    ]


def test_rmtree_force_mode_000_without_procfs_handles_fallback_or_fails_closed_safely(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Verify unavailable /proc/self/fd tries safe AT_SYMLINK_NOFOLLOW chmod or fails closed without following links."""

    if os.name != "nt" and hasattr(os, "geteuid") and os.geteuid() != 0:
        # Probe whether the current OS kernel/libc supports non-following dir_fd chmod on directories.
        probe_parent = tmp_path / "probe-parent"
        probe_parent.mkdir()
        probe_dir = probe_parent / "probe-d"
        probe_dir.mkdir()
        probe_dir.chmod(0o000)
        parent_fd = os.open(probe_parent, os.O_RDONLY | getattr(os, "O_DIRECTORY", 0))
        kernel_nofollow_dir_chmod = False
        try:
            os.chmod("probe-d", 0o700, dir_fd=parent_fd, follow_symlinks=False)
            kernel_nofollow_dir_chmod = True
        except (NotImplementedError, ValueError, OSError):
            probe_dir.chmod(0o700)
        finally:
            os.close(parent_fd)

        real_chmod = os.chmod
        unsafe_following_calls: list[Any] = []

        # Case A: /proc/self/fd is unmounted/inaccessible on an O_PATH host, while OS dir_fd nofollow chmod is untouched.
        tree_a = tmp_path / "noproc-tree-a"
        sub_a = tree_a / "mode000-a"
        sub_a.mkdir(parents=True)
        (sub_a / "payload.txt").write_text("a\n", encoding="utf-8")
        sub_a.chmod(0o000)

        def chmod_no_procfs(target: Any, mode: int, *, dir_fd: int | None = None, follow_symlinks: bool = True) -> None:
            path_str = os.fspath(target) if not isinstance(target, int) else str(target)
            if path_str.startswith("/proc/self/fd/"):
                raise FileNotFoundError(errno.ENOENT, "procfs unavailable", path_str)
            if follow_symlinks and not isinstance(target, int):
                unsafe_following_calls.append(path_str)
            if dir_fd is not None:
                real_chmod(target, mode, dir_fd=dir_fd, follow_symlinks=follow_symlinks)
            else:
                real_chmod(target, mode, follow_symlinks=follow_symlinks)

        try:
            with monkeypatch.context() as mp:
                mp.setattr(models_mod.os, "chmod", chmod_no_procfs)
                rmtree_force(tree_a)
            assert unsafe_following_calls == []
            if kernel_nofollow_dir_chmod:
                assert not tree_a.exists()
        finally:
            if sub_a.exists():
                real_chmod(sub_a, 0o700)

        # Case B: Both /proc/self/fd AND AT_SYMLINK_NOFOLLOW fchmodat are unavailable (older Linux container without /proc),
        # including an external symlink target to prove fail-closed never falls back to symlink-following chmod.
        ext_target = tmp_path / "ext-noproc-target"
        ext_target.mkdir()
        ext_target.chmod(0o751)
        (ext_target / "keep.txt").write_text("safe\n", encoding="utf-8")

        tree_b = tmp_path / "noproc-tree-b"
        sub_b = tree_b / "mode000-b"
        sub_b.mkdir(parents=True)
        (sub_b / "payload.txt").write_text("b\n", encoding="utf-8")
        (tree_b / "sibling.txt").write_text("sibling\n", encoding="utf-8")
        (tree_b / "ext-link").symlink_to(ext_target, target_is_directory=True)
        sub_b.chmod(0o000)

        def chmod_neither_supported(
            target: Any, mode: int, *, dir_fd: int | None = None, follow_symlinks: bool = True
        ) -> None:
            path_str = os.fspath(target) if not isinstance(target, int) else str(target)
            if path_str.startswith("/proc/self/fd/"):
                raise FileNotFoundError(errno.ENOENT, "procfs unavailable", path_str)
            if not follow_symlinks:
                raise NotImplementedError("AT_SYMLINK_NOFOLLOW unavailable without procfs")
            if not isinstance(target, int):
                unsafe_following_calls.append(path_str)
                raise AssertionError(f"Unsafe symlink-following chmod called on {path_str}")
            real_chmod(target, mode)

        try:
            with monkeypatch.context() as mp:
                mp.setattr(models_mod.os, "chmod", chmod_neither_supported)
                rmtree_force(tree_b)
            assert unsafe_following_calls == []
            assert not (tree_b / "sibling.txt").exists()
            assert not (tree_b / "ext-link").is_symlink()
            assert sub_b.is_dir()
            assert stat.S_IMODE(ext_target.stat().st_mode) == 0o751
            assert (ext_target / "keep.txt").read_text(encoding="utf-8") == "safe\n"
        finally:
            if sub_b.exists():
                real_chmod(sub_b, 0o700)

    # Portable seam verification on all OSes (including Windows): _open_dir_nofollow_posix closes O_PATH fd
    # and fails closed without ever calling a following chmod when /proc/self/fd and nofollow chmod fail.
    closed_fds: list[int] = []
    following_chmod_attempts: list[Any] = []

    class FakeDirStat:
        st_mode = stat.S_IFDIR | 0o000
        st_dev = 1
        st_ino = 42

    def fake_open(name: Any, flags: int, *, dir_fd: int | None = None) -> int:
        opath_bit = getattr(models_mod.os, "O_PATH", 0x200000)
        if flags & opath_bit:
            return 99
        raise PermissionError(errno.EACCES, "Permission denied")

    def fake_chmod(target: Any, mode: int, *, dir_fd: int | None = None, follow_symlinks: bool = True) -> None:
        if str(target).startswith("/proc/self/fd/"):
            raise FileNotFoundError(errno.ENOENT, "no procfs")
        if not follow_symlinks:
            raise NotImplementedError("nofollow unsupported")
        following_chmod_attempts.append(target)

    with monkeypatch.context() as mp:
        mp.setattr(models_mod.os, "O_PATH", getattr(os, "O_PATH", 0x200000), raising=False)
        mp.setattr(models_mod.os, "open", fake_open)
        mp.setattr(models_mod.os, "fstat", lambda fd: FakeDirStat())
        mp.setattr(models_mod.os, "stat", lambda *a, **kw: FakeDirStat())
        mp.setattr(models_mod.os, "chmod", fake_chmod)
        mp.setattr(models_mod.os, "close", lambda fd: closed_fds.append(fd))
        assert models_mod._open_dir_nofollow_posix("locked", dir_fd=10) is None

    assert closed_fds == [99]
    assert following_chmod_attempts == []


def _terminate_pid_best_effort(pid: int) -> None:
    if pid <= 0:
        return
    try:
        os.kill(pid, signal.SIGTERM)
    except OSError:
        pass


def _is_pid_running(pid: int) -> bool:
    if pid <= 0:
        return False
    if sys.platform == "win32":
        import ctypes

        kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)
        kernel32.OpenProcess.argtypes = [ctypes.c_uint32, ctypes.c_int, ctypes.c_uint32]
        kernel32.OpenProcess.restype = ctypes.c_void_p
        kernel32.WaitForSingleObject.argtypes = [ctypes.c_void_p, ctypes.c_uint32]
        kernel32.WaitForSingleObject.restype = ctypes.c_uint32
        kernel32.CloseHandle.argtypes = [ctypes.c_void_p]
        kernel32.CloseHandle.restype = ctypes.c_int
        handle = kernel32.OpenProcess(0x00100000, 0, pid)  # SYNCHRONIZE
        if not handle:
            return False
        try:
            return int(kernel32.WaitForSingleObject(handle, 0)) == 0x00000102  # WAIT_TIMEOUT
        finally:
            kernel32.CloseHandle(handle)
    try:
        os.kill(pid, 0)
    except ProcessLookupError:
        return False
    except PermissionError:
        return True
    return True


def test_windows_popen_stream_cleanup_skips_close_when_reader_thread_alive() -> None:
    """Verify pipe cleanup never blocks in BufferedReader.close() while a reader thread holds its mutex."""

    assert ctypes.sizeof(models_mod._IoCounters) == 48
    assert ctypes.sizeof(models_mod._ThreadEntry32) == 28
    assert ctypes.sizeof(models_mod._ByHandleFileInformation) == 52
    assert ctypes.sizeof(models_mod._FileBasicInfo) == 40
    assert models_mod._normalize_rmtree_target("/tmp/demo/link/") == "/tmp/demo/link"
    assert models_mod._normalize_rmtree_target("/tmp/demo/link/.") == "/tmp/demo/link"
    assert models_mod._normalize_rmtree_target("/") == "/"
    if ctypes.sizeof(ctypes.c_void_p) == 8:
        assert ctypes.sizeof(models_mod._JobObjectBasicLimitInformation) == 64
        assert ctypes.sizeof(models_mod._JobObjectExtendedLimitInformation) == 144

    r_fd, w_fd = os.pipe()
    reader_stream = io.open(r_fd, "rb")
    started = threading.Event()

    def blocked_reader() -> None:
        started.set()
        try:
            reader_stream.read()
        except OSError:
            pass
        finally:
            try:
                reader_stream.close()
            except OSError:
                pass

    reader_thread = threading.Thread(target=blocked_reader, daemon=True)
    reader_thread.start()
    assert started.wait(timeout=2.0)
    time.sleep(0.05)

    in_r, in_w = os.pipe()
    stdin_stream = io.open(in_w, "wb")
    os.close(in_r)

    class FakeWinPopen:
        stdin = stdin_stream
        stdout = reader_stream
        stderr = None
        stdout_thread = reader_thread
        stderr_thread = None

    done = threading.Event()
    errors: list[BaseException] = []

    def run_cleanup() -> None:
        try:
            models_mod._close_windows_popen_pipes(FakeWinPopen())
        except BaseException as exc:  # pragma: no cover - surfaced below
            errors.append(exc)
        finally:
            done.set()

    worker = threading.Thread(target=run_cleanup, daemon=True)
    worker.start()
    try:
        assert done.wait(timeout=1.5), "_close_windows_popen_pipes deadlocked on BufferedReader.close()"
        assert not errors, errors
        assert stdin_stream.closed
        assert not reader_stream.closed
    finally:
        os.close(w_fd)
        reader_thread.join(timeout=2.0)


@pytest.mark.skipif(sys.platform != "win32", reason="Native Windows surviving-descendant & Job Object timeout tests")
def test_windows_native_timeout_surviving_descendant_and_fast_exiting_parent(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Verify bounded return when tree kill fails AND orphan grandchild cleanup when direct parent exits early."""

    # Scenario A: Both Job Object and taskkill are disabled so a pipe-holding grandchild genuinely survives.
    # run_subprocess_bounded must still raise TimeoutExpired within a bounded window instead of hanging on pipe close.
    pid_file_a = tmp_path / "grandchild_a.pid"
    child_code_a = (
        "import pathlib, subprocess, sys, time\n"
        "p = subprocess.Popen([sys.executable, '-c', 'import time; time.sleep(30)'])\n"
        f"pathlib.Path({str(pid_file_a)!r}).write_text(str(p.pid), encoding='utf-8')\n"
        "sys.stdout.flush()\n"
        "time.sleep(30)\n"
    )
    with monkeypatch.context() as mp:
        mp.setattr(models_mod, "_kill_windows_process_tree", lambda _pid: None)
        mp.setattr(models_mod, "_create_windows_kill_job", lambda: None)
        outcome_a: list[BaseException | None] = []

        def run_a() -> None:
            try:
                run_subprocess_bounded([sys.executable, "-c", child_code_a], timeout=1.0)
                outcome_a.append(None)
            except BaseException as exc:
                outcome_a.append(exc)

        t_a = threading.Thread(target=run_a, daemon=True)
        start_a = time.monotonic()
        t_a.start()
        t_a.join(timeout=10.0)
        elapsed_a = time.monotonic() - start_a
        grandchild_a_pid = int(pid_file_a.read_text(encoding="utf-8").strip()) if pid_file_a.is_file() else 0
        try:
            assert not t_a.is_alive(), "run_subprocess_bounded hung closing pipes with surviving descendant"
            assert outcome_a and isinstance(outcome_a[0], subprocess.TimeoutExpired)
            assert grandchild_a_pid > 0
            assert elapsed_a < 8.0
        finally:
            _terminate_pid_best_effort(grandchild_a_pid)

    # Scenario B: Direct child spawns a pipe-holding grandchild and exits immediately (0.02s), while taskkill is
    # disabled (simulating original PID already gone). The Win32 Job Object must terminate the orphan grandchild.
    pid_file_b = tmp_path / "grandchild_b.pid"
    child_code_b = (
        "import pathlib, subprocess, sys\n"
        "p = subprocess.Popen([sys.executable, '-c', 'import time; time.sleep(30)'])\n"
        f"pathlib.Path({str(pid_file_b)!r}).write_text(str(p.pid), encoding='utf-8')\n"
        "sys.exit(0)\n"
    )
    with monkeypatch.context() as mp:
        mp.setattr(models_mod, "_kill_windows_process_tree", lambda _pid: None)
        outcome_b: list[BaseException | None] = []

        def run_b() -> None:
            try:
                run_subprocess_bounded([sys.executable, "-c", child_code_b], timeout=1.0)
                outcome_b.append(None)
            except BaseException as exc:
                outcome_b.append(exc)

        t_b = threading.Thread(target=run_b, daemon=True)
        start_b = time.monotonic()
        t_b.start()
        t_b.join(timeout=10.0)
        elapsed_b = time.monotonic() - start_b
        grandchild_b_pid = int(pid_file_b.read_text(encoding="utf-8").strip()) if pid_file_b.is_file() else 0
        try:
            assert not t_b.is_alive(), "run_subprocess_bounded hung after fast parent exit"
            assert outcome_b and isinstance(outcome_b[0], subprocess.TimeoutExpired)
            assert elapsed_b < 8.0
            assert grandchild_b_pid > 0
            deadline = time.monotonic() + 3.0
            while time.monotonic() < deadline and _is_pid_running(grandchild_b_pid):
                time.sleep(0.05)
            assert not _is_pid_running(grandchild_b_pid), "Win32 Job Object failed to kill orphan grandchild"
        finally:
            _terminate_pid_best_effort(grandchild_b_pid)
