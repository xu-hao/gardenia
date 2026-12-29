"""Native Windows-executable tests for fleet roots, venv layout, gate execution, and project defaults."""

from __future__ import annotations

import json
import os
from pathlib import Path
import shutil
import subprocess
import sys
import tomllib
from typing import Any

import pytest

from conftest import init_git_repo, make_isolated_env
from gardenia import repos as repos_mod
from gardenia.cli import main as cli_main
from gardenia.models import CommandResult
from gardenia.repo import (
    RepoProfile,
    check_repo,
    detect_default_gate,
    init_repo,
    render_managed_block,
)
from gardenia.repos import (
    _execute_single_repo_upgrade,
    _gate_invokes_bash,
    _provision_pyproject_venv,
    effective_log_dir,
    effective_repos_config_path,
    effective_worktree_root,
)

EXPECTED_DEFAULT_BLOCK = """\
<!-- gardenia:begin -->
- Add canonical docs plus a `CHANGELOG.md` entry for user-facing changes. Tests stop and remove
  all they create and never touch `~/.codex`, `~/.claude`, `~/.gemini`, `~/.config`, or `~/.local`.
- Docs-only changes (every path `README.md`, `CHANGELOG.md`, `AGENTS.md`, Markdown in `docs/`, or
  a `docs/assets/` `.png`/`.svg` with provenance in `docs/assets/README.md`) skip tests and the
  gate; verify the PR file list and diff, then merge via the forge.
- Never put private project names, machine-local paths, or other repositories' issue links in
  tracked files, commits, or pull requests.
<!-- gardenia:end -->"""


def _write_and_commit_repo(
    root: Path,
    env: dict[str, str],
    *,
    gate: str,
    tools: list[str] | None = None,
    extra_files: dict[str, str] | None = None,
) -> Path:
    repo = init_git_repo(root, env)
    toml_lines = [f"gate = {json.dumps(gate)}"]
    if tools is not None:
        toml_lines.append(f"tools = {json.dumps(tools)}")
    (repo / "gardenia.toml").write_text("\n".join(toml_lines) + "\n", encoding="utf-8")
    for rel_path, content in (extra_files or {}).items():
        target = repo / rel_path
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_text(content, encoding="utf-8")
    subprocess.run(["git", "add", "."], cwd=repo, env=env, check=True, capture_output=True)
    subprocess.run(
        ["git", "commit", "-m", "Add gardenia profile and fixtures"],
        cwd=repo,
        env=env,
        check=True,
        capture_output=True,
    )
    return repo


