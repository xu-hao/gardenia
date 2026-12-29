"""Per-repository policy rendering, initialization, and diagnostics (strictly isolated from host state)."""

from __future__ import annotations

from copy import deepcopy
from dataclasses import asdict, dataclass, field, replace
import errno
import json
import os
from pathlib import Path
import re
import shlex
import shutil
import sys
import tomllib
from typing import TYPE_CHECKING, Any, Mapping, Sequence
import uuid

from gardenia import __version__
from gardenia.models import (
    AGCOORD_CONFIG_FILENAME,
    CHECK_FORMAT,
    DEFAULT_TIMEOUT_SECONDS,
    ENTRY_NAME_RE,
    MANAGED_BEGIN,
    MANAGED_END,
    PLUGIN_SNIPPET_FILENAME,
    RESERVED_ENTRY_NAMES,
    Finding,
    GardeniaError,
    PlannedAction,
    compute_ok,
    is_windows,
    run_cmd,
    which_executable,
)
from gardenia.params import (
    GARDENIA_PARAM_SCHEMA,
    ParamSchema,
    check_param_names_and_values,
    param_errors,
    parse_param_value,
    render_params_toml,
    resolve_params,
    split_param_arg,
    substitute_placeholders,
    toml_string,
    toml_value,
    unknown_param_error,
)

if TYPE_CHECKING:
    from gardenia.host import SnippetResolution

# Built-in plugins that may own a sibling ``AGENTS.md`` block, in cleanup order.
BUILTIN_SIBLING_TOOLS = ("agrein", "agroute", "howhard", "agcoord")

CONFIG_KEYS = frozenset({"gate", "claude_symlink", "tools", "params"})

_ANY_BLOCK_MARKER_RE = re.compile(r"<!--\s*[A-Za-z0-9][A-Za-z0-9._-]*:(?:begin|end)\s*-->")


@dataclass(frozen=True)
class RepoProfile:
    """Tracked repository profile controlling managed AGENTS.md instructions."""

    gate: str = "bash scripts/check"
    claude_symlink: bool = True
    tools: tuple[str, ...] = ("agrein", "agroute", "agcoord")
    # Explicit ``[params.<plugin>]`` values only; schema defaults are applied when resolved.
    params: Mapping[str, Mapping[str, Any]] = field(default_factory=dict)

    def validate(self) -> None:
        """Validate everything that needs no plugin schema from the host."""

        if not isinstance(self.gate, str) or not self.gate.strip():
            raise GardeniaError("Repo profile 'gate' must be a non-empty string.", exit_code=2)
        if not isinstance(self.claude_symlink, bool):
            raise GardeniaError("Repo profile 'claude_symlink' must be a boolean.", exit_code=2)
        if not isinstance(self.tools, tuple) or any(
            not isinstance(item, str) or not ENTRY_NAME_RE.fullmatch(item) for item in self.tools
        ):
            raise GardeniaError(
                "Repo profile 'tools' must be a list of tool names (letters, digits, '.', '_', '-').",
                exit_code=2,
            )
        if len(set(self.tools)) != len(self.tools):
            raise GardeniaError("Repo profile 'tools' must not contain duplicate names.", exit_code=2)
        if "agroute" in self.tools and "howhard" in self.tools:
            raise GardeniaError(
                "Repo profile 'tools' must not contain both 'agroute' and 'howhard': "
                "agroute already wraps howhard. Choose one routing plugin.",
                exit_code=2,
            )
        reserved = sorted(set(self.tools) & RESERVED_ENTRY_NAMES)
        if reserved:
            raise GardeniaError(f"Repo profile 'tools' must not list reserved name(s): {', '.join(reserved)}.", exit_code=2)
        check_param_names_and_values(self.params)
        errors = param_errors("gardenia", self.params.get("gardenia", {}), GARDENIA_PARAM_SCHEMA)
        if errors:
            raise GardeniaError(" ".join(errors), exit_code=2)

    def gardenia_params(self) -> dict[str, Any]:
        """Return ``[params.gardenia]`` with built-in defaults applied."""

        return resolve_params(GARDENIA_PARAM_SCHEMA, self.params.get("gardenia", {}))

    def to_dict(self) -> dict[str, Any]:
        data = asdict(self)
        data["tools"] = list(self.tools)
        return data


@dataclass(frozen=True)
class GitRepoInfo:
    """Resolved Git repository root and common state directory."""

    root: Path
    git_dir: Path
    git_common_dir: Path
    is_linked_worktree: bool


def _effective_env(env: Mapping[str, str] | None) -> dict[str, str]:
    return dict(os.environ if env is None else env)


def detect_default_gate(repo_root: Path, *, platform: str | None = None) -> str:
    """Choose the first recognizable validation command for a new profile."""

    if is_windows(platform):
        for filename, command in (
            ("scripts/check.ps1", "powershell -NoProfile -File scripts/check.ps1"),
            ("scripts/check.cmd", r"scripts\check.cmd"),
            ("scripts/check.py", "python scripts/check.py"),
            ("pyproject.toml", "pytest"), ("pytest.ini", "pytest"), ("setup.py", "pytest"),
            ("Cargo.toml", "cargo test"), ("package.json", "npm test"), ("go.mod", "go test ./..."),
        ):
            if (repo_root / filename).is_file():
                return command
        makefile = repo_root / "Makefile"
        if makefile.is_file():
            rules = makefile.read_text(encoding="utf-8", errors="replace")
            for target in ("check", "test"):
                if re.search(rf"^{target}[ \t]*:", rules, re.MULTILINE):
                    return f"make {target}"
        if (repo_root / "scripts/check").is_file():
            return "bash scripts/check"
        return "powershell -NoProfile -File scripts/check.ps1"

    for filename, command in (
        ("scripts/check", "bash scripts/check"),
        ("pyproject.toml", "pytest"), ("pytest.ini", "pytest"), ("setup.py", "pytest"),
        ("Cargo.toml", "cargo test"), ("package.json", "npm test"), ("go.mod", "go test ./..."),
    ):
        if (repo_root / filename).is_file():
            return command
    makefile = repo_root / "Makefile"
    if makefile.is_file():
        rules = makefile.read_text(encoding="utf-8", errors="replace")
        for target in ("check", "test"):
            if re.search(rf"^{target}[ \t]*:", rules, re.MULTILINE):
                return f"make {target}"
    return "bash scripts/check"


def resolve_git_repo(
    repo_path: str | os.PathLike[str] | None = None,
    *,
    env: Mapping[str, str] | None = None,
) -> GitRepoInfo:
    """Resolve Git top-level, git-dir, and git-common-dir; refuse non-Git directories."""

    target = Path(repo_path).resolve() if repo_path is not None else Path.cwd().resolve()
    if not target.exists():
        raise GardeniaError(f"Repository path does not exist: {target}", exit_code=2)
    if not target.is_dir():
        raise GardeniaError(f"Repository path is not a directory: {target}", exit_code=2)

    res = run_cmd(
        ["git", "rev-parse", "--show-toplevel", "--git-dir", "--git-common-dir"],
        cwd=target,
        timeout=DEFAULT_TIMEOUT_SECONDS,
        env=_effective_env(env),
    )
    if not res.ok:
        raise GardeniaError(
            f"Not inside a Git repository: {target}",
            exit_code=2,
        )

    lines = [line.strip() for line in res.stdout.splitlines() if line.strip()]
    if len(lines) < 3:
        raise GardeniaError(
            f"Unexpected output from git rev-parse in {target}: {res.stdout.strip()}",
            exit_code=2,
        )
    root = Path(lines[0]).resolve()
    raw_git_dir = Path(lines[1])
    raw_common_dir = Path(lines[2])
    git_dir = raw_git_dir.resolve() if raw_git_dir.is_absolute() else (target / raw_git_dir).resolve()
    git_common_dir = raw_common_dir.resolve() if raw_common_dir.is_absolute() else (target / raw_common_dir).resolve()
    return GitRepoInfo(
        root=root,
        git_dir=git_dir,
        git_common_dir=git_common_dir,
        is_linked_worktree=(git_dir != git_common_dir),
    )


def try_resolve_git_repo(
    repo_path: str | os.PathLike[str] | None = None,
    *,
    env: Mapping[str, str] | None = None,
) -> GitRepoInfo | None:
    """Resolve Git repository info or return None when outside a Git repo."""

    try:
        return resolve_git_repo(repo_path, env=env)
    except GardeniaError:
        return None


