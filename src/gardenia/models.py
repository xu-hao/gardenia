"""Shared data models, version parsing, and subprocess helpers for gardenia."""

from __future__ import annotations

import contextlib
import ctypes
from dataclasses import asdict, dataclass, field
import errno
import math
import ntpath
import os
from pathlib import Path, PureWindowsPath
import re
import shlex
import shutil
import stat
import subprocess
import sys
import tempfile
from typing import Any, Literal, Mapping, Sequence

Scope = Literal["host", "repo"]
Severity = Literal["error", "warning", "info"]

CHECK_FORMAT = "gardenia-check-v1"
REPOS_REGISTRY_FORMAT = "gardenia-repos-v1"
REPOS_LIST_FORMAT = "gardenia-repos-list-v1"
REPOS_CHECK_FORMAT = "gardenia-repos-check-v1"
REPOS_UPGRADE_FORMAT = "gardenia-repos-upgrade-v1"
GITHUB_OWNER = "xu-hao"

MANAGED_BEGIN = "<!-- gardenia:begin -->"
MANAGED_END = "<!-- gardenia:end -->"

SUPPORTED_CLIENTS: tuple[str, ...] = ("codex", "claude", "agy")
PLUGIN_SNIPPET_FILENAME = "AGENTS.snippet.md"
PLUGIN_MANIFEST_FILENAME = "gardenia.plugin.toml"
AGCOORD_CONFIG_FILENAME = "agcoord.toml"
# Where a plugin comes from: the default branch of its repository, or its newest release tag. A plugin whose source is
# a local path has neither, so its channel is reported as local and cannot be configured.
DEFAULT_BRANCH_CHANNEL = "default-branch"
RELEASE_CHANNEL = "release"
LOCAL_CHANNEL = "local"
PLUGIN_CHANNELS: tuple[str, ...] = (DEFAULT_BRANCH_CHANNEL, RELEASE_CHANNEL)
# Tool and plugin names double as path components and ``<!-- <name>:begin -->`` markers.
ENTRY_NAME_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._-]*$")
RESERVED_ENTRY_NAMES = frozenset({"gardenia"})

DEFAULT_TIMEOUT_SECONDS = 5.0
# A plugin list starts the whole client, which can be slow on a loaded machine. Every other probe keeps the default.
PLUGIN_LIST_TIMEOUT_SECONDS = 30.0
SETUP_COMMAND_TIMEOUT_SECONDS = 300.0


@dataclass(frozen=True)
class CliSpec:
    """Definition of a managed host-level CLI tool."""

    name: str
    binary: str
    min_version: str
    linux_only: bool = False
    install_target: str = ""
    requires_tools: tuple[str, ...] = ()
    platforms: tuple[str, ...] | None = None

    @property
    def target(self) -> str:
        """Return the ``uv tool install`` / ``pipx install`` argument."""

        return self.install_target or self.name

    def supported_platforms(self) -> frozenset[str] | None:
        """Return the restricted platform set, or None when the tool applies on all platforms."""

        if self.linux_only:
            return frozenset({"linux"})
        if self.platforms is None:
            return None
        return frozenset(self.platforms)

    def applies_on(self, platform: str) -> bool:
        """Return True when this tool applies on ``platform`` (ignoring ``--with-agcoord``)."""

        allowed = self.supported_platforms()
        if allowed is None:
            return True
        return any(
            platform.startswith("linux") if target == "linux" else platform == target
            for target in allowed
        )


@dataclass(frozen=True)
class PluginSpec:
    """Definition of a managed user-scoped agent client plugin."""

    name: str
    source: str
    clients: tuple[str, ...] = SUPPORTED_CLIENTS
    cli: str | None = None
    # The plugin's hooks run ``cli``, so it is skipped wherever that CLI is skipped as platform-unsupported.
    requires_cli: bool = False
    channel: str = DEFAULT_BRANCH_CHANNEL
    # Stamp the plugin's AGENTS.snippet.md, with these params, into each client's user-level instructions.
    host_snippet: bool = False
    params: Mapping[str, Any] = field(default_factory=dict, hash=False)
    requires_plugins: tuple[str, ...] = ()


@dataclass(frozen=True)
class RetiredCliSpec:
    """A host CLI that gardenia no longer manages and removes when it finds it left installed."""

    name: str
    binary: str
    # Why the CLI must go, worded to follow "<binary> found at <path>:" in findings and plans.
    reason: str
    # The plugin whose installed copies may still call the CLI, so they are refreshed before it is removed.
    plugin: str | None = None
    # The first version of ``plugin`` that no longer calls the CLI; any older or unreadable version still does.
    plugin_only_from: str | None = None


BUILTIN_TOOLS: tuple[CliSpec, ...] = (
    CliSpec(name="howhard", binary="howhard", min_version="7.3.3", linux_only=False),
    CliSpec(name="agroute", binary="agr", min_version="0.18.1", linux_only=False),
    CliSpec(name="agcoord", binary="agc", min_version="0.10.0", linux_only=True),
    CliSpec(
        name="portula",
        binary="portula",
        min_version="0.4.0",
        linux_only=False,
        platforms=("linux", "win32"),
        requires_tools=("agroute", "howhard"),
    ),
)

# agrein is plugin-only: its plugin has no CLI to compare versions with.
BUILTIN_PLUGINS: tuple[PluginSpec, ...] = (
    PluginSpec(name="agrein", source=f"{GITHUB_OWNER}/agrein"),
    PluginSpec(name="agcoord", source=f"{GITHUB_OWNER}/agcoord", cli="agcoord"),
    PluginSpec(name="howhard", source=f"{GITHUB_OWNER}/howhard", cli="howhard"),
    PluginSpec(name="agroute", source=f"{GITHUB_OWNER}/agroute", cli="agroute"),
    PluginSpec(
        name="portula", source=f"{GITHUB_OWNER}/portula", cli="portula", requires_cli=True,
        requires_plugins=("agroute", "howhard"),
    ),
)

RETIRED_TOOLS: tuple[RetiredCliSpec, ...] = (
    RetiredCliSpec(
        name="agrein",
        binary="agrein",
        plugin="agrein",
        plugin_only_from="0.9.0",
        reason=(
            "agrein is plugin-only from 0.9.0, and its 'agrein coord' would start a second coordinator "
            "beside portula."
        ),
    ),
)


class GardeniaError(Exception):
    """Error carrying a deterministic CLI exit code (default: 2 for usage/precondition)."""

    def __init__(self, message: str, *, exit_code: int = 2) -> None:
        super().__init__(message)
        self.message = message
        self.exit_code = exit_code


@dataclass(frozen=True)
class Finding:
    """Diagnostic finding tagged explicitly with host or repository scope."""

    scope: Scope
    severity: Severity
    component: str
    message: str
    remediation: str

    def to_dict(self) -> dict[str, str]:
        return {
            "scope": self.scope,
            "severity": self.severity,
            "component": self.component,
            "message": self.message,
            "remediation": self.remediation,
        }


