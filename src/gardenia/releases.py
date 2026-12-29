"""The releases of a plugin: the tags in its repository, and gardenia's local checkout of one of them.

Nothing here knows a client. On the release channel, every client installs a plugin from that checkout.
"""

from __future__ import annotations

import contextlib
from dataclasses import dataclass, field, replace
import os
from pathlib import Path
import re
import tempfile
import time
from typing import Callable, Mapping

from gardenia.models import CommandResult, classify_source, outside_repo_cwd, rmtree_force, run_cmd

READ_TIMEOUT_SECONDS = 15.0
FETCH_TIMEOUT_SECONDS = 300.0
# The pause before each further attempt, so Git gets one attempt more than there are pauses.
RETRY_PAUSES_SECONDS: tuple[float, ...] = (1.0, 2.0)
# Says which release a checkout holds. It lies in .git, so the files of the release stay as they are. A client that
# copies the whole checkout copies it too.
MARK_FILE = Path(".git", "gardenia-release")

# MAJOR, MINOR, and PATCH.
Version = tuple[float, ...]

_NUMBER = r"(0|[1-9][0-9]*)"
_RELEASE_REF_RE = re.compile(rf"^(\S+)\srefs/tags/v{_NUMBER}\.{_NUMBER}\.{_NUMBER}$", re.MULTILINE)
# The last group marks a build that comes before its release, such as 0.10.0.dev1, 0.10.0rc1, or 0.10.0-beta.2.
_VERSION_RE = re.compile(
    r"(?<![0-9a-z._-])v?(\d+)\.(\d+)\.(\d+)(-|[._]?(?:dev|alpha|beta|preview|pre|rc|a|b|c)(?![a-z]))?", re.IGNORECASE
)
# A Git hook sets these, and they would lead Git into the repository of that hook.
_HOOK_VARIABLES = ("GIT_DIR", "GIT_COMMON_DIR", "GIT_WORK_TREE", "GIT_INDEX_FILE", "GIT_OBJECT_DIRECTORY")


def release_limit(text: str | None) -> Version | None:
    """Return the version in a text as a limit for releases. 0.10.0.dev1 lies between every 0.9 release and 0.10.0."""

    found = _VERSION_RE.search(text or "")
    if found is None:
        return None
    major, minor, patch = (int(number) for number in found.groups()[:3])
    return major, minor, patch - 0.5 if found[4] else patch


@dataclass(frozen=True)
class Release:
    """The release of a plugin that this host should run, or the reason why it is unknown."""

    url: str
    # The Git object of each release tag.
    tags: Mapping[Version, str] = field(default_factory=dict)
    version: Version | None = None
    reason: str | None = None

    @property
    def tag(self) -> str | None:
        return None if self.version is None else "v" + ".".join(str(number) for number in self.version)

    @property
    def mark(self) -> str:
        # The object tells releases of one name apart: those of two repositories, and those before and after a tag moved.
        return f"{self.tag} {self.object_id}"

    @property
    def object_id(self) -> str:
        return self.tags.get(self.version, "")

    def up_to(self, limit: Version, cli: str) -> Release:
        """Return the newest release that is not above the limit of the plugin's CLI."""

        if not self.tags:
            return self
        version = max((tag for tag in self.tags if tag <= limit), default=None)
        return replace(self, version=version, reason=None if version else f"every release of {self.url} is above {cli}")


def release_url(source: str) -> str:
    """Return the address that Git reads a plugin's source from."""

    return f"https://github.com/{source}" if classify_source(source) == "github" else source.removeprefix("git+")


def read_release(source: str, env: Mapping[str, str]) -> Release:
    """Read the release tags of a plugin's source, and return its newest release."""

    url = release_url(source)
    result = _git(["ls-remote", "--tags", url], env=env, timeout=READ_TIMEOUT_SECONDS)
    if not result.ok:
        return Release(url, reason=f"the tags of {url} could not be read ({_detail(result)})")
    tags = {tuple(map(int, numbers)): tag for tag, *numbers in _RELEASE_REF_RE.findall(result.stdout)}
    if not tags:
        return Release(url, reason=f"{url} has no vMAJOR.MINOR.PATCH tag")
    return Release(url, tags, max(tags))


def source_problem(source: str, env: Mapping[str, str]) -> str | None:
    """Return why a plugin cannot be installed from its source without the release channel, or None."""

    if classify_source(source) == "local":
        return None if Path(source).is_dir() else f"{source} is not a directory"
    url = release_url(source)
    result = _git(["ls-remote", "--exit-code", url, "HEAD"], env=env, timeout=READ_TIMEOUT_SECONDS)
    return None if result.ok else f"the default branch of {url} could not be read ({_detail(result)})"


def held_release(directory: str | Path | None) -> str | None:
    """Return the mark of the release in a directory, which is a checkout, a client's copy of one, or a part of them."""

    for place in (Path(directory), *Path(directory).parents) if directory is not None else ():
        with contextlib.suppress(OSError, UnicodeDecodeError):
            return (place / MARK_FILE).read_text(encoding="utf-8")
    return None


def fetch_release(
    release: Release, directory: Path, env: Mapping[str, str], problem_in: Callable[[Path], str | None]
) -> str | None:
    """Make a directory the checkout of a release, and return why that failed, or None.

    The new checkout is complete, and problem_in has found nothing wrong with it, before two renames put it in the place
    of the old one, which clients may be reading.
    """

    if held_release(directory) == release.mark:
        return problem_in(directory)
    # A new repository has the object format of Git's settings, and can fetch only from sources with the same one.
    env = {**env, "GIT_DEFAULT_HASH": "sha1" if len(release.object_id) == 40 else "sha256"}
    try:
        directory.parent.mkdir(parents=True, exist_ok=True)
        scratch = Path(tempfile.mkdtemp(prefix=f".{directory.name}-", dir=directory.parent))
        try:
            new, old = scratch / "new", scratch / "old"
            for command in (
                ["init", "--quiet", str(new)],
                # The full name of the ref, because a branch can have the name of the tag.
                ["-C", str(new), "fetch", "--quiet", "--depth", "1", release.url, f"refs/tags/{release.tag}"],
                ["-C", str(new), "checkout", "--quiet", "FETCH_HEAD"],
            ):
                result = _git(command, env=env, timeout=FETCH_TIMEOUT_SECONDS)
                if not result.ok:
                    return f"release {release.tag} of {release.url} could not be fetched ({_detail(result)})"
            problem = problem_in(new)
            if problem is not None:
                return problem
            (new / MARK_FILE).write_text(release.mark, encoding="utf-8")
            if directory.exists():
                directory.rename(old)
            try:
                new.rename(directory)
            except OSError:
                if old.exists():
                    old.rename(directory)
                raise
        finally:
            rmtree_force(scratch)
    except OSError as exc:
        return f"release {release.tag} of {release.url} could not be put in {directory} ({exc})"
    return None


def _git(arguments: list[str], *, env: Mapping[str, str], timeout: float) -> CommandResult:
    """Run Git outside any repository and without prompts, and try again a few times when it fails."""

    own = {name: value for name, value in env.items() if name.upper() not in _HOOK_VARIABLES}
    own["GIT_TERMINAL_PROMPT"] = "0"
    for pause in (*RETRY_PAUSES_SECONDS, None):
        result = run_cmd(["git", *arguments], cwd=outside_repo_cwd(), env=own, timeout=timeout, errors="replace")
        if result.ok or pause is None:
            break
        time.sleep(pause)
    return result


def _detail(result: CommandResult) -> str:
    return " ".join(result.stderr.split()) or f"exit code {result.returncode}"