def _parse_profile_table(table: dict[str, Any], source_label: str) -> RepoProfile:
    removed = sorted(set(table) & {"routing", "agcoord"})
    if removed:
        raise GardeniaError(
            f"Removed top-level key(s) in {source_label}: {', '.join(removed)}. "
            'Built-in plugins (agrein, agroute, howhard, agcoord) now belong in tools = [...]. '
            'For the default stack, use tools = ["agrein", "agroute", "agcoord"]. '
            'Listing agcoord requires agc; omit it to run the gate directly.',
            exit_code=2,
        )
    unknown = sorted(set(table.keys()) - CONFIG_KEYS)
    if unknown:
        raise GardeniaError(
            f"Unknown key(s) in {source_label}: {', '.join(unknown)}. "
            f"Allowed keys: {', '.join(sorted(CONFIG_KEYS))}. Per-plugin settings belong in [params.<plugin>] "
            f"tables; gate resource settings belong in {AGCOORD_CONFIG_FILENAME}.",
            exit_code=2,
        )
    kwargs: dict[str, Any] = {}
    for key, val in table.items():
        if key == "tools" and isinstance(val, list):
            kwargs[key] = tuple(val)
        else:
            kwargs[key] = val
    profile = RepoProfile(**kwargs)
    profile.validate()
    return profile


def stealth_profile_path(git_common_dir: Path) -> Path:
    """Return the untracked stealth profile location shared by all worktrees of one clone."""

    return git_common_dir / "gardenia" / "gardenia.toml"


def _load_stealth_config(path: Path) -> dict[str, Any]:
    error: str | None = None
    profile = RepoProfile()
    try:
        profile = _parse_profile_table(tomllib.loads(path.read_text(encoding="utf-8")), str(path))
    except (OSError, tomllib.TOMLDecodeError) as exc:
        error = str(exc)
    except GardeniaError as exc:
        error = exc.message
    return {
        "source": "stealth",
        "path": str(path),
        "valid": error is None,
        "profile": profile,
        "values": profile.to_dict(),
        "error": error,
        "duplicate_sources": False,
        "stealth": True,
        "stealth_ignored": False,
    }


def load_repo_config(repo_root: Path, git_common_dir: Path | None = None) -> dict[str, Any]:
    """Load the repository profile.

    Tracked ``gardenia.toml`` or ``pyproject.toml`` ``[tool.gardenia]`` take precedence. When
    neither exists, an untracked stealth profile under ``git_common_dir`` applies.
    """

    stealth_path = stealth_profile_path(git_common_dir) if git_common_dir is not None else None
    has_stealth = stealth_path is not None and stealth_path.is_file()
    cfg = _load_tracked_config(repo_root)
    tracked_section = cfg["source"] == "gardenia.toml" or (
        cfg["source"] == "pyproject.toml" and _has_pyproject_gardenia_table(repo_root)
    )
    if has_stealth and not tracked_section:
        assert stealth_path is not None
        return _load_stealth_config(stealth_path)
    cfg["stealth"] = False
    cfg["stealth_ignored"] = has_stealth
    return cfg


def _has_pyproject_gardenia_table(repo_root: Path) -> bool:
    try:
        data = tomllib.loads((repo_root / "pyproject.toml").read_text(encoding="utf-8"))
    except (OSError, tomllib.TOMLDecodeError):
        return False
    tool_section = data.get("tool")
    return isinstance(tool_section, dict) and "gardenia" in tool_section


def _load_tracked_config(repo_root: Path) -> dict[str, Any]:
    gardenia_toml = repo_root / "gardenia.toml"
    pyproject_toml = repo_root / "pyproject.toml"

    has_gardenia_toml = gardenia_toml.is_file()
    pyproject_table: dict[str, Any] | None = None
    pyproject_parse_error: str | None = None
    has_pyproject_section = False

    if pyproject_toml.is_file():
        try:
            py_data = tomllib.loads(pyproject_toml.read_text(encoding="utf-8"))
        except (OSError, tomllib.TOMLDecodeError) as exc:
            pyproject_parse_error = str(exc)
        else:
            tool_section = py_data.get("tool")
            if isinstance(tool_section, dict) and "gardenia" in tool_section:
                has_pyproject_section = True
                raw_section = tool_section["gardenia"]
                if isinstance(raw_section, dict):
                    pyproject_table = raw_section
                else:
                    pyproject_parse_error = "[tool.gardenia] must be a TOML table."

    if has_gardenia_toml:
        try:
            raw_data = tomllib.loads(gardenia_toml.read_text(encoding="utf-8"))
        except (OSError, tomllib.TOMLDecodeError) as exc:
            return {
                "source": "gardenia.toml",
                "path": str(gardenia_toml),
                "valid": False,
                "profile": RepoProfile(),
                "values": RepoProfile().to_dict(),
                "error": str(exc),
                "duplicate_sources": has_pyproject_section,
            }
        try:
            profile = _parse_profile_table(raw_data, str(gardenia_toml))
        except GardeniaError as exc:
            return {
                "source": "gardenia.toml",
                "path": str(gardenia_toml),
                "valid": False,
                "profile": RepoProfile(),
                "values": RepoProfile().to_dict(),
                "error": exc.message,
                "duplicate_sources": has_pyproject_section,
            }
        return {
            "source": "gardenia.toml",
            "path": str(gardenia_toml),
            "valid": True,
            "profile": profile,
            "values": profile.to_dict(),
            "error": None,
            "duplicate_sources": has_pyproject_section,
        }

    if has_pyproject_section or (pyproject_toml.is_file() and pyproject_parse_error is not None and not has_gardenia_toml):
        if pyproject_parse_error is not None:
            return {
                "source": "pyproject.toml",
                "path": str(pyproject_toml),
                "valid": False,
                "profile": RepoProfile(),
                "values": RepoProfile().to_dict(),
                "error": pyproject_parse_error,
                "duplicate_sources": False,
            }
        assert pyproject_table is not None
        try:
            profile = _parse_profile_table(pyproject_table, f"{pyproject_toml} [tool.gardenia]")
        except GardeniaError as exc:
            return {
                "source": "pyproject.toml",
                "path": str(pyproject_toml),
                "valid": False,
                "profile": RepoProfile(),
                "values": RepoProfile().to_dict(),
                "error": exc.message,
                "duplicate_sources": False,
            }
        return {
            "source": "pyproject.toml",
            "path": str(pyproject_toml),
            "valid": True,
            "profile": profile,
            "values": profile.to_dict(),
            "error": None,
            "duplicate_sources": False,
        }

    default_profile = RepoProfile()
    return {
        "source": "defaults",
        "path": None,
        "valid": True,
        "profile": default_profile,
        "values": default_profile.to_dict(),
        "error": None,
        "duplicate_sources": False,
    }


def merge_profile_overrides(
    base: RepoProfile,
    *,
    gate: str | None = None,
    claude_symlink: bool | None = None,
    tools: list[str] | tuple[str, ...] | None = None,
    add_tools: Sequence[str] = (),
) -> RepoProfile:
    """Overlay explicit CLI flags onto a loaded RepoProfile and validate."""

    merged = RepoProfile(
        gate=base.gate if gate is None else gate,
        claude_symlink=base.claude_symlink if claude_symlink is None else claude_symlink,
        tools=tuple(dict.fromkeys((*(base.tools if tools is None else tools), *add_tools))),
        params=base.params,
    )
    merged.validate()
    return merged


def render_gardenia_toml(profile: RepoProfile, *, stealth: bool = False) -> str:
    """Serialize a RepoProfile to clean, deterministic ``gardenia.toml``."""

    profile.validate()
    lines = [
        (
            "# Untracked stealth repository profile managed by gardenia."
            if stealth
            else "# Tracked repository profile managed by gardenia."
        ),
        f"gate = {toml_string(profile.gate)}",
        f"claude_symlink = {toml_value(profile.claude_symlink)}",
        f"tools = {toml_value(list(profile.tools))}",
    ]
    lines.extend(render_params_toml(profile.params))
    lines.append("")
    return "\n".join(lines)


def sibling_block_names(profile: RepoProfile) -> tuple[str, ...]:
    """Return the selected plugins in profile order."""

    return profile.tools


def inactive_builtin_tools(profile: RepoProfile) -> tuple[str, ...]:
    """Return built-in plugin names whose sibling block the profile does not expect."""

    return tuple(name for name in BUILTIN_SIBLING_TOOLS if name not in profile.tools)