@dataclass
class PlannedAction:
    """Mutating or skipped step planned/executed by ``host setup`` or ``repo init``."""

    kind: Literal["command", "write_file", "symlink", "skip"]
    component: str
    description: str
    command: list[str] | None = None
    path: str | None = None
    status: Literal["planned", "executed", "skipped", "failed"] = "planned"
    returncode: int | None = None
    stdout: str | None = None
    stderr: str | None = None
    # On a failed step of a plugin, the commands that are left to run for that plugin.
    recovery: list[str] | None = None

    def to_dict(self) -> dict[str, Any]:
        data = asdict(self)
        if self.recovery is None:
            del data["recovery"]
        return data


@dataclass(frozen=True)
class CommandResult:
    """Normalized subprocess execution outcome."""

    ok: bool
    returncode: int | None
    stdout: str
    stderr: str
    timed_out: bool = False
    missing: bool = False


_SEMVER_RE = re.compile(r"(?:^|[^0-9A-Za-z._-])v?(\d+\.\d+\.\d+(?:[-+][0-9A-Za-z.-]+)?)\b")
_CORE_VERSION_RE = re.compile(r"^(\d+)\.(\d+)\.(\d+)(?:-([0-9A-Za-z.-]+))?(?:\+[0-9A-Za-z.-]+)?$")


def extract_version(text: str) -> str | None:
    """Extract the first semantic version string (e.g. ``4.0.0``) from CLI output."""

    match = _SEMVER_RE.search(text.strip())
    if not match:
        return None
    return match.group(1)


def parse_version(raw: str | None) -> tuple[int, int, int, int, str] | None:
    """Parse ``MAJOR.MINOR.PATCH[-prerelease]`` into a comparable tuple.

    Stable releases sort higher than pre-releases with the same core triple.
    """

    if not raw:
        return None
    cleaned = raw.strip().lstrip("v")
    match = _CORE_VERSION_RE.match(cleaned)
    if not match:
        return None
    major, minor, patch = int(match.group(1)), int(match.group(2)), int(match.group(3))
    prerelease = match.group(4)
    is_stable = 1 if prerelease is None else 0
    return (major, minor, patch, is_stable, prerelease or "")


def version_lt(left: str | None, right: str | None) -> bool | None:
    """Return True if ``left < right``, False if ``left >= right``, or None if unparseable."""

    parsed_left = parse_version(left)
    parsed_right = parse_version(right)
    if parsed_left is None or parsed_right is None:
        return None
    return parsed_left < parsed_right


def is_finite_number(value: Any) -> bool:
    """Return True if value is an int/float (excluding bool) and finite."""

    if isinstance(value, bool) or not isinstance(value, (int, float)):
        return False
    return math.isfinite(float(value))


def compute_ok(findings: list[Finding], *, strict: bool = False) -> bool:
    """Return True when findings satisfy the active strictness threshold."""

    for finding in findings:
        if finding.severity == "error":
            return False
        if strict and finding.severity == "warning":
            return False
    return True


_POWERSHELL_SAFE_RE = re.compile(r"^[A-Za-z0-9_./:\\=+-]+(?:@[A-Za-z0-9_./:\\=+-]+)*$")
_CMD_UNSAFE_RE = re.compile(r'[\s"&|^%<>!(),;=]')


def is_windows(platform: str | None = None) -> bool:
    """Return True when the target platform is Windows (``win32``)."""

    return (sys.platform if platform is None else platform) == "win32"


def get_env_var(env: Mapping[str, str], name: str, *, platform: str | None = None) -> str | None:
    """Look up ``name`` in ``env``, case-insensitively on Windows with exact-key precedence."""

    if name in env:
        return env[name]
    if not is_windows(platform):
        return None
    target = name.casefold()
    for key, value in env.items():
        if key.casefold() == target:
            return value
    return None


def normalize_windows_env(env: Mapping[str, str], *, platform: str | None = None) -> dict[str, str]:
    """Return a copy of ``env`` with Windows keys normalized to uppercase without duplicate variants.

    Exact uppercase keys win over mixed-case variants; otherwise the first seen variant wins.
    On non-Windows platforms, returns ``dict(env)`` with exact case preserved.
    """

    if not is_windows(platform):
        return dict(env)
    normalized: dict[str, str] = {}
    exact: dict[str, str] = {}
    for key, value in env.items():
        upper = key.upper()
        if key == upper:
            exact[upper] = value
        elif upper not in normalized:
            normalized[upper] = value
    normalized.update(exact)
    return normalized


def effective_home(env: Mapping[str, str], *, platform: str | None = None) -> Path:
    """Resolve the effective user home directory from ``env`` without leaking ambient user state."""

    if is_windows(platform):
        userprofile = get_env_var(env, "USERPROFILE", platform=platform)
        if userprofile and userprofile.strip():
            return Path(userprofile)
        homedrive = get_env_var(env, "HOMEDRIVE", platform=platform)
        homepath = get_env_var(env, "HOMEPATH", platform=platform)
        if homedrive and homedrive.strip() and homepath and homepath.strip():
            return Path(f"{homedrive}{homepath}")
    home = get_env_var(env, "HOME", platform=platform)
    if home and home.strip():
        return Path(home)
    return Path.home()


def expand_user_path(raw: str, env: Mapping[str, str], *, platform: str | None = None) -> Path:
    """Expand a leading ``~`` against :func:`effective_home` for the target platform."""

    if raw == "~":
        return effective_home(env, platform=platform)
    if is_windows(platform):
        if raw.startswith(("~/", "~\\")):
            parts = [part for part in re.split(r"[/\\]+", raw[2:]) if part]
            home = effective_home(env, platform=platform)
            return home.joinpath(*parts) if parts else home
        return Path(raw)
    if raw.startswith("~/"):
        return effective_home(env, platform=platform) / raw[2:]
    return Path(raw)


def _is_platform_absolute(path: Path, *, platform: str | None = None) -> bool:
    if path.is_absolute():
        return True
    if is_windows(platform):
        return PureWindowsPath(str(path)).is_absolute()
    return False


def config_root(env: Mapping[str, str], *, platform: str | None = None) -> Path:
    """Resolve the per-user configuration root directory."""

    xdg = (get_env_var(env, "XDG_CONFIG_HOME", platform=platform) or "").strip()
    if xdg:
        return expand_user_path(xdg, env, platform=platform)
    if is_windows(platform):
        appdata = (get_env_var(env, "APPDATA", platform=platform) or "").strip()
        if appdata:
            return expand_user_path(appdata, env, platform=platform)
        return effective_home(env, platform=platform) / "AppData" / "Roaming"
    return effective_home(env, platform=platform) / ".config"


def data_root(env: Mapping[str, str], *, platform: str | None = None) -> Path:
    """Resolve the per-user data root directory."""

    raw_xdg = (get_env_var(env, "XDG_DATA_HOME", platform=platform) or "").strip()
    if raw_xdg:
        xdg = expand_user_path(raw_xdg, env, platform=platform)
        if _is_platform_absolute(xdg, platform=platform):
            return xdg
    if is_windows(platform):
        localappdata = (get_env_var(env, "LOCALAPPDATA", platform=platform) or "").strip()
        if localappdata:
            return expand_user_path(localappdata, env, platform=platform)
        return effective_home(env, platform=platform) / "AppData" / "Local"
    return effective_home(env, platform=platform) / ".local" / "share"


