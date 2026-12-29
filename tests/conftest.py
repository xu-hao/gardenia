"""Hermetic test fixtures for gardenia (never touches real HOME or live host state)."""

from __future__ import annotations

import json
import os
from pathlib import Path
import shutil
import stat
import subprocess
import sys
import textwrap
from typing import Any

import pytest


@pytest.fixture(autouse=True)
def _no_codex_home_from_the_shell(monkeypatch: pytest.MonkeyPatch) -> None:
    """Drop CODEX_HOME from every test process, so a developer's shell cannot point Codex's cache elsewhere."""

    monkeypatch.delenv("CODEX_HOME", raising=False)


def write_executable(path: Path, content: str) -> Path:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(content, encoding="utf-8", newline="\n")
    path.chmod(path.stat().st_mode | stat.S_IXUSR | stat.S_IXGRP | stat.S_IXOTH)
    return path


_WINDOWS_RUNTIME_ENV_KEYS = ("SYSTEMROOT", "WINDIR", "COMSPEC", "PATHEXT")
_REAL_GIT = shutil.which("git")


def _escape_batch(value: str) -> str:
    return value.replace("%", "%%")


def _write_windows_cmd_wrapper(path: Path, command: str) -> Path:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_bytes(f"@echo off\r\n{command}\r\n".encode("utf-8"))
    return path


def remove_shim(bin_dir: Path, name: str) -> None:
    """Remove a shim (or wrapper) from ``bin_dir`` across POSIX and Windows."""

    for candidate in (
        bin_dir / name,
        bin_dir / f"{name}.cmd",
        bin_dir / f"{name}.bat",
        bin_dir / f"{name}.exe",
        bin_dir / f"{name}.py",
    ):
        candidate.unlink(missing_ok=True)


def make_isolated_env(tmp_path: Path) -> tuple[dict[str, str], Path, Path]:
    """Build a strictly isolated (env, home_dir, bin_dir) with zero host tool leakage."""

    home = tmp_path / "home"
    home.mkdir(parents=True, exist_ok=True)
    bin_dir = tmp_path / "bin"
    bin_dir.mkdir(parents=True, exist_ok=True)

    # Expose only git inside bin_dir so real agrein/howhard/agr/agc/portula/agy/claude/codex/uv/pipx never leak.
    git_real = shutil.which("git") or _REAL_GIT
    assert git_real is not None, "git must be installed on the test machine"
    if os.name == "nt":
        git_cmd = bin_dir / "git.cmd"
        if not git_cmd.exists():
            _write_windows_cmd_wrapper(git_cmd, f'"{_escape_batch(git_real)}" %*')
    else:
        git_link = bin_dir / "git"
        if not git_link.exists():
            git_link.symlink_to(git_real)

    env = {
        "HOME": str(home),
        "XDG_CONFIG_HOME": str(home / ".config"),
        "XDG_STATE_HOME": str(home / ".local" / "state"),
        "PATH": str(bin_dir),
        "GIT_CONFIG_NOSYSTEM": "1",
        "GIT_CONFIG_GLOBAL": str(home / ".gitconfig"),
        "LANG": "C.UTF-8",
        "LC_ALL": "C.UTF-8",
    }
    if os.name == "nt":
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
        for key in _WINDOWS_RUNTIME_ENV_KEYS:
            value = os.environ.get(key)
            if value is not None:
                env[key] = value
    return env, home, bin_dir


def make_python_shim(bin_dir: Path, name: str, body: str, *, log_path: Path | None = None) -> Path:
    header = f"#!{sys.executable}\n"
    if log_path is not None:
        header += (
            "import json as _json, sys as _sys\n"
            f"with open({str(log_path)!r}, 'a', encoding='utf-8') as _fh:\n"
            "    _fh.write(_json.dumps({'argv': _sys.argv}) + '\\n')\n"
        )
    script = header + textwrap.dedent(body).lstrip()
    if os.name == "nt":
        bin_dir.mkdir(parents=True, exist_ok=True)
        script_path = bin_dir / f"{name}.py"
        script_path.write_text(script, encoding="utf-8")
        return _write_windows_cmd_wrapper(
            bin_dir / f"{name}.cmd",
            f'"{_escape_batch(sys.executable)}" "%~dp0{_escape_batch(name)}.py" %*',
        )
    return write_executable(bin_dir / name, script)


