"""Unit and behavioral tests for Windows platform boundaries, root resolution, and PowerShell formatting."""

from __future__ import annotations

import json
import os
from pathlib import Path, PureWindowsPath
import shlex
import shutil
import subprocess
import sys
from typing import Any

import pytest

from gardenia import cli as cli_mod
from gardenia import clients as clients_mod
from gardenia import models as models_mod
from gardenia.clients import ADAPTERS, _agy_staged_remediation, _codex_home
from gardenia.models import (
    CommandResult,
    PluginSpec,
    _prepare_windows_cmd_argv,
    classify_source,
    config_root,
    data_root,
    effective_home,
    expand_user_path,
    format_shell_command,
    is_windows,
    outside_repo_cwd,
    quote_cmd_arg,
    quote_shell_arg,
    run_cmd,
    state_root,
    temp_root,
)


@pytest.mark.parametrize(
    ("source", "expected"),
    [
        # Windows drive-letter paths (forward/backslashes, spaces, lowercase drive)
        (r"C:\foo", "local"),
        ("C:/foo", "local"),
        (r"D:\Program Files\tool", "local"),
        (r"c:\users\dev\my repo", "local"),
        (r"E:\\", "local"),
        # UNC and extended-length paths
        (r"\\server\share\repo", "local"),
        (r"\\server\share\team tools\repo", "local"),
        (r"\\?\C:\foo", "local"),
        (r"\\?\C:\Program Files\repo", "local"),
        # Backslash-relative and rooted paths
        (r".\repo", "local"),
        (r"..\repo", "local"),
        (r"~\repo", "local"),
        (r"\repo", "local"),
        (r".\my repo", "local"),
        (r"..\Program Files\tool", "local"),
        (r"~\my tools\plugin", "local"),
        # POSIX local paths
        ("/opt/repo", "local"),
        ("/path/with spaces", "local"),
        ("./repo", "local"),
        ("../repo", "local"),
        ("~/repo", "local"),
        (".", "local"),
        ("..", "local"),
        ("~", "local"),
        # Git URLs, SCP, GitHub, PyPI packages
        ("https://github.com/xu-hao/gardenia.git", "git"),
        ("git+https://github.com/xu-hao/gardenia.git", "git"),
        ("git+ssh://git@github.com/xu-hao/gardenia.git", "git"),
        ("file:///C:/repos/gardenia", "git"),
        ("git@github.com:xu-hao/gardenia.git", "scp"),
        ("user@host:C:\\repos\\gardenia", "scp"),
        ("xu-hao/gardenia", "github"),
        ("howhard", "package"),
        ("my-tool[extra]>=1.0", "package"),
        # Invalid sources
        ("", None),
        ("   ", None),
        (r"-C:\foo", None),
        ("-rf", None),
        ("bad\npath", None),
        ("bad\x00path", None),
        ("not a package", None),
    ],
)
def test_classify_source_windows_and_posix(source: str, expected: str | None) -> None:
    assert classify_source(source) == expected


def test_is_windows() -> None:
    assert is_windows("win32") is True
    assert is_windows("linux") is False
    assert is_windows("darwin") is False


def test_effective_home_resolution(tmp_path: Path) -> None:
    win_env = {
        "USERPROFILE": r"C:\Users\alice",
        "HOMEDRIVE": "D:",
        "HOMEPATH": r"\Users\bob",
        "HOME": "/home/ignored",
    }
    assert effective_home(win_env, platform="win32") == Path(r"C:\Users\alice")
    assert effective_home(win_env, platform="linux") == Path("/home/ignored")

    drive_env = {"HOMEDRIVE": "D:", "HOMEPATH": r"\Users\bob", "HOME": "/home/fallback"}
    assert effective_home(drive_env, platform="win32") == Path(r"D:\Users\bob")

    incomplete_drive = {"HOMEDRIVE": "D:", "HOME": str(tmp_path / "home")}
    assert effective_home(incomplete_drive, platform="win32") == tmp_path / "home"
    assert effective_home({}, platform="win32") == Path.home()
    assert effective_home({}, platform="linux") == Path.home()