def state_root(env: Mapping[str, str], *, platform: str | None = None) -> Path:
    """Resolve the per-user state root directory."""

    xdg = (get_env_var(env, "XDG_STATE_HOME", platform=platform) or "").strip()
    if xdg:
        return expand_user_path(xdg, env, platform=platform)
    if is_windows(platform):
        localappdata = (get_env_var(env, "LOCALAPPDATA", platform=platform) or "").strip()
        if localappdata:
            return expand_user_path(localappdata, env, platform=platform)
        return effective_home(env, platform=platform) / "AppData" / "Local"
    return effective_home(env, platform=platform) / ".local" / "state"


def temp_root(env: Mapping[str, str], *, platform: str | None = None) -> Path:
    """Resolve the scratch/temp root directory for the target platform."""

    if is_windows(platform):
        for var in ("TEMP", "TMP", "TMPDIR"):
            raw = (get_env_var(env, var, platform=platform) or "").strip()
            if raw:
                return expand_user_path(raw, env, platform=platform)
        return Path(tempfile.gettempdir())
    var_tmp = Path("/var/tmp")
    if var_tmp.is_dir() and os.access(var_tmp, os.W_OK):
        return var_tmp
    return Path(tempfile.gettempdir())


def quote_shell_arg(arg: str, *, platform: str | None = None) -> str:
    """Quote a shell argument for POSIX shells or PowerShell on Windows."""

    if not is_windows(platform):
        return shlex.quote(arg)
    if arg and _POWERSHELL_SAFE_RE.fullmatch(arg):
        return arg
    return "'" + arg.replace("'", "''") + "'"


def format_shell_command(argv: Sequence[str], *, platform: str | None = None) -> str:
    """Format an argument vector into a printable shell command for the target platform."""

    if not is_windows(platform):
        return shlex.join(argv)
    if not argv:
        return ""
    quoted = [quote_shell_arg(arg, platform=platform) for arg in argv]
    formatted = " ".join(quoted)
    if quoted[0] != argv[0]:
        return f"& {formatted}"
    return formatted


def outside_repo_cwd(*, platform: str | None = None) -> str:
    """Return a safe root directory outside any Git repository."""

    if is_windows(platform):
        return os.path.abspath(os.sep) if os.name == "nt" else "C:\\"
    return os.sep if os.name != "nt" else "/"


def _normalize_rmtree_target(path: str | os.PathLike[str]) -> str:
    """Strip trailing separators and ``/.`` segments so root symlinks/junctions are never dereferenced."""

    raw = os.fspath(path)
    if not raw:
        return raw
    mod = ntpath if os.name == "nt" else os.path
    seps = "/\\" if os.name == "nt" else "/"
    drive, tail = mod.splitdrive(raw)
    while True:
        stripped = tail.rstrip(seps)
        if not stripped:
            return drive + (tail[:1] if tail else "")
        parent, base = mod.split(stripped)
        if base == ".":
            if not parent:
                return drive + "."
            tail = parent
            continue
        return drive + stripped


def _is_st_link_or_reparse(st: os.stat_result, path: str) -> bool:
    if stat.S_ISLNK(st.st_mode):
        return True
    is_junction = getattr(os.path, "isjunction", None)
    if is_junction is not None and is_junction(path):
        return True
    file_attrs = getattr(st, "st_file_attributes", 0) or 0
    reparse_flag = getattr(stat, "FILE_ATTRIBUTE_REPARSE_POINT", 0x400)
    return bool(file_attrs & reparse_flag)


def _is_permission_error(exc: BaseException) -> bool:
    return isinstance(exc, PermissionError) or (
        isinstance(exc, OSError) and exc.errno in (errno.EACCES, errno.EPERM)
    )


def _open_dir_nofollow_posix(name: str, *, dir_fd: int) -> int | None:
    """Open a verified non-symlink directory relative to ``dir_fd``, repairing mode-000 dirs safely.

    Non-root mode-``000`` directory repair on POSIX first opens an ``O_PATH | O_DIRECTORY |
    O_NOFOLLOW`` descriptor and repairs permissions through ``/proc/self/fd/<fd>``, then falls
    back to ``os.chmod(name, ..., dir_fd=dir_fd, follow_symlinks=False)`` (``fchmodat`` /
    ``fchmodat2`` with ``AT_SYMLINK_NOFOLLOW``). On environments where neither object-safe
    non-following mechanism is supported (for example, older Linux kernels whose ``fchmodat``
    lacks ``AT_SYMLINK_NOFOLLOW`` running in a container without mounted ``/proc/self/fd``),
    this helper fails closed and returns ``None`` rather than risking symlink traversal.
    """

    flags = os.O_RDONLY | getattr(os, "O_DIRECTORY", 0) | getattr(os, "O_NOFOLLOW", 0)
    try:
        return os.open(name, flags, dir_fd=dir_fd)
    except OSError as exc:
        if not _is_permission_error(exc):
            return None

    pst: os.stat_result
    repaired = False
    if hasattr(os, "O_PATH"):
        opath_flags = os.O_PATH | getattr(os, "O_DIRECTORY", 0) | getattr(os, "O_NOFOLLOW", 0)
        try:
            pfd = os.open(name, opath_flags, dir_fd=dir_fd)
        except OSError:
            return None
        try:
            pst = os.fstat(pfd)
            if not stat.S_ISDIR(pst.st_mode) or stat.S_ISLNK(pst.st_mode):
                return None
            mode_target = stat.S_IMODE(pst.st_mode) | 0o700
            try:
                os.chmod(f"/proc/self/fd/{pfd}", mode_target)
                repaired = True
            except OSError:
                cur_st = os.stat(name, dir_fd=dir_fd, follow_symlinks=False)
                if (
                    stat.S_ISDIR(cur_st.st_mode)
                    and not stat.S_ISLNK(cur_st.st_mode)
                    and os.path.samestat(pst, cur_st)
                ):
                    os.chmod(name, mode_target, dir_fd=dir_fd, follow_symlinks=False)
                    repaired = True
        except (NotImplementedError, ValueError, TypeError, OSError):
            return None
        finally:
            os.close(pfd)
    else:
        try:
            pst = os.stat(name, dir_fd=dir_fd, follow_symlinks=False)
            if not stat.S_ISDIR(pst.st_mode) or stat.S_ISLNK(pst.st_mode):
                return None
            os.chmod(
                name,
                stat.S_IMODE(pst.st_mode) | 0o700,
                dir_fd=dir_fd,
                follow_symlinks=False,
            )
            repaired = True
        except (NotImplementedError, ValueError, TypeError, OSError):
            return None

    if not repaired:
        return None

    try:
        fd = os.open(name, flags, dir_fd=dir_fd)
    except OSError:
        return None
    try:
        if not os.path.samestat(pst, os.fstat(fd)):
            os.close(fd)
            return None
    except OSError:
        os.close(fd)
        return None
    return fd