# The fake claude, agy, and codex CLIs answer their plugin lists from state files in the test home. When REFRESH is
# true, a successful refresh brings the agrein copy to RELEASED: claude plugin update, codex plugin add, and agy
# uninstall followed by install. 0.9.0 is the first agrein release that no longer calls its CLI.
AGREIN_RELEASED = "0.9.0"

CLAUDE_SHIM = """
import json
import sys
from pathlib import Path

STATE = Path(__STATE__)
BEHAVIOR = Path(__BEHAVIOR__)
RELEASED = __RELEASED__
REFRESH = __REFRESH__
__PLUGIN_LIST_ANSWER__
args = sys.argv[1:]
if "--version" in sys.argv:
    print("2.1.353 (Claude Code)")
    sys.exit(0)
state = json.loads(STATE.read_text(encoding="utf-8"))
if args[:2] == ["plugin", "list"]:
    answer_plugin_list(args, json.dumps(state["plugins"]))
if REFRESH and args[:2] == ["plugin", "update"] and "--scope" in args:
    scope = args[args.index("--scope") + 1]
    for item in state["plugins"]:
        if item.get("id") == args[2] and item.get("scope") == scope and args[2] in RELEASED:
            item["version"] = RELEASED[args[2]]
    STATE.write_text(json.dumps(state), encoding="utf-8")
sys.exit(0)
"""

AGY_SHIM = """
import json
import sys
from pathlib import Path

STATE = Path(__STATE__)
BEHAVIOR = Path(__BEHAVIOR__)
RELEASED = __RELEASED__
REFRESH = __REFRESH__
__PLUGIN_LIST_ANSWER__
args = sys.argv[1:]
if "--version" in sys.argv:
    print("1.6.1")
    sys.exit(0)
state = json.loads(STATE.read_text(encoding="utf-8"))
if args[:2] == ["plugin", "list"]:
    answer_plugin_list(args, json.dumps(state["plugins"]))
if REFRESH and args[:2] == ["plugin", "uninstall"] and len(args) == 3:
    state["plugins"] = [item for item in state["plugins"] if item.get("name") != args[2]]
    state["pending"] = [args[2]]
    STATE.write_text(json.dumps(state), encoding="utf-8")
elif REFRESH and args[:2] == ["plugin", "install"] and state["pending"]:
    name = state["pending"].pop()
    state["plugins"].append({"name": name, "enabled": True, "version": RELEASED.get(name)})
    STATE.write_text(json.dumps(state), encoding="utf-8")
sys.exit(0)
"""

# How a fake client answers its plugin list. Each call reads the behavior file in the test home (set_plugin_list_mode):
# "list" prints the listing, "garbage" prints text that is not JSON, "wrong-shape" prints JSON of the wrong shape,
# "reject" and "fail" exit 1, and any other mode hangs past the timeout the test sets. "flag" answers the form that
# adds --disable remote_plugin, and "plain" answers the plain command.
PLUGIN_LIST_ANSWER = '''
import time

PLUGIN_LIST_ARGS = (["plugin", "list", "--json"], ["plugin", "list", "--json", "--disable", "remote_plugin"])


def answer_plugin_list(args, listing):
    if args not in PLUGIN_LIST_ARGS:
        print("error: unexpected arguments: " + " ".join(args), file=sys.stderr)
        sys.exit(2)
    behavior = json.loads(BEHAVIOR.read_text(encoding="utf-8")) if BEHAVIOR.exists() else {}
    mode = behavior.get("flag" if "--disable" in args else "plain", "list")
    if mode == "list":
        print(listing)
    elif mode == "garbage":
        print("this is not JSON")
    elif mode == "wrong-shape":
        print(json.dumps({"unexpected": True}))
    elif mode == "reject":
        print("error: Unknown feature flag: remote_plugin", file=sys.stderr)
        sys.exit(1)
    elif mode == "fail":
        print("error: plugin list failed", file=sys.stderr)
        sys.exit(1)
    else:
        time.sleep(120)
    sys.exit(0)
'''


CODEX_SHIM = """
import json
import sys
from pathlib import Path

LISTING = Path(__LISTING__)
BEHAVIOR = Path(__BEHAVIOR__)
RELEASED = __RELEASED__
REFRESH = __REFRESH__
__PLUGIN_LIST_ANSWER__
args = sys.argv[1:]
if "--version" in sys.argv:
    print("codex-cli 0.177.4")
    sys.exit(0)
if args[:2] == ["plugin", "list"]:
    answer_plugin_list(args, LISTING.read_text(encoding="utf-8"))
if REFRESH and args[:2] == ["plugin", "add"] and len(args) == 3 and args[2] in RELEASED:
    payload = json.loads(LISTING.read_text(encoding="utf-8"))
    name, _, marketplace = args[2].partition("@")
    others = [item for item in payload["installed"] if item["pluginId"] != args[2]]
    entry = {"pluginId": args[2], "name": name, "marketplaceName": marketplace, "version": RELEASED[args[2]]}
    payload["installed"] = [*others, {**entry, "installed": True, "enabled": True}]
    LISTING.write_text(json.dumps(payload), encoding="utf-8")
sys.exit(0)
"""