def render_managed_block(profile: RepoProfile) -> str:
    """Render the canonical delimited ``<!-- gardenia:begin --> ... <!-- gardenia:end -->`` block.

    The block holds only repository-profile and host-hygiene guardrails. Workflow, routing, and
    gate/landing rules live in sibling blocks stamped from each plugin's ``AGENTS.snippet.md``,
    and gate resource claims live in the gate coordinator's own configuration.
    """

    profile.validate()
    gate = profile.gate
    policy = profile.gardenia_params()
    bullets: list[str] = [
        (
            "- Add canonical docs plus a `CHANGELOG.md` entry for user-facing changes. Tests stop and remove\n"
            "  all they create and never touch `~/.codex`, `~/.claude`, `~/.gemini`, `~/.config`, or `~/.local`."
            if policy["changelog"]
            else "- Add canonical docs for user-facing changes. Tests stop and remove all they create and never\n"
            "  touch `~/.codex`, `~/.claude`, `~/.gemini`, `~/.config`, or `~/.local`."
        ),
    ]

    if policy["docs_exemption"]:
        bullets.append(
            "- Docs-only changes (every path `README.md`, `CHANGELOG.md`, `AGENTS.md`, Markdown in `docs/`, or\n"
            "  a `docs/assets/` `.png`/`.svg` with provenance in `docs/assets/README.md`) skip tests and the\n"
            "  gate; verify the PR file list and diff, then merge via the forge."
            if policy["changelog"]
            else "- Docs-only changes (every path `README.md`, `AGENTS.md`, Markdown in `docs/`, or a\n"
            "  `docs/assets/` `.png`/`.svg` with provenance in `docs/assets/README.md`) skip tests and the\n"
            "  gate; verify the PR file list and diff, then merge via the forge."
        )

    if "agcoord" not in profile.tools:
        bullets.append(f"- Run `{gate}` before every merge, and merge via the forge only after it passes.")

    bullets.append(
        "- Never put private project names, machine-local paths, or other repositories' issue links in\n"
        "  tracked files, commits, or pull requests."
    )

    body = "\n".join(bullets)
    return f"{MANAGED_BEGIN}\n{body}\n{MANAGED_END}"


def block_markers(name: str) -> tuple[str, str]:
    """Return the ``<!-- <name>:begin -->`` / ``<!-- <name>:end -->`` marker pair."""

    return f"<!-- {name}:begin -->", f"<!-- {name}:end -->"


def _extract_delimited_block(text: str, begin: str, end: str) -> tuple[str | None, bool]:
    begin_count = text.count(begin)
    end_count = text.count(end)
    if begin_count == 0 and end_count == 0:
        return None, False
    if begin_count != 1 or end_count != 1:
        return None, True
    begin_idx = text.index(begin)
    end_idx = text.index(end)
    if end_idx < begin_idx:
        return None, True
    return text[begin_idx : end_idx + len(end)], False


def extract_managed_block(text: str) -> tuple[str | None, bool]:
    """Extract the managed block from ``AGENTS.md``.

    Returns ``(block_text_or_none, malformed)``.
    """

    return _extract_delimited_block(text, MANAGED_BEGIN, MANAGED_END)


def extract_sibling_block(text: str, name: str) -> tuple[str | None, bool]:
    """Extract the ``<!-- <name>:begin --> ... <!-- <name>:end -->`` sibling block.

    Returns ``(block_text_or_none, malformed)``. A sibling block is also malformed when it
    is empty, contains any other block marker, or sits inside the gardenia managed block.
    """

    begin, end = block_markers(name)
    block, malformed = _extract_delimited_block(text, begin, end)
    if block is None:
        return None, malformed
    inner = block[len(begin) : -len(end)]
    if not inner.strip() or _ANY_BLOCK_MARKER_RE.search(inner):
        return None, True
    managed, _ = extract_managed_block(text)
    if managed is not None:
        managed_start = text.index(MANAGED_BEGIN)
        if managed_start < text.index(begin) < managed_start + len(managed):
            return None, True
    return block, False


def normalize_snippet(name: str, text: str) -> str:
    """Return the block body for a plugin ``AGENTS.snippet.md``.

    The snippet may be a bare body or may already be wrapped in its own marker pair.
    """

    begin, end = block_markers(name)
    body = text.replace("\r\n", "\n").lstrip("\ufeff").strip()
    if body.startswith(begin) and body.endswith(end):
        body = body[len(begin) : -len(end)].strip()
    if not body:
        raise GardeniaError(f"{PLUGIN_SNIPPET_FILENAME} for '{name}' is empty.", exit_code=2)
    if _ANY_BLOCK_MARKER_RE.search(body):
        raise GardeniaError(
            f"{PLUGIN_SNIPPET_FILENAME} for '{name}' contains stray block markers; "
            f"it may only be wrapped once in '{begin}' / '{end}'.",
            exit_code=2,
        )
    return body


def render_snippet_body(name: str, body: str, schema: ParamSchema | None, values: Mapping[str, Any]) -> str:
    """Substitute ``{{<key>}}`` placeholders when the plugin declares params; otherwise keep ``body``."""

    if not schema:
        return body
    try:
        return normalize_snippet(name, substitute_placeholders(body, schema, values))
    except GardeniaError as exc:
        raise GardeniaError(f"After substituting [params.{name}]: {exc.message}", exit_code=2) from exc


def check_profile_params(
    profile: RepoProfile,
    resolutions: Mapping[str, SnippetResolution],
) -> tuple[list[tuple[str, str]], list[str]]:
    """Validate ``[params]`` against the schemas of active built-in plugins and declared tools.

    Returns ``(errors, unverified)``: ``(plugin, message)`` pairs, and the plugins whose
    params could not be validated because their schema is unknown on this host.
    ``[params.gardenia]`` needs no host schema and is validated by ``RepoProfile.validate``.
    """

    active = sibling_block_names(profile)
    errors = [
        (plugin, _unknown_plugin_message(plugin, active))
        for plugin in profile.params
        if plugin != "gardenia" and plugin not in active
    ]
    unverified: list[str] = []
    for name in active:
        resolution = resolutions[name]
        values = profile.params.get(name, {})
        if resolution.params_schema is None:
            if values:
                unverified.append(name)
            continue
        problems = param_errors(name, values, resolution.params_schema)
        if not problems and resolution.body is not None:
            try:
                render_snippet_body(name, resolution.body, resolution.params_schema, values)
            except GardeniaError as exc:
                problems = [exc.message]
        errors.extend((name, problem) for problem in problems)
    return errors, unverified


def _unknown_plugin_message(plugin: str, active: Sequence[str]) -> str:
    return (
        f"Unknown plugin '{plugin}' in [params]: only 'gardenia', active built-in plugins, and declared tools "
        f"accept params ({', '.join(('gardenia', *active))})."
    )


def _unverified_message(name: str, resolution: SnippetResolution) -> str:
    return f"Could not validate [params.{name}] on this host: {resolution.error}."


def _require_valid_params(profile: RepoProfile, resolutions: Mapping[str, SnippetResolution]) -> list[str]:
    """Raise on invalid params; return warnings for params that could not be validated."""

    errors, unverified = check_profile_params(profile, resolutions)
    if errors:
        raise GardeniaError(f"Invalid plugin params: {' '.join(message for _, message in errors)}", exit_code=2)
    return [_unverified_message(name, resolutions[name]) for name in unverified]


def _apply_param_args(
    profile: RepoProfile,
    param_args: Sequence[str] | None,
    resolutions: Mapping[str, SnippetResolution],
) -> RepoProfile:
    """Merge repeatable ``--param <plugin>.<key>=<value>`` arguments over the profile's params."""

    if not param_args:
        return profile
    active = sibling_block_names(profile)
    params = {plugin: dict(table) for plugin, table in deepcopy(dict(profile.params)).items()}
    for raw in param_args:
        plugin, key, text = split_param_arg(raw)
        if plugin == "gardenia":
            schema: ParamSchema | None = GARDENIA_PARAM_SCHEMA
        elif plugin in active:
            schema = resolutions[plugin].params_schema
        else:
            raise GardeniaError(_unknown_plugin_message(plugin, active), exit_code=2)
        if schema is not None and key not in schema:
            raise GardeniaError(unknown_param_error(plugin, key, schema), exit_code=2)
        spec = None if schema is None else schema[key]
        params.setdefault(plugin, {})[key] = parse_param_value(text, spec, f"{plugin}.{key}")
    merged = replace(profile, params=params)
    merged.validate()
    return merged


def _resolve_plugins_read_only(
    profile: RepoProfile,
    env: Mapping[str, str],
    *,
    platform: str | None = None,
) -> dict[str, SnippetResolution]:
    """Resolve plugin schemas for read-only commands, where host problems are never fatal."""

    from gardenia.host import SnippetResolution, resolve_tool_snippets

    names = sibling_block_names(profile)
    try:
        return resolve_tool_snippets(names, env=env, platform=platform)
    except (GardeniaError, OSError, UnicodeDecodeError) as exc:
        message = exc.message if isinstance(exc, GardeniaError) else str(exc)
        return {name: SnippetResolution(name=name, error=message) for name in names}