def _rmdir_verified_posix(
    name: str,
    *,
    parent_fd: int,
    target_fd: int,
    repair_parent: bool = False,
) -> None:
    """Remove empty directory ``name`` under ``parent_fd`` only if it still refers to ``target_fd``.

    POSIX ``unlinkat(..., AT_REMOVEDIR)`` has no descriptor-only ``frmdir(fd)`` syscall, so
    holding ``target_fd`` open (preventing inode reuse) while checking ``os.path.samestat``
    immediately before ``os.rmdir(name, dir_fd=parent_fd)`` is the tightest POSIX guard against
    post-open directory replacement.
    """

    try:
        fd_st = os.fstat(target_fd)
        cur_st = os.stat(name, dir_fd=parent_fd, follow_symlinks=False)
    except OSError as exc:
        if not (repair_parent and _is_permission_error(exc)):
            return
        try:
            pst = os.fstat(parent_fd)
            os.fchmod(parent_fd, stat.S_IMODE(pst.st_mode) | 0o700)
            fd_st = os.fstat(target_fd)
            cur_st = os.stat(name, dir_fd=parent_fd, follow_symlinks=False)
        except OSError:
            return

    if not stat.S_ISDIR(cur_st.st_mode) or stat.S_ISLNK(cur_st.st_mode):
        return
    if not os.path.samestat(fd_st, cur_st):
        return

    try:
        os.rmdir(name, dir_fd=parent_fd)
    except OSError as exc:
        if repair_parent and _is_permission_error(exc):
            with contextlib.suppress(OSError):
                pst = os.fstat(parent_fd)
                os.fchmod(parent_fd, stat.S_IMODE(pst.st_mode) | 0o700)
                cur_st2 = os.stat(name, dir_fd=parent_fd, follow_symlinks=False)
                if (
                    stat.S_ISDIR(cur_st2.st_mode)
                    and not stat.S_ISLNK(cur_st2.st_mode)
                    and os.path.samestat(fd_st, cur_st2)
                ):
                    os.rmdir(name, dir_fd=parent_fd)


def _rmtree_fd_posix(dir_fd: int) -> None:
    try:
        st = os.fstat(dir_fd)
        if (st.st_mode & 0o700) != 0o700:
            with contextlib.suppress(OSError):
                os.fchmod(dir_fd, stat.S_IMODE(st.st_mode) | 0o700)
        scandir_it = os.scandir(dir_fd)
    except OSError:
        return

    with scandir_it:
        entries = list(scandir_it)

    for entry in entries:
        name = entry.name
        try:
            est = os.stat(name, dir_fd=dir_fd, follow_symlinks=False)
        except OSError:
            continue
        if stat.S_ISDIR(est.st_mode) and not stat.S_ISLNK(est.st_mode):
            child_fd = _open_dir_nofollow_posix(name, dir_fd=dir_fd)
            if child_fd is not None:
                try:
                    _rmtree_fd_posix(child_fd)
                    _rmdir_verified_posix(name, parent_fd=dir_fd, target_fd=child_fd)
                finally:
                    os.close(child_fd)
            else:
                with contextlib.suppress(OSError):
                    os.unlink(name, dir_fd=dir_fd)
        else:
            with contextlib.suppress(OSError):
                os.unlink(name, dir_fd=dir_fd)


def _rmtree_posix(target: str) -> None:
    parent_dir, base = os.path.split(target)
    if base in ("", ".", ".."):
        return
    try:
        parent_fd = os.open(parent_dir or ".", os.O_RDONLY | getattr(os, "O_DIRECTORY", 0))
    except OSError:
        return
    try:
        try:
            st = os.stat(base, dir_fd=parent_fd, follow_symlinks=False)
        except OSError as exc:
            if not _is_permission_error(exc):
                return
            with contextlib.suppress(OSError):
                pst = os.fstat(parent_fd)
                os.fchmod(parent_fd, stat.S_IMODE(pst.st_mode) | 0o700)
            try:
                st = os.stat(base, dir_fd=parent_fd, follow_symlinks=False)
            except OSError:
                return

        if stat.S_ISDIR(st.st_mode) and not stat.S_ISLNK(st.st_mode):
            root_fd = _open_dir_nofollow_posix(base, dir_fd=parent_fd)
            if root_fd is not None:
                try:
                    _rmtree_fd_posix(root_fd)
                    _rmdir_verified_posix(
                        base,
                        parent_fd=parent_fd,
                        target_fd=root_fd,
                        repair_parent=True,
                    )
                finally:
                    os.close(root_fd)
            else:
                with contextlib.suppress(OSError):
                    os.unlink(base, dir_fd=parent_fd)
        else:
            try:
                os.unlink(base, dir_fd=parent_fd)
            except OSError as exc:
                if _is_permission_error(exc):
                    with contextlib.suppress(OSError):
                        pst = os.fstat(parent_fd)
                        os.fchmod(parent_fd, stat.S_IMODE(pst.st_mode) | 0o700)
                        os.unlink(base, dir_fd=parent_fd)
    finally:
        os.close(parent_fd)


class _FileTime(ctypes.Structure):
    _fields_ = [("dwLowDateTime", ctypes.c_uint32), ("dwHighDateTime", ctypes.c_uint32)]


class _ByHandleFileInformation(ctypes.Structure):
    _fields_ = [
        ("dwFileAttributes", ctypes.c_uint32),
        ("ftCreationTime", _FileTime),
        ("ftLastAccessTime", _FileTime),
        ("ftLastWriteTime", _FileTime),
        ("dwVolumeSerialNumber", ctypes.c_uint32),
        ("nFileSizeHigh", ctypes.c_uint32),
        ("nFileSizeLow", ctypes.c_uint32),
        ("nNumberOfLinks", ctypes.c_uint32),
        ("nFileIndexHigh", ctypes.c_uint32),
        ("nFileIndexLow", ctypes.c_uint32),
    ]


class _FileBasicInfo(ctypes.Structure):
    _fields_ = [
        ("CreationTime", ctypes.c_int64),
        ("LastAccessTime", ctypes.c_int64),
        ("LastWriteTime", ctypes.c_int64),
        ("ChangeTime", ctypes.c_int64),
        ("FileAttributes", ctypes.c_uint32),
    ]


class _FileDispositionInfo(ctypes.Structure):
    _fields_ = [("DeleteFile", ctypes.c_ubyte)]


class _FileDispositionInfoEx(ctypes.Structure):
    _fields_ = [("Flags", ctypes.c_uint32)]


def _win32_file_kernel32() -> Any:
    k32 = ctypes.WinDLL("kernel32", use_last_error=True)
    k32.CreateFileW.argtypes = [
        ctypes.c_wchar_p,
        ctypes.c_uint32,
        ctypes.c_uint32,
        ctypes.c_void_p,
        ctypes.c_uint32,
        ctypes.c_uint32,
        ctypes.c_void_p,
    ]
    k32.CreateFileW.restype = ctypes.c_void_p
    k32.GetFileInformationByHandle.argtypes = [ctypes.c_void_p, ctypes.POINTER(_ByHandleFileInformation)]
    k32.GetFileInformationByHandle.restype = ctypes.c_int
    k32.SetFileInformationByHandle.argtypes = [ctypes.c_void_p, ctypes.c_int, ctypes.c_void_p, ctypes.c_uint32]
    k32.SetFileInformationByHandle.restype = ctypes.c_int
    k32.CloseHandle.argtypes = [ctypes.c_void_p]
    k32.CloseHandle.restype = ctypes.c_int
    return k32