def install_healthy_host_shims(
    bin_dir: Path,
    home: Path,
    *,
    agrein_ver: str = "0.9.0",
    agrein_client_vers: dict[str, str | None] | None = None,
    agrein_disabled: tuple[str, ...] = (),
    agrein_claude_entries: list[dict[str, Any]] | None = None,
    agrein_cli_ver: str | None = None,
    howhard_ver: str = "7.3.3",
    agr_ver: str = "0.18.1",
    agc_ver: str = "0.10.1",
    portula_ver: str = "0.4.0",
    tmux_installed: bool = True,
    zellij_ver: str | None = "0.44.0",
    broker_mode: str = "cgroup-v2",
    agy_plugins: list[dict[str, Any]] | None = None,
    claude_plugins: list[dict[str, Any]] | None = None,
    codex_versions: dict[str, str] | None = None,
    codex_enabled: dict[str, bool] | None = None,
    log_path: Path | None = None,
    refresh_applies: bool = True,
) -> None:
    """Populate fake host CLI shims and Codex config/cache inside tmp_path.

    ``agrein_ver`` is the version of the plugin-only agrein plugin; the agrein CLI is a leftover of
    agrein 0.8.0 and earlier, so it exists only when ``agrein_cli_ver`` names its version.
    ``agrein_client_vers`` overrides the plugin version per client (``codex``, ``claude``, ``agy``), with
    ``None`` meaning not installed there, and ``agrein_disabled`` lists the clients where it is disabled.
    ``agrein_claude_entries`` replaces the Claude Code agrein entry with these entries, which may differ in
    ``id``, ``scope`` (``user``, ``project``, ``local``, ``managed``, or ``None`` to leave the key out),
    ``version``, ``enabled``, and ``projectPath``.
    """

    def agrein_on(client: str) -> str | None:
        return (agrein_client_vers or {}).get(client, agrein_ver)

    if agrein_cli_ver is not None:
        make_python_shim(
            bin_dir,
            "agrein",
            f"""
            import sys
            if "--version" in sys.argv:
                print("agrein {agrein_cli_ver}")
                sys.exit(0)
            sys.exit(0)
            """,
            log_path=log_path,
        )

    make_python_shim(
        bin_dir,
        "portula",
        f"""
        import sys
        if "--version" in sys.argv:
            print("portula {portula_ver}")
            sys.exit(0)
        sys.exit(0)
        """,
        log_path=log_path,
    )

    if tmux_installed:
        make_python_shim(
            bin_dir,
            "tmux",
            """
            import sys
            if "-V" in sys.argv or "--version" in sys.argv:
                print("tmux 3.4")
                sys.exit(0)
            sys.exit(0)
            """,
            log_path=log_path,
        )

    if zellij_ver is not None:
        make_python_shim(
            bin_dir,
            "zellij",
            f"""
            import sys
            if "--version" in sys.argv:
                print("zellij {zellij_ver}")
                sys.exit(0)
            sys.exit(0)
            """,
            log_path=log_path,
        )

    make_python_shim(
        bin_dir,
        "howhard",
        f"""
        import sys
        if "--version" in sys.argv:
            print("howhard {howhard_ver}")
            sys.exit(0)
        sys.exit(0)
        """,
        log_path=log_path,
    )

    make_python_shim(
        bin_dir,
        "agr",
        f"""
        import json, sys
        if "--version" in sys.argv:
            print("agr {agr_ver}")
            sys.exit(0)
        if sys.argv[1:4] == ["prices", "pending", "--json"]:
            print(json.dumps({{"format": "agroute-price-pending-v1", "pending_count": 0, "price_request": None}}))
            sys.exit(0)
        sys.exit(0)
        """,
        log_path=log_path,
    )

    if broker_mode == "cgroup-v2":
        agc_list_payload: dict[str, Any] = {
            "protocol": 5,
            "broker_pid": 12345,
            "capacities": {"cpu": 8, "jobs": 8, "memory": 17179869184},
            "resource_bindings": {
                "cpu": {"backend": "cgroup-v2", "kind": "cpu", "mode": "required", "unit": "logical-cpu"},
                "memory": {"backend": "cgroup-v2", "kind": "memory", "mode": "required", "unit": "bytes"},
            },
            "active": [],
            "queued": [],
        }
    elif broker_mode == "admission-only":
        agc_list_payload = {
            "protocol": 5,
            "broker_pid": 12345,
            "capacities": {"cpu": 8, "jobs": 8},
            "resource_bindings": {
                "jobs": {"backend": None, "kind": "generic", "mode": "admission-only", "unit": "admission-unit"},
            },
            "active": [],
            "queued": [],
        }
    else:
        agc_list_payload = {}

    if broker_mode in ("cgroup-v2", "admission-only"):
        agc_body = f"""
        import sys
        if "--version" in sys.argv:
            print("agc {agc_ver}")
            sys.exit(0)
        if sys.argv[1:3] == ["--json", "list"]:
            rest = sys.argv[3:]
            if rest:
                if len(rest) == 2 and rest[0] == "--limit":
                    try:
                        limit_val = int(rest[1])
                    except ValueError:
                        limit_val = 0
                    if limit_val <= 0:
                        print("error: limit must be a positive integer", file=sys.stderr)
                        sys.exit(2)
                else:
                    print(f"unexpected args: {{rest}}", file=sys.stderr)
                    sys.exit(2)
            print({json.dumps(json.dumps(agc_list_payload))})
            sys.exit(0)
        sys.exit(0)
        """
    elif broker_mode == "timeout":
        agc_body = f"""
        import sys, time
        if "--version" in sys.argv:
            print("agc {agc_ver}")
            sys.exit(0)
        if sys.argv[1:3] == ["--json", "list"]:
            time.sleep(60)  # Far past the probe's timeout, which kills this process.
            sys.exit(0)
        sys.exit(0)
        """
    else:
        agc_body = f"""
        import sys
        if "--version" in sys.argv:
            print("agc {agc_ver}")
            sys.exit(0)
        if sys.argv[1:3] == ["--json", "list"]:
            print("broker unreachable", file=sys.stderr)
            sys.exit(1)
        sys.exit(0)
        """

    make_python_shim(bin_dir, "agc", agc_body, log_path=log_path)

    agy_agrein = agrein_on("agy")
    default_agy = agy_plugins if agy_plugins is not None else [
        *(
            [{"name": "agrein", "enabled": "agy" not in agrein_disabled, "version": agy_agrein}]
            if agy_agrein is not None
            else []
        ),
        {"name": "agcoord", "enabled": True, "version": agc_ver},
        {"name": "howhard", "enabled": True, "version": howhard_ver},
        {"name": "agroute", "enabled": True, "version": agr_ver},
        {"name": "portula", "enabled": True, "version": portula_ver},
    ]
    agy_state = home / "fake-agy-plugin-list.json"
    agy_state.write_text(json.dumps({"plugins": default_agy, "pending": []}), encoding="utf-8")
    make_python_shim(
        bin_dir,
        "agy",
        AGY_SHIM.replace("__STATE__", repr(str(agy_state)))
        .replace("__BEHAVIOR__", repr(str(plugin_list_behavior_path(home, "agy"))))
        .replace("__PLUGIN_LIST_ANSWER__", PLUGIN_LIST_ANSWER)
        .replace("__RELEASED__", json.dumps({"agrein": AGREIN_RELEASED}))
        .replace("__REFRESH__", repr(refresh_applies)),
        log_path=log_path,
    )

    claude_agrein = agrein_on("claude")
    if agrein_claude_entries is not None:
        claude_agrein_entries = [
            {
                key: value
                for key, value in {"id": "agrein@agrein", "scope": "user", "enabled": True, **entry}.items()
                if not (key == "scope" and value is None)
            }
            for entry in agrein_claude_entries
        ]
    elif claude_agrein is not None:
        claude_agrein_entries = [
            {"id": "agrein@agrein", "version": claude_agrein, "scope": "user", "enabled": "claude" not in agrein_disabled}
        ]
    else:
        claude_agrein_entries = []
    default_claude = claude_plugins if claude_plugins is not None else [
        *claude_agrein_entries,
        {"id": "agcoord@agcoord", "version": agc_ver, "scope": "user", "enabled": True},
        {"id": "howhard@howhard", "version": howhard_ver, "scope": "user", "enabled": True},
        {"id": "agroute@agroute", "version": agr_ver, "scope": "user", "enabled": True},
        {"id": "portula@portula", "version": portula_ver, "scope": "user", "enabled": True},
    ]
    claude_state = home / "fake-claude-plugin-list.json"
    claude_state.write_text(json.dumps({"plugins": default_claude}), encoding="utf-8")
    make_python_shim(
        bin_dir,
        "claude",
        CLAUDE_SHIM.replace("__STATE__", repr(str(claude_state)))
        .replace("__BEHAVIOR__", repr(str(plugin_list_behavior_path(home, "claude"))))
        .replace("__PLUGIN_LIST_ANSWER__", PLUGIN_LIST_ANSWER)
        .replace("__RELEASED__", json.dumps({"agrein@agrein": AGREIN_RELEASED}))
        .replace("__REFRESH__", repr(refresh_applies)),
        log_path=log_path,
    )

    listing = codex_listing_path(home)
    codex_agrein = agrein_on("codex")
    c_versions = codex_versions if codex_versions is not None else {
        **({"agrein": codex_agrein} if codex_agrein is not None else {}),
        "agcoord": agc_ver,
        "howhard": howhard_ver,
        "agroute": agr_ver,
        "portula": portula_ver,
    }
    c_enabled = (
        codex_enabled
        if codex_enabled is not None
        else {pkg: not (pkg == "agrein" and "codex" in agrein_disabled) for pkg in c_versions}
    )
    entries = [
        codex_plugin_entry(f"{pkg}@{pkg}", c_versions.get(pkg), c_enabled.get(pkg, True))
        for pkg in dict.fromkeys([*c_versions, *c_enabled])
    ]
    listing.write_text(json.dumps({"installed": entries, "available": []}), encoding="utf-8")
    for pkg, ver in c_versions.items():
        manifest = home / ".codex" / "plugins" / "cache" / pkg / pkg / ver / "plugin.json"
        manifest.parent.mkdir(parents=True, exist_ok=True)
        manifest.write_text(json.dumps({"name": pkg, "version": ver}), encoding="utf-8")

    # The fake codex CLI answers plugin list --json from the listing file, as the codex it mimics does.
    make_python_shim(
        bin_dir,
        "codex",
        CODEX_SHIM.replace("__LISTING__", repr(str(listing)))
        .replace("__BEHAVIOR__", repr(str(plugin_list_behavior_path(home, "codex"))))
        .replace("__PLUGIN_LIST_ANSWER__", PLUGIN_LIST_ANSWER)
        .replace("__RELEASED__", json.dumps({"agrein@agrein": AGREIN_RELEASED}))
        .replace("__REFRESH__", repr(refresh_applies)),
        log_path=log_path,
    )