def render_sibling_block(name: str, body: str) -> str:
    """Wrap a normalized snippet body in its sibling marker pair."""

    begin, end = block_markers(name)
    return f"{begin}\n{body}\n{end}"


def _append_block(existing: str, block: str) -> str:
    if not existing:
        return f"# Repository agent instructions\n\n{block}\n"
    sep = "\n\n" if not existing.endswith("\n") else ("\n" if not existing.endswith("\n\n") else "")
    return f"{existing}{sep}{block}\n"


def _malformed_sibling_error(name: str) -> GardeniaError:
    begin, end = block_markers(name)
    return GardeniaError(
        f"Malformed {name} markers in AGENTS.md: ensure exactly one '{begin}' precedes one '{end}', "
        "with non-empty content that does not overlap any other managed block.",
        exit_code=2,
    )


def apply_sibling_block(existing: str, name: str, body: str, *, after: str | None = None) -> str:
    """Idempotently insert or replace ONLY the ``<name>`` sibling block.

    An existing block is replaced in place. A new block goes right after the ``after``
    block's end marker (``"gardenia"`` names the managed block) when that block exists,
    and at the end of the file otherwise.
    """

    extracted, malformed = extract_sibling_block(existing, name)
    if malformed:
        raise _malformed_sibling_error(name)
    block = render_sibling_block(name, body)
    if extracted is not None:
        begin_idx = existing.index(extracted)
        return existing[:begin_idx] + block + existing[begin_idx + len(extracted) :]
    if after is not None:
        anchor_end = MANAGED_END if after == "gardenia" else block_markers(after)[1]
        if existing.count(anchor_end) == 1:
            end_idx = existing.index(anchor_end) + len(anchor_end)
            rest = existing[end_idx:]
            return existing[:end_idx] + "\n\n" + block + (rest if rest else "\n")
    return _append_block(existing, block)


def remove_sibling_block(existing: str, name: str) -> str:
    """Remove ONLY the ``<name>`` sibling block and the blank line that separated it."""

    extracted, malformed = extract_sibling_block(existing, name)
    if malformed:
        raise _malformed_sibling_error(name)
    if extracted is None:
        return existing
    begin_idx = existing.index(extracted)
    before = existing[:begin_idx]
    after = existing[begin_idx + len(extracted) :]
    if after.startswith("\n"):
        after = after[1:]
    if before.endswith("\n\n") and (not after or after.startswith("\n")):
        before = before[:-1]
    return before + after


def apply_managed_block(existing: str | None, block: str) -> str:
    """Insert or replace ONLY the managed block while preserving all surrounding lines."""

    if existing is None:
        return f"# Repository agent instructions\n\n{block}\n"

    extracted, malformed = extract_managed_block(existing)
    if malformed:
        raise GardeniaError(
            f"Malformed gardenia markers in AGENTS.md: ensure exactly one '{MANAGED_BEGIN}' "
            f"precedes one '{MANAGED_END}'.",
            exit_code=2,
        )
    if extracted is not None:
        begin_idx = existing.index(MANAGED_BEGIN)
        end_idx = existing.index(MANAGED_END) + len(MANAGED_END)
        return existing[:begin_idx] + block + existing[end_idx:]

    return _append_block(existing, block)


def _inspect_optional_toml(path: Path, component: str, findings: list[Finding]) -> dict[str, Any]:
    if not path.is_file():
        return {"path": str(path), "exists": False, "valid": None, "error": None}
    try:
        tomllib.loads(path.read_text(encoding="utf-8"))
    except (OSError, UnicodeDecodeError, tomllib.TOMLDecodeError) as exc:
        findings.append(
            Finding(
                scope="repo",
                severity="error",
                component=component,
                message=f"Tracked repository config {path.name} has invalid TOML: {exc}",
                remediation=f"Fix TOML syntax in {path}",
            )
        )
        return {"path": str(path), "exists": True, "valid": False, "error": str(exc)}
    return {"path": str(path), "exists": True, "valid": True, "error": None}


CLAUDE_IMPORT_CONTENT = "@AGENTS.md\n"


def _read_claude_regular_file_text(path: Path) -> str | None:
    if path.is_symlink() or not path.is_file():
        return None
    try:
        return path.read_text(encoding="utf-8")
    except (OSError, UnicodeDecodeError):
        return None


def _is_claude_import_content(text: str | None) -> bool:
    return text in ("@AGENTS.md", "@AGENTS.md\n", "@AGENTS.md\r\n")


def _is_git_symlink_placeholder(text: str | None) -> bool:
    return text in ("AGENTS.md", "AGENTS.md\n", "AGENTS.md\r\n")


def _is_windows_symlink_denial(exc: OSError, current_platform: str) -> bool:
    if current_platform != "win32":
        return False
    if getattr(exc, "winerror", None) == 1314:
        return True
    return isinstance(exc, PermissionError) or exc.errno in (errno.EPERM, errno.EACCES)


def _quote_powershell_literal(path: Path) -> str:
    return "'" + str(path).replace("'", "''") + "'"


def _inspect_claude_md(repo_root: Path, profile: RepoProfile, findings: list[Finding]) -> dict[str, Any]:
    claude_path = repo_root / "CLAUDE.md"
    if claude_path.is_symlink():
        target = os.readlink(claude_path)
        if target == "AGENTS.md":
            return {"path": str(claude_path), "status": "symlink_to_agents", "target": target}
        if profile.claude_symlink:
            findings.append(
                Finding(
                    scope="repo",
                    severity="warning",
                    component="claude-md",
                    message=f"CLAUDE.md is a symlink to '{target}' instead of 'AGENTS.md'.",
                    remediation="gardenia repo init --force-claude-symlink",
                )
            )
        return {"path": str(claude_path), "status": "symlink_other", "target": target}

    if claude_path.exists():
        text = _read_claude_regular_file_text(claude_path)
        if _is_claude_import_content(text):
            return {"path": str(claude_path), "status": "import_file", "target": "AGENTS.md"}
        if _is_git_symlink_placeholder(text):
            if profile.claude_symlink:
                findings.append(
                    Finding(
                        scope="repo",
                        severity="warning",
                        component="claude-md",
                        message=(
                            "CLAUDE.md is a regular file containing bare 'AGENTS.md' "
                            "(a Git symlink materialized with core.symlinks = false) rather than "
                            "a symlink to AGENTS.md or an '@AGENTS.md' import file."
                        ),
                        remediation=(
                            "Enable Windows Developer Mode, run 'git config core.symlinks true && "
                            "git checkout -- CLAUDE.md', or run 'gardenia repo init --force-claude-symlink'."
                        ),
                    )
                )
            return {"path": str(claude_path), "status": "git_symlink_placeholder", "target": None}
        if profile.claude_symlink:
            findings.append(
                Finding(
                    scope="repo",
                    severity="warning",
                    component="claude-md",
                    message="CLAUDE.md is a regular file rather than a symlink to AGENTS.md or an '@AGENTS.md' import file.",
                    remediation="gardenia repo init --force-claude-symlink  # or set claude_symlink = false in gardenia.toml",
                )
            )
        return {"path": str(claude_path), "status": "regular_file", "target": None}

    if profile.claude_symlink:
        findings.append(
            Finding(
                scope="repo",
                severity="warning",
                component="claude-md",
                message="CLAUDE.md symlink to AGENTS.md is missing.",
                remediation="gardenia repo init",
            )
        )
    return {"path": str(claude_path), "status": "missing", "target": None}