def _open_windows_nofollow_handle(
    target: str, *, access: int, share: int
) -> tuple[Any, int, int, tuple[int, int, int]] | None:
    try:
        k32 = _win32_file_kernel32()
    except OSError:
        return None
    invalid_handle = ctypes.c_void_p(-1).value
    # OPEN_EXISTING=3, FILE_FLAG_OPEN_REPARSE_POINT=0x00200000, FILE_FLAG_BACKUP_SEMANTICS=0x02000000
    handle = k32.CreateFileW(target, access, share, None, 3, 0x00200000 | 0x02000000, None)
    if not handle or handle == invalid_handle:
        return None
    info = _ByHandleFileInformation()
    if not k32.GetFileInformationByHandle(handle, ctypes.byref(info)):
        k32.CloseHandle(handle)
        return None
    file_id = (
        int(info.dwVolumeSerialNumber),
        int(info.nFileIndexHigh),
        int(info.nFileIndexLow),
    )
    return k32, int(handle), int(info.dwFileAttributes), file_id


def _clear_windows_handle_readonly(k32: Any, handle: int, attrs: int) -> bool:
    """Clear ``FILE_ATTRIBUTE_READONLY`` on an already-open handle, refusing reparse points."""

    if attrs & 0x00000400:  # FILE_ATTRIBUTE_REPARSE_POINT
        return False
    if not (attrs & 0x00000001):  # FILE_ATTRIBUTE_READONLY
        return True
    basic = _FileBasicInfo()
    # Mask off READONLY (0x1) and DIRECTORY (0x10); pass FILE_ATTRIBUTE_NORMAL (0x80) when 0.
    basic.FileAttributes = (attrs & ~(0x00000001 | 0x00000010)) or 0x00000080
    return bool(k32.SetFileInformationByHandle(handle, 0, ctypes.byref(basic), ctypes.sizeof(basic)))


def _open_windows_delete_nofollow_handle(target: str, *, share: int) -> tuple[Any, int, int] | None:
    """Open a non-following handle with ``DELETE | FILE_READ_ATTRIBUTES | FILE_WRITE_ATTRIBUTES``."""

    delete_access = 0x00010000 | 0x0080 | 0x0100
    opened = _open_windows_nofollow_handle(target, access=delete_access, share=share)
    if opened is not None:
        k32, handle, attrs, _fid = opened
        return k32, handle, attrs

    # Fallback for filesystems that deny DELETE desired access while FILE_ATTRIBUTE_READONLY is set:
    # hold an attribute handle open across the READONLY clear + DELETE reopen and verify file identity.
    attr_opened = _open_windows_nofollow_handle(target, access=0x0080 | 0x0100, share=0x07)
    if attr_opened is None:
        return None
    k32, attr_handle, attrs, attr_fid = attr_opened
    try:
        if (attrs & 0x00000400) or not (attrs & 0x00000001):
            return None
        if not _clear_windows_handle_readonly(k32, attr_handle, attrs):
            return None
        reopened = _open_windows_nofollow_handle(target, access=delete_access, share=share)
        if reopened is None:
            return None
        rk32, rhandle, rattrs, rfid = reopened
        if rfid != attr_fid:
            rk32.CloseHandle(rhandle)
            return None
        return rk32, rhandle, rattrs
    finally:
        k32.CloseHandle(attr_handle)


def _mark_windows_handle_for_delete(k32: Any, handle: int, attrs: int) -> bool:
    """Mark an open ``DELETE`` handle for atomic deletion on close without path re-lookup."""

    if (attrs & 0x00000001) and not (attrs & 0x00000400):
        _clear_windows_handle_readonly(k32, handle, attrs)
    # Try FileDispositionInfoEx (21) with DELETE | POSIX_SEMANTICS (0x3) first so directory entries
    # unlink immediately on CloseHandle; fall back to classic FileDispositionInfo (4).
    disp_ex = _FileDispositionInfoEx(Flags=0x00000003)
    if k32.SetFileInformationByHandle(handle, 21, ctypes.byref(disp_ex), ctypes.sizeof(disp_ex)):
        return True
    disp = _FileDispositionInfo(DeleteFile=1)
    return bool(k32.SetFileInformationByHandle(handle, 4, ctypes.byref(disp), ctypes.sizeof(disp)))


def _delete_windows_entry_nofollow(target: str) -> bool:
    opened = _open_windows_delete_nofollow_handle(target, share=0x07)
    if opened is None:
        return False
    k32, handle, attrs = opened
    try:
        return _mark_windows_handle_for_delete(k32, handle, attrs)
    finally:
        k32.CloseHandle(handle)


def _rmtree_walk_windows(dir_path: str) -> None:
    # Omit FILE_SHARE_DELETE (share=READ|WRITE=0x03) so dir_path cannot be renamed or swapped while
    # open, and mark deletion directly on dir_handle prior to CloseHandle (zero close-then-rmdir window).
    can_delete = True
    opened = _open_windows_delete_nofollow_handle(dir_path, share=0x03)
    if opened is None:
        can_delete = False
        fallback = _open_windows_nofollow_handle(dir_path, access=0x0080, share=0x03)
        if fallback is None:
            return
        k32, dir_handle, attrs, _fid = fallback
    else:
        k32, dir_handle, attrs = opened

    try:
        if (attrs & 0x00000400) or not (attrs & 0x00000010):
            if can_delete:
                _mark_windows_handle_for_delete(k32, dir_handle, attrs)
            return

        try:
            scandir_it = os.scandir(dir_path)
        except OSError:
            return
        with scandir_it:
            entries = list(scandir_it)

        for entry in entries:
            entry_path = entry.path
            try:
                st = entry.stat(follow_symlinks=False)
            except OSError:
                continue
            if _is_st_link_or_reparse(st, entry_path):
                _delete_windows_entry_nofollow(entry_path)
            elif stat.S_ISDIR(st.st_mode):
                _rmtree_walk_windows(entry_path)
            else:
                try:
                    os.unlink(entry_path)
                except OSError as exc:
                    if _is_permission_error(exc):
                        _delete_windows_entry_nofollow(entry_path)

        if can_delete:
            _mark_windows_handle_for_delete(k32, dir_handle, attrs)
    finally:
        k32.CloseHandle(dir_handle)


def _rmtree_windows(target: str) -> None:
    _drive, tail = ntpath.splitdrive(target)
    _parent, base = ntpath.split(tail)
    if base in ("", ".", ".."):
        return
    _rmtree_walk_windows(target)


def rmtree_force(path: str | os.PathLike[str]) -> None:
    """Remove a directory tree best-effort without following or chmodding symlinks or junctions.

    Windows deletes directories directly through open non-following ``DELETE`` handles via
    ``SetFileInformationByHandle`` (omitting ``FILE_SHARE_DELETE`` while traversing). POSIX keeps
    each directory descriptor open across ``samestat`` verification and ``os.rmdir(..., dir_fd=...)``
    (the tightest POSIX guard because ``unlinkat(AT_REMOVEDIR)`` has no fd-only syscall) and fails
    closed on mode-``000`` directories when neither ``/proc/self/fd`` nor ``AT_SYMLINK_NOFOLLOW``
    ``fchmodat`` is available.
    """

    target = _normalize_rmtree_target(path)
    if not target:
        return
    if os.name == "nt":
        _rmtree_windows(target)
    else:
        _rmtree_posix(target)