def plugin_list_behavior_path(home: Path, client: str) -> Path:
    """The file, in the test home, that says how the fake client named client answers its plugin list."""

    return home / f"fake-{client}-plugin-list-behavior.json"


def set_plugin_list_mode(home: Path, client: str, *, plain: str = "list", flag: str = "list") -> None:
    """Make the fake client answer its plugin list in these modes (see PLUGIN_LIST_ANSWER), on every later call.

    ``flag`` applies to the form that adds --disable remote_plugin, and ``plain`` to the plain command.
    """

    plugin_list_behavior_path(home, client).write_text(json.dumps({"flag": flag, "plain": plain}), encoding="utf-8")


def shim_command_name(argv0: str) -> str:
    """Normalize an argv[0] path to its shim command name across POSIX and Windows."""

    name = argv0.rsplit("/", 1)[-1].rsplit("\\", 1)[-1]
    lower = name.lower()
    for suffix in (".py", ".cmd", ".bat", ".exe"):
        if lower.endswith(suffix):
            return name[: -len(suffix)]
    return name


_shim_command_name = shim_command_name


def logged_calls(log_path: Path, client: str) -> list[list[str]]:
    """The arguments of each call that the fake CLI named client received, in order, from the shims' call log."""

    if not log_path.exists():
        return []
    calls: list[list[str]] = []
    for line in log_path.read_text(encoding="utf-8").splitlines():
        argv = json.loads(line)["argv"]
        if _shim_command_name(argv[0]) == client:
            calls.append(argv[1:])
    return calls


