"""Focused portability tests for the hermetic test fixtures in ``tests/conftest.py``."""

from __future__ import annotations

import json
import os
from pathlib import Path
import shutil
import subprocess
import sys

import pytest

from conftest import (
    init_git_repo,
    install_agcoord_pair,
    install_healthy_host_shims,
    install_installer_shim,
    logged_calls,
    make_isolated_env,
    make_python_shim,
    plugin_list_calls,
    remove_shim,
    run_cli,
)


def _child_env(env: dict[str, str], cwd: Path) -> dict[str, str]:
    proc = subprocess.run(
        [sys.executable, "-c", "import json, os; print(json.dumps(dict(os.environ)))"],
        cwd=cwd,
        env=env,
        capture_output=True,
        text=True,
        check=True,
    )
    raw = json.loads(proc.stdout)
    return {k.upper(): v for k, v in raw.items()} if sys.platform == "win32" else raw


def test_make_isolated_env_and_init_git_repo_in_spaced_paths(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("HOMEDRIVE", "Z:")
    monkeypatch.setenv("HOMEPATH", r"\Users\leaked")
    monkeypatch.setenv("GARDENIA_LEAKED_PARENT_VAR", "must-not-leak")

    base = tmp_path / "env with spaces"
    env, home, bin_dir = make_isolated_env(base)
    observed = _child_env(env, base)

    assert observed["HOME"] == str(home)
    assert observed["XDG_CONFIG_HOME"] == str(home / ".config")
    assert observed["XDG_STATE_HOME"] == str(home / ".local" / "state")
    assert observed["PATH"] == str(bin_dir)
    assert observed["GIT_CONFIG_NOSYSTEM"] == "1"
    assert observed["GIT_CONFIG_GLOBAL"] == str(home / ".gitconfig")
    assert "GARDENIA_LEAKED_PARENT_VAR" not in observed
    assert "HOMEDRIVE" not in observed
    assert "HOMEPATH" not in observed

    git_found = shutil.which("git", path=env["PATH"])
    assert git_found is not None
    git_path = Path(git_found)
    if sys.platform == "win32":
        assert observed["USERPROFILE"] == str(home)
        assert Path(observed["APPDATA"]) == home / "AppData" / "Roaming"
        assert Path(observed["LOCALAPPDATA"]) == home / "AppData" / "Local"
        assert Path(observed["TEMP"]) == base / "tmp"
        assert Path(observed["TMP"]) == base / "tmp"
        assert Path(observed["TMPDIR"]) == base / "tmp"
        assert (home / "AppData" / "Roaming").is_dir()
        assert (home / "AppData" / "Local").is_dir()
        assert (base / "tmp").is_dir()
        for key in ("SYSTEMROOT", "WINDIR", "COMSPEC", "PATHEXT"):
            expected = os.environ.get(key)
            if expected is not None:
                assert observed[key] == expected
        assert git_path == bin_dir / "git.cmd"
        assert not git_path.is_symlink()
    else:
        assert git_path == bin_dir / "git"

    repo = init_git_repo(base / "repo with spaces", env)
    assert (repo / ".git").is_dir()
    assert (repo / "README.md").is_file()
    branch = subprocess.run(
        [git_found, "rev-parse", "--abbrev-ref", "HEAD"],
        cwd=repo,
        env=env,
        capture_output=True,
        text=True,
        check=True,
    ).stdout.strip()
    assert branch == "main"


def test_make_python_shim_arguments_and_remove_shim_in_spaced_bin_dir(tmp_path: Path) -> None:
    base = tmp_path / "shim space"
    env, _home, bin_dir = make_isolated_env(base)
    log_path = base / "calls.jsonl"

    shim_path = make_python_shim(
        bin_dir,
        "echo-tool",
        """
        import json, sys
        print(json.dumps(sys.argv[1:]))
        """,
        log_path=log_path,
    )
    resolved = shutil.which("echo-tool", path=env["PATH"])
    assert resolved is not None
    assert Path(resolved) == shim_path
    if sys.platform == "win32":
        assert shim_path == bin_dir / "echo-tool.cmd"
        assert (bin_dir / "echo-tool.py").is_file()
        assert (bin_dir / "echo-tool.cmd").is_file()
    else:
        assert shim_path == bin_dir / "echo-tool"

    args = ["--flag", "plain", "two words", "key=value with spaces"]
    proc = subprocess.run([resolved, *args], cwd=base, env=env, capture_output=True, text=True, check=True)
    assert json.loads(proc.stdout) == args
    assert logged_calls(log_path, "echo-tool") == [args]

    remove_shim(bin_dir, "echo-tool")
    assert shutil.which("echo-tool", path=env["PATH"]) is None
    assert not (bin_dir / "echo-tool").exists()
    assert not (bin_dir / "echo-tool.cmd").exists()
    assert not (bin_dir / "echo-tool.py").exists()
    # Removing an already-absent shim is a no-op.
    remove_shim(bin_dir, "echo-tool")


def test_logged_calls_normalizes_posix_and_windows_extensions(tmp_path: Path) -> None:
    log_path = tmp_path / "calls.jsonl"
    entries = [
        {"argv": ["/tmp/bin/codex", "--version"]},
        {"argv": [r"C:\tmp\bin\codex.py", "plugin", "list", "--json"]},
        {"argv": [r"C:\tmp\bin\codex.cmd", "plugin", "add", "agrein@agrein"]},
        {"argv": [r"C:\tmp\bin\codex.CMD", "status"]},
        {"argv": [r"C:\tmp\bin\codex.exe", "help"]},
        {"argv": [r"C:\tmp\bin\codex.EXE", "info"]},
        {"argv": ["/tmp/bin/acme.gate", "check"]},
        {"argv": [r"C:\tmp\bin\acme.gate.py", "verify"]},
        {"argv": [r"C:\tmp\bin\other.py", "ignore"]},
    ]
    log_path.write_text("\n".join(json.dumps(item) for item in entries) + "\n", encoding="utf-8")

    assert logged_calls(log_path, "codex") == [
        ["--version"],
        ["plugin", "list", "--json"],
        ["plugin", "add", "agrein@agrein"],
        ["status"],
        ["help"],
        ["info"],
    ]
    assert logged_calls(log_path, "acme.gate") == [["check"], ["verify"]]
    assert logged_calls(log_path, "acme") == []


def test_run_cli_and_host_and_installer_shims_execute_cleanly(tmp_path: Path) -> None:
    base = tmp_path / "host space"
    env, home, bin_dir = make_isolated_env(base)
    log_path = base / "host-calls.jsonl"

    version_proc = run_cli(["--version"], cwd=base, env=env)
    assert version_proc.returncode == 0, version_proc.stdout + version_proc.stderr
    assert version_proc.stdout.strip().startswith("gardenia ")

    render_proc = run_cli(
        ["repo", "render", "--gate", "pytest -q", "--no-tools", "--param", "gardenia.changelog=false"],
        cwd=base,
        env=env,
        platform="darwin",
    )
    assert render_proc.returncode == 0, render_proc.stdout + render_proc.stderr
    assert "<!-- gardenia:begin -->" in render_proc.stdout

    install_healthy_host_shims(bin_dir, home, log_path=log_path)
    for binary, args, expected in (
        ("portula", ["--version"], "portula 0.4.0"),
        ("howhard", ["--version"], "howhard 7.3.3"),
        ("agr", ["--version"], "agr 0.18.1"),
        ("agc", ["--version"], "agc 0.10.1"),
    ):
        resolved = shutil.which(binary, path=env["PATH"])
        assert resolved is not None
        out = subprocess.run([resolved, *args], cwd=base, env=env, capture_output=True, text=True, check=True)
        assert out.stdout.strip() == expected

    for client in ("agy", "claude", "codex"):
        resolved = shutil.which(client, path=env["PATH"])
        assert resolved is not None
        out = subprocess.run(
            [resolved, "plugin", "list", "--json"],
            cwd=base,
            env=env,
            capture_output=True,
            text=True,
            check=True,
        )
        json.loads(out.stdout)
        assert plugin_list_calls(log_path, client) == [["plugin", "list", "--json"]]

    install_installer_shim(bin_dir, "uv", tools={"gardenia": "0.9.0"}, log_path=log_path)
    install_installer_shim(bin_dir, "pipx", tools={"gardenia": "0.9.0"}, log_path=log_path)
    uv_bin = shutil.which("uv", path=env["PATH"])
    pipx_bin = shutil.which("pipx", path=env["PATH"])
    assert uv_bin is not None and pipx_bin is not None

    uv_out = subprocess.run([uv_bin, "tool", "list"], cwd=base, env=env, capture_output=True, text=True, check=True)
    assert "gardenia v0.9.0" in uv_out.stdout
    pipx_out = subprocess.run([pipx_bin, "list", "--json"], cwd=base, env=env, capture_output=True, text=True, check=True)
    assert "gardenia" in json.loads(pipx_out.stdout)["venvs"]
    assert logged_calls(log_path, "uv") == [["tool", "list"]]
    assert logged_calls(log_path, "pipx") == [["list", "--json"]]


def test_install_agcoord_pair_broker_and_installer_removal_and_replacement(tmp_path: Path) -> None:
    base = tmp_path / "agcoord space"
    env, _home, bin_dir = make_isolated_env(base)
    log_path = base / "agcoord-calls.jsonl"

    version_file = install_agcoord_pair(
        bin_dir,
        base,
        client_ver="0.14.0",
        broker_ver="0.14.2",
        latest_ver="0.15.0",
        installers=("uv", "pipx"),
        log_path=log_path,
    )
    agc_bin = shutil.which("agc", path=env["PATH"])
    assert agc_bin is not None
    ver_out = subprocess.run([agc_bin, "--version"], cwd=base, env=env, capture_output=True, text=True, check=True)
    assert ver_out.stdout.strip() == "agc 0.14.0"

    cfg_out = subprocess.run([agc_bin, "--json", "host", "config"], cwd=base, env=env, capture_output=True, text=True, check=True)
    broker_path = json.loads(cfg_out.stdout)["native_broker"]["path"]
    broker_out = subprocess.run(
        [broker_path, "identity", "--json"], cwd=base, env=env, capture_output=True, text=True, check=True
    )
    assert json.loads(broker_out.stdout)["version"] == "0.14.2"
    assert shutil.which("uv", path=env["PATH"]) is not None
    assert shutil.which("pipx", path=env["PATH"]) is not None

    # Re-installing with only uv removes pipx (including .cmd/.py on Windows) and replaces uv with the new latest_ver.
    install_agcoord_pair(
        bin_dir,
        base,
        client_ver="0.14.0",
        broker_ver="0.14.2",
        latest_ver="0.16.0",
        installers=("uv",),
        log_path=log_path,
    )
    assert shutil.which("pipx", path=env["PATH"]) is None
    assert not (bin_dir / "pipx").exists()
    assert not (bin_dir / "pipx.cmd").exists()
    assert not (bin_dir / "pipx.py").exists()

    uv_bin = shutil.which("uv", path=env["PATH"])
    assert uv_bin is not None
    subprocess.run([uv_bin, "tool", "upgrade", "agcoord"], cwd=base, env=env, capture_output=True, text=True, check=True)
    assert version_file.read_text(encoding="utf-8").strip() == "0.16.0"
    assert logged_calls(log_path, "uv") == [["tool", "upgrade", "agcoord"]]
