"""Shared data models, version parsing, and subprocess helpers for gardenia."""

from __future__ import annotations

from dataclasses import asdict, dataclass
import math
import os
from pathlib import Path
import re
import subprocess
import tempfile
from typing import Any, Literal, Mapping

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


@dataclass(frozen=True)
class CliSpec:
    """Definition of a managed host-level CLI tool."""

    name: str
    binary: str
    min_version: str
    linux_only: bool = False
    install_target: str = ""

    @property
    def target(self) -> str:
        """Return the ``uv tool install`` / ``pipx install`` argument."""

        return self.install_target or self.name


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
    CliSpec(name="howhard", binary="howhard", min_version="6.0.0", linux_only=False),
    CliSpec(name="agroute", binary="agr", min_version="0.7.0", linux_only=False),
    CliSpec(name="agcoord", binary="agc", min_version="0.10.0", linux_only=True),
    CliSpec(name="portula", binary="portula", min_version="0.2.0", linux_only=True),
)

# agrein is plugin-only: its plugin has no CLI to compare versions with.
BUILTIN_PLUGINS: tuple[PluginSpec, ...] = (
    PluginSpec(name="agrein", source=f"{GITHUB_OWNER}/agrein"),
    PluginSpec(name="agcoord", source=f"{GITHUB_OWNER}/agcoord", cli="agcoord"),
    PluginSpec(name="howhard", source=f"{GITHUB_OWNER}/howhard", cli="howhard"),
    PluginSpec(name="agroute", source=f"{GITHUB_OWNER}/agroute", cli="agroute"),
    PluginSpec(name="portula", source=f"{GITHUB_OWNER}/portula", cli="portula", requires_cli=True),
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
    # The commands that finish a plugin's switch to another channel, on the step that stopped it half-way.
    recovery: list[str] | None = None
    # What a write_file step of a plugin writes. It is not reported.
    text: str | None = None

    def to_dict(self) -> dict[str, Any]:
        data = asdict(self)
        del data["text"]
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

    effective_env = dict(os.environ if env is None else env)
    try:
        completed = subprocess.run(
            argv,
            cwd=cwd,
            env=effective_env,
            capture_output=True,
            text=True,
            errors=errors,
            timeout=timeout,
            check=False,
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


def write_text_atomically(path: Path, text: str) -> None:
    """Replace a file through a sibling temporary file, so a reader sees the old text or the new, never a part."""

    path.parent.mkdir(parents=True, exist_ok=True)
    tmp_path: str | None = None
    try:
        with tempfile.NamedTemporaryFile(
            mode="w",
            encoding="utf-8",
            dir=path.parent,
            prefix=f".{path.name}.",
            suffix=".tmp",
            delete=False,
        ) as fh:
            tmp_path = fh.name
            fh.write(text)
            fh.flush()
            os.fsync(fh.fileno())
        os.replace(tmp_path, path)
        tmp_path = None
    finally:
        if tmp_path is not None:
            try:
                os.unlink(tmp_path)
            except OSError:
                pass


LOCAL_PREFIXES = ("/", "./", "../", "~/")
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
    if value in (".", "..", "~") or value.startswith(LOCAL_PREFIXES):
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