def plugin_list_calls(log_path: Path, client: str) -> list[list[str]]:
    """The plugin list calls that the fake CLI named client received, in order."""

    return [args for args in logged_calls(log_path, client) if args[:2] == ["plugin", "list"]]


CODEX_FLAG_ARGS = ["plugin", "list", "--json", "--disable", "remote_plugin"]
CODEX_PLAIN_ARGS = ["plugin", "list", "--json"]
CODEX_FLAG_LIST_COMMAND = "codex plugin list --json --disable remote_plugin"
CODEX_PLAIN_LIST_COMMAND = "codex plugin list --json"
UNREADABLE_PLUGIN_LISTS = ("timeout", "garbage", "wrong-shape", "nonzero")


def unreadable_plugin_list_command(client: str, mode: str) -> str:
    """The plugin list command that gardenia runs, and reports, when client's list is unreadable in mode."""

    if client == "codex":
        return CODEX_PLAIN_LIST_COMMAND if mode == "nonzero" else CODEX_FLAG_LIST_COMMAND
    return f"{client} plugin list --json"


def break_plugin_list(home: Path, client: str, mode: str) -> None:
    """Make client's plugin list unreadable in mode: a hang past the timeout, output that is not JSON, JSON of the
    wrong shape, or a non-zero exit. Codex rejects the --disable flag, and its plain list then fails."""

    if mode == "nonzero":
        set_plugin_list_mode(home, client, flag="reject", plain="fail")
        return
    answer = {"timeout": "hang", "garbage": "garbage", "wrong-shape": "wrong-shape"}[mode]
    set_plugin_list_mode(home, client, flag=answer, plain=answer)