def _report_agrein_leftovers(
    repo_root: Path,
    git_common_dir: Path,
    findings: list[Finding],
    *,
    platform: str | None = None,
) -> None:
    """Report the files of agrein 0.8.0 and earlier as deletable leftovers, never deleting them.

    agrein is plugin-only from 0.9.0: it reads no configuration and keeps no state, so neither
    ``agrein.toml`` nor ``<git-common-dir>/agrein/`` is live any more.
    """

    current_platform = sys.platform if platform is None else platform
    is_windows = current_platform == "win32"

    config_path = repo_root / "agrein.toml"
    if config_path.is_file():
        toml_remediation = (
            f"git -C {_quote_powershell_literal(repo_root)} rm agrein.toml  "
            f"# or: Remove-Item -LiteralPath {_quote_powershell_literal(config_path)} when it is not tracked"
            if is_windows
            else (
                f"git -C {shlex.quote(str(repo_root))} rm agrein.toml  "
                f"# or: rm {shlex.quote(str(config_path))} when it is not tracked"
            )
        )
        findings.append(
            Finding(
                scope="repo",
                severity="warning",
                component="agrein-toml",
                message=(
                    f"{config_path} is a leftover: agrein is plugin-only from 0.9.0 and no longer reads "
                    "configuration. gardenia never deletes it."
                ),
                remediation=toml_remediation,
            )
        )
    store_dir = git_common_dir / "agrein"
    if store_dir.is_dir():
        store_remediation = (
            f"Remove-Item -Recurse -Force -LiteralPath {_quote_powershell_literal(store_dir)}  "
            "# once no agrein coordinator is running"
            if is_windows
            else f"rm -rf {shlex.quote(str(store_dir))}  # once no agrein coordinator is running"
        )
        findings.append(
            Finding(
                scope="repo",
                severity="warning",
                component="agrein-store",
                message=(
                    f"{store_dir} is leftover agrein state: agrein is plugin-only from 0.9.0 and keeps none, "
                    "and portula ignores it. gardenia never deletes it."
                ),
                remediation=store_remediation,
            )
        )


def _inspect_howhard_local_store(git_common_dir: Path, findings: list[Finding]) -> dict[str, Any]:
    store_dir = git_common_dir / "howhard"
    exists = store_dir.is_dir()
    payloads_sqlite = (store_dir / "payloads.sqlite3").is_file()

    requests_dir = store_dir / "requests"
    decisions_dir = store_dir / "decisions"
    legacy_requests = len(list(requests_dir.glob("*.json"))) if requests_dir.is_dir() else 0
    legacy_decisions = len(list(decisions_dir.glob("*.json"))) if decisions_dir.is_dir() else 0
    has_legacy = (legacy_requests + legacy_decisions) > 0

    if has_legacy:
        findings.append(
            Finding(
                scope="repo",
                severity="warning",
                component="howhard-store",
                message=(
                    f"Pre-4.0 loose howhard JSON files detected under {store_dir} "
                    f"(requests/*.json: {legacy_requests}, decisions/*.json: {legacy_decisions}). "
                    "gardenia never deletes or mutates these files automatically."
                ),
                remediation="Run howhard's migrate-payloads.py migration script against this repository's howhard store.",
            )
        )

    return {
        "path": str(store_dir),
        "exists": exists,
        "payloads_sqlite": payloads_sqlite,
        "legacy_requests_json_count": legacy_requests,
        "legacy_decisions_json_count": legacy_decisions,
        "has_legacy_loose_json": has_legacy,
    }


def _inspect_agroute_local_store(
    repo_root: Path,
    git_common_dir: Path,
    env: Mapping[str, str],
    findings: list[Finding],
    *,
    platform: str | None = None,
) -> dict[str, Any]:
    store_dir = git_common_dir / "agroute"
    exists = store_dir.is_dir()

    agr_path = which_executable("agr", env, platform=platform)
    if agr_path is None:
        return {
            "path": str(store_dir),
            "exists": exists,
            "prices_pending_checked": False,
            "pending_price_count": None,
            "pending_models": [],
            "prices_pending_error": "agr-not-on-path",
        }

    result = run_cmd([agr_path, "prices", "pending", "--json"], cwd=repo_root, timeout=DEFAULT_TIMEOUT_SECONDS, env=env)
    if not result.ok:
        detail = result.stderr.strip() or result.stdout.strip() or f"exit code {result.returncode}"
        return {
            "path": str(store_dir),
            "exists": exists,
            "prices_pending_checked": False,
            "pending_price_count": None,
            "pending_models": [],
            "prices_pending_error": detail,
        }

    try:
        payload = json.loads(result.stdout)
    except json.JSONDecodeError as exc:
        return {
            "path": str(store_dir),
            "exists": exists,
            "prices_pending_checked": False,
            "pending_price_count": None,
            "pending_models": [],
            "prices_pending_error": f"invalid JSON: {exc}",
        }

    pending_count = payload.get("pending_count")
    if not isinstance(pending_count, int):
        pending_count = 0
    pending_models: list[str] = []
    price_request = payload.get("price_request")
    if isinstance(price_request, dict):
        raw_models = price_request.get("models") or price_request.get("unknown_models") or []
        if isinstance(raw_models, list):
            for item in raw_models:
                if isinstance(item, str):
                    pending_models.append(item)
                elif isinstance(item, dict):
                    key = item.get("catalog_key") or item.get("model") or item.get("slug")
                    if key:
                        pending_models.append(str(key))

    if pending_count > 0:
        model_note = f" ({', '.join(pending_models)})" if pending_models else ""
        findings.append(
            Finding(
                scope="repo",
                severity="warning",
                component="agroute-prices",
                message=f"{pending_count} discovered model(s) have pending unresolved prices in local agroute state{model_note}.",
                remediation="Run 'agr prices pending --json', look up official provider pricing, and run 'agr prices resolve --file <path> --json'.",
            )
        )

    return {
        "path": str(store_dir),
        "exists": exists,
        "prices_pending_checked": True,
        "pending_price_count": pending_count,
        "pending_models": pending_models,
        "prices_pending_error": None,
    }


def _check_tracked_agents_md(
    profile: RepoProfile,
    *,
    agents_exists: bool,
    extracted_block: str | None,
    block_malformed: bool,
    findings: list[Finding],
) -> bool | None:
    """Validate the gardenia managed block and return its sync state."""

    if not agents_exists:
        findings.append(
            Finding(
                scope="repo",
                severity="error",
                component="agents-md",
                message="Tracked AGENTS.md file is missing from the repository root.",
                remediation="gardenia repo init",
            )
        )
        return None
    if block_malformed:
        findings.append(
            Finding(
                scope="repo",
                severity="error",
                component="agents-md",
                message=f"AGENTS.md has malformed '{MANAGED_BEGIN}' / '{MANAGED_END}' markers.",
                remediation="Repair the marker pair in AGENTS.md, then run: gardenia repo init",
            )
        )
        return False
    if extracted_block is None:
        findings.append(
            Finding(
                scope="repo",
                severity="warning",
                component="agents-md",
                message="AGENTS.md exists but does not contain a gardenia managed block.",
                remediation="gardenia repo init",
            )
        )
        return False
    if extracted_block != render_managed_block(profile):
        findings.append(
            Finding(
                scope="repo",
                severity="warning",
                component="agents-md",
                message="AGENTS.md managed block has drifted from the repository gardenia profile.",
                remediation="gardenia repo init",
            )
        )
        return False
    return True


def _check_sibling_blocks(
    sibling_blocks: Mapping[str, Mapping[str, bool]],
    profile: RepoProfile,
    agents_text: str,
    findings: list[Finding],
) -> None:
    """Validate sibling blocks from repository files only, never reading host plugin caches.

    A missing block for a declared tool is an error because only a host with the plugin can
    stamp it; a missing built-in block is a warning because ``repo init`` can always stamp
    the built-in copy offline. A leftover block for an inactive built-in is a warning.
    """

    for name, state in sibling_blocks.items():
        begin, end = block_markers(name)
        severity = "error"
        if state["malformed"]:
            message = f"AGENTS.md has malformed '{begin}' / '{end}' markers."
            remediation = "Repair the marker pair in AGENTS.md, then run: gardenia repo init"
        elif state["present"]:
            continue
        elif name not in BUILTIN_SIBLING_TOOLS:
            message = f"AGENTS.md is missing the '{begin}' / '{end}' block for declared tool '{name}'."
            remediation = "gardenia repo init  # on a host with the plugin installed"
        else:
            severity = "warning"
            message = f"AGENTS.md is missing the '{begin}' / '{end}' block for built-in plugin '{name}'."
            remediation = "gardenia repo init"
        findings.append(
            Finding(
                scope="repo",
                severity=severity,
                component=f"agents-md:{name}",
                message=message,
                remediation=remediation,
            )
        )

    for name in inactive_builtin_tools(profile):
        if not any(marker in agents_text for marker in block_markers(name)):
            continue
        findings.append(
            Finding(
                scope="repo",
                severity="warning",
                component=f"agents-md:{name}",
                message=(
                    f"AGENTS.md still has '{name}' block markers, but the repository profile does not "
                    f"activate built-in plugin '{name}'."
                ),
                remediation="gardenia repo init",
            )
        )


