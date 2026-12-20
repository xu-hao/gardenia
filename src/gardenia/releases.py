"""Plugin releases: reading a plugin's release tags, and choosing the release a host should run.

Nothing here knows a client. An adapter in clients.py turns a chosen release into its client's files and commands.
"""

from __future__ import annotations

from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass
from functools import partial
import os
import re
import shlex
import shutil
import threading
import time
from typing import Any, Callable, Iterable, Mapping, Sequence
from urllib.parse import urlsplit

from gardenia.models import SCP_SOURCE_RE, PluginSpec, classify_source, parse_version, run_cmd

TAG_READ_TIMEOUT_SECONDS = 15.0
# The pause before each further attempt, so a read is tried once more than there are pauses.
TAG_READ_PAUSES_SECONDS: tuple[float, ...] = (1.0, 2.0)

# A version as parse_version returns it, which compares by MAJOR, MINOR, PATCH, then pre-release.
Version = tuple[float, float, float, int, str]

_NUMBER = r"(?:0|[1-9][0-9]*)"
_RELEASE_REF_RE = re.compile(rf"refs/tags/(v{_NUMBER}\.{_NUMBER}\.{_NUMBER})")


@dataclass(frozen=True)
class Release:
    """One release of a plugin: a tag in a Git repository."""

    url: str
    tag: str


@dataclass(frozen=True)
class TagRead:
    """The release tags of one repository, or why they could not be read and what to do about it."""

    tags: tuple[str, ...] = ()
    problem: str = ""
    remedy: str = ""


@dataclass(frozen=True)
class WantedRelease:
    """The release a plugin on the release channel should run on this host, or why it is unknown.

    problem is worded to follow "because", and remedy is a sentence.
    """

    release: Release | None = None
    problem: str = ""
    remedy: str = ""
    # Whether a switch that an earlier run began may still be finished with the release that it was for.
    resumable: bool = True


def release_url(source: str) -> str:
    """Return the address that Git and the clients clone a plugin's source from."""

    if classify_source(source) == "github":
        return f"https://github.com/{source.removesuffix('.git')}.git"
    return source.removeprefix("git+")


def same_repository(left: str, right: str) -> bool:
    """Whether two Git addresses name one repository, whatever their protocol, user, port, or .git suffix."""

    return _repository_key(left) == _repository_key(right)


def _repository_key(url: str) -> tuple[str, str]:
    scp = SCP_SOURCE_RE.match(url)
    if scp is not None:
        host, path = scp["host"], scp["path"]
    else:
        try:
            parts = urlsplit(url)
        except ValueError:
            return "", url
        host, path = parts.hostname or "", parts.path
    return host.casefold(), path.strip("/").removesuffix(".git").casefold()


def read_release_tags(url: str, env: Mapping[str, str], *, pause: Callable[[float], Any] = time.sleep) -> TagRead:
    """Read a repository's stable release tags, trying a failed read again a few times. Git never prompts.

    pause waits the given seconds before another attempt, and returns True when there must be none.
    """

    if shutil.which("git", path=env.get("PATH")) is None:
        return TagRead(problem="git was not found on PATH", remedy="Install git.")
    command = ["git", "ls-remote", "--tags", url]
    attempts = len(TAG_READ_PAUSES_SECONDS) + 1
    for attempt in range(attempts):
        if attempt and pause(TAG_READ_PAUSES_SECONDS[attempt - 1]):
            break
        # Outside any repository, so that the settings of the one gardenia runs in do not redirect the address.
        result = run_cmd(
            command,
            cwd=os.sep,
            timeout=TAG_READ_TIMEOUT_SECONDS,
            env={**env, "GIT_TERMINAL_PROMPT": "0"},
            errors="replace",
        )
        if result.ok:
            refs = (line.partition("\t")[2] for line in result.stdout.splitlines())
            return TagRead(tags=tuple(match[1] for match in map(_RELEASE_REF_RE.fullmatch, refs) if match))
    detail = " ".join((result.stderr.strip() or result.stdout.strip() or f"exit code {result.returncode}").split()).rstrip(".")
    line = shlex.join(command)
    return TagRead(problem=f"'{line}' failed {attempts} times: {detail}", remedy=f"Run '{line}' to see why.")


def read_plugin_tags(plugins: Sequence[PluginSpec], env: Mapping[str, str]) -> dict[str, TagRead]:
    """Read the release tags of every plugin, by plugin name, asking all the repositories at once."""

    if not plugins:
        return {}
    stop = threading.Event()
    with ThreadPoolExecutor(max_workers=len(plugins)) as pool:
        try:
            read = partial(read_release_tags, env=env, pause=stop.wait)
            reads = pool.map(read, [release_url(plugin.source) for plugin in plugins])
            return {plugin.name: tags for plugin, tags in zip(plugins, reads)}
        finally:
            # The pool waits for its threads, so an interrupt has to end their retries.
            stop.set()


def newest_release_tag(tags: Iterable[str], ceiling: Version | None = None) -> str | None:
    """Return the highest tag by version, and none above the ceiling when there is one."""

    versions = [(version, tag) for tag in tags if (version := parse_version(tag)) is not None]
    allowed = [(version, tag) for version, tag in versions if ceiling is None or version <= ceiling]
    return max(allowed)[1] if allowed else None


def wanted_release(
    plugin: PluginSpec, read: TagRead, *, cli: Mapping[str, Any] | None = None, ceiling: Version | None = None
) -> WantedRelease:
    """Choose the newest release of a plugin that is not above its linked CLI.

    cli is what the host check found of that CLI, and None when the plugin has none. ceiling stands in for it while
    the run has yet to change the CLI.
    """

    if read.problem:
        return WantedRelease(problem=read.problem, remedy=read.remedy)
    if not read.tags:
        return WantedRelease(
            problem="its repository has no vMAJOR.MINOR.PATCH tag",
            remedy='Set channel = "default-branch" for it in the host configuration until it has a release.',
        )
    # A CLI that is not supported on this platform never runs beside the plugin, so it holds nothing back.
    if cli is not None and cli["status"] != "skipped":
        binary = cli["binary"]
        if not cli["installed"]:
            return WantedRelease(
                problem=f"its CLI '{binary}' was not found on PATH",
                remedy="Run 'gardenia host setup' to install the CLI, or add its directory to PATH.",
            )
        ceiling = parse_version(cli["version"]) if cli["status"] != "error" else None
        if ceiling is None:
            return WantedRelease(
                problem=f"the version of its CLI '{binary}' could not be read", remedy=f"Run '{binary} --version' to see why."
            )
    tag = newest_release_tag(read.tags, ceiling)
    if tag is None:
        limit = f"its CLI '{cli['binary']}' {cli['version']}" if cli is not None else "the CLI that this run installs"
        return WantedRelease(
            problem=f"every release is above {limit}",
            remedy="Run 'gardenia host setup --upgrade' to upgrade the CLI.",
            resumable=False,
        )
    return WantedRelease(Release(release_url(plugin.source), tag))