def empty_plugin_list(home: Path, client: str) -> None:
    """Make client's plugin list readable, with no plugins installed."""

    if client == "codex":
        codex_listing_path(home).write_text(json.dumps({"installed": [], "available": []}), encoding="utf-8")
    elif client == "claude":
        (home / "fake-claude-plugin-list.json").write_text(json.dumps({"plugins": []}), encoding="utf-8")
    else:
        (home / "fake-agy-plugin-list.json").write_text(json.dumps({"plugins": [], "pending": []}), encoding="utf-8")


def codex_listing_path(home: Path) -> Path:
    """Return the file that the fake codex CLI answers plugin list --json from."""

    return home / "fake-codex-plugin-list.json"


def codex_plugin_entry(plugin_id: str, version: str | None, enabled: bool, *, named: bool = True) -> dict[str, Any]:
    """Return one installed plugin as codex plugin list --json reports it, with the keys gardenia reads.

    `named=False` leaves out the name key, so a test can check that a copy is found by its plugin id alone.
    """

    name, _, marketplace = plugin_id.partition("@")
    entry = {
        "pluginId": plugin_id,
        "name": name,
        "marketplaceName": marketplace,
        "version": version,
        "installed": True,
        "enabled": enabled,
    }
    if not named:
        del entry["name"]
    return entry


def add_codex_plugin(home: Path, plugin_id: str, *, version: str | None, enabled: bool = True, named: bool = True) -> None:
    """Add one installed plugin to the fake codex plugin list, after the healthy shims.

    A ``version`` also writes the cache directory that Codex keeps the plugin in, which gardenia reads only to
    find the plugin's AGENTS snippet.
    """

    name, _, marketplace = plugin_id.partition("@")
    listing = codex_listing_path(home)
    payload = json.loads(listing.read_text(encoding="utf-8")) if listing.exists() else {"installed": [], "available": []}
    others = [item for item in payload["installed"] if item["pluginId"] != plugin_id]
    payload["installed"] = [*others, codex_plugin_entry(plugin_id, version, enabled, named=named)]
    listing.write_text(json.dumps(payload), encoding="utf-8")
    if version is not None:
        manifest = home / ".codex" / "plugins" / "cache" / marketplace / name / version / "plugin.json"
        manifest.parent.mkdir(parents=True, exist_ok=True)
        manifest.write_text(json.dumps({"name": name, "version": version}), encoding="utf-8")


def install_installer_shim(
    bin_dir: Path,
    name: str,
    *,
    tools: dict[str, str] | None = None,
    log_path: Path | None = None,
) -> Path:
    """Install a fake ``uv`` or ``pipx``: every call succeeds, and its list command names ``tools``."""

    assert name in ("uv", "pipx")
    listed = dict(tools or {})
    # pipx: each environment name and its recorded main package are read, from the documented ``pipx list --json`` snapshot.
    snapshot = json.dumps(
        {"pipx_spec_version": "0.1", "venvs": {tool: {"metadata": {"main_package": {"package": tool}}} for tool in listed}}
    )
    return make_python_shim(
        bin_dir,
        name,
        f"""
        import sys
        args = sys.argv[1:]
        for tool, version in {listed!r}.items():
            if {name!r} == "uv" and args == ["tool", "list"]:
                print(f"{{tool}} v{{version}}")
                print(f"- {{tool}}")
        if {name!r} == "pipx" and args == ["list", "--json"]:
            print({snapshot!r})
        sys.exit(0)
        """,
        log_path=log_path,
    )