def _check_repo_params(
    profile: RepoProfile,
    config_path: str | None,
    env: Mapping[str, str],
    findings: list[Finding],
    *,
    platform: str | None = None,
) -> None:
    """Report invalid ``[params]``; params this host cannot validate are informational."""

    resolutions = _resolve_plugins_read_only(profile, env, platform=platform)
    errors, unverified = check_profile_params(profile, resolutions)
    for plugin, message in errors:
        findings.append(
            Finding(
                scope="repo",
                severity="error",
                component=f"params:{plugin}",
                message=message,
                remediation=f"Fix [params.{plugin}] in {config_path or 'gardenia.toml'}",
            )
        )
    for name in unverified:
        findings.append(
            Finding(
                scope="repo",
                severity="info",
                component=f"params:{name}",
                message=_unverified_message(name, resolutions[name]),
                remediation="gardenia repo check  # on a host with a usable copy of the plugin",
            )
        )


def _check_stealth_markers(agents_text: str, profile: RepoProfile, findings: list[Finding]) -> None:
    """Warn when a stealth repository's AGENTS.md carries markers that must stay uncommitted."""

    present = [
        name
        for name in ("gardenia", *sibling_block_names(profile))
        if any(marker in agents_text for marker in block_markers(name))
    ]
    if present:
        findings.append(
            Finding(
                scope="repo",
                severity="warning",
                component="agents-md",
                message=(
                    "A stealth profile is active, but AGENTS.md contains managed markers that must not be "
                    f"committed: {', '.join(present)}."
                ),
                remediation="Remove those marker blocks from AGENTS.md",
            )
        )


def check_repo(
    repo_path: str | os.PathLike[str] | None = None,
    *,
    strict: bool = False,
    env: Mapping[str, str] | None = None,
    platform: str | None = None,
) -> dict[str, Any]:
    """Perform read-only inspection of tracked repository settings and local ``.git/`` state."""

    current_platform = sys.platform if platform is None else platform
    effective_env = _effective_env(env)
    git_info = resolve_git_repo(repo_path, env=effective_env)
    findings: list[Finding] = []

    if git_info.is_linked_worktree:
        findings.append(
            Finding(
                scope="repo",
                severity="info",
                component="worktree",
                message=(
                    f"Target checkout {git_info.root} is a linked Git worktree sharing common Git state "
                    f"at {git_info.git_common_dir}."
                ),
                remediation="Run 'gardenia repo init' in the primary checkout (or pass --allow-worktree explicitly).",
            )
        )

    cfg = load_repo_config(git_info.root, git_info.git_common_dir)
    profile: RepoProfile = cfg["profile"]
    config_values = cfg["values"]
    if is_windows(current_platform) and cfg["source"] == "defaults":
        profile = replace(
            profile,
            gate=detect_default_gate(git_info.root, platform=current_platform),
            tools=("agrein", "agroute"),
        )
        config_values = profile.to_dict()
    stealth: bool = cfg["stealth"]
    if cfg["stealth_ignored"]:
        findings.append(
            Finding(
                scope="repo",
                severity="warning",
                component="gardenia-config",
                message=(
                    f"Untracked stealth profile {stealth_profile_path(git_info.git_common_dir)} is ignored "
                    "because the repository has a tracked gardenia profile."
                ),
                remediation=f"Remove {stealth_profile_path(git_info.git_common_dir)}",
            )
        )
    if not cfg["valid"]:
        findings.append(
            Finding(
                scope="repo",
                severity="error",
                component="gardenia-config",
                message=f"Invalid repository gardenia configuration ({cfg['path']}): {cfg['error']}",
                remediation=f"Fix configuration errors in {cfg['path']}",
            )
        )
    if cfg.get("duplicate_sources"):
        findings.append(
            Finding(
                scope="repo",
                severity="warning",
                component="gardenia-config",
                message="Both gardenia.toml and [tool.gardenia] in pyproject.toml exist; gardenia.toml takes precedence.",
                remediation="Keep repository profile settings in a single file (gardenia.toml recommended).",
            )
        )

    if cfg["valid"]:
        _check_repo_params(profile, cfg["path"], effective_env, findings, platform=current_platform)

    agents_path = git_info.root / "AGENTS.md"
    agents_exists = agents_path.is_file()
    agents_text = agents_path.read_text(encoding="utf-8") if agents_exists else ""
    extracted_block, block_malformed = extract_managed_block(agents_text) if agents_exists else (None, False)
    in_sync: bool | None = None
    sibling_blocks: dict[str, dict[str, bool]] = {}
    for name in sibling_block_names(profile):
        sibling, sibling_malformed = extract_sibling_block(agents_text, name)
        sibling_blocks[name] = {"present": sibling is not None, "malformed": sibling_malformed}

    if stealth:
        _check_stealth_markers(agents_text, profile, findings)
    else:
        in_sync = _check_tracked_agents_md(
            profile,
            agents_exists=agents_exists,
            extracted_block=extracted_block,
            block_malformed=block_malformed,
            findings=findings,
        )
        if agents_exists:
            _check_sibling_blocks(sibling_blocks, profile, agents_text, findings)

    lower_agents = agents_text.lower()
    layers_referenced = {
        "agrein": "agrein" in lower_agents,
        "agroute": ("agroute" in lower_agents) or ("agr " in lower_agents),
        "howhard": "howhard" in lower_agents,
        "agcoord": ("agcoord" in lower_agents) or ("agc " in lower_agents),
    }

    claude_md = _inspect_claude_md(
        git_info.root,
        replace(profile, claude_symlink=False) if stealth else profile,
        findings,
    )
    _report_agrein_leftovers(git_info.root, git_info.git_common_dir, findings, platform=current_platform)
    howhard_toml = _inspect_optional_toml(git_info.root / "howhard.toml", "howhard-toml", findings)
    agroute_toml = _inspect_optional_toml(git_info.root / "agroute.toml", "agroute-toml", findings)
    # ``agc`` owns this file's keys, so only its TOML syntax is checked.
    agcoord_toml = _inspect_optional_toml(git_info.root / AGCOORD_CONFIG_FILENAME, "agcoord-toml", findings)

    howhard_store = _inspect_howhard_local_store(git_info.git_common_dir, findings)
    agroute_store = _inspect_agroute_local_store(
        git_info.root, git_info.git_common_dir, effective_env, findings, platform=current_platform
    )

    ok = compute_ok(findings, strict=strict)
    repo_data = {
        "tracked": {
            "root": str(git_info.root),
            "is_linked_worktree": git_info.is_linked_worktree,
            "stealth": stealth,
            "sibling_blocks": sibling_blocks,
            "config": {
                "source": cfg["source"],
                "path": cfg["path"],
                "valid": cfg["valid"],
                "values": config_values,
                "error": cfg["error"],
                "duplicate_sources": cfg["duplicate_sources"],
            },
            "agents_md": {
                "path": str(agents_path),
                "exists": agents_exists,
                "has_managed_block": extracted_block is not None,
                "block_malformed": block_malformed,
                "in_sync": in_sync,
                "layers_referenced": layers_referenced,
            },
            "claude_md": claude_md,
            "howhard_toml": howhard_toml,
            "agroute_toml": agroute_toml,
            "agcoord_toml": agcoord_toml,
        },
        "local_state": {
            "git_dir": str(git_info.git_dir),
            "git_common_dir": str(git_info.git_common_dir),
            "howhard_store": howhard_store,
            "agroute_store": agroute_store,
        },
    }

    return {
        "format": CHECK_FORMAT,
        "version": __version__,
        "scope": "repo",
        "ok": ok,
        "strict": strict,
        "repo": repo_data,
        "findings": [f.to_dict() for f in findings],
        "_findings": findings,
    }