def test_windows_fleet_roots_and_precedence(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    win_home = tmp_path / "winhome"
    posix_home = tmp_path / "posixhome"
    base_env = {
        "USERPROFILE": str(win_home),
        "HOME": str(posix_home),
        "APPDATA": str(tmp_path / "Roaming"),
        "LOCALAPPDATA": str(tmp_path / "Local"),
        "TEMP": str(tmp_path / "Temp"),
        "TMP": str(tmp_path / "Tmp"),
    }

    # effective_repos_config_path: GARDENIA_REPOS_CONFIG -> XDG_CONFIG_HOME -> %APPDATA% -> USERPROFILE/AppData/Roaming
    assert effective_repos_config_path(base_env, platform="win32") == tmp_path / "Roaming" / "gardenia" / "repos.toml"
    assert (
        effective_repos_config_path({**base_env, "XDG_CONFIG_HOME": str(tmp_path / "xdg-cfg")}, platform="win32")
        == tmp_path / "xdg-cfg" / "gardenia" / "repos.toml"
    )
    assert (
        effective_repos_config_path(
            {**base_env, "XDG_CONFIG_HOME": str(tmp_path / "xdg-cfg"), "GARDENIA_REPOS_CONFIG": str(tmp_path / "custom.toml")},
            platform="win32",
        )
        == tmp_path / "custom.toml"
    )
    assert effective_repos_config_path({"USERPROFILE": str(win_home)}, platform="win32") == (
        win_home / "AppData" / "Roaming" / "gardenia" / "repos.toml"
    )
    assert effective_repos_config_path(base_env, platform="linux") == posix_home / ".config" / "gardenia" / "repos.toml"

    # effective_log_dir: --log-dir -> GARDENIA_LOG_DIR -> XDG_STATE_HOME -> %LOCALAPPDATA% -> USERPROFILE/AppData/Local
    assert effective_log_dir(env=base_env, platform="win32") == tmp_path / "Local" / "gardenia" / "logs"
    assert (
        effective_log_dir(env={**base_env, "XDG_STATE_HOME": str(tmp_path / "xdg-state")}, platform="win32")
        == tmp_path / "xdg-state" / "gardenia" / "logs"
    )
    assert (
        effective_log_dir(
            env={**base_env, "XDG_STATE_HOME": str(tmp_path / "xdg-state"), "GARDENIA_LOG_DIR": str(tmp_path / "logs")},
            platform="win32",
        )
        == (tmp_path / "logs").resolve()
    )
    assert (
        effective_log_dir(
            log_dir=tmp_path / "flag-logs",
            env={**base_env, "GARDENIA_LOG_DIR": str(tmp_path / "logs")},
            platform="win32",
        )
        == (tmp_path / "flag-logs").resolve()
    )
    assert effective_log_dir(env={"USERPROFILE": str(win_home)}, platform="win32") == (
        win_home / "AppData" / "Local" / "gardenia" / "logs"
    )
    assert effective_log_dir(env=base_env, platform="linux") == posix_home / ".local" / "state" / "gardenia" / "logs"

    # effective_worktree_root: --worktree-root -> GARDENIA_WORKTREE_ROOT -> TEMP -> TMP -> tempfile.gettempdir()
    orig_access = os.access

    def guarded_access(path: Any, mode: int) -> bool:
        assert str(path) != "/var/tmp", "Windows effective_worktree_root must never probe /var/tmp"
        return orig_access(path, mode)

    monkeypatch.setattr(os, "access", guarded_access)
    assert effective_worktree_root(env=base_env, platform="win32") == tmp_path / "Temp"
    assert effective_worktree_root(env={**base_env, "TEMP": ""}, platform="win32") == tmp_path / "Tmp"
    assert (
        effective_worktree_root(env={**base_env, "GARDENIA_WORKTREE_ROOT": str(tmp_path / "wt-env")}, platform="win32")
        == (tmp_path / "wt-env").resolve()
    )
    assert (
        effective_worktree_root(
            worktree_root=tmp_path / "wt-flag",
            env={**base_env, "GARDENIA_WORKTREE_ROOT": str(tmp_path / "wt-env")},
            platform="win32",
        )
        == (tmp_path / "wt-flag").resolve()
    )


def test_windows_venv_provisioning_layout_simulated(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    wt_dir = tmp_path / "wt"
    wt_dir.mkdir()
    (wt_dir / "pyproject.toml").write_text('[project]\nname = "demo"\nversion = "0.1.0"\n', encoding="utf-8")
    venv_dir = tmp_path / "venv"
    recorded: list[list[str]] = []

    def fake_run_cmd(argv: list[str], **_kwargs: Any) -> CommandResult:
        recorded.append(argv)
        return CommandResult(ok=True, returncode=0, stdout="", stderr="")

    monkeypatch.setattr(repos_mod, "run_cmd", fake_run_cmd)
    gate_env = {"PATH": r"C:\Windows\System32"}
    actions: list[str] = []
    logs: list[str] = []
    err = _provision_pyproject_venv(
        wt_dir,
        venv_dir=venv_dir,
        uv_bin=None,
        upgrade=False,
        packages=[],
        gate_env=gate_env,
        upgrade_actions=actions,
        upgrade_logs=logs,
        platform="win32",
    )
    assert err is None
    expected_python = venv_dir / "Scripts" / "python.exe"
    assert recorded[0] == [sys.executable, "-m", "venv", str(venv_dir)]
    assert recorded[1][:4] == [str(expected_python), "-m", "pip", "install"]
    # Case-variant Windows "Path" key preserves original directories and drops duplicate keys.
    mixed_env = {"Path": r"C:\Tools;C:\Other"}
    recorded.clear()
    err = _provision_pyproject_venv(
        wt_dir,
        venv_dir=venv_dir,
        uv_bin=None,
        upgrade=False,
        packages=[],
        gate_env=mixed_env,
        upgrade_actions=actions,
        upgrade_logs=logs,
        platform="win32",
    )
    assert err is None
    assert "Path" not in mixed_env
    assert mixed_env["PATH"] == f"{venv_dir / 'Scripts'};C:\\Tools;C:\\Other"

    # Multiple case-variant keys preserve exact "PATH" first, then remaining non-empty values.
    both_env = {"Path": r"C:\Tools", "PATH": r"C:\Windows\System32", "path": r"C:\More"}
    err = _provision_pyproject_venv(
        wt_dir,
        venv_dir=venv_dir,
        uv_bin=None,
        upgrade=False,
        packages=[],
        gate_env=both_env,
        upgrade_actions=actions,
        upgrade_logs=logs,
        platform="win32",
    )
    assert err is None
    assert list(k for k in both_env if k.upper() == "PATH") == ["PATH"]
    assert both_env["PATH"] == f"{venv_dir / 'Scripts'};C:\\Windows\\System32;C:\\Tools;C:\\More"

    # Empty and missing PATH avoid trailing separator.
    for empty_case in ({"PATH": ""}, {}):
        err = _provision_pyproject_venv(
            wt_dir,
            venv_dir=venv_dir,
            uv_bin=None,
            upgrade=False,
            packages=[],
            gate_env=empty_case,
            upgrade_actions=actions,
            upgrade_logs=logs,
            platform="win32",
        )
        assert err is None
        assert empty_case["PATH"] == str(venv_dir / "Scripts")

    # POSIX stays case-sensitive.
    posix_env = {"Path": "/ignored", "PATH": "/usr/bin"}
    err = _provision_pyproject_venv(
        wt_dir,
        venv_dir=venv_dir,
        uv_bin=None,
        upgrade=False,
        packages=[],
        gate_env=posix_env,
        upgrade_actions=actions,
        upgrade_logs=logs,
        platform="linux",
    )
    assert err is None
    assert posix_env["Path"] == "/ignored"
    assert posix_env["PATH"].startswith(f"{venv_dir / 'bin'}:")


@pytest.mark.parametrize(
    ("gate", "expected"),
    [
        ("bash scripts/check", True),
        ("  BASH.EXE scripts/check", True),
        ('"/bin/bash" -c "echo ok"', True),
        ("'/usr/bin/bash' scripts/check", True),
        (r'"C:\Program Files\Git\bin\bash.exe" scripts/check', True),
        ("/usr/bin/env bash scripts/check", True),
        ("env bash.exe scripts/check", True),
        ("env FOO=1 bash scripts/check", True),
        ("CI=1 bash scripts/check", True),
        ("env A=1 B=2 C=3 D=4 E=5 F=6 G=7 bash scripts/check", True),
        ("CI=1 env A=1 B=2 C=3 D=4 E=5 F=6 G=7 bash.exe scripts/check", True),
        ("bashful", False),
        ("FOO=bash pytest", False),
        ("pytest -q", False),
        ("python -c \"print('bash')\"", False),
        ("powershell -NoProfile -File scripts/check.ps1", False),
        ("echo bash", False),
        ("", False),
    ],
)
def test_gate_invokes_bash_detection(gate: str, expected: bool) -> None:
    assert _gate_invokes_bash(gate) is expected


def test_windows_prefixed_bash_gate_execution_paths(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    env, _, _ = make_isolated_env(tmp_path)
    gates = [
        "CI=1 bash scripts/check",
        "env A=1 B=2 C=3 D=4 E=5 F=6 G=7 bash scripts/check",
    ]
    for idx, gate in enumerate(gates):
        repo = _write_and_commit_repo(
            tmp_path / f"prefix-bash-{idx}",
            env,
            gate=gate,
            tools=["agrein", "agroute"],
        )

        # Missing bash -> actionable error (never native cmd path).
        monkeypatch.setattr(repos_mod, "_resolve_windows_executable", lambda *_a, **_kw: None)
        missing_res = _execute_single_repo_upgrade(
            str(repo),
            packages=[],
            sync_policy=False,
            upgrade_locks=False,
            land=False,
            file_issues=False,
            wt_root=tmp_path / f"wt-miss-{idx}",
            resolved_log_dir=tmp_path / f"logs-miss-{idx}",
            env=env,
            platform="win32",
        )
        assert missing_res["status"] == "error", missing_res
        msg = missing_res["error"] or ""
        assert "gardenia.toml" in msg and "pytest" in msg and "PATH" in msg

        # Present bash -> dispatches to [bash_exe, "-c", gate], never cmd.exe.
        dispatched: list[list[str]] = []

        def fake_run_cmd(argv: list[str], **kwargs: Any) -> CommandResult:
            if argv and argv[0] == r"C:\Git\bin\bash.exe":
                dispatched.append(argv)
                return CommandResult(ok=True, returncode=0, stdout="ok", stderr="")
            return real_run_cmd(argv, **kwargs)

        real_run_cmd = repos_mod.run_cmd
        monkeypatch.setattr(
            repos_mod,
            "_resolve_windows_executable",
            lambda cmd, *_a, **_kw: r"C:\Git\bin\bash.exe" if cmd == "bash" else None,
        )
        monkeypatch.setattr(repos_mod, "run_cmd", fake_run_cmd)
        ok_res = _execute_single_repo_upgrade(
            str(repo),
            packages=[],
            sync_policy=False,
            upgrade_locks=False,
            land=False,
            file_issues=False,
            wt_root=tmp_path / f"wt-ok-{idx}",
            resolved_log_dir=tmp_path / f"logs-ok-{idx}",
            env=env,
            platform="win32",
        )
        monkeypatch.setattr(repos_mod, "run_cmd", real_run_cmd)
        assert ok_res["status"] == "up_to_date", ok_res
        assert dispatched == [[r"C:\Git\bin\bash.exe", "-c", gate]]


def test_windows_comspec_lookup_is_case_insensitive_and_deterministic(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    captured: list[tuple[Any, dict[str, Any]]] = []

    def fake_subprocess_run(args: Any, **kwargs: Any) -> subprocess.CompletedProcess[str]:
        captured.append((args, kwargs))
        return subprocess.CompletedProcess(args=args, returncode=0, stdout="ok", stderr="")

    monkeypatch.setenv("COMSPEC", r"C:\Ambient\shell.exe")
    monkeypatch.setattr(repos_mod.subprocess, "run", fake_subprocess_run)

    res_default, cmd_default = repos_mod._run_windows_native_gate("echo hi", cwd=tmp_path, timeout=5.0, env={})
    assert res_default.ok is True
    assert cmd_default[0] == "cmd.exe"
    assert "executable" not in captured[-1][1]
    assert captured[-1][0] == 'cmd.exe /d /s /c "echo hi"'

    res_custom, cmd_custom = repos_mod._run_windows_native_gate(
        "echo hi", cwd=tmp_path, timeout=5.0, env={"ComSpec": r"C:\Custom\cmd.exe"}
    )
    assert res_custom.ok is True
    assert cmd_custom[0] == r"C:\Custom\cmd.exe"
    assert captured[-1][1]["executable"] == r"C:\Custom\cmd.exe"


def test_windows_missing_bash_gate_fails_actionably_without_bin_bash(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    env, _, _ = make_isolated_env(tmp_path)
    repo = _write_and_commit_repo(
        tmp_path / "bash-repo",
        env,
        gate="bash scripts/check",
        tools=["agrein", "agroute"],
    )
    # Remove any bash from an isolated PATH copy used for the gate check while keeping git accessible.
    monkeypatch.setattr(repos_mod, "_resolve_windows_executable", lambda cmd, *_a, **_kw: None)

    res = _execute_single_repo_upgrade(
        str(repo),
        packages=[],
        sync_policy=False,
        upgrade_locks=False,
        land=False,
        file_issues=False,
        wt_root=tmp_path / "wt-root",
        resolved_log_dir=tmp_path / "logs",
        env=env,
        platform="win32",
    )
    assert res["status"] == "error"
    assert res["used_agcoord"] is False
    msg = res["error"] or ""
    assert "bash" in msg.lower()
    assert "gardenia.toml" in msg
    assert "pytest" in msg
    assert "PATH" in msg


def test_windows_detect_default_gate_and_new_project_defaults(tmp_path: Path) -> None:
    # Windows priority order.
    r = tmp_path / "priority"
    r.mkdir()
    assert detect_default_gate(r, platform="win32") == "powershell -NoProfile -File scripts/check.ps1"
    (r / "scripts").mkdir()
    (r / "scripts" / "check").write_text("#!/bin/sh\n", encoding="utf-8")
    assert detect_default_gate(r, platform="win32") == "bash scripts/check"
    (r / "Makefile").write_text("check:\n\techo ok\n", encoding="utf-8")
    assert detect_default_gate(r, platform="win32") == "make check"
    (r / "go.mod").write_text("module example.com/demo\n", encoding="utf-8")
    assert detect_default_gate(r, platform="win32") == "go test ./..."
    (r / "package.json").write_text("{}", encoding="utf-8")
    assert detect_default_gate(r, platform="win32") == "npm test"
    (r / "Cargo.toml").write_text('[package]\nname = "demo"\n', encoding="utf-8")
    assert detect_default_gate(r, platform="win32") == "cargo test"
    (r / "pyproject.toml").write_text('[project]\nname = "demo"\n', encoding="utf-8")
    assert detect_default_gate(r, platform="win32") == "pytest"
    (r / "scripts" / "check.py").write_text("print('ok')\n", encoding="utf-8")
    assert detect_default_gate(r, platform="win32") == "python scripts/check.py"
    (r / "scripts" / "check.cmd").write_text("@echo off\r\n", encoding="utf-8")
    assert detect_default_gate(r, platform="win32") == r"scripts\check.cmd"
    (r / "scripts" / "check.ps1").write_text("Write-Host ok\n", encoding="utf-8")
    assert detect_default_gate(r, platform="win32") == "powershell -NoProfile -File scripts/check.ps1"

    # POSIX priority order stays unchanged.
    assert detect_default_gate(r, platform="linux") == "bash scripts/check"

    # New Windows repo without saved profile defaults to ("agrein", "agroute") AND native detected gate
    # in both repo init and repo check.
    env, _, _ = make_isolated_env(tmp_path)
    fresh = init_git_repo(tmp_path / "fresh", env)
    (fresh / "pyproject.toml").write_text('[project]\nname = "demo"\nversion = "0.1.0"\n', encoding="utf-8")
    init_res = init_repo(repo_path=fresh, env=env, platform="win32", register=False)
    assert init_res["ok"] is True
    assert init_res["profile"]["tools"] == ["agrein", "agroute"]
    assert init_res["profile"]["gate"] == "pytest"
    assert "<!-- agcoord:begin -->" not in (fresh / "AGENTS.md").read_text(encoding="utf-8")
    assert "<!-- agrein:begin -->" in (fresh / "AGENTS.md").read_text(encoding="utf-8")
    assert "<!-- agroute:begin -->" in (fresh / "AGENTS.md").read_text(encoding="utf-8")
    assert "`pytest`" in (fresh / "AGENTS.md").read_text(encoding="utf-8")

    chk_res = check_repo(fresh, env=env, platform="win32")
    assert chk_res["repo"]["tracked"]["config"]["values"]["tools"] == ["agrein", "agroute"]
    assert chk_res["repo"]["tracked"]["config"]["values"]["gate"] == "pytest"
    assert chk_res["repo"]["tracked"]["agents_md"]["in_sync"] is True
    assert chk_res["ok"] is True

    # Fresh Windows repo with scripts/check.ps1 chooses PowerShell gate.
    ps_repo = init_git_repo(tmp_path / "fresh-ps1", env)
    (ps_repo / "scripts").mkdir()
    (ps_repo / "scripts" / "check.ps1").write_text("Write-Host ok\n", encoding="utf-8")
    ps_init = init_repo(repo_path=ps_repo, env=env, platform="win32", save_config=True, register=False)
    assert ps_init["profile"]["gate"] == "powershell -NoProfile -File scripts/check.ps1"
    assert ps_init["profile"]["tools"] == ["agrein", "agroute"]
    ps_saved = tomllib.loads((ps_repo / "gardenia.toml").read_text(encoding="utf-8"))
    assert ps_saved["gate"] == "powershell -NoProfile -File scripts/check.ps1"
    assert ps_saved["tools"] == ["agrein", "agroute"]

    # Existing tracked profile with agcoord stays untouched on Windows.
    existing = init_git_repo(tmp_path / "existing", env)
    (existing / "gardenia.toml").write_text(
        'gate = "pytest"\ntools = ["agrein", "agroute", "agcoord"]\n',
        encoding="utf-8",
    )
    existing_init = init_repo(repo_path=existing, env=env, platform="win32", register=False)
    assert existing_init["profile"]["tools"] == ["agrein", "agroute", "agcoord"]
    assert existing_init["profile"]["gate"] == "pytest"

    # RepoProfile default and rendered DEFAULT_BLOCK stay byte-identical.
    assert RepoProfile().tools == ("agrein", "agroute", "agcoord")
    assert render_managed_block(RepoProfile()) == EXPECTED_DEFAULT_BLOCK


def test_windows_native_gate_execution_and_quoted_commands(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    if sys.platform != "win32":
        # Verify Windows CLI init path with simulated platform on POSIX without breaking stdlib shutil.which.
        env, _, _ = make_isolated_env(tmp_path)
        repo = init_git_repo(tmp_path / "cli-win", env)
        (repo / "pyproject.toml").write_text('[project]\nname = "demo"\nversion = "0.1.0"\n', encoding="utf-8")
        from gardenia import cli as cli_mod
        from gardenia import repo as repo_mod

        real_detect = repo_mod.detect_default_gate
        real_init_repo = repo_mod.init_repo
        monkeypatch.setattr(cli_mod, "detect_default_gate", lambda root: real_detect(root, platform="win32"))
        monkeypatch.setattr(cli_mod, "init_repo", lambda **kw: real_init_repo(**kw, platform="win32"))
        for k, v in env.items():
            monkeypatch.setenv(k, v)
        rc = cli_main(["init", "--repo", str(repo), "--skip-host", "--no-register", "--json"])
        assert rc == 0
        payload = json.loads(capsys.readouterr().out)
        assert payload["repo"]["profile"]["tools"] == ["agrein", "agroute"]
        saved = tomllib.loads((repo / "gardenia.toml").read_text(encoding="utf-8"))
        assert saved["gate"] == "pytest"
        assert saved["tools"] == ["agrein", "agroute"]
        return

    # Real native Windows execution (runs on windows-latest CI with zero skips!).
    env, _, _ = make_isolated_env(tmp_path)
    # Copy real system PATH / PATHEXT / COMSPEC / SYSTEMROOT so git and cmd.exe work cleanly.
    for key in ("PATH", "PATHEXT", "COMSPEC", "SYSTEMROOT", "WINDIR"):
        if key in os.environ:
            env[key] = os.environ[key]

    # 1. Native quoted gate command executes with unmangled quotes against provisioned Scripts/python.exe.
    passing_repo = _write_and_commit_repo(
        tmp_path / "win-pass-repo",
        env,
        gate='python -c "import os, sys; assert \'Scripts\' in sys.executable; print(\'QUOTED_OK\')"',
        tools=["agrein", "agroute"],
        extra_files={
            "pyproject.toml": '[project]\nname = "win-demo"\nversion = "0.1.0"\n',
        },
    )
    pass_res = _execute_single_repo_upgrade(
        str(passing_repo),
        packages=[],
        sync_policy=False,
        upgrade_locks=False,
        land=False,
        file_issues=False,
        wt_root=tmp_path / "wt-pass",
        resolved_log_dir=tmp_path / "logs-pass",
        env=env,
    )
    assert pass_res["status"] == "up_to_date", pass_res
    assert pass_res["used_agcoord"] is False

    # 2. Failing native gate records gate_failed with nonzero exit code and persists failure log.
    failing_repo = _write_and_commit_repo(
        tmp_path / "win-fail-repo",
        env,
        gate='python -c "import sys; print(\'BOOM_WIN\'); sys.exit(3)"',
        tools=["agrein", "agroute"],
    )
    fail_logs = tmp_path / "logs-fail"
    fail_res = _execute_single_repo_upgrade(
        str(failing_repo),
        packages=[],
        sync_policy=False,
        upgrade_locks=False,
        land=False,
        file_issues=False,
        wt_root=tmp_path / "wt-fail",
        resolved_log_dir=fail_logs,
        env=env,
    )
    assert fail_res["status"] == "gate_failed", fail_res
    assert fail_res["returncode"] == 3
    assert fail_res["log_path"] is not None
    log_text = Path(fail_res["log_path"]).read_text(encoding="utf-8")
    assert "BOOM_WIN" in log_text

    # 3. Missing bash on PATH fails clearly without invoking /bin/bash.
    # Wrap git.exe inside a dedicated directory so PATH never accidentally includes Git's sibling bash.exe.
    git_only_bin = tmp_path / "git-only-bin"
    git_only_bin.mkdir()
    git_exe = shutil.which("git")
    assert git_exe is not None
    (git_only_bin / "git.cmd").write_text(f'@echo off\r\n"{git_exe}" %*\r\n', encoding="utf-8")
    bash_repo = _write_and_commit_repo(
        tmp_path / "win-bash-repo",
        env,
        gate="bash scripts/check",
        tools=["agrein", "agroute"],
    )
    no_bash_env = {**env, "PATH": str(git_only_bin)}
    bash_res = _execute_single_repo_upgrade(
        str(bash_repo),
        packages=[],
        sync_policy=False,
        upgrade_locks=False,
        land=False,
        file_issues=False,
        wt_root=tmp_path / "wt-bash",
        resolved_log_dir=tmp_path / "logs-bash",
        env=no_bash_env,
    )
    assert bash_res["status"] == "error", bash_res
    assert "gardenia.toml" in (bash_res["error"] or "")
    assert "pytest" in (bash_res["error"] or "")

    # 4. Quoted executable path with spaces plus cmd shell operators (&, &&, |).
    spaced_dir = tmp_path / "my python dir"
    spaced_dir.mkdir()
    wrapper_cmd = spaced_dir / "run tool.cmd"
    wrapper_cmd.write_text(f'@echo off\r\n"{sys.executable}" %*\r\n', encoding="utf-8")
    ops_gate = f'"{wrapper_cmd}" -c "print(\'OP_ONE\')" | findstr OP_ONE && echo OP_TWO & exit /b 0'
    ops_repo = _write_and_commit_repo(
        tmp_path / "win-ops-repo",
        env,
        gate=ops_gate,
        tools=["agrein", "agroute"],
    )
    ops_res = _execute_single_repo_upgrade(
        str(ops_repo),
        packages=[],
        sync_policy=False,
        upgrade_locks=False,
        land=False,
        file_issues=False,
        wt_root=tmp_path / "wt-ops",
        resolved_log_dir=tmp_path / "logs-ops",
        env=env,
    )
    assert ops_res["status"] == "up_to_date", ops_res

    # 5. Real Windows CLI invocations: gardenia init, gardenia repo init, gardenia repo check,
    #    explicit --tools, and stealth preservation.
    cli_env = {**env}
    for key, val in cli_env.items():
        monkeypatch.setenv(key, val)

    cli_repo_init = init_git_repo(tmp_path / "cli-repo-init", cli_env)
    (cli_repo_init / "pyproject.toml").write_text('[project]\nname = "cli-demo"\nversion = "0.1.0"\n', encoding="utf-8")
    assert cli_main(["repo", "init", "--repo", str(cli_repo_init), "--save-config", "--no-register", "--json"]) == 0
    ri_payload = json.loads(capsys.readouterr().out)
    assert ri_payload["profile"]["gate"] == "pytest"
    assert ri_payload["profile"]["tools"] == ["agrein", "agroute"]
    assert cli_main(["repo", "check", "--repo", str(cli_repo_init), "--json"]) == 0
    rc_payload = json.loads(capsys.readouterr().out)
    assert rc_payload["ok"] is True
    assert rc_payload["repo"]["tracked"]["config"]["values"]["gate"] == "pytest"
    assert rc_payload["repo"]["tracked"]["config"]["values"]["tools"] == ["agrein", "agroute"]

    cli_onboard = init_git_repo(tmp_path / "cli-onboard", cli_env)
    (cli_onboard / "scripts").mkdir()
    (cli_onboard / "scripts" / "check.ps1").write_text("Write-Host ok\n", encoding="utf-8")
    assert cli_main(["init", "--repo", str(cli_onboard), "--skip-host", "--no-register", "--json"]) == 0
    ob_payload = json.loads(capsys.readouterr().out)
    assert ob_payload["repo"]["profile"]["gate"] == "powershell -NoProfile -File scripts/check.ps1"
    assert ob_payload["repo"]["profile"]["tools"] == ["agrein", "agroute"]

    cli_explicit = init_git_repo(tmp_path / "cli-explicit", cli_env)
    assert cli_main(
        ["repo", "init", "--repo", str(cli_explicit), "--gate", "pytest -q", "--tools", "agrein", "--save-config", "--no-register", "--json"]
    ) == 0
    ex_payload = json.loads(capsys.readouterr().out)
    assert ex_payload["profile"]["gate"] == "pytest -q"
    assert ex_payload["profile"]["tools"] == ["agrein"]

    cli_stealth = init_git_repo(tmp_path / "cli-stealth", cli_env)
    assert cli_main(["repo", "init", "--repo", str(cli_stealth), "--stealth", "--no-register", "--json"]) == 0
    st_payload = json.loads(capsys.readouterr().out)
    assert st_payload["stealth"] is True
    assert st_payload["profile"]["tools"] == ["agrein", "agroute"]
    assert not (cli_stealth / "gardenia.toml").exists()