def install_agcoord_pair(
    bin_dir: Path,
    root: Path,
    *,
    client_ver: str,
    broker_ver: str,
    latest_ver: str = "0.15.0",
    broker_mode: str = "cgroup-v2",
    discovery: str = "ok",
    reachable: bool = True,
    installers: tuple[str, ...] = ("uv", "pipx"),
    log_path: Path | None = None,
) -> Path:
    """Replace the fake ``agc`` and installers with a version-coupled client/broker pair.

    The fake client refuses a broker on another minor line (as AGCoord does), the fake
    installers "install" the newest release their requirement admits, and the fake broker
    executable answers ``identity --json``. Returns the file holding the client version.

    ``discovery`` breaks one step of reading the broker version: ``no-path`` (host config names
    no executable), ``config-fails`` (``agc --json host config`` exits non-zero), or
    ``identity-fails`` (the executable does not answer). ``reachable=False`` models a stopped broker.
    """

    version_file = root / "agc-client-version.txt"
    version_file.write_text(client_ver, encoding="utf-8")
    broker_path = make_python_shim(
        root / "libexec",
        "agcoord-broker",
        f"""
        import json, sys
        if sys.argv[1:] == ["identity", "--json"] and {discovery!r} != "identity-fails":
            print(json.dumps({{"name": "agcoord-broker", "version": {broker_ver!r}, "protocol": 5}}))
            sys.exit(0)
        sys.exit(2)
        """,
    )
    enforced = broker_mode == "cgroup-v2"
    bindings: dict[str, Any] = (
        {
            "cpu": {"backend": "cgroup-v2", "kind": "cpu", "mode": "required", "unit": "logical-cpu"},
            "memory": {"backend": "cgroup-v2", "kind": "memory", "mode": "required", "unit": "bytes"},
        }
        if enforced
        else {"jobs": {"backend": None, "kind": "generic", "mode": "admission-only", "unit": "admission-unit"}}
    )
    list_payload = {
        "protocol": 5,
        "broker_pid": 12345,
        "capacities": {"cpu": 8, "jobs": 8, "memory": 17179869184},
        "resource_bindings": bindings,
        "active": [],
        "queued": [],
    }
    native_broker: dict[str, Any] = {"managed_service": enforced}
    if discovery != "no-path":
        native_broker["path"] = str(broker_path)
    host_config = {"bindings": bindings, "native_broker": native_broker}
    make_python_shim(
        bin_dir,
        "agc",
        f"""
        import json, sys
        version = open({str(version_file)!r}, encoding="utf-8").read().strip()
        if "--version" in sys.argv:
            print(f"agc {{version}}")
            sys.exit(0)
        if sys.argv[1:] == ["--json", "host", "config"]:
            if {discovery!r} == "config-fails":
                print("error: cannot derive host configuration", file=sys.stderr)
                sys.exit(1)
            print({json.dumps(json.dumps(host_config))})
            sys.exit(0)
        if sys.argv[1:3] == ["--json", "list"]:
            if not {reachable!r}:
                print("broker unreachable", file=sys.stderr)
                sys.exit(1)
            if version.split(".")[:2] != {broker_ver!r}.split(".")[:2]:
                print("error: native broker version is unsupported by this client: {broker_ver}", file=sys.stderr)
                sys.exit(1)
            print({json.dumps(json.dumps(list_payload))})
            sys.exit(0)
        sys.exit(0)
        """,
        log_path=log_path,
    )
    older_minor = ".".join(latest_ver.split(".")[:2])
    for installer in ("uv", "pipx"):
        if installer not in installers:
            remove_shim(bin_dir, installer)
            continue
        make_python_shim(
            bin_dir,
            installer,
            f"""
            import sys
            for arg in sys.argv[1:]:
                if arg == "agcoord" or arg.startswith(("agcoord>", "agcoord<", "agcoord=")):
                    held = "<{older_minor}" in arg
                    with open({str(version_file)!r}, "w", encoding="utf-8") as fh:
                        fh.write({broker_ver!r}.rsplit(".", 1)[0] + ".9" if held else {latest_ver!r})
            sys.exit(0)
            """,
            log_path=log_path,
        )
    return version_file


