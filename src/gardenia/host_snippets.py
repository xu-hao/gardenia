"""Host-scoped standing rule blocks in each client's user-level instruction file.

A ``[[plugins]]`` entry with ``host_snippet = true`` has its ``AGENTS.snippet.md`` stamped there, between its
``<!-- <name>:begin -->`` / ``<!-- <name>:end -->`` markers. Only the blocks of plugins with their own
``[[plugins]]`` entry are ever read, written, or removed; no repository file is.
"""

from __future__ import annotations

from dataclasses import dataclass
import os
from pathlib import Path
import stat
import tempfile
from typing import Callable, Mapping, Sequence

from gardenia.clients import ADAPTERS, PluginListings
from gardenia.models import SUPPORTED_CLIENTS, GardeniaError, PluginSpec
from gardenia.repo import apply_sibling_block, extract_sibling_block, remove_sibling_block, render_sibling_block

# Returns (block body, None), or (None, why there is none).
ResolveBody = Callable[[PluginSpec], tuple[str | None, str | None]]


@dataclass(frozen=True)
class SnippetTarget:
    """The state of one plugin's block in one client's instruction file."""

    client: str
    plugin: str
    wanted: bool
    # ok, missing, drifted, stale, malformed, unavailable (see detail), or not-installed.
    status: str
    path: Path | None = None
    body: str | None = None
    detail: str | None = None

    def to_dict(self) -> dict[str, str | None]:
        return {
            "client": self.client,
            "plugin": self.plugin,
            "path": None if self.path is None else str(self.path),
            "status": self.status,
        }


def _read(path: Path) -> tuple[str, bool]:
    """Return (text, crlf). A file with only CRLF line ends is read with LF ones and written back with CRLF."""

    try:
        text = path.read_bytes().decode("utf-8")
    except FileNotFoundError:
        return "", False
    crlf = "\r\n" in text and text.count("\r\n") == text.count("\n")
    return (text.replace("\r\n", "\n") if crlf else text), crlf


def _write(path: Path, text: str, *, crlf: bool = False) -> None:
    """Replace the file a path leads to in one step, keeping its permissions and any symbolic link to it."""

    target = Path(os.path.realpath(path))
    target.parent.mkdir(parents=True, exist_ok=True)
    mode = stat.S_IMODE(target.stat().st_mode) if target.exists() else None
    if mode is None:
        umask = os.umask(0)
        os.umask(umask)
        mode = 0o666 & ~umask
    handle, temporary = tempfile.mkstemp(prefix=f".{target.name}.", dir=target.parent)
    try:
        with os.fdopen(handle, "wb") as stream:
            stream.write((text.replace("\n", "\r\n") if crlf else text).encode("utf-8"))
        os.chmod(temporary, mode)
        os.replace(temporary, target)
    finally:
        Path(temporary).unlink(missing_ok=True)


def _repository_file(path: Path) -> str | None:
    """Return why writing to a path would change a repository's own instructions, or None."""

    target = Path(os.path.realpath(path))
    if target.name in ("AGENTS.md", "CLAUDE.md") and (target.parent / ".git").exists():
        return f"it leads to {target}, a repository's own instruction file, which host setup never changes"
    return None


def _state(path: Path, name: str, body: str | None) -> tuple[str, str | None]:
    """Compare the block in a file with body, or with no block at all when body is None."""

    try:
        text, _ = _read(path)
    except (OSError, UnicodeDecodeError) as exc:
        return "unavailable", f"could not read {path}: {exc}"
    block, malformed = extract_sibling_block(text, name)
    if malformed:
        return "malformed", None
    if body is None:
        return ("ok" if block is None else "stale"), None
    if block is None:
        return "missing", None
    return ("ok" if block == render_sibling_block(name, body) else "drifted"), None