def quote_cmd_arg(arg: str) -> str:
    """Quote and escape an argument for safe Windows ``cmd.exe /d /s /c`` batch invocation."""

    if not arg:
        return '""'
    if not _CMD_UNSAFE_RE.search(arg):
        return arg
    parts: list[str] = []
    chunk: list[str] = []

    def flush_quoted() -> None:
        if not chunk:
            return
        trailing = 0
        for ch in reversed(chunk):
            if ch == "\\":
                trailing += 1
            else:
                break
        parts.append('"' + "".join(chunk) + ("\\" * trailing) + '"')
        chunk.clear()

    for ch in arg:
        if ch == '"':
            flush_quoted()
            parts.append(r'\^^^"')
        elif ch == "%":
            flush_quoted()
            parts.append("^%")
        elif ch == "!":
            flush_quoted()
            parts.append("^^!")
        else:
            chunk.append(ch)
    flush_quoted()
    return "".join(parts)


def _prepare_windows_cmd_argv(argv: Sequence[str], *, comspec: str = "cmd.exe") -> str:
    """Build a ``cmd.exe /d /s /c`` command line string for a ``.cmd`` or ``.bat`` launcher."""

    inner = " ".join(quote_cmd_arg(part) for part in argv)
    return f'{quote_cmd_arg(comspec)} /d /s /c "{inner}"'


_WINDOWS_DEFAULT_PATHEXT = ".COM;.EXE;.BAT;.CMD"


def _is_windows_executable_file(path: str) -> bool:
    return os.path.isfile(path) and os.access(path, os.F_OK | os.X_OK)


def _resolve_windows_executable(
    command: str,
    env: Mapping[str, str],
    *,
    cwd: str | os.PathLike[str] | None = None,
) -> str | None:
    """Resolve ``command`` against ``env['PATH']`` and ``env['PATHEXT']`` without reading ambient process env."""

    if not command:
        return None
    cwd_str = os.fspath(cwd) if cwd is not None else ""
    use_nt_target = (
        os.name == "nt"
        or "\\" in command
        or bool(WINDOWS_DRIVE_PATH_RE.match(command))
        or "\\" in cwd_str
        or bool(WINDOWS_DRIVE_PATH_RE.match(cwd_str))
    )
    target_mod = ntpath if use_nt_target else os.path

    target = command
    if cwd is not None and target_mod.dirname(command) and not target_mod.isabs(command):
        target = target_mod.join(cwd_str, command)

    dirname, bare = target_mod.split(target)
    if dirname:
        search_dirs = [dirname]
    else:
        search_path = get_env_var(env, "PATH", platform="win32") or ""
        if not search_path:
            return None
        if (
            os.name != "nt"
            and ";" not in search_path
            and ":" in search_path
            and not WINDOWS_DRIVE_PATH_RE.match(search_path)
        ):
            search_dirs = [directory for directory in search_path.split(":") if directory]
        else:
            search_dirs = [directory for directory in search_path.split(";") if directory]

    pathext_val = get_env_var(env, "PATHEXT", platform="win32")
    pathext_raw = pathext_val if pathext_val is not None else _WINDOWS_DEFAULT_PATHEXT
    exts = [ext for ext in pathext_raw.split(";") if ext]
    suffix = target_mod.splitext(bare)[1].upper()
    ext_candidates = [f"{bare}{ext}" for ext in exts]
    if os.name != "nt":
        ext_candidates = list(dict.fromkeys(c for ext in exts for c in (f"{bare}{ext}", f"{bare}{ext.lower()}")))
    if any(suffix == ext.upper() for ext in exts):
        candidates = [bare, *ext_candidates]
    else:
        candidates = [*ext_candidates, bare]

    for directory in search_dirs:
        join_fn = (
            ntpath.join
            if os.name == "nt" or "\\" in directory or bool(WINDOWS_DRIVE_PATH_RE.match(directory))
            else os.path.join
        )
        for candidate in candidates:
            full = join_fn(directory, candidate)
            if _is_windows_executable_file(full):
                return full
    return None


def which_executable(binary: str, env: Mapping[str, str], *, platform: str | None = None) -> str | None:
    """Resolve ``binary`` against ``env['PATH']`` without leaking ambient ``PATH`` or ``PATHEXT``."""

    if is_windows(platform) or os.name == "nt":
        win_env = normalize_windows_env(env, platform="win32")
        raw_path = win_env.get("PATH", "")
        if os.name != "nt" and ";" not in raw_path and ":" in raw_path and not WINDOWS_DRIVE_PATH_RE.match(raw_path):
            win_env["PATH"] = raw_path.replace(":", ";")
        return _resolve_windows_executable(binary, win_env)
    raw_path = env.get("PATH", "")
    if not raw_path:
        return None
    return shutil.which(binary, path=raw_path)


_REAL_SUBPROCESS_RUN = subprocess.run


class _IoCounters(ctypes.Structure):
    _fields_ = [
        ("ReadOperationCount", ctypes.c_uint64),
        ("WriteOperationCount", ctypes.c_uint64),
        ("OtherOperationCount", ctypes.c_uint64),
        ("ReadTransferCount", ctypes.c_uint64),
        ("WriteTransferCount", ctypes.c_uint64),
        ("OtherTransferCount", ctypes.c_uint64),
    ]


class _JobObjectBasicLimitInformation(ctypes.Structure):
    _fields_ = [
        ("PerProcessUserTimeLimit", ctypes.c_int64),
        ("PerJobUserTimeLimit", ctypes.c_int64),
        ("LimitFlags", ctypes.c_uint32),
        ("MinimumWorkingSetSize", ctypes.c_size_t),
        ("MaximumWorkingSetSize", ctypes.c_size_t),
        ("ActiveProcessLimit", ctypes.c_uint32),
        ("Affinity", ctypes.c_size_t),
        ("PriorityClass", ctypes.c_uint32),
        ("SchedulingClass", ctypes.c_uint32),
    ]


class _JobObjectExtendedLimitInformation(ctypes.Structure):
    _fields_ = [
        ("BasicLimitInformation", _JobObjectBasicLimitInformation),
        ("IoInfo", _IoCounters),
        ("ProcessMemoryLimit", ctypes.c_size_t),
        ("JobMemoryLimit", ctypes.c_size_t),
        ("PeakProcessMemoryUsed", ctypes.c_size_t),
        ("PeakJobMemoryUsed", ctypes.c_size_t),
    ]


class _ThreadEntry32(ctypes.Structure):
    _fields_ = [
        ("dwSize", ctypes.c_uint32),
        ("cntUsage", ctypes.c_uint32),
        ("th32ThreadID", ctypes.c_uint32),
        ("th32OwnerProcessID", ctypes.c_uint32),
        ("tpBasePri", ctypes.c_int32),
        ("tpDeltaPri", ctypes.c_int32),
        ("dwFlags", ctypes.c_uint32),
    ]