def init_git_repo(repo_dir: Path, env: dict[str, str]) -> Path:
    repo_dir.mkdir(parents=True, exist_ok=True)
    git_exe = shutil.which("git", path=env.get("PATH")) or "git"
    subprocess.run([git_exe, "init", "-b", "main"], cwd=repo_dir, env=env, check=True, capture_output=True)
    subprocess.run([git_exe, "config", "user.name", "Test User"], cwd=repo_dir, env=env, check=True)
    subprocess.run([git_exe, "config", "user.email", "test@example.com"], cwd=repo_dir, env=env, check=True)
    (repo_dir / "README.md").write_text("# Sample repo\n", encoding="utf-8")
    subprocess.run([git_exe, "add", "README.md"], cwd=repo_dir, env=env, check=True)
    subprocess.run([git_exe, "commit", "-m", "Initial commit"], cwd=repo_dir, env=env, check=True, capture_output=True)
    return repo_dir


def run_cli(
    args: list[str],
    *,
    cwd: Path,
    env: dict[str, str],
    platform: str | None = None,
) -> subprocess.CompletedProcess[str]:
    """Run the gardenia CLI in a child process; ``platform`` simulates another ``sys.platform`` (such as darwin)."""

    run_env = dict(env)
    src_dir = str(Path(__file__).resolve().parents[1] / "src")
    run_env["PYTHONPATH"] = src_dir
    if platform is None:
        command = [sys.executable, "-m", "gardenia", *args]
    else:
        code = f"import sys; from gardenia.cli import main; sys.platform = {platform!r}; sys.exit(main())"
        command = [sys.executable, "-c", code, *args]
    return subprocess.run(
        command,
        cwd=cwd,
        env=run_env,
        capture_output=True,
        text=True,
        check=False,
    )


# A value of MISSING leaves the identifier key out of an entry. NOT_AN_OBJECT makes the whole installed entry a bare string.
MISSING = object()
NOT_AN_OBJECT = object()

# One row per identifier case, shared by the adapter and host tests. Each row gives the value under Codex's pluginId and
# Claude Code's id (name@marketplace), the value under Antigravity's name (a bare name), and whether each client reads it.
IDENTIFIER_CASES: list[tuple[Any, ...]] = [
    ("valid", "agrein@agrein", "agrein", True, True),
    ("missing", MISSING, MISSING, False, False),
    ("empty", "", "", False, False),
    ("blank", "  ", "  ", False, False),
    ("non-string", 7, 7, False, False),
    ("not-an-object", NOT_AN_OBJECT, NOT_AN_OBJECT, False, False),
    ("no-at", "agrein", "agrein", False, True),
    ("extra-at", "agrein@agrein@agrein", "agrein@agrein", False, False),
    ("empty-name", "@agrein", "@agrein", False, False),
    ("empty-marketplace", "agrein@", "agrein@", False, False),
    ("leading-space", " agrein@agrein", " agrein", False, False),
    ("trailing-space", "agrein@agrein ", "agrein ", False, False),
    ("inner-space", "agr ein@agrein", "agr ein", False, False),
    ("different-case", "Agrein@agrein", "Agrein", True, True),
]
IDENTIFIER_KEYS = {"codex": "pluginId", "claude": "id", "agy": "name"}
IDENTIFIER_ROWS: list[tuple[str, str, Any, bool]] = [
    (client, case, value, readable)
    for case, codex_value, agy_value, codex_readable, agy_readable in IDENTIFIER_CASES
    for client, value, readable in (
        ("codex", codex_value, codex_readable),
        ("claude", codex_value, codex_readable),
        ("agy", agy_value, agy_readable),
    )
]
IDENTIFIER_PARAMS = [
    pytest.param(client, case, value, readable, id=f"{client}-{case}")
    for client, case, value, readable in IDENTIFIER_ROWS
]


def identifier_entry(client: str, value: Any) -> Any:
    """One installed entry of the client, carrying value under its identifier key, with no key, or as a bare string."""

    if value is NOT_AN_OBJECT:
        return "agrein" if client == "agy" else "agrein@agrein"
    fields = {
        "codex": {"marketplaceName": "agrein", "version": "0.8.0", "installed": True, "enabled": True},
        "claude": {"scope": "user", "version": "0.8.0", "enabled": True},
        "agy": {"version": "0.8.0", "enabled": True},
    }[client]
    if value is MISSING:
        return dict(fields)
    return {IDENTIFIER_KEYS[client]: value, **fields}
