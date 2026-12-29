"""End-to-end Windows CLI verification across all five top-level commands and portability regressions."""

from __future__ import annotations

import errno
import json
import os
from pathlib import Path
import shutil
import stat
import subprocess
import sys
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

    # 6. which_executable resolves against explicit env["PATH"] and env["PATHEXT"] without ambient leakage.
    hermetic_bin = tmp_path / "hermetic-bin"
    hermetic_bin.mkdir()
    make_python_shim(hermetic_bin, "agr", 'print("agr 0.18.1")\n')
    empty_env = {"PATH": "", "PATHEXT": ".COM;.EXE;.BAT;.CMD"}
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