class _WindowsKillJob:
    """Non-inherited Win32 Job Object with ``JOB_OBJECT_LIMIT_KILL_ON_JOB_CLOSE``."""

    def __init__(self, kernel32: Any, handle: int) -> None:
        self._k32 = kernel32
        self._handle: int | None = handle

    def assign(self, process_handle: int) -> bool:
        if not self._handle:
            return False
        ctypes.set_last_error(0)
        if self._k32.AssignProcessToJobObject(self._handle, process_handle):
            return True
        err = ctypes.get_last_error()
        if err == 5:  # ERROR_ACCESS_DENIED (legacy non-nested job host)
            self.close()
            return False
        self.close()
        raise OSError(err, "AssignProcessToJobObject failed")

    def terminate(self) -> None:
        if self._handle:
            self._k32.TerminateJobObject(self._handle, 1)

    def close(self) -> None:
        if self._handle:
            handle = self._handle
            self._handle = None
            self._k32.CloseHandle(handle)


def _win32_kernel32() -> Any:
    k32 = ctypes.WinDLL("kernel32", use_last_error=True)
    k32.CreateJobObjectW.argtypes = [ctypes.c_void_p, ctypes.c_wchar_p]
    k32.CreateJobObjectW.restype = ctypes.c_void_p
    k32.SetInformationJobObject.argtypes = [ctypes.c_void_p, ctypes.c_int, ctypes.c_void_p, ctypes.c_uint32]
    k32.SetInformationJobObject.restype = ctypes.c_int
    k32.AssignProcessToJobObject.argtypes = [ctypes.c_void_p, ctypes.c_void_p]
    k32.AssignProcessToJobObject.restype = ctypes.c_int
    k32.TerminateJobObject.argtypes = [ctypes.c_void_p, ctypes.c_uint32]
    k32.TerminateJobObject.restype = ctypes.c_int
    k32.CloseHandle.argtypes = [ctypes.c_void_p]
    k32.CloseHandle.restype = ctypes.c_int
    k32.CreateToolhelp32Snapshot.argtypes = [ctypes.c_uint32, ctypes.c_uint32]
    k32.CreateToolhelp32Snapshot.restype = ctypes.c_void_p
    k32.Thread32First.argtypes = [ctypes.c_void_p, ctypes.POINTER(_ThreadEntry32)]
    k32.Thread32First.restype = ctypes.c_int
    k32.Thread32Next.argtypes = [ctypes.c_void_p, ctypes.POINTER(_ThreadEntry32)]
    k32.Thread32Next.restype = ctypes.c_int
    k32.OpenThread.argtypes = [ctypes.c_uint32, ctypes.c_int, ctypes.c_uint32]
    k32.OpenThread.restype = ctypes.c_void_p
    k32.ResumeThread.argtypes = [ctypes.c_void_p]
    k32.ResumeThread.restype = ctypes.c_uint32
    return k32


def _create_windows_kill_job() -> _WindowsKillJob | None:
    if os.name != "nt":
        return None
    try:
        k32 = _win32_kernel32()
        handle = k32.CreateJobObjectW(None, None)
        if not handle:
            return None
        info = _JobObjectExtendedLimitInformation()
        info.BasicLimitInformation.LimitFlags = 0x00002000  # JOB_OBJECT_LIMIT_KILL_ON_JOB_CLOSE
        if not k32.SetInformationJobObject(handle, 9, ctypes.byref(info), ctypes.sizeof(info)):
            k32.CloseHandle(handle)
            return None
        return _WindowsKillJob(k32, int(handle))
    except OSError:
        return None


def _resume_windows_process(proc: subprocess.Popen[Any]) -> None:
    proc_handle = int(proc._handle)  # type: ignore[attr-defined]
    try:
        ntdll = ctypes.WinDLL("ntdll")
        ntdll.NtResumeProcess.argtypes = [ctypes.c_void_p]
        ntdll.NtResumeProcess.restype = ctypes.c_int32
        if int(ntdll.NtResumeProcess(proc_handle)) == 0:
            return
    except (OSError, AttributeError):
        pass

    k32 = _win32_kernel32()
    invalid_handle = ctypes.c_void_p(-1).value
    ctypes.set_last_error(0)
    snap = k32.CreateToolhelp32Snapshot(0x00000004, 0)  # TH32CS_SNAPTHREAD
    if not snap or snap == invalid_handle:
        raise OSError(ctypes.get_last_error(), "CreateToolhelp32Snapshot failed")
    resumed = 0
    try:
        entry = _ThreadEntry32()
        entry.dwSize = ctypes.sizeof(_ThreadEntry32)
        ctypes.set_last_error(0)
        if not k32.Thread32First(snap, ctypes.byref(entry)):
            raise OSError(ctypes.get_last_error(), "Thread32First failed")
        while True:
            if entry.th32OwnerProcessID == proc.pid:
                th = k32.OpenThread(0x0002, 0, entry.th32ThreadID)  # THREAD_SUSPEND_RESUME
                if th:
                    try:
                        res = k32.ResumeThread(th)
                        if res != 0xFFFFFFFF:
                            resumed += 1
                    finally:
                        k32.CloseHandle(th)
            ctypes.set_last_error(0)
            if not k32.Thread32Next(snap, ctypes.byref(entry)):
                break
    finally:
        k32.CloseHandle(snap)
    if resumed == 0 and proc.poll() is None:
        raise OSError("Failed to resume any thread for suspended child process")


def _close_windows_popen_pipes(proc: Any) -> None:
    """Close Popen pipes without deadlocking on BufferedReader locks held by live reader threads."""

    stdin_stream = getattr(proc, "stdin", None)
    if stdin_stream is not None:
        with contextlib.suppress(OSError):
            stdin_stream.close()
    for stream_attr, thread_attr in (("stdout", "stdout_thread"), ("stderr", "stderr_thread")):
        stream = getattr(proc, stream_attr, None)
        if stream is None:
            continue
        reader = getattr(proc, thread_attr, None)
        if reader is None or not reader.is_alive():
            with contextlib.suppress(OSError):
                stream.close()


def _kill_windows_process_tree(pid: int) -> None:
    """Terminate ``pid`` and all descendant processes on Windows so inherited pipes do not hang."""

    system_root = os.environ.get("SYSTEMROOT") or os.environ.get("WINDIR") or r"C:\Windows"
    taskkill = ntpath.join(system_root, "System32", "taskkill.exe")
    exe = taskkill if os.path.isfile(taskkill) else (shutil.which("taskkill") or "taskkill")
    try:
        _REAL_SUBPROCESS_RUN(
            [exe, "/F", "/T", "/PID", str(pid)],
            capture_output=True,
            timeout=5.0,
            check=False,
        )
    except (OSError, subprocess.SubprocessError):
        pass


def _decode_subprocess_stream(raw: bytes | str | None, *, errors: str = "strict") -> str:
    if raw is None:
        return ""
    text = raw if isinstance(raw, str) else raw.decode("utf-8", errors=errors)
    return text.replace("\r\n", "\n").replace("\r", "\n")