def render_repo(
    *,
    repo_path: str | os.PathLike[str] | None = None,
    gate: str | None = None,
    claude_symlink: bool | None = None,
    tools: list[str] | tuple[str, ...] | None = None,
    add_tools: Sequence[str] = (),
    param_args: Sequence[str] | None = None,
    env: Mapping[str, str] | None = None,
    platform: str | None = None,
) -> dict[str, Any]:
    """Render the managed ``AGENTS.md`` block using optional repo config + CLI overrides."""

    current_platform = sys.platform if platform is None else platform
    effective_env = _effective_env(env)
    base_profile = RepoProfile()
    config_source = "defaults"
    if repo_path is not None:
        git_info = resolve_git_repo(repo_path, env=effective_env)
        cfg = load_repo_config(git_info.root, git_info.git_common_dir)
        if not cfg["valid"]:
            raise GardeniaError(f"Invalid repository config ({cfg['path']}): {cfg['error']}", exit_code=2)
        base_profile = cfg["profile"]
        config_source = cfg["source"]
    else:
        git_info = try_resolve_git_repo(None, env=effective_env)
        if git_info is not None:
            cfg = load_repo_config(git_info.root, git_info.git_common_dir)
            if not cfg["valid"]:
                raise GardeniaError(f"Invalid repository config ({cfg['path']}): {cfg['error']}", exit_code=2)
            base_profile = cfg["profile"]
            config_source = cfg["source"]

    if git_info is not None and is_windows(current_platform) and config_source == "defaults":
        base_profile = replace(
            base_profile,
            gate=detect_default_gate(git_info.root, platform=current_platform),
            tools=("agrein", "agroute"),
        )

    profile = merge_profile_overrides(
        base_profile,
        gate=gate,
        claude_symlink=claude_symlink,
        tools=tools,
        add_tools=add_tools,
    )
    resolutions = _resolve_plugins_read_only(profile, effective_env, platform=current_platform)
    profile = _apply_param_args(profile, param_args, resolutions)
    warnings = _require_valid_params(profile, resolutions)
    block = render_managed_block(profile)
    return {
        "scope": "repo",
        "config_source": config_source,
        "profile": profile.to_dict(),
        "managed_block": block,
        "sibling_blocks": list(sibling_block_names(profile)),
        "warnings": warnings,
    }


def _plan_agents_md_action(actions: list[PlannedAction], *, changed: bool, created: bool, path: Path) -> None:
    if not changed:
        actions.append(
            PlannedAction(
                kind="skip",
                component="agents-md",
                description="AGENTS.md managed block is already up to date.",
                path=str(path),
                status="skipped",
            )
        )
        return
    desc = "Create AGENTS.md with gardenia managed block." if created else "Update gardenia managed block in AGENTS.md."
    actions.append(PlannedAction(kind="write_file", component="agents-md", description=desc, path=str(path)))


def _plan_sibling_blocks(
    actions: list[PlannedAction],
    warnings: list[str],
    text: str,
    profile: RepoProfile,
    *,
    path: Path,
    resolutions: Mapping[str, SnippetResolution],
) -> tuple[str, list[str]]:
    """Stamp every expected sibling block and drop blocks of inactive built-in plugins.

    Snippets resolve from installed plugin roots first; built-in plugins fall back to the
    copy shipped with ``gardenia``. Unresolved blocks are preserved unchanged.
    """

    names = sibling_block_names(profile)
    stale = inactive_builtin_tools(profile)
    for name in (*names, *stale):
        if extract_sibling_block(text, name)[1]:
            raise _malformed_sibling_error(name)

    unresolved: list[str] = []
    anchor = "gardenia"
    for name in names:
        resolution = resolutions[name]
        component = f"agents-md:{name}"
        if resolution.body is None:
            if extract_sibling_block(text, name)[0] is not None:
                anchor = name
            unresolved.append(name)
            message = (
                f"Could not resolve {PLUGIN_SNIPPET_FILENAME} for '{name}' ({resolution.error}); "
                "its AGENTS.md block was left unchanged."
            )
            warnings.append(message)
            actions.append(
                PlannedAction(kind="skip", component=component, description=message, path=str(path), status="skipped")
            )
            continue
        body = render_snippet_body(name, resolution.body, resolution.params_schema, profile.params.get(name, {}))
        updated = apply_sibling_block(text, name, body, after=anchor)
        anchor = name
        if updated == text:
            actions.append(
                PlannedAction(
                    kind="skip",
                    component=component,
                    description=f"AGENTS.md '{name}' block is already up to date.",
                    path=str(path),
                    status="skipped",
                )
            )
        else:
            source = resolution.path or f"the built-in gardenia copy of {PLUGIN_SNIPPET_FILENAME}"
            actions.append(
                PlannedAction(
                    kind="write_file",
                    component=component,
                    description=f"Update AGENTS.md '{name}' block from {source}.",
                    path=str(path),
                )
            )
        text = updated

    for name in stale:
        updated = remove_sibling_block(text, name)
        if updated == text:
            continue
        actions.append(
            PlannedAction(
                kind="write_file",
                component=f"agents-md:{name}",
                description=f"Remove AGENTS.md '{name}' block; the profile does not activate built-in plugin '{name}'.",
                path=str(path),
            )
        )
        text = updated
    return text, unresolved


def _plan_claude_symlink(
    actions: list[PlannedAction],
    warnings: list[str],
    claude_path: Path,
    *,
    enabled: bool,
    force: bool,
) -> tuple[bool, bool]:
    """Plan the ``CLAUDE.md -> AGENTS.md`` step and return ``(create, replace_existing)``."""

    def _skip(description: str) -> tuple[bool, bool]:
        actions.append(
            PlannedAction(
                kind="skip",
                component="claude-md",
                description=description,
                path=str(claude_path),
                status="skipped",
            )
        )
        return False, False

    def _link(description: str, *, replace_existing: bool) -> tuple[bool, bool]:
        actions.append(
            PlannedAction(kind="symlink", component="claude-md", description=description, path=str(claude_path))
        )
        return True, replace_existing

    if not enabled:
        return _skip("CLAUDE.md symlink management disabled by profile.")
    if claude_path.is_symlink() and os.readlink(claude_path) == "AGENTS.md":
        return _skip("CLAUDE.md symlink to AGENTS.md is already in place.")
    if not claude_path.exists() and not claude_path.is_symlink():
        return _link("Create symlink CLAUDE.md -> AGENTS.md.", replace_existing=False)
    if not force and _is_claude_import_content(_read_claude_regular_file_text(claude_path)):
        return _skip("CLAUDE.md '@AGENTS.md' import file is already in place.")
    if force:
        if claude_path.is_dir() and not claude_path.is_symlink():
            raise GardeniaError(
                f"Refusing to replace directory at {claude_path} with CLAUDE.md.",
                exit_code=2,
            )
        return _link("Replace existing CLAUDE.md with symlink CLAUDE.md -> AGENTS.md.", replace_existing=True)
    warning_msg = (
        "Skipping CLAUDE.md symlink because a non-matching file or symlink already exists "
        "(pass --force-claude-symlink to replace it)."
    )
    warnings.append(warning_msg)
    return _skip(warning_msg)


def _write_claude_link_or_fallback(
    claude_path: Path,
    *,
    replace_existing: bool,
    current_platform: str,
    action: PlannedAction,
) -> None:
    """Create ``CLAUDE.md -> AGENTS.md``, falling back to ``@AGENTS.md\\n`` on Windows denial."""

    if claude_path.is_dir() and not claude_path.is_symlink():
        raise GardeniaError(
            f"Refusing to replace directory at {claude_path} with CLAUDE.md.",
            exit_code=2,
        )

    backup_path: Path | None = None
    if replace_existing and (claude_path.exists() or claude_path.is_symlink()):
        backup_path = claude_path.parent / f".CLAUDE.md.gardenia-backup-{os.getpid()}-{uuid.uuid4().hex[:8]}"
        os.replace(claude_path, backup_path)

    try:
        try:
            claude_path.symlink_to("AGENTS.md")
            action.status = "executed"
        except OSError as exc:
            if not _is_windows_symlink_denial(exc, current_platform):
                raise
            claude_path.write_text(CLAUDE_IMPORT_CONTENT, encoding="utf-8", newline="\n")
            action.kind = "write_file"
            action.description = (
                "Write CLAUDE.md '@AGENTS.md' import fallback because symlink creation was denied on Windows."
            )
            action.status = "executed"
    except BaseException:
        if backup_path is not None and (backup_path.exists() or backup_path.is_symlink()):
            if claude_path.exists() or claude_path.is_symlink():
                claude_path.unlink()
            os.replace(backup_path, claude_path)
        raise
    else:
        if backup_path is not None and (backup_path.exists() or backup_path.is_symlink()):
            backup_path.unlink()