def inspect_host_snippets(
    specs: Sequence[PluginSpec],
    *,
    clients: Mapping[str, str],
    env: Mapping[str, str],
    home: Path,
    listings: PluginListings,
    resolve: ResolveBody,
    platform: str | None = None,
) -> list[SnippetTarget]:
    """Read (only) the block of each configured plugin on each client, given as name to binary path.

    ``specs`` are the plugins with a ``[[plugins]]`` entry; one that is not to have a block on a client is
    reported only when a block or broken marker of it is there.
    """

    def wants(spec: PluginSpec, client: str) -> bool:
        return spec.host_snippet and client in spec.clients

    # Two clients can share one file through a symbolic link, so a block stays while any of them wants it.
    kept: set[tuple[str, str]] = set()
    for client in SUPPORTED_CLIENTS:
        shared = ADAPTERS[client].instructions_file(env, home, platform=platform)
        if shared is not None:
            kept.update((os.path.realpath(shared), spec.name) for spec in specs if wants(spec, client))

    resolved: dict[str, tuple[str | None, str | None]] = {}
    targets: list[SnippetTarget] = []
    for client, binary in clients.items():
        if not specs:
            break
        adapter = ADAPTERS[client]
        plugins, error = adapter.inspect_plugins(
            binary, env=env, home=home, findings=[], specs=specs, listings=listings, platform=platform
        )
        for spec in specs:
            wanted = wants(spec, client)
            info = plugins.get(spec.name) or {}
            installed = bool(info.get("installed"))
            shared = adapter.instructions_file(env, home, platform=platform)
            path = shared
            if path is None and installed:
                path = adapter.plugin_instructions_file(info)

            def target(status: str, *, body: str | None = None, detail: str | None = None) -> SnippetTarget:
                return SnippetTarget(client, spec.name, wanted, status, path, body, detail)

            if not wanted:
                if path is None or (shared is not None and (os.path.realpath(path), spec.name) in kept):
                    continue
                status, detail = _state(path, spec.name, None)
                if status == "stale":
                    detail = _repository_file(path)
                    targets.append(target("unavailable" if detail else status, detail=detail))
                elif status != "ok":
                    targets.append(target(status, detail=detail))
                continue
            # An unreadable plugin list has a finding of its own, and says nothing about what is installed.
            if error is not None or not installed:
                targets.append(target("not-installed", detail=error))
                continue
            if path is None:
                targets.append(target("unavailable", detail=f"{adapter.label} reports no directory for the plugin"))
                continue
            if spec.name not in resolved:
                resolved[spec.name] = resolve(spec)
            body, problem = resolved[spec.name]
            problem = problem or _repository_file(path)
            if body is None or problem is not None:
                targets.append(target("unavailable", detail=problem))
                continue
            status, detail = _state(path, spec.name, body)
            targets.append(target(status, body=body, detail=detail))
    return targets


def write_host_snippet(target: SnippetTarget) -> None:
    """Stamp, refresh, or remove the one block of a missing, drifted, or stale target."""

    assert target.path is not None
    text, crlf = _read(target.path)
    if target.body is None:
        updated = remove_sibling_block(text, target.plugin)
    elif text:
        updated = apply_sibling_block(text, target.plugin, target.body)
    else:
        updated = render_sibling_block(target.plugin, target.body) + "\n"
    _write(target.path, updated, crlf=crlf)


def read_surrounding_prose(path: Path, name: str) -> str | None:
    """Return the text around a plugin's block, or None when the file has no sound block or nothing else."""

    try:
        text, _ = _read(path)
        if extract_sibling_block(text, name)[0] is None:
            return None
        rest = remove_sibling_block(text, name)
    except (OSError, UnicodeDecodeError, GardeniaError):
        return None
    return rest if rest.strip() else None


def restore_prose(path: Path, prose: str) -> bool:
    """Write prose back where a reinstalled plugin has no instruction file of its own."""

    if path.exists() or not path.parent.parent.is_dir():
        return False
    _write(path, prose)
    return True