def test_expand_user_path_windows_and_posix(tmp_path: Path) -> None:
    home = tmp_path / "winhome"
    env = {"USERPROFILE": str(home), "HOME": str(tmp_path / "posixhome")}

    assert expand_user_path("~", env, platform="win32") == home
    assert expand_user_path("~/sub/dir", env, platform="win32") == home / "sub" / "dir"
    assert expand_user_path(r"~\sub\dir", env, platform="win32") == home / "sub" / "dir"
    assert expand_user_path(r"~\Program Files\tool", env, platform="win32") == home / "Program Files" / "tool"
    assert expand_user_path("~other", env, platform="win32") == Path("~other")
    assert expand_user_path(r"C:\abs\path", env, platform="win32") == Path(r"C:\abs\path")

    # POSIX only expands ~ and ~/..., never ~\...
    assert expand_user_path("~", env, platform="linux") == tmp_path / "posixhome"
    assert expand_user_path("~/sub/dir", env, platform="linux") == tmp_path / "posixhome" / "sub" / "dir"
    assert expand_user_path(r"~\sub\dir", env, platform="linux") == Path(r"~\sub\dir")


def test_root_helpers_windows_and_posix(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    win_home = tmp_path / "winhome"
    posix_home = tmp_path / "posixhome"
    base_env = {"USERPROFILE": str(win_home), "HOME": str(posix_home)}

    # config_root
    assert config_root(base_env, platform="win32") == win_home / "AppData" / "Roaming"
    assert config_root({**base_env, "APPDATA": r"C:\Roaming"}, platform="win32") == Path(r"C:\Roaming")
    assert config_root({**base_env, "APPDATA": r"C:\Roaming", "XDG_CONFIG_HOME": r"C:\XdgCfg"}, platform="win32") == Path(
        r"C:\XdgCfg"
    )
    assert config_root({**base_env, "APPDATA": r"C:\Roaming"}, platform="linux") == posix_home / ".config"
    assert config_root({**base_env, "XDG_CONFIG_HOME": str(tmp_path / "xdg-cfg")}, platform="linux") == tmp_path / "xdg-cfg"

    # data_root
    assert data_root(base_env, platform="win32") == win_home / "AppData" / "Local"
    assert data_root({**base_env, "LOCALAPPDATA": r"C:\Local"}, platform="win32") == Path(r"C:\Local")
    assert data_root({**base_env, "LOCALAPPDATA": r"C:\Local", "XDG_DATA_HOME": "relative/data"}, platform="win32") == Path(
        r"C:\Local"
    )
    assert data_root({**base_env, "LOCALAPPDATA": r"C:\Local", "XDG_DATA_HOME": r"C:\XdgData"}, platform="win32") == Path(
        r"C:\XdgData"
    )
    assert data_root({**base_env, "LOCALAPPDATA": r"C:\Local"}, platform="linux") == posix_home / ".local" / "share"
    assert data_root({**base_env, "XDG_DATA_HOME": "relative"}, platform="linux") == posix_home / ".local" / "share"

    # state_root
    assert state_root(base_env, platform="win32") == win_home / "AppData" / "Local"
    assert state_root({**base_env, "LOCALAPPDATA": r"C:\Local"}, platform="win32") == Path(r"C:\Local")
    assert state_root({**base_env, "LOCALAPPDATA": r"C:\Local", "XDG_STATE_HOME": r"C:\XdgState"}, platform="win32") == Path(
        r"C:\XdgState"
    )
    assert state_root({**base_env, "LOCALAPPDATA": r"C:\Local"}, platform="linux") == posix_home / ".local" / "state"

    # temp_root on Windows never probes /var/tmp and follows TEMP -> TMP -> TMPDIR
    orig_access = os.access

    def guarded_access(path: Any, mode: int) -> bool:
        assert str(path) != "/var/tmp", "Windows temp_root must never probe /var/tmp"
        return orig_access(path, mode)

    monkeypatch.setattr(os, "access", guarded_access)
    assert temp_root({"TEMP": r"C:\Temp", "TMP": r"C:\Tmp", "TMPDIR": r"C:\TmpDir"}, platform="win32") == Path(r"C:\Temp")
    assert temp_root({"TEMP": "", "TMP": r"C:\Tmp", "TMPDIR": r"C:\TmpDir"}, platform="win32") == Path(r"C:\Tmp")
    assert temp_root({"TMPDIR": r"C:\TmpDir"}, platform="win32") == Path(r"C:\TmpDir")
    assert temp_root({}, platform="win32") == Path(models_mod.tempfile.gettempdir())


def test_shell_quoting_and_outside_repo_cwd() -> None:
    argv = ["claude", "plugin", "marketplace", "add", r"C:\Program Files\O'Brien\plugin", "agrein@agrein"]
    assert format_shell_command(argv, platform="linux") == shlex.join(argv)
    assert quote_shell_arg("a b", platform="linux") == shlex.quote("a b")

    win_cmd = format_shell_command(argv, platform="win32")
    assert win_cmd == r"claude plugin marketplace add 'C:\Program Files\O''Brien\plugin' agrein@agrein"
    quoted_exe_cmd = format_shell_command(
        [r"C:\Program Files\O'Brien\agy.exe", "plugin", "install", r"C:\my plugins\demo"],
        platform="win32",
    )
    assert quoted_exe_cmd == r"& 'C:\Program Files\O''Brien\agy.exe' plugin install 'C:\my plugins\demo'"
    assert format_shell_command([], platform="win32") == ""
    assert quote_shell_arg("", platform="win32") == "''"
    assert quote_shell_arg(r"C:\Users\alice\.codex", platform="win32") == r"C:\Users\alice\.codex"
    assert quote_shell_arg("a&b|c$d", platform="win32") == "'a&b|c$d'"
    assert quote_shell_arg("%PATH%", platform="win32") == "'%PATH%'"

    assert outside_repo_cwd(platform="linux") == "/"
    win_cwd = outside_repo_cwd(platform="win32")
    assert win_cwd.endswith("\\")
    assert PureWindowsPath(win_cwd).is_absolute()


def test_quote_cmd_arg_and_prepare_windows_cmd_argv() -> None:
    assert quote_cmd_arg("") == '""'
    assert quote_cmd_arg("--version") == "--version"
    assert quote_cmd_arg(r"C:\bin\tool.cmd") == r"C:\bin\tool.cmd"
    assert quote_cmd_arg("hello world") == '"hello world"'
    assert quote_cmd_arg(r"C:\dir\\") == r"C:\dir\\"
    assert quote_cmd_arg(r"C:\my dir\\") == r'"C:\my dir\\\\"'
    assert quote_cmd_arg('a"b') == r'"a"\^^^""b"'
    assert quote_cmd_arg("%OS%") == '^%"OS"^%'
    assert quote_cmd_arg("a!b") == '"a"^^!"b"'
    assert quote_cmd_arg("a&b|c^d<e>f(g)h") == '"a&b|c^d<e>f(g)h"'

    cmdline = _prepare_windows_cmd_argv(
        [r"C:\Program Files\tool.cmd", "hello world", 'a"b', "%OS%", "a&b|c!d"],
        comspec=r"C:\Windows\System32\cmd.exe",
    )
    assert cmdline.startswith(r'C:\Windows\System32\cmd.exe /d /s /c "')
    assert cmdline.endswith('"')
    assert r'"C:\Program Files\tool.cmd"' in cmdline


def test_run_cmd_windows_path_pathext_and_batch_dispatch_simulated(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(models_mod.sys, "platform", "win32")
    # Ambient PATHEXT includes .EXE, while env["PATHEXT"] will restrict to .CMD.
    monkeypatch.setenv("PATHEXT", ".EXE;.CMD")
    only_exe_dir = tmp_path / "only-exe"
    only_exe_dir.mkdir()
    exe_file = only_exe_dir / "tool.exe"
    exe_file.write_text("", encoding="utf-8")
    exe_file.chmod(0o755)

    both_dir = tmp_path / "both"
    both_dir.mkdir()
    for name in ("tool.exe", "tool.cmd", "native.exe"):
        entry = both_dir / name
        entry.write_text("", encoding="utf-8")
        entry.chmod(0o755)

    calls: list[tuple[Any, dict[str, Any]]] = []

    def fake_subprocess_run(args: Any, **kwargs: Any) -> subprocess.CompletedProcess[str]:
        calls.append((args, kwargs))
        return subprocess.CompletedProcess(args=args, returncode=0, stdout="ok", stderr="")

    monkeypatch.setattr(models_mod.subprocess, "run", fake_subprocess_run)

    # Excluded .exe must NEVER be resolved when env["PATHEXT"] == ".CMD", even if ambient os.environ["PATHEXT"] has .EXE.
    excluded = run_cmd(["tool", "--version"], env={"PATH": str(only_exe_dir), "PATHEXT": ".CMD"})
    assert excluded.ok is False and excluded.missing is True and calls == []

    # Matching .cmd in both_dir resolves ahead of .exe when env["PATHEXT"] == ".CMD;.EXE" and uses cmd.exe wrapper.
    res_cmd = run_cmd(
        ["tool", "a b", "x&y%OS%"],
        env={"PATH": str(both_dir), "PATHEXT": ".CMD;.EXE", "COMSPEC": r"C:\Windows\System32\cmd.exe"},
    )
    assert res_cmd.ok is True
    assert isinstance(calls[-1][0], str)
    expected_prefix = f'C:\\Windows\\System32\\cmd.exe /d /s /c "{both_dir / "tool.cmd"} '
    assert calls[-1][0].lower().startswith(expected_prefix.lower())
    assert calls[-1][1]["executable"] == r"C:\Windows\System32\cmd.exe"

    # When PATHEXT is omitted from env, default .COM;.EXE;.BAT;.CMD resolves native.exe cleanly.
    res_exe = run_cmd(["native", "--version"], env={"PATH": str(both_dir)})
    assert res_exe.ok is True
    assert isinstance(calls[-1][0], list)
    assert calls[-1][0][0].lower() == str(both_dir / "native.exe").lower()
    assert calls[-1][0][1:] == ["--version"]
    assert "executable" not in calls[-1][1]


@pytest.mark.skipif(sys.platform != "win32", reason="Windows-only native PATHEXT isolation test")
def test_run_cmd_windows_pathext_excludes_ambient_extensions(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("PATHEXT", ".COM;.EXE;.BAT;.CMD")
    only_exe_dir = tmp_path / "only-exe"
    only_exe_dir.mkdir()
    shutil.copy2(sys.executable, only_exe_dir / "tool.exe")

    excluded = run_cmd(["tool", "-c", "print('ran')"], env={"PATH": str(only_exe_dir), "PATHEXT": ".CMD"})
    assert excluded.ok is False
    assert excluded.missing is True

    both_dir = tmp_path / "both"
    both_dir.mkdir()
    shutil.copy2(sys.executable, both_dir / "tool.exe")
    (both_dir / "tool.cmd").write_text("@echo off\r\necho from-cmd\r\n", encoding="utf-8")

    selected = run_cmd(["tool"], env={**os.environ, "PATH": str(both_dir), "PATHEXT": ".CMD"})
    assert selected.ok is True, selected.stderr
    assert selected.stdout.strip() == "from-cmd"


@pytest.mark.skipif(sys.platform != "win32", reason="Windows-only native .cmd/.bat launcher execution test")
@pytest.mark.parametrize("ext", [".cmd", ".bat"])
def test_run_cmd_windows_batch_launcher_roundtrip(tmp_path: Path, ext: str) -> None:
    bin_dir = tmp_path / "my bin"
    bin_dir.mkdir()
    launcher = bin_dir / f"echo args{ext}"
    launcher.write_text(
        f'@echo off\r\n"{sys.executable}" -c "import json, sys; print(json.dumps(sys.argv[1:]))" %*\r\n',
        encoding="utf-8",
    )
    env = {**os.environ, "PATH": str(bin_dir), "GARDENIA_TEST_VAR": "EXPANDED"}
    payload = [
        "hello world",
        "",
        'say "hi"',
        r"C:\dir with space\\",
        "a&b|c^d<e>f(g)h",
        "%GARDENIA_TEST_VAR%",
        "!GARDENIA_TEST_VAR!",
        "semi;colon,comma=eq",
    ]
    result = run_cmd(["echo args", *payload], env=env)
    assert result.ok is True, result.stderr
    assert json.loads(result.stdout) == payload


@pytest.mark.skipif(sys.platform != "win32", reason="Windows-only PATH isolation test")
def test_run_cmd_windows_does_not_leak_parent_path(tmp_path: Path) -> None:
    empty_bin = tmp_path / "empty-bin"
    empty_bin.mkdir()
    # Even when cmd.exe or git exists on parent PATH, an isolated PATH must not find it.
    result = run_cmd(["where", "cmd"], env={"PATH": str(empty_bin)})
    assert result.ok is False
    assert result.missing is True


def test_clients_windows_roots_and_refusal_stripping(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    home = tmp_path / "winhome"
    assert _codex_home({}, home, platform="win32") == home / ".codex"
    assert _codex_home({"CODEX_HOME": r"C:\custom\codex"}, home, platform="win32") == Path(r"C:\custom\codex")
    assert ADAPTERS["claude"].instructions_file({}, home, platform="win32") == home / ".claude" / "CLAUDE.md"
    assert ADAPTERS["claude"].instructions_file(
        {"CLAUDE_CONFIG_DIR": r"C:\custom\claude"}, home, platform="win32"
    ) == Path(r"C:\custom\claude") / "CLAUDE.md"

    monkeypatch.chdir(tmp_path)
    assert _codex_home({"CODEX_HOME": "rel-codex"}, home, platform="win32") == tmp_path / "rel-codex"
    assert (
        ADAPTERS["claude"].instructions_file({"CLAUDE_CONFIG_DIR": "rel-claude"}, home, platform="win32")
        == tmp_path / "rel-claude" / "CLAUDE.md"
    )

    # _refusal_in strips both / and \ prefixes from reported refusal errors.
    trial = tmp_path / "trial"
    trial.mkdir()
    source_dir = tmp_path / "src-plugin"
    source_dir.mkdir()
    plugin = PluginSpec(name="demo", source=str(source_dir))

    seen_cwds: list[Any] = []

    def fake_run_cmd(command: list[str], **kwargs: Any) -> CommandResult:
        seen_cwds.append(kwargs.get("cwd"))
        if command[1:4] == ["plugin", "marketplace", "list"]:
            return CommandResult(
                ok=True,
                returncode=0,
                stdout=json.dumps([{"name": f"gardenia-trial-{trial.name.removeprefix('.trial-')}"}]),
                stderr="",
            )
        if command[1:4] == ["plugin", "marketplace", "add"] and command[-1].endswith("empty"):
            return CommandResult(ok=True, returncode=0, stdout="", stderr="")
        if command[1:4] == ["plugin", "marketplace", "add"]:
            cfg_dir = trial / "CLAUDE_CONFIG_DIR"
            return CommandResult(
                ok=False,
                returncode=1,
                stdout="",
                stderr=f"bad {source_dir}\\file.json and {cfg_dir}/settings.json",
            )
        return CommandResult(ok=True, returncode=0, stdout="", stderr="")

    monkeypatch.setattr(models_mod.sys, "platform", "win32")
    monkeypatch.setattr(clients_mod, "run_cmd", fake_run_cmd)
    monkeypatch.setattr(ADAPTERS["claude"], "_trial_marker", lambda *_a, **_kw: True)
    monkeypatch.setattr(ADAPTERS["claude"], "_trial_commands", lambda _p: [["claude", "plugin", "marketplace", "add", str(source_dir)]])
    refused = ADAPTERS["claude"]._refusal_in(trial, plugin, {})
    assert refused == "bad file.json and settings.json"
    expected_cwd = outside_repo_cwd(platform="win32")
    assert seen_cwds and all(cwd == expected_cwd for cwd in seen_cwds)


def test_clients_powershell_remediation_vs_posix_identity() -> None:
    ssh_plugin = PluginSpec(name="hotgate", source="git@github.com:example-owner/hotgate.git")
    space_plugin = PluginSpec(name="localmod", source=r"C:\Program Files\O'Brien\localmod")
    gh_plugin = PluginSpec(name="agrein", source="xu-hao/agrein")

    # POSIX output stays byte-identical to shlex.quote / && / mktemp -d.
    assert ADAPTERS["claude"].install_remediation(gh_plugin, platform="linux") == (
        "claude plugin marketplace add xu-hao/agrein && claude plugin install agrein@agrein --scope user"
    )
    assert ADAPTERS["claude"].upgrade_remediation(gh_plugin, platform="linux") == (
        "claude plugin marketplace update agrein && claude plugin update agrein@agrein --scope user"
    )
    assert ADAPTERS["codex"].install_remediation(gh_plugin, platform="linux") == (
        "codex plugin marketplace add xu-hao/agrein && codex plugin add agrein@agrein"
    )
    assert ADAPTERS["codex"].upgrade_remediation(gh_plugin, platform="linux") == (
        "codex plugin marketplace upgrade agrein && codex plugin add agrein@agrein"
    )
    assert ADAPTERS["agy"].install_remediation(gh_plugin, platform="linux") == (
        "agy plugin install https://github.com/xu-hao/agrein"
    )
    assert ADAPTERS["agy"].upgrade_remediation(gh_plugin, platform="linux") == (
        "agy plugin uninstall agrein && agy plugin install https://github.com/xu-hao/agrein"
    )
    posix_staged = _agy_staged_remediation(ssh_plugin, refresh=True, platform="linux")
    assert "mktemp -d" in posix_staged and "trap 'rm -rf" in posix_staged

    # Windows output uses PowerShell quoting and $LASTEXITCODE / try-finally staging.
    assert ADAPTERS["claude"].install_remediation(space_plugin, platform="win32") == (
        "claude plugin marketplace add 'C:\\Program Files\\O''Brien\\localmod'; "
        "if ($LASTEXITCODE -eq 0) { claude plugin install localmod@localmod --scope user }"
    )
    assert ADAPTERS["claude"].upgrade_remediation(gh_plugin, platform="win32") == (
        "claude plugin marketplace update agrein; "
        "if ($LASTEXITCODE -eq 0) { claude plugin update agrein@agrein --scope user }"
    )
    assert ADAPTERS["codex"].install_remediation(space_plugin, platform="win32") == (
        "codex plugin marketplace add 'C:\\Program Files\\O''Brien\\localmod'; "
        "if ($LASTEXITCODE -eq 0) { codex plugin add localmod@localmod }"
    )
    assert ADAPTERS["agy"].install_remediation(space_plugin, platform="win32") == (
        "agy plugin install 'C:\\Program Files\\O''Brien\\localmod'"
    )
    assert ADAPTERS["agy"].upgrade_remediation(space_plugin, platform="win32") == (
        "agy plugin uninstall localmod; "
        "if ($LASTEXITCODE -eq 0) { agy plugin install 'C:\\Program Files\\O''Brien\\localmod' }"
    )

    win_staged_install = _agy_staged_remediation(ssh_plugin, refresh=False, platform="win32")
    win_staged_upgrade = _agy_staged_remediation(ssh_plugin, refresh=True, platform="win32")
    for staged in (win_staged_install, win_staged_upgrade):
        assert "[System.IO.Path]::GetTempPath()" in staged
        assert "New-Item -ItemType Directory" in staged
        assert "try {" in staged
        assert "git clone --depth 1 git@github.com:example-owner/hotgate.git" in staged
        assert "agy plugin install" in staged
        assert "finally { Remove-Item -Recurse -Force" in staged
        assert "mktemp -d" not in staged
    assert "agy plugin uninstall hotgate" not in win_staged_install
    assert "agy plugin uninstall hotgate" in win_staged_upgrade


@pytest.mark.skipif(sys.platform != "win32", reason="Windows-only PowerShell syntax verification")
def test_clients_powershell_remediation_parses_cleanly() -> None:
    ps = shutil.which("powershell.exe") or shutil.which("pwsh")
    if ps is None:
        pytest.skip("powershell not found")
    ssh_plugin = PluginSpec(name="hotgate", source="git@github.com:example-owner/hotgate.git")
    space_plugin = PluginSpec(name="localmod", source=r"C:\Program Files\O'Brien\localmod")
    scripts = [
        ADAPTERS["claude"].install_remediation(space_plugin, platform="win32"),
        ADAPTERS["claude"].upgrade_remediation(space_plugin, platform="win32"),
        ADAPTERS["codex"].install_remediation(space_plugin, platform="win32"),
        ADAPTERS["codex"].upgrade_remediation(space_plugin, platform="win32"),
        ADAPTERS["agy"].install_remediation(space_plugin, platform="win32"),
        ADAPTERS["agy"].upgrade_remediation(space_plugin, platform="win32"),
        _agy_staged_remediation(ssh_plugin, refresh=False, platform="win32"),
        _agy_staged_remediation(ssh_plugin, refresh=True, platform="win32"),
    ]
    for script in scripts:
        checker = (
            "$errs = $null; "
            f"[void][System.Management.Automation.Language.Parser]::ParseInput({json.dumps(script)}, [ref]$null, [ref]$errs); "
            "if ($errs.Count -gt 0) { $errs | ForEach-Object { $_.Message }; exit 1 }"
        )
        proc = subprocess.run([ps, "-NoProfile", "-Command", checker], capture_output=True, text=True, check=False)
        assert proc.returncode == 0, f"{script!r} failed PowerShell parse: {proc.stderr} {proc.stdout}"


@pytest.mark.skipif(sys.platform != "win32", reason="Windows-only PowerShell execution verification")
def test_format_shell_command_executes_in_powershell_with_quoted_exe(tmp_path: Path) -> None:
    ps = shutil.which("powershell.exe") or shutil.which("pwsh")
    if ps is None:
        pytest.skip("powershell not found")
    tool_dir = tmp_path / "Program Files" / "O'Brien"
    tool_dir.mkdir(parents=True)
    launcher = tool_dir / "echo args.cmd"
    launcher.write_text(
        f'@echo off\r\n"{sys.executable}" -c "import json, sys; print(json.dumps(sys.argv[1:]))" %*\r\n',
        encoding="utf-8",
    )
    formatted = format_shell_command([str(launcher), "hello world", r"C:\my plugins\demo"], platform="win32")
    assert formatted.startswith("& '")
    proc = subprocess.run([ps, "-NoProfile", "-Command", formatted], capture_output=True, text=True, check=False)
    assert proc.returncode == 0, proc.stderr
    assert json.loads(proc.stdout) == ["hello world", r"C:\my plugins\demo"]


def test_cli_format_actions_human_windows_and_posix() -> None:
    actions = [
        {
            "status": "failed",
            "component": "agy:demo",
            "description": "Install Antigravity plugin 'demo'.",
            "command": [r"C:\Program Files\O'Brien\agy.exe", "plugin", "install", r"C:\my plugins\demo"],
            "recovery": [
                r"& 'C:\Program Files\O''Brien\agy.exe' plugin install 'C:\my plugins\demo'",
                r"& 'C:\Program Files\O''Brien\agy.exe' plugin disable demo",
            ],
        }
    ]
    win_lines = cli_mod._format_actions_human("Host setup", actions, dry_run=False, platform="win32")
    assert "$ & 'C:\\Program Files\\O''Brien\\agy.exe' plugin install 'C:\\my plugins\\demo'" in win_lines[1]
    assert "another setup run would leave the plugin enabled:" in win_lines[2]

    # Also test &'...' (without space after &) and double-quoted trailing-backslash recovery line.
    no_space_actions = [
        {
            "status": "failed",
            "component": "agy:demo",
            "description": "Install Antigravity plugin 'demo'.",
            "command": ["agy", "plugin", "install", "demo"],
            "recovery": [r"&'C:\Program Files\agy.exe' plugin disable demo"],
        }
    ]
    no_space_lines = cli_mod._format_actions_human("Host setup", no_space_actions, dry_run=False, platform="win32")
    assert "another setup run would leave the plugin enabled:" in no_space_lines[2]

    # Also test double-quoted trailing-backslash recovery line (would fail shlex.split posix=True).
    trailing_actions = [
        {
            "status": "failed",
            "component": "claude:demo",
            "description": "Install Claude plugin 'demo'.",
            "command": ["claude", "plugin", "install", "demo@demo", "--scope", "user"],
            "recovery": [
                r'"C:\bin\" plugin disable demo@demo --scope user',
            ],
        }
    ]
    trailing_lines = cli_mod._format_actions_human("Host setup", trailing_actions, dry_run=False, platform="win32")
    assert "another setup run would leave the plugin enabled:" in trailing_lines[2]

    # Non-disable recovery uses standard message.
    normal_actions = [
        {
            "status": "failed",
            "component": "claude:demo",
            "description": "Install Claude plugin 'demo'.",
            "command": ["claude", "plugin", "install", "demo@demo"],
            "recovery": [r"'C:\Program Files\claude.cmd' plugin install demo@demo"],
        }
    ]
    normal_lines = cli_mod._format_actions_human("Host setup", normal_actions, dry_run=False, platform="win32")
    assert "Run 'gardenia host setup' again, or run what is left:" in normal_lines[2]

    # POSIX output keeps shlex.join / shlex.split semantics.
    posix_actions = [
        {
            "status": "planned",
            "component": "claude:demo",
            "description": "Add marketplace.",
            "command": ["claude", "plugin", "marketplace", "add", "/tmp/my dir"],
        }
    ]
    posix_lines = cli_mod._format_actions_human("Host setup", posix_actions, dry_run=True, platform="linux")
    assert posix_lines[0] == "[dry-run] Host setup:"
    assert "$ claude plugin marketplace add '/tmp/my dir'" in posix_lines[1]