def init_repo(
    *,
    repo_path: str | os.PathLike[str] | None = None,
    gate: str | None = None,
    claude_symlink: bool | None = None,
    tools: list[str] | tuple[str, ...] | None = None,
    add_tools: Sequence[str] = (),
    param_args: Sequence[str] | None = None,
    stealth: bool = False,
    force_claude_symlink: bool = False,
    save_config: bool = False,
    validate_existing_markers: bool = False,
    allow_worktree: bool = False,
    register: bool | None = None,
    dry_run: bool = False,
    env: Mapping[str, str] | None = None,
    platform: str | None = None,
) -> dict[str, Any]:
    """Initialize or update tracked repository files (``AGENTS.md``, ``CLAUDE.md``, ``gardenia.toml``).

    In stealth mode (``stealth=True`` or an existing stealth profile) only the untracked
    profile under the Git common directory is written; tracked files are never touched.
    """

    current_platform = sys.platform if platform is None else platform
    effective_env = _effective_env(env)
    git_info = resolve_git_repo(repo_path, env=effective_env)
    cfg = load_repo_config(git_info.root, git_info.git_common_dir)
    stealth_active = stealth or cfg["stealth"]
    if git_info.is_linked_worktree and not allow_worktree and not stealth_active:
        raise GardeniaError(
            f"Refusing to run 'repo init' inside linked Git worktree {git_info.root}. "
            "Run in the primary checkout or pass --allow-worktree explicitly.",
            exit_code=2,
        )
    if git_info.is_linked_worktree and register is True:
        raise GardeniaError(
            f"Refusing to register linked Git worktree {git_info.root} in the host repository registry. "
            "Register the primary checkout instead or omit --register.",
            exit_code=2,
        )

    if not cfg["valid"]:
        raise GardeniaError(f"Invalid repository config ({cfg['path']}): {cfg['error']}", exit_code=2)
    stealth_path = stealth_profile_path(git_info.git_common_dir)
    if stealth_active:
        if not cfg["stealth"] and cfg["source"] != "defaults":
            raise GardeniaError(
                f"Refusing --stealth: the repository already has a tracked gardenia profile ({cfg['path']}).",
                exit_code=2,
            )
        if save_config or force_claude_symlink:
            raise GardeniaError(
                "--save-config and --force-claude-symlink write tracked files and cannot be used with a "
                f"stealth profile. To switch to a tracked profile, first remove {stealth_path}.",
                exit_code=2,
            )

    base_profile = cfg["profile"]
    if is_windows(current_platform) and cfg["source"] == "defaults":
        base_profile = replace(
            base_profile,
            gate=detect_default_gate(git_info.root, platform=current_platform),
            tools=("agrein", "agroute"),
        )
    profile = merge_profile_overrides(
        base_profile,
        gate=gate,
        claude_symlink=claude_symlink,
        tools=tools,
        add_tools=add_tools,
    )

    from gardenia.host import resolve_tool_snippets

    # Params are validated before anything is planned or written.
    resolutions = resolve_tool_snippets(sibling_block_names(profile), env=effective_env, platform=current_platform)
    profile = _apply_param_args(profile, param_args, resolutions)
    warnings: list[str] = _require_valid_params(profile, resolutions)

    block = render_managed_block(profile)
    agents_path = git_info.root / "AGENTS.md"
    claude_path = git_info.root / "CLAUDE.md"

    actions: list[PlannedAction] = []
    unresolved_tools: list[str] = []
    updated_agents = ""
    create_symlink = False
    replace_symlink = False
    gardenia_toml_path = git_info.root / "gardenia.toml"
    rendered_toml: str | None = None

    existing_agents = None
    if (validate_existing_markers or not stealth_active) and agents_path.is_file():
        existing_agents = agents_path.read_text(encoding="utf-8")
    if validate_existing_markers and existing_agents:
        # Check the original text before replacing the managed block can hide a nested marker.
        managed, malformed = extract_managed_block(existing_agents)
        if malformed or (managed and _ANY_BLOCK_MARKER_RE.search(managed[len(MANAGED_BEGIN):-len(MANAGED_END)])):
            raise GardeniaError("Malformed gardenia markers in AGENTS.md.")
        for name in (*sibling_block_names(profile), *inactive_builtin_tools(profile)):
            if extract_sibling_block(existing_agents, name)[1]:
                raise _malformed_sibling_error(name)

    if stealth_active:
        rendered_toml = render_gardenia_toml(profile, stealth=True)
        if stealth_path.is_file() and profile == cfg["profile"]:
            actions.append(
                PlannedAction(
                    kind="skip",
                    component="stealth-profile",
                    description="Stealth profile is already up to date; tracked files are never modified.",
                    path=str(stealth_path),
                    status="skipped",
                )
            )
        else:
            actions.append(
                PlannedAction(
                    kind="write_file",
                    component="stealth-profile",
                    description="Write untracked stealth profile; tracked files are never modified.",
                    path=str(stealth_path),
                )
            )
    else:
        updated_agents = apply_managed_block(existing_agents, block)
        # 1. AGENTS.md managed block, then one sibling block per declared tool.
        _plan_agents_md_action(
            actions,
            changed=existing_agents != updated_agents,
            created=existing_agents is None,
            path=agents_path,
        )
        updated_agents, unresolved_tools = _plan_sibling_blocks(
            actions,
            warnings,
            updated_agents,
            profile,
            path=agents_path,
            resolutions=resolutions,
        )

        # 2. CLAUDE.md -> AGENTS.md symlink.
        create_symlink, replace_symlink = _plan_claude_symlink(
            actions,
            warnings,
            claude_path,
            enabled=profile.claude_symlink,
            force=force_claude_symlink,
        )

        # 3. Optional gardenia.toml persistence.
        if save_config:
            rendered_toml = render_gardenia_toml(profile)
            existing_toml = gardenia_toml_path.read_text(encoding="utf-8") if gardenia_toml_path.is_file() else None
            if existing_toml == rendered_toml:
                actions.append(
                    PlannedAction(
                        kind="skip",
                        component="gardenia-config",
                        description="gardenia.toml is already up to date.",
                        path=str(gardenia_toml_path),
                        status="skipped",
                    )
                )
            else:
                actions.append(
                    PlannedAction(
                        kind="write_file",
                        component="gardenia-config",
                        description="Write tracked repository profile to gardenia.toml.",
                        path=str(gardenia_toml_path),
                    )
                )

    # 4. Optional host repository registry update.
    from gardenia.repos import effective_repos_config_path, load_repos_registry, save_repos_registry

    registry_path = effective_repos_config_path(effective_env, platform=current_platform)
    updated_registry_repos: list[str] | None = None
    should_register = (register is True) or (register is None and not git_info.is_linked_worktree)
    if register is False:
        actions.append(
            PlannedAction(
                kind="skip",
                component="repos-registry",
                description="Skipping host repository registry update (--no-register).",
                path=str(registry_path),
                status="skipped",
            )
        )
    elif git_info.is_linked_worktree:
        actions.append(
            PlannedAction(
                kind="skip",
                component="repos-registry",
                description="Skipping host repository registry update inside a linked Git worktree.",
                path=str(registry_path),
                status="skipped",
            )
        )
    elif should_register:
        reg = load_repos_registry(effective_env, platform=current_platform)
        root_str = str(git_info.root)
        if root_str in reg["repos"]:
            actions.append(
                PlannedAction(
                    kind="skip",
                    component="repos-registry",
                    description="Repository is already registered in the host repository registry.",
                    path=str(registry_path),
                    status="skipped",
                )
            )
        else:
            updated_registry_repos = sorted(set(reg["repos"]) | {root_str})
            actions.append(
                PlannedAction(
                    kind="write_file",
                    component="repos-registry",
                    description=f"Register {root_str} in the host repository registry.",
                    path=str(registry_path),
                )
            )

    if not dry_run:
        for action in actions:
            if action.kind == "skip":
                continue
            if action.component.split(":", 1)[0] == "agents-md" and action.kind == "write_file":
                agents_path.write_text(updated_agents, encoding="utf-8")
                action.status = "executed"
            elif action.component == "stealth-profile" and rendered_toml is not None:
                stealth_path.parent.mkdir(parents=True, exist_ok=True)
                stealth_path.write_text(rendered_toml, encoding="utf-8")
                action.status = "executed"
            elif action.component == "claude-md" and action.kind == "symlink" and create_symlink:
                _write_claude_link_or_fallback(
                    claude_path,
                    replace_existing=replace_symlink,
                    current_platform=current_platform,
                    action=action,
                )
            elif action.component == "gardenia-config" and action.kind == "write_file" and rendered_toml is not None:
                gardenia_toml_path.write_text(rendered_toml, encoding="utf-8")
                action.status = "executed"
            elif (
                action.component == "repos-registry"
                and action.kind == "write_file"
                and updated_registry_repos is not None
            ):
                save_repos_registry(updated_registry_repos, env=effective_env, platform=current_platform)
                action.status = "executed"

    return {
        "scope": "repo",
        "ok": True,
        "dry_run": dry_run,
        "root": str(git_info.root),
        "is_linked_worktree": git_info.is_linked_worktree,
        "profile": profile.to_dict(),
        "managed_block": block,
        "sibling_blocks": [] if stealth_active else list(sibling_block_names(profile)),
        "stealth": stealth_active,
        "unresolved_tools": unresolved_tools,
        "warnings": warnings,
        "actions": [action.to_dict() for action in actions],
    }