def run_subprocess_bounded(
    run_args: list[str] | str,
    *,
    cwd: str | os.PathLike[str] | None = None,
    env: Mapping[str, str] | None = None,
    timeout: float = DEFAULT_TIMEOUT_SECONDS,
    errors: str = "strict",
    subproc_run: Any = None,
    **run_kwargs: Any,
) -> subprocess.CompletedProcess[str]:
    """Run a child process with bounded timeout, killing the full process tree on Windows timeouts."""

    runner = subprocess.run if subproc_run is None else subproc_run
    if os.name == "nt" and runner is _REAL_SUBPROCESS_RUN:
        job = _create_windows_kill_job()
        popen_kwargs = dict(run_kwargs)
        if job is not None:
            popen_kwargs["creationflags"] = (
                int(popen_kwargs.get("creationflags", 0))
                | getattr(subprocess, "CREATE_NEW_PROCESS_GROUP", 0)
                | 0x00000004  # CREATE_SUSPENDED
            )
        proc: subprocess.Popen[bytes] | None = None
        try:
            proc = subprocess.Popen(
                run_args,
                cwd=cwd,
                env=env,
                stdout=subprocess.PIPE,
                stderr=subprocess.PIPE,
                **popen_kwargs,
            )
            if job is not None:
                try:
                    if not job.assign(int(proc._handle)):  # type: ignore[attr-defined]
                        job = None
                    _resume_windows_process(proc)
                except BaseException:
                    with contextlib.suppress(OSError):
                        proc.kill()
                    with contextlib.suppress(subprocess.TimeoutExpired, OSError):
                        proc.wait(timeout=1.0)
                    raise
            try:
                raw_stdout, raw_stderr = proc.communicate(timeout=timeout)
            except subprocess.TimeoutExpired:
                if job is not None:
                    job.terminate()
                _kill_windows_process_tree(proc.pid)
                with contextlib.suppress(OSError):
                    proc.kill()
                with contextlib.suppress(subprocess.TimeoutExpired, OSError):
                    proc.wait(timeout=0.5)
                try:
                    raw_stdout, raw_stderr = proc.communicate(timeout=0.5)
                except subprocess.TimeoutExpired:
                    raw_stdout, raw_stderr = b"", b""
                if proc.returncode is None:
                    proc.returncode = 1
                raise subprocess.TimeoutExpired(
                    run_args,
                    timeout,
                    output=_decode_subprocess_stream(raw_stdout, errors="replace"),
                    stderr=_decode_subprocess_stream(raw_stderr, errors="replace"),
                )
            stdout = _decode_subprocess_stream(raw_stdout, errors=errors)
            stderr = _decode_subprocess_stream(raw_stderr, errors=errors)
            return subprocess.CompletedProcess(run_args, proc.returncode, stdout, stderr)
        finally:
            if proc is not None:
                _close_windows_popen_pipes(proc)
            if job is not None:
                job.close()

    return runner(
        run_args,
        cwd=cwd,
        env=env,
        capture_output=True,
        text=True,
        encoding="utf-8",
        errors=errors,
        timeout=timeout,
        check=False,
        **run_kwargs,
    )


def run_cmd(
    argv: list[str],
    *,
    cwd: str | os.PathLike[str] | None = None,
    timeout: float = DEFAULT_TIMEOUT_SECONDS,
    env: Mapping[str, str] | None = None,
    errors: str = "strict",
) -> CommandResult:
    """Execute a subprocess with bounded timeout and normalized error capture.

    Output that is not valid text raises UnicodeDecodeError, unless ``errors`` names another way to decode it.
    """

    use_win_process = is_windows() or (os.name == "nt" and subprocess.run is _REAL_SUBPROCESS_RUN)
    effective_env = normalize_windows_env(
        os.environ if env is None else env,
        platform="win32" if use_win_process else None,
    )
    exec_cwd: str | os.PathLike[str] | None = (
        "/"
        if (os.name != "nt" and subprocess.run is _REAL_SUBPROCESS_RUN and cwd == "C:\\")
        else cwd
    )
    run_args: list[str] | str = argv
    run_kwargs: dict[str, Any] = {}
    if use_win_process and argv:
        resolved = _resolve_windows_executable(argv[0], effective_env, cwd=exec_cwd)
        if resolved is None:
            return CommandResult(
                ok=False,
                returncode=None,
                stdout="",
                stderr=f"Executable not found: {argv[0]}",
                timed_out=False,
                missing=True,
            )
        if Path(resolved).suffix.lower() in {".cmd", ".bat"}:
            comspec = (
                effective_env.get("COMSPEC")
                or get_env_var(os.environ, "COMSPEC", platform="win32")
                or shutil.which("cmd.exe")
            )
            run_args = _prepare_windows_cmd_argv([resolved, *argv[1:]], comspec=comspec or "cmd.exe")
            if comspec and ntpath.isabs(comspec):
                run_kwargs["executable"] = comspec
        else:
            run_args = [resolved, *argv[1:]]

    try:
        completed = run_subprocess_bounded(
            run_args,
            cwd=exec_cwd,
            env=effective_env,
            errors=errors,
            timeout=timeout,
            subproc_run=subprocess.run,
            **run_kwargs,
        )
    except FileNotFoundError as exc:
        return CommandResult(
            ok=False,
            returncode=None,
            stdout="",
            stderr=str(exc),
            timed_out=False,
            missing=True,
        )
    except subprocess.TimeoutExpired as exc:
        stdout = exc.stdout if isinstance(exc.stdout, str) else (exc.stdout.decode(errors="replace") if exc.stdout else "")
        stderr = exc.stderr if isinstance(exc.stderr, str) else (exc.stderr.decode(errors="replace") if exc.stderr else "")
        timeout_note = f"Command timed out after {timeout}s"
        stderr = f"{stderr.rstrip()}\n{timeout_note}" if stderr.strip() else timeout_note
        return CommandResult(
            ok=False,
            returncode=None,
            stdout=stdout,
            stderr=stderr,
            timed_out=True,
            missing=False,
        )
    return CommandResult(
        ok=completed.returncode == 0,
        returncode=completed.returncode,
        stdout=completed.stdout,
        stderr=completed.stderr,
        timed_out=False,
        missing=False,
    )


LOCAL_PREFIXES = ("/", "./", "../", "~/", "\\", ".\\", "..\\", "~\\")
WINDOWS_DRIVE_PATH_RE = re.compile(r"^[A-Za-z]:[/\\]")
GIT_URL_PREFIXES = ("git+ssh://", "git+https://", "git+file://", "ssh://", "https://", "file://")
SCP_SOURCE_RE = re.compile(r"^(?P<user>[A-Za-z0-9._-]+)@(?P<host>[A-Za-z0-9.-]+):(?P<path>[^/].*)$")
GITHUB_SOURCE_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9-]*/[A-Za-z0-9._-]+$")
PACKAGE_TARGET_RE = re.compile(
    r"^(?P<dist>[A-Za-z0-9][A-Za-z0-9._-]*)(?:\[[A-Za-z0-9._,-]+\])?(?:(?:[<>]=?|[=!~]=)[A-Za-z0-9.*+!,<>=~-]+)?$"
)


def classify_source(value: str) -> str | None:
    """Classify an install source as ``local``, ``git``, ``scp``, ``github``, or ``package``."""

    if value.startswith("-") or any(ord(char) < 32 for char in value):
        return None
    if value in (".", "..", "~") or value.startswith(LOCAL_PREFIXES) or WINDOWS_DRIVE_PATH_RE.match(value):
        return "local"
    if any(char.isspace() for char in value):
        return None
    if value.startswith(GIT_URL_PREFIXES):
        return "git"
    if SCP_SOURCE_RE.match(value):
        return "scp"
    if GITHUB_SOURCE_RE.match(value):
        return "github"
    if PACKAGE_TARGET_RE.match(value):
        return "package"
    return None
