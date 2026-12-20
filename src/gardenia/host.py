"""Per-host workstation inspection and setup (strictly isolated from Git repositories)."""

from __future__ import annotations

from contextlib import ExitStack
from dataclasses import dataclass, replace
from functools import partial
import json
import math
import os
from pathlib import Path
import re
import shlex
import shutil
import tempfile
import sys
import tomllib
from typing import Any, Callable, Mapping, Sequence

from gardenia import __version__
from gardenia.channels import ClientChannels
from gardenia.clients import ADAPTERS, MARKETPLACES, PluginListings, Steps, read_json
from gardenia.models import PACKAGE_TARGET_RE, SCP_SOURCE_RE, classify_source
from gardenia.models import (
    BUILTIN_PLUGINS,
    BUILTIN_TOOLS,
    CHECK_FORMAT,
    DEFAULT_BRANCH_CHANNEL,
    DEFAULT_TIMEOUT_SECONDS,
    ENTRY_NAME_RE,
    LOCAL_CHANNEL,
    PLUGIN_CHANNELS,
    PLUGIN_MANIFEST_FILENAME,
    PLUGIN_SNIPPET_FILENAME,
    RELEASE_CHANNEL,
    RESERVED_ENTRY_NAMES,
    RETIRED_TOOLS,
    SUPPORTED_CLIENTS,
    CliSpec,
    Finding,
    GardeniaError,
    PlannedAction,
    PluginSpec,
    RetiredCliSpec,
    compute_ok,
    extract_version,
    is_finite_number,
    parse_version,
    run_cmd,
    version_lt,
    write_text_atomically,
)
from gardenia.params import ParamSchema, builtin_param_schema, param_errors, parse_plugin_manifest
from gardenia.releases import TagRead, Version, WantedRelease, read_plugin_tags, wanted_release
from gardenia.repo import extract_sibling_block, normalize_snippet, render_sibling_block, render_snippet_body
from gardenia.snippets import BUILTIN_SNIPPETS

SETUP_COMMAND_TIMEOUT_SECONDS = 300.0
BROKER_PROBE_TIMEOUT_SECONDS = 30.0

# The installers that put gardenia's CLI tools on a host, in the order they are consulted.
_INSTALLERS = ("uv", "pipx")

HOST_CONFIG_KEYS = frozenset({"plugin_channel", "tools", "plugins"})
HOST_TOOL_KEYS = frozenset({"name", "install_target", "package", "binary", "min_version", "linux_only"})
HOST_PLUGIN_KEYS = frozenset({"name", "source", "clients", "cli", "channel"})

def _effective_env(env: Mapping[str, str] | None) -> dict[str, str]:
    return dict(os.environ if env is None else env)


def _effective_home(env: Mapping[str, str]) -> Path:
    raw = env.get("HOME")
    if raw:
        return Path(raw)
    return Path.home()


def effective_agroute_config_path(env: Mapping[str, str] | None = None) -> Path:
    env = os.environ if env is None else env
    override = env.get("AGROUTE_USER_CONFIG")
    if override:
        return Path(override)
    xdg = env.get("XDG_CONFIG_HOME")
    if xdg:
        return Path(xdg) / "agroute" / "config.toml"
    return _effective_home(env) / ".config" / "agroute" / "config.toml"


@dataclass(frozen=True)
class HostConfig:
    """Built-in managed stack merged with the user's host ``config.toml``."""

    path: Path
    exists: bool
    tools: tuple[CliSpec, ...] = BUILTIN_TOOLS
    plugins: tuple[PluginSpec, ...] = BUILTIN_PLUGINS
    plugin_channel: str = DEFAULT_BRANCH_CHANNEL
    user_tools: tuple[str, ...] = ()
    user_plugins: tuple[str, ...] = ()

    def tool(self, name: str | None) -> CliSpec | None:
        return next((spec for spec in self.tools if spec.name == name), None)

    def plugin(self, name: str) -> PluginSpec | None:
        return next((spec for spec in self.plugins if spec.name == name), None)

    def plugins_for(self, client: str) -> tuple[PluginSpec, ...]:
        return tuple(spec for spec in self.plugins if client in spec.clients)

    def to_dict(self) -> dict[str, Any]:
        return {
            "path": str(self.path),
            "exists": self.exists,
            "plugin_channel": self.plugin_channel,
            "user_tools": list(self.user_tools),
            "user_plugins": list(self.user_plugins),
        }


def _expand_user(raw: str, env: Mapping[str, str]) -> Path:
    """Expand a leading ``~`` against the effective ``HOME`` (never the ambient one)."""

    if raw == "~" or raw.startswith("~/"):
        return _effective_home(env) / raw[2:]
    return Path(raw)


def effective_host_config_path(env: Mapping[str, str] | None = None) -> Path:
    """Resolve the host tool and plugin configuration path."""

    effective_env = _effective_env(env)
    override = effective_env.get("GARDENIA_HOST_CONFIG", "").strip()
    if override:
        return _expand_user(override, effective_env)
    xdg = effective_env.get("XDG_CONFIG_HOME", "").strip()
    if xdg:
        return _expand_user(xdg, effective_env) / "gardenia" / "config.toml"
    return _effective_home(effective_env) / ".config" / "gardenia" / "config.toml"


def effective_marketplaces_root(env: Mapping[str, str] | None = None) -> Path:
    """Return the directory where gardenia keeps its own marketplace directory for each plugin on the release channel."""

    effective_env = _effective_env(env)
    xdg = _expand_user(effective_env.get("XDG_DATA_HOME", "").strip(), effective_env)
    # The XDG Base Directory Specification has a relative path ignored.
    data_home = xdg if xdg.is_absolute() else _effective_home(effective_env) / ".local" / "share"
    return Path(os.path.abspath(data_home)) / MARKETPLACES


def _resolve_local_source(value: str, *, config_dir: Path, env: Mapping[str, str]) -> str:
    path = _expand_user(value, env)
    if not path.is_absolute():
        path = config_dir / path
    return os.path.normpath(os.path.abspath(path))


def _tool_install_target(value: str, kind: str, *, config_dir: Path, env: Mapping[str, str]) -> str:
    """Normalize a configured tool source into a ``uv`` / ``pipx`` install argument."""

    if kind == "local":
        return _resolve_local_source(value, config_dir=config_dir, env=env)
    if kind == "github":
        return f"git+https://github.com/{value.removesuffix('.git')}.git"
    if kind == "scp":
        match = SCP_SOURCE_RE.match(value)
        assert match is not None
        return f"git+ssh://{match['user']}@{match['host']}/{match['path']}"
    if kind == "git" and (value.startswith("ssh://") or (value.startswith("https://") and value.endswith(".git"))):
        return f"git+{value}"
    return value


def _config_error(path: Path, message: str) -> GardeniaError:
    return GardeniaError(f"Invalid host gardenia configuration ({path}): {message}", exit_code=2)


def _config_entries(data: Mapping[str, Any], key: str, allowed: frozenset[str], path: Path) -> list[dict[str, Any]]:
    raw = data.get(key, [])
    if not isinstance(raw, list) or any(not isinstance(item, dict) for item in raw):
        raise _config_error(path, f"'{key}' must be an array of tables ([[{key}]]).")
    seen: set[str] = set()
    for item in raw:
        name = item.get("name")
        if not isinstance(name, str) or not ENTRY_NAME_RE.fullmatch(name) or name in RESERVED_ENTRY_NAMES:
            raise _config_error(
                path,
                f"every [[{key}]] entry needs a 'name' of letters, digits, '.', '_', or '-' "
                f"(not 'gardenia'); got {name!r}.",
            )
        unknown = sorted(set(item) - allowed)
        if unknown:
            raise _config_error(
                path,
                f"unknown key(s) in [[{key}]] '{name}': {', '.join(unknown)}. "
                f"Allowed keys: {', '.join(sorted(allowed))}.",
            )
        if name in seen:
            raise _config_error(path, f"duplicate [[{key}]] entry '{name}'.")
        seen.add(name)
    return raw


def _config_string(item: Mapping[str, Any], key: str, path: Path) -> str:
    value = item[key]
    if not isinstance(value, str) or not value.strip() or value.startswith("-"):
        raise _config_error(path, f"'{key}' for '{item['name']}' must be a non-empty string not starting with '-'.")
    return value.strip()


def _parse_tool_entry(
    item: Mapping[str, Any],
    base: CliSpec | None,
    *,
    path: Path,
    env: Mapping[str, str],
) -> CliSpec:
    name = item["name"]
    spec = base or CliSpec(name=name, binary=name, min_version="0.0.0")
    changes: dict[str, Any] = {}
    if "install_target" in item and "package" in item:
        raise _config_error(path, f"set only one of 'install_target' or 'package' for tool '{name}'.")
    for key in ("install_target", "package"):
        if key in item:
            value = _config_string(item, key, path)
            kind = classify_source(value)
            if kind is None:
                raise _config_error(
                    path,
                    f"'{key}' for tool '{name}' must be a PyPI name, git+ssh:// or git+https:// URL, "
                    "GitHub owner/repo, or a local path starting with '/', './', '../', or '~/'.",
                )
            changes["install_target"] = _tool_install_target(value, kind, config_dir=path.parent, env=env)
    if "binary" in item:
        binary = _config_string(item, "binary", path)
        if any(char.isspace() for char in binary):
            raise _config_error(path, f"'binary' for tool '{name}' must not contain whitespace.")
        changes["binary"] = binary
    if "min_version" in item:
        min_version = _config_string(item, "min_version", path)
        if parse_version(min_version) is None:
            raise _config_error(path, f"'min_version' for tool '{name}' must be MAJOR.MINOR.PATCH.")
        changes["min_version"] = min_version.lstrip("v")
    if "linux_only" in item:
        if not isinstance(item["linux_only"], bool):
            raise _config_error(path, f"'linux_only' for tool '{name}' must be a boolean.")
        changes["linux_only"] = item["linux_only"]
    # Never default a new tool to a public index package that merely shares its name.
    if base is None and "install_target" not in changes:
        raise _config_error(path, f"tool '{name}' requires an 'install_target' (or 'package').")
    return replace(spec, **changes)


def _config_channel(value: Any, label: str, path: Path) -> str:
    if value not in PLUGIN_CHANNELS:
        raise _config_error(path, f"{label} must be one of: {', '.join(PLUGIN_CHANNELS)}; got {value!r}.")
    return value


def _parse_plugin_entry(
    item: Mapping[str, Any],
    base: PluginSpec | None,
    *,
    host_channel: str,
    path: Path,
    env: Mapping[str, str],
) -> PluginSpec:
    name = item["name"]
    changes: dict[str, Any] = {"channel": host_channel}
    if "source" in item:
        value = _config_string(item, "source", path)
        kind = classify_source(value)
        if kind not in ("local", "git", "scp", "github"):
            raise _config_error(
                path,
                f"'source' for plugin '{name}' must be a Git URL, GitHub owner/repo, or a local path "
                "starting with '/', './', '../', or '~/'.",
            )
        if kind == "local":
            value = _resolve_local_source(value, config_dir=path.parent, env=env)
        changes["source"] = value
    elif base is None:
        raise _config_error(path, f"plugin '{name}' requires a 'source'.")
    if "clients" in item:
        clients = item["clients"]
        if (
            not isinstance(clients, list)
            or not clients
            or any(client not in SUPPORTED_CLIENTS for client in clients)
            or len(set(clients)) != len(clients)
        ):
            raise _config_error(
                path,
                f"'clients' for plugin '{name}' must be a non-empty list of unique values from: "
                f"{', '.join(SUPPORTED_CLIENTS)}.",
            )
        changes["clients"] = tuple(clients)
    if "cli" in item:
        changes["cli"] = _config_string(item, "cli", path)
    if "channel" in item:
        changes["channel"] = _config_channel(item["channel"], f"'channel' for plugin '{name}'", path)
    spec = PluginSpec(name=name, **changes) if base is None else replace(base, **changes)
    if classify_source(spec.source) == "local":
        if item.get("channel") == RELEASE_CHANNEL:
            raise _config_error(
                path,
                f"plugin '{name}' cannot set channel = \"{RELEASE_CHANNEL}\": its source is a local path, which has no "
                "release.",
            )
        spec = replace(spec, channel=LOCAL_CHANNEL)
    return spec


def load_host_config(env: Mapping[str, str] | None = None) -> HostConfig:
    """Load the host configuration and merge it over the built-in tools and plugins.

    An entry named like a built-in overrides only the keys it sets; other entries are appended.
    """

    effective_env = _effective_env(env)
    path = effective_host_config_path(effective_env)
    if path.is_dir():
        raise _config_error(path, "path is a directory.")
    if not path.exists():
        return HostConfig(path=path, exists=False)
    try:
        data = tomllib.loads(path.read_text(encoding="utf-8"))
    except (OSError, UnicodeDecodeError, tomllib.TOMLDecodeError) as exc:
        raise _config_error(path, str(exc)) from exc

    unknown = sorted(set(data) - HOST_CONFIG_KEYS)
    if unknown:
        raise _config_error(
            path, f"unknown key(s): {', '.join(unknown)}. Allowed keys: {', '.join(sorted(HOST_CONFIG_KEYS))}."
        )

    tools = {spec.name: spec for spec in BUILTIN_TOOLS}
    user_tools = _config_entries(data, "tools", HOST_TOOL_KEYS, path)
    for item in user_tools:
        tools[item["name"]] = _parse_tool_entry(item, tools.get(item["name"]), path=path, env=effective_env)

    host_channel = _config_channel(data.get("plugin_channel", DEFAULT_BRANCH_CHANNEL), "'plugin_channel'", path)
    plugins = {spec.name: replace(spec, channel=host_channel) for spec in BUILTIN_PLUGINS}
    user_plugins = _config_entries(data, "plugins", HOST_PLUGIN_KEYS, path)
    for item in user_plugins:
        plugin = _parse_plugin_entry(
            item, plugins.get(item["name"]), host_channel=host_channel, path=path, env=effective_env
        )
        if plugin.cli is not None and plugin.cli not in tools:
            raise _config_error(path, f"plugin '{plugin.name}' references unknown tool cli = '{plugin.cli}'.")
        plugins[plugin.name] = plugin

    return HostConfig(
        path=path,
        exists=True,
        tools=tuple(tools.values()),
        plugins=tuple(plugins.values()),
        plugin_channel=host_channel,
        user_tools=tuple(item["name"] for item in user_tools),
        user_plugins=tuple(item["name"] for item in user_plugins),
    )


def parse_clients_arg(raw: str | None) -> list[str] | None:
    """Validate and deduplicate a comma-separated ``--clients`` argument."""

    if raw is None:
        return None
    items = [item.strip().lower() for item in raw.split(",") if item.strip()]
    if not items:
        raise GardeniaError(
            f"--clients requires at least one client from: {', '.join(SUPPORTED_CLIENTS)}",
            exit_code=2,
        )
    invalid = [item for item in items if item not in SUPPORTED_CLIENTS]
    if invalid:
        raise GardeniaError(
            f"Unknown client(s): {', '.join(invalid)}. Supported clients: {', '.join(SUPPORTED_CLIENTS)}",
            exit_code=2,
        )
    deduped: list[str] = []
    for item in items:
        if item not in deduped:
            deduped.append(item)
    return deduped


def _which(binary: str, env: Mapping[str, str]) -> str | None:
    return shutil.which(binary, path=env.get("PATH"))


def _tool_applies(spec: CliSpec, *, is_linux: bool, with_agcoord: bool) -> bool:
    return not spec.linux_only or is_linux or (with_agcoord and spec.name == "agcoord")


def _tool_identity(spec: CliSpec) -> dict[str, str]:
    return {"package": spec.name, "install_target": spec.target}


def _inspect_cli(
    spec: CliSpec,
    *,
    is_linux: bool,
    with_agcoord: bool,
    env: Mapping[str, str],
    findings: list[Finding],
) -> dict[str, Any]:
    if not _tool_applies(spec, is_linux=is_linux, with_agcoord=with_agcoord):
        return {
            **_tool_identity(spec),
            "binary": spec.binary,
            "min_version": spec.min_version,
            "installed": False,
            "path": None,
            "version": None,
            "status": "skipped",
            "reason": "platform-unsupported",
        }

    path = _which(spec.binary, env)
    if path is None:
        findings.append(
            Finding(
                scope="host",
                severity="error",
                component=spec.name,
                message=f"Required host CLI '{spec.binary}' ({spec.name} >= {spec.min_version}) was not found on PATH.",
                remediation=f"uv tool install {spec.target}  # or: gardenia host setup",
            )
        )
        return {
            **_tool_identity(spec),
            "binary": spec.binary,
            "min_version": spec.min_version,
            "installed": False,
            "path": None,
            "version": None,
            "status": "missing",
            "reason": "not-on-path",
        }

    result = run_cmd([path, "--version"], timeout=DEFAULT_TIMEOUT_SECONDS, env=env)
    combined = f"{result.stdout}\n{result.stderr}".strip()
    version = extract_version(combined)
    if not result.ok or version is None:
        detail = result.stderr.strip() or result.stdout.strip() or f"exit code {result.returncode}"
        findings.append(
            Finding(
                scope="host",
                severity="error",
                component=spec.name,
                message=f"Could not determine '{spec.binary}' version from '{path} --version': {detail}",
                remediation=f"uv tool install --upgrade {spec.target}",
            )
        )
        return {
            **_tool_identity(spec),
            "binary": spec.binary,
            "min_version": spec.min_version,
            "installed": True,
            "path": path,
            "version": version,
            "status": "error",
            "reason": "version-probe-failed",
        }

    below = version_lt(version, spec.min_version)
    if below:
        findings.append(
            Finding(
                scope="host",
                severity="error",
                component=spec.name,
                message=f"Host CLI '{spec.binary}' version {version} is below minimum {spec.min_version}.",
                remediation=f"uv tool install --upgrade {spec.target}  # or: gardenia host setup --upgrade",
            )
        )
        return {
            **_tool_identity(spec),
            "binary": spec.binary,
            "min_version": spec.min_version,
            "installed": True,
            "path": path,
            "version": version,
            "status": "outdated",
            "reason": "below-min-version",
        }

    return {
        **_tool_identity(spec),
        "binary": spec.binary,
        "min_version": spec.min_version,
        "installed": True,
        "path": path,
        "version": version,
        "status": "ok",
        "reason": None,
    }


def _normalized_package(name: str) -> str:
    return re.sub(r"[-_.]+", "-", name).lower()


def _pipx_venv_is_package(name: str, entry: Any, wanted: str) -> bool:
    """Whether a pipx environment holds the package: its name and its recorded main package both normalize to it.

    Metadata that is missing or malformed does not count, so nothing is uninstalled on its strength.
    """

    metadata = entry.get("metadata") if isinstance(entry, dict) else None
    main_package = metadata.get("main_package") if isinstance(metadata, dict) else None
    recorded = main_package.get("package") if isinstance(main_package, dict) else None
    return _normalized_package(name) == wanted and isinstance(recorded, str) and _normalized_package(recorded) == wanted


def _installer_lists(installer: str, package: str, env: Mapping[str, str]) -> bool:
    """Return whether uv or pipx reports package among its installed tools (read-only).

    Output that is not UTF-8 cannot name the package, so it is read as a failed list, the same as a non-zero exit.
    """

    wanted = _normalized_package(package)
    if installer == "pipx":
        # pipx list --json is the documented snapshot: its venvs map is keyed by environment name, and each
        # environment metadata records the main package it was installed for.
        try:
            result = run_cmd(["pipx", "list", "--json"], timeout=DEFAULT_TIMEOUT_SECONDS, env=env)
        except UnicodeDecodeError:
            return False
        if not result.ok:
            return False
        try:
            snapshot = json.loads(result.stdout)
        except ValueError:
            return False
        venvs = snapshot.get("venvs") if isinstance(snapshot, dict) else None
        return isinstance(venvs, dict) and any(
            _pipx_venv_is_package(name, entry, wanted) for name, entry in venvs.items()
        )
    try:
        result = run_cmd(["uv", "tool", "list"], timeout=DEFAULT_TIMEOUT_SECONDS, env=env)
    except UnicodeDecodeError:
        return False
    if not result.ok:
        return False
    # uv prints a name and version per tool, then "- <executable>" lines under it, which are skipped.
    return any(
        _normalized_package(parts[0]) == wanted
        for parts in (line.split() for line in result.stdout.splitlines())
        if parts and not parts[0].startswith("-")
    )


def _version_label(version: str | None) -> str:
    return f" {version}" if version else ""


def _uninstall_command(installer: str, package: str) -> list[str]:
    return ["uv", "tool", "uninstall", package] if installer == "uv" else ["pipx", "uninstall", package]


def _inspect_leftover_clis(config: HostConfig, *, env: Mapping[str, str]) -> dict[str, dict[str, Any]]:
    """Find retired CLIs that are still installed and which installers manage them (read-only)."""

    leftovers: dict[str, dict[str, Any]] = {}
    for spec in RETIRED_TOOLS:
        # A host config that defines a tool of this name manages that CLI itself.
        if config.tool(spec.name) is not None:
            continue
        path = _which(spec.binary, env)
        if path is None:
            continue
        probe = run_cmd([path, "--version"], timeout=DEFAULT_TIMEOUT_SECONDS, env=env)
        leftovers[spec.name] = {
            "package": spec.name,
            "binary": spec.binary,
            "path": path,
            "version": extract_version(f"{probe.stdout}\n{probe.stderr}") if probe.ok else None,
            "installers": [name for name in _INSTALLERS if _installer_lists(name, spec.name, env)],
            # Filled in once the clients are inspected: where an installed plugin may still call the CLI.
            "plugins": {},
        }
    return leftovers


_BROKER_VERSION_REFUSAL_RE = re.compile(r"native broker version is unsupported by this client: (\S+)")
BROKER_PAIR_UPGRADE_COMMAND = "gardenia host setup --upgrade --broker enforced"


def _minor_line(version: str | None) -> tuple[int, int] | None:
    """Return the ``(MAJOR, MINOR)`` release line of a version, or None when unparseable."""

    parsed = parse_version(version)
    return None if parsed is None else (parsed[0], parsed[1])


def _minor_line_requirement(line: tuple[int, int], min_version: str) -> str:
    """Return the version clause that keeps a package on ``line`` at or above ``min_version``."""

    floor = min_version if _minor_line(min_version) == line else f"{line[0]}.{line[1]}.0"
    return f">={floor},<{line[0]}.{line[1] + 1}.0"


def _probe_broker_install(agc_path: str, env: Mapping[str, str]) -> tuple[str | None, bool | None, dict[str, Any]]:
    """Read the installed broker's version and enforcement without contacting the broker.

    Returns ``(version, enforced, bindings)``; ``version`` and ``enforced`` are None when
    ``agc --json host config`` or the broker executable it names cannot answer.
    """

    config = run_cmd([agc_path, "--json", "host", "config"], timeout=DEFAULT_TIMEOUT_SECONDS, env=env)
    if not config.ok:
        return None, None, {}
    try:
        payload = json.loads(config.stdout)
    except json.JSONDecodeError:
        return None, None, {}
    if not isinstance(payload, dict):
        return None, None, {}
    native = payload.get("native_broker")
    if not isinstance(native, dict):
        native = {}
    bindings = payload.get("bindings")
    managed = native.get("managed_service")
    enforced: bool | None = None
    if isinstance(bindings, dict) or isinstance(managed, bool):
        enforced = managed is True or any(
            isinstance(binding, dict) and binding.get("backend") == "cgroup-v2"
            for binding in (bindings.values() if isinstance(bindings, dict) else ())
        )
    if not isinstance(bindings, dict):
        bindings = {}
    broker_path = native.get("path")
    if not isinstance(broker_path, str) or not broker_path:
        return None, enforced, bindings
    try:
        identity = run_cmd([broker_path, "identity", "--json"], timeout=DEFAULT_TIMEOUT_SECONDS, env=env)
    except OSError:
        return None, enforced, bindings
    if not identity.ok:
        return None, enforced, bindings
    try:
        data = json.loads(identity.stdout)
    except json.JSONDecodeError:
        return None, enforced, bindings
    version = data.get("version") if isinstance(data, dict) else None
    if not isinstance(version, str) or parse_version(version) is None:
        version = None
    return version, enforced, bindings


def _version_mismatch_finding(client_version: str, broker_version: str, env: Mapping[str, str]) -> Finding:
    line = _minor_line(broker_version)
    assert line is not None
    requirement = f"'agcoord{_minor_line_requirement(line, '0.0.0')}'"
    if _which("uv", env) is None and _which("pipx", env) is not None:
        reinstall = f"pipx install --force {requirement}"
    else:
        reinstall = f"uv tool install --force {requirement}"
    return Finding(
        scope="host",
        severity="error",
        component="agcoord-broker",
        message=(
            f"AGCoord client 'agc' {client_version} and the AGCoord broker {broker_version} are on different "
            "minor release lines, so the client refuses the broker and agc commands fail."
        ),
        remediation=(
            f"{reinstall}  # or: gardenia host setup; "
            f"to upgrade client and broker together: {BROKER_PAIR_UPGRADE_COMMAND}"
        ),
    )


def _inspect_agcoord_broker(
    agc_info: dict[str, Any],
    *,
    is_linux: bool,
    with_agcoord: bool,
    env: Mapping[str, str],
    findings: list[Finding],
) -> dict[str, Any]:
    if not is_linux and not with_agcoord:
        return {
            "status": "skipped",
            "reason": "platform-unsupported",
            "reachable": False,
            "version": None,
            "mode": None,
            "enforced": False,
            "protocol": None,
            "broker_pid": None,
            "capacities": {},
            "resource_bindings": {},
        }

    if not agc_info.get("installed") or not agc_info.get("path"):
        return {
            "status": "unavailable",
            "reason": "agc-not-installed",
            "reachable": False,
            "version": None,
            "mode": None,
            "enforced": False,
            "protocol": None,
            "broker_pid": None,
            "capacities": {},
            "resource_bindings": {},
        }

    client_version = agc_info.get("version")
    broker_version, installed_enforced, installed_bindings = _probe_broker_install(agc_info["path"], env)
    result = run_cmd([agc_info["path"], "--json", "list", "--limit", "1"], timeout=BROKER_PROBE_TIMEOUT_SECONDS, env=env)
    if broker_version is None and not result.ok:
        refused = _BROKER_VERSION_REFUSAL_RE.search(f"{result.stderr}\n{result.stdout}")
        if refused and parse_version(refused.group(1)) is not None:
            broker_version = refused.group(1)
    client_line = _minor_line(client_version)
    broker_line = _minor_line(broker_version)
    mismatch = client_line is not None and broker_line is not None and client_line != broker_line
    if not result.ok:
        detail = result.stderr.strip() or result.stdout.strip() or f"exit code {result.returncode}"
        if mismatch and not result.timed_out:
            # The client cannot ask the broker for its bindings, so the enforcement mode comes
            # from the host configuration; None means it could not be determined.
            findings.append(_version_mismatch_finding(client_version, broker_version, env))
            skewed_mode = None
            if installed_enforced is not None:
                skewed_mode = "cgroup-v2" if installed_enforced else "admission-only"
            return {
                "status": "unreachable",
                "reason": "version-mismatch",
                "reachable": False,
                "version": broker_version,
                "mode": skewed_mode,
                "enforced": bool(installed_enforced),
                "protocol": None,
                "broker_pid": None,
                "capacities": {},
                "resource_bindings": installed_bindings,
                "error": detail,
            }
        if result.timed_out:
            findings.append(
                Finding(
                    scope="host",
                    severity="error",
                    component="agcoord-broker",
                    message=f"AGCoord host broker probe timed out via 'agc --json list --limit 1': {detail}",
                    remediation="agc --json list --limit 1",
                )
            )
        else:
            findings.append(
                Finding(
                    scope="host",
                    severity="error",
                    component="agcoord-broker",
                    message=f"AGCoord host broker is not reachable via 'agc --json list --limit 1': {detail}",
                    remediation="agc host install --user  # or for cgroup-v2 enforcement: agc host install --download",
                )
            )
        return {
            "status": "unreachable",
            "reason": "timeout" if result.timed_out else "command-failed",
            "reachable": False,
            "version": broker_version,
            "mode": None,
            "enforced": False,
            "protocol": None,
            "broker_pid": None,
            "capacities": {},
            "resource_bindings": {},
            "error": detail,
        }

    try:
        payload = json.loads(result.stdout)
    except json.JSONDecodeError as exc:
        findings.append(
            Finding(
                scope="host",
                severity="error",
                component="agcoord-broker",
                message=f"Could not parse JSON output from 'agc --json list --limit 1': {exc}",
                remediation="agc --json list --limit 1",
            )
        )
        return {
            "status": "error",
            "reason": "invalid-json",
            "reachable": False,
            "version": broker_version,
            "mode": None,
            "enforced": False,
            "protocol": None,
            "broker_pid": None,
            "capacities": {},
            "resource_bindings": {},
            "error": str(exc),
        }

    bindings = payload.get("resource_bindings")
    if not isinstance(bindings, dict):
        bindings = {}
    enforced_resources: list[str] = []
    for name, binding in bindings.items():
        if isinstance(binding, dict) and binding.get("backend") == "cgroup-v2":
            enforced_resources.append(str(name))
    enforced = bool(enforced_resources)
    mode = "cgroup-v2" if enforced else "admission-only"
    if not enforced:
        findings.append(
            Finding(
                scope="host",
                severity="info",
                component="agcoord-broker",
                message="AGCoord broker is running in user-mode admission-only accounting (no cgroup-v2 enforcement).",
                remediation="For kernel-enforced cgroup-v2 limits on supported Linux hosts, run: agc host install --download",
            )
        )

    if mismatch:
        findings.append(_version_mismatch_finding(client_version, broker_version, env))

    return {
        "status": "error" if mismatch else "ok",
        "reason": "version-mismatch" if mismatch else None,
        "reachable": True,
        "version": broker_version,
        "mode": mode,
        "enforced": enforced,
        "enforced_resources": sorted(enforced_resources),
        "protocol": payload.get("protocol"),
        "broker_pid": payload.get("broker_pid"),
        "capacities": payload.get("capacities") if isinstance(payload.get("capacities"), dict) else {},
        "resource_bindings": bindings,
    }


def _evaluate_client_plugins(
    client: str,
    plugins: dict[str, dict[str, Any]],
    cli_versions: dict[str, str | None],
    findings: list[Finding],
    specs: tuple[PluginSpec, ...],
    channel: ClientChannels,
) -> None:
    for spec in specs:
        pkg = spec.name
        info = plugins.get(pkg)
        if info is None:
            continue
        if not info.get("installed"):
            findings.append(
                Finding(
                    scope="host",
                    severity="error",
                    component=f"{client}:{pkg}",
                    message=f"User-scoped plugin '{pkg}' is not installed for client '{client}'.",
                    remediation=channel.remedy(pkg) or ADAPTERS[client].install_remediation(spec),
                )
            )
            continue
        if not info.get("enabled"):
            findings.append(
                Finding(
                    scope="host",
                    severity="warning",
                    component=f"{client}:{pkg}",
                    message=f"User-scoped plugin '{pkg}' is installed but disabled in client '{client}'.",
                    remediation=channel.remedies.get(pkg) or ADAPTERS[client].enable_remediation(pkg, info),
                )
            )
        # A plugin on the release channel is compared with its release, which follows the CLI.
        if spec.cli is not None and spec.channel != RELEASE_CHANNEL:
            cli_ver = cli_versions.get(spec.cli)
            plugin_ver = info.get("version")
            if cli_ver and plugin_ver and cli_ver != plugin_ver:
                findings.append(
                    Finding(
                        scope="host",
                        severity="warning",
                        component=f"{client}:{pkg}",
                        message=(
                            f"Version drift in client '{client}' for '{pkg}': "
                            f"plugin is {plugin_ver} while host CLI is {cli_ver}."
                        ),
                        remediation=channel.remedy(pkg) or ADAPTERS[client].upgrade_remediation(spec),
                    )
                )


def _plugin_unsupported_here(plugin: PluginSpec, config: HostConfig, *, is_linux: bool, with_agcoord: bool) -> bool:
    """Whether ``plugin`` is skipped because its hooks run a CLI that is skipped as platform-unsupported."""

    if not plugin.requires_cli or plugin.cli is None:
        return False
    cli = config.tool(plugin.cli)
    return cli is not None and not _tool_applies(cli, is_linux=is_linux, with_agcoord=with_agcoord)


def _copy_status(retired: RetiredCliSpec, version: str | None) -> str:
    """``plugin-only`` from the first version that no longer calls the retired CLI, else ``legacy`` (incl. unreadable)."""

    if retired.plugin_only_from is not None and version_lt(version, retired.plugin_only_from) is False:
        return "plugin-only"
    return "legacy"


def _unrecognized_version(entry: Mapping[str, Any]) -> bool:
    """Whether a copy reports a version gardenia cannot parse, which counts as legacy but is not known to run the CLI."""

    return entry["version"] is not None and parse_version(entry["version"]) is None


def _plugin_copies(
    client: str,
    path: str | None,
    *,
    home: Path,
    env: Mapping[str, str],
    spec: PluginSpec,
    listings: PluginListings | None,
) -> tuple[list[dict[str, Any]], str | None]:
    """Read every installed copy of plugin spec on one client, in every scope it reports, as (copies, error).

    Unlike the stack-wide inspection, which keeps one entry per plugin, this lists them all. The adapter
    decides which entries are copies of the plugin.
    """

    return ADAPTERS[client].copies_of(path, env=env, home=home, spec=spec, listings=listings)



def _retired_plugin_clients(
    retired: RetiredCliSpec,
    *,
    config: HostConfig,
    home: Path,
    env: Mapping[str, str],
    listings: PluginListings | None = None,
) -> dict[str, dict[str, Any]]:
    """Report, per client, every installed copy of the retired CLI's plugin and whether it may still call the CLI.

    The CLI can go only once no copy does, so this reads every client found on ``PATH`` (not only the check's
    ``--clients``), every scope a client reports, and the clients whose host config entry does not manage the
    plugin. A client whose binary is not on ``PATH`` cannot be listed, so it is not reported, Codex included. A copy is ``plugin-only``
    from the first version that no longer calls the CLI, and ``legacy`` when it is older or its version cannot
    be read. A client is ``absent`` (no copy), ``plugin-only`` (every copy is), ``legacy`` (any copy is), or
    ``unknown`` (its plugins could not be read).
    """

    spec = config.plugin(retired.plugin) if retired.plugin else None
    if spec is None:
        return {}
    report: dict[str, dict[str, Any]] = {}
    for client in SUPPORTED_CLIENTS:
        path = _which(client, env)
        if path is None and ADAPTERS[client].needs_binary:
            continue
        copies, error = _plugin_copies(client, path, home=home, env=env, spec=spec, listings=listings)
        entries = [{**copy, "status": _copy_status(retired, copy["version"])} for copy in copies]
        if error is not None:
            status = "unknown"
        elif not entries:
            status = "absent"
        elif any(entry["status"] == "legacy" for entry in entries):
            status = "legacy"
        else:
            status = "plugin-only"
        if path is None and status == "absent":
            continue
        report[client] = {
            "status": status,
            # Whether ``host setup`` manages this plugin on the client at all (the host config can limit it).
            "managed": client in spec.clients,
            "on_path": path is not None,
            "entries": entries,
        }
        if error is not None:
            report[client]["error"] = error
    return report


def _setup_refreshes(client: str, entry: Mapping[str, Any], plugin: str) -> bool:
    """Whether refreshing plugin on client replaces this installed copy. Each adapter decides."""

    return ADAPTERS[client].refreshes(entry, plugin)



def _setup_refresh_needed(client: str, record: Mapping[str, Any], plugin: str) -> bool:
    """Whether a refresh would replace a copy that may still run the retired CLI on this client."""

    return record["status"] == "unknown" or any(
        entry["status"] == "legacy" and _setup_refreshes(client, entry, plugin) for entry in record["entries"]
    )


@dataclass(frozen=True)
class _Blocker:
    """An installed copy of a retired CLI's plugin that may still run the CLI once the current run is over.

    ``kind`` says what must happen to it: ``refresh`` (a ``host setup --clients`` run that includes the client),
    ``config`` (the host config does not manage the plugin on that client), ``scope`` (a copy setup never
    refreshes, in whatever scope or from whatever marketplace, so the user must), or ``unreadable`` (the client's
    plugins could not be read, so ``entry`` is ``None``).
    """

    client: str
    kind: str
    entry: Mapping[str, Any] | None = None


def _retired_plugin_blockers(
    plugin: str,
    plugins: Mapping[str, Mapping[str, Any]],
    *,
    target_clients: Sequence[str] | None,
) -> list[_Blocker]:
    """List the installed copies that may still run the retired CLI after a run that refreshes ``target_clients``.

    A copy is not a blocker when it is plugin-only, or when the run refreshes it: its client is a target, the host
    config manages the plugin there, and setup replaces that copy. A copy that setup never replaces is a blocker
    whatever the client's ``PATH`` and the host config say, because only the user can deal with it.
    ``target_clients=None`` means no run is planned, so every copy a ``--clients`` run could refresh is reported
    as one to refresh.
    """

    blockers = []
    for client, record in plugins.items():
        if record["status"] == "unknown":
            blockers.append(_Blocker(client, "unreadable"))
            continue
        for entry in record["entries"]:
            if entry["status"] != "legacy":
                continue
            if not _setup_refreshes(client, entry, plugin):
                kind = "scope"
            elif not record["managed"]:
                kind = "config"
            elif target_clients is not None and client in target_clients:
                continue
            else:
                kind = "refresh"
            blockers.append(_Blocker(client, kind, entry))
    return blockers


def _and_join(items: Sequence[str]) -> str:
    return items[0] if len(items) == 1 else f"{', '.join(items[:-1])} and {items[-1]}"


def _copies_label(plugin: str, entries: Sequence[Mapping[str, Any]]) -> str:
    """Describe installed copies by version, naming the scope, the project, or the id when it is not the plain one."""

    plain_ids = (plugin, f"{plugin}@{plugin}")
    if len(entries) == 1 and entries[0]["scope"] == "user" and entries[0]["id"] in plain_ids:
        return entries[0]["version"] or "unknown version"
    parts = []
    for entry in entries:
        part = f"{entry['scope'] or 'unscoped'} {entry['version'] or 'unknown version'}"
        if entry["id"] not in plain_ids:
            part += f" as {entry['id']}"
        if entry["project_path"]:
            part += f" in {entry['project_path']}"
        parts.append(part)
    return ", ".join(parts)


def leftover_plugin_labels(plugin: str, plugins: Mapping[str, Mapping[str, Any]]) -> list[str]:
    """Name each client whose installed copy of a leftover CLI's plugin still runs the CLI, or may."""

    labels = []
    for client, record in plugins.items():
        if record["status"] == "unknown":
            labels.append(f"{client} (unreadable)")
        elif record["status"] == "legacy":
            legacy = [entry for entry in record["entries"] if entry["status"] == "legacy"]
            labels.append(f"{client} ({_copies_label(plugin, legacy)})")
    return labels


def _blocker_clause(plugin: str, blockers: Sequence[_Blocker]) -> str:
    """Say which clients' installed copy of ``plugin`` may still run the retired CLI (lower case, no final period).

    A copy whose version cannot be parsed is reported as unrecognized, because gardenia cannot tell what it runs.
    """

    running: dict[str, list[Mapping[str, Any]]] = {}
    unrecognized: dict[str, list[Mapping[str, Any]]] = {}
    unreadable = []
    for blocker in blockers:
        if blocker.entry is None:
            unreadable.append(blocker.client)
        elif _unrecognized_version(blocker.entry):
            unrecognized.setdefault(blocker.client, []).append(blocker.entry)
        else:
            running.setdefault(blocker.client, []).append(blocker.entry)
    clauses = []
    if running:
        copies = ", ".join(f"{client} ({_copies_label(plugin, entries)})" for client, entries in running.items())
        clauses.append(f"the installed {plugin} plugin on {copies} still runs it")
    if unrecognized:
        copies = ", ".join(f"{client} ({_copies_label(plugin, entries)})" for client, entries in unrecognized.items())
        clauses.append(
            f"the installed {plugin} plugin on {copies} reports a version gardenia does not recognize, "
            "so it may still run the CLI"
        )
    if unreadable:
        clauses.append(f"the {plugin} plugin on {', '.join(unreadable)} could not be read, so it may still run it")
    return "; ".join(clauses)


def _blocker_steps(
    plugin: str,
    blockers: Sequence[_Blocker],
    plugins: Mapping[str, Mapping[str, Any]],
    *,
    config_path: Path,
) -> tuple[list[str], list[str]]:
    """Return the manual steps that come first, and the clients the ``host setup --upgrade --clients`` run after them names."""

    def clients_of(kind: str) -> list[str]:
        return list(dict.fromkeys(blocker.client for blocker in blockers if blocker.kind == kind))

    steps = []
    unreadable = clients_of("unreadable")
    if unreadable:
        steps.append(
            f"run 'gardenia host check --clients {','.join(unreadable)}' to see why the {plugin} plugin there "
            "could not be read"
        )
    unmanaged = clients_of("config")
    if unmanaged:
        # Setup never touches a plugin the host config does not manage.
        pronoun = "it" if len(unmanaged) == 1 else "them"
        steps.append(
            f"update or uninstall the {plugin} plugin on {_and_join(unmanaged)} yourself, or add {pronoun} to the "
            f"'clients' of its [[plugins]] entry in {config_path}"
        )
    steps.extend(
        ADAPTERS[blocker.client].unrefreshed_copy_step(blocker.entry)
        for blocker in blockers
        if blocker.kind == "scope" and blocker.entry
    )
    # Whatever setup can refresh, once the steps above are done, is named so that the same run does it.
    refresh = {*clients_of("refresh"), *clients_of("config"), *(c for c in unreadable if plugins[c]["managed"])}
    return steps, [client for client in plugins if client in refresh]


def _leftover_cli_finding(retired: RetiredCliSpec, entry: Mapping[str, Any], *, config_path: Path) -> Finding:
    """Report a retired CLI that is still installed, with what ``host setup`` does about it."""

    path = entry["path"]
    plugin = retired.plugin
    blockers = _retired_plugin_blockers(plugin, entry["plugins"], target_clients=None) if plugin else []
    message = f"Leftover host CLI '{retired.binary}'{_version_label(entry['version'])} found at {path}: {retired.reason}"
    if blockers:
        clause = _blocker_clause(plugin, blockers)
        message += f" {clause[0].upper()}{clause[1:]}."
    if entry["installers"]:
        commands = " && ".join(shlex.join(_uninstall_command(name, retired.name)) for name in entry["installers"])
        removal = f"runs: {commands}"
    else:
        removal = f"remove {path} with the tool that installed it (neither uv nor pipx lists it)"
    steps, refresh = _blocker_steps(plugin, blockers, entry["plugins"], config_path=config_path) if blockers else ([], [])
    command = f"gardenia host setup --upgrade --clients {','.join(refresh)}" if refresh else "gardenia host setup"
    if steps:
        remediation = (
            f"{'; '.join(steps)}; then run: {command}  # setup keeps the CLI while an installed {plugin} plugin "
            f"still runs it, then {removal}"
        )
    elif blockers:
        remediation = f"{command}  # refreshes the {plugin} plugin there, then {removal}"
    elif entry["installers"]:
        remediation = f"gardenia host setup  # {removal}"
    else:
        remediation = removal
    return Finding(scope="host", severity="warning", component=retired.name, message=message, remediation=remediation)


def _retired_cli_removal_actions(
    retired: RetiredCliSpec,
    leftover: Mapping[str, Any],
    *,
    target_clients: Sequence[str],
    config_path: Path,
) -> list[PlannedAction]:
    """Plan the removal of a leftover retired CLI, or say why it stays.

    The CLI goes only when no installed copy of its plugin may still run it: every copy is plugin-only, or is
    refreshed earlier in this run (the plugin loop refreshes the copy that setup replaces on each target client
    that the host config manages). Any other copy, including one in a scope setup never refreshes or one that
    could not be read, keeps calling the CLI, so the CLI stays until a later run has dealt with it.
    """

    label = f"{retired.name} CLI{_version_label(leftover['version'])}"
    plugin = retired.plugin
    blockers = _retired_plugin_blockers(plugin, leftover["plugins"], target_clients=target_clients) if plugin else []
    if blockers:
        steps, refresh = _blocker_steps(plugin, blockers, leftover["plugins"], config_path=config_path)
        command = f"gardenia host setup --upgrade --clients {','.join(refresh)}" if refresh else "gardenia host setup"
        parts = [f"Keeping {label} at {leftover['path']}: {_blocker_clause(plugin, blockers)}."]
        if steps:
            parts.append(f"To remove it, {'; '.join(steps)}; then run '{command}'.")
        else:
            parts.append(f"This run does not refresh it there; run '{command}'.")
        if leftover["installers"]:
            parts.append(f"Setup removes the CLI once no installed {plugin} plugin runs it.")
        else:
            parts.append(
                "Neither uv nor pipx lists it, so remove it with the tool that installed it once no installed "
                f"{plugin} plugin runs it."
            )
        return [PlannedAction(kind="skip", component=retired.name, description=" ".join(parts), status="skipped")]
    if not leftover["installers"]:
        return [
            PlannedAction(
                kind="skip",
                component=retired.name,
                description=(
                    f"Leaving {label} at {leftover['path']} in place: neither uv nor pipx lists it, so "
                    f"remove it with the tool that installed it. {retired.reason}"
                ),
                status="skipped",
            )
        ]
    return [
        PlannedAction(
            kind="command",
            component=retired.name,
            description=f"Uninstall leftover {label} via {installer_name}. {retired.reason}",
            command=_uninstall_command(installer_name, retired.name),
        )
        for installer_name in leftover["installers"]
    ]


def _recheck_retired_cli(
    retired: RetiredCliSpec,
    leftover: Mapping[str, Any],
    *,
    config: HostConfig,
    env: Mapping[str, str],
) -> str | None:
    """Re-list the clients once this run's refreshes have run, and return why the CLI stays, or None if none still runs it.

    A refresh can exit 0 and still leave a legacy copy listed, so the removal checks what the clients report now.
    """

    if not retired.plugin:
        return None
    plugins = _retired_plugin_clients(retired, config=config, home=_effective_home(env), env=env)
    blockers = _retired_plugin_blockers(retired.plugin, plugins, target_clients=None)
    if not blockers:
        return None
    label = f"{retired.name} CLI{_version_label(leftover['version'])}"
    return (
        f"Keeping {label} at {leftover['path']}: after this run's refreshes, "
        f"{_blocker_clause(retired.plugin, blockers)}. Setup removes the CLI once no installed {retired.plugin} "
        "plugin runs it."
    )


def _inspect_agroute_config(
    env: Mapping[str, str],
    findings: list[Finding],
) -> dict[str, Any]:
    config_path = effective_agroute_config_path(env)
    if not config_path.is_file():
        return {
            "path": str(config_path),
            "exists": False,
            "valid": None,
            "agents": {},
            "error": None,
        }

    try:
        parsed = tomllib.loads(config_path.read_text(encoding="utf-8"))
    except (OSError, tomllib.TOMLDecodeError) as exc:
        findings.append(
            Finding(
                scope="host",
                severity="error",
                component="agroute-config",
                message=f"Host agroute config {config_path} has invalid TOML: {exc}",
                remediation=f"Fix TOML syntax in {config_path}",
            )
        )
        return {
            "path": str(config_path),
            "exists": True,
            "valid": False,
            "agents": {},
            "error": str(exc),
        }

    agents_raw = parsed.get("agents", {})
    if agents_raw is not None and not isinstance(agents_raw, dict):
        msg = "Expected [agents] to be a TOML table."
        findings.append(
            Finding(
                scope="host",
                severity="error",
                component="agroute-config",
                message=f"Invalid [agents] table in {config_path}: {msg}",
                remediation=f"Fix [agents] table in {config_path}",
            )
        )
        return {
            "path": str(config_path),
            "exists": True,
            "valid": False,
            "agents": {},
            "error": msg,
        }

    reserve_keys = (
        "plan",
        "enabled",
        "host_reserve_pct",
        "host_reserve_credit_usd",
        "min_remaining_credit_usd",
        "max_session_used_pct",
        "max_weekly_used_pct",
        "max_tier_used_pct",
    )
    pct_keys = ("host_reserve_pct", "max_session_used_pct", "max_weekly_used_pct", "max_tier_used_pct")
    credit_keys = ("host_reserve_credit_usd", "min_remaining_credit_usd")

    summary: dict[str, dict[str, Any]] = {}
    valid = True
    for agent_name, agent_cfg in (agents_raw or {}).items():
        if not isinstance(agent_cfg, dict):
            valid = False
            findings.append(
                Finding(
                    scope="host",
                    severity="error",
                    component="agroute-config",
                    message=f"Expected [agents.{agent_name}] in {config_path} to be a TOML table.",
                    remediation=f"Fix [agents.{agent_name}] in {config_path}",
                )
            )
            continue
        agent_summary: dict[str, Any] = {}
        for key in reserve_keys:
            if key in agent_cfg:
                agent_summary[key] = agent_cfg[key]
        for key in pct_keys:
            if key in agent_cfg:
                val = agent_cfg[key]
                if not is_finite_number(val) or not (0.0 <= float(val) <= 100.0):
                    valid = False
                    findings.append(
                        Finding(
                            scope="host",
                            severity="error",
                            component="agroute-config",
                            message=f"Invalid {key}={val!r} under [agents.{agent_name}] in {config_path} (expected 0..100).",
                            remediation=f"Set agents.{agent_name}.{key} between 0 and 100 in {config_path}",
                        )
                    )
        for key in credit_keys:
            if key in agent_cfg:
                val = agent_cfg[key]
                if not is_finite_number(val) or float(val) < 0.0:
                    valid = False
                    findings.append(
                        Finding(
                            scope="host",
                            severity="error",
                            component="agroute-config",
                            message=f"Invalid {key}={val!r} under [agents.{agent_name}] in {config_path} (expected >= 0).",
                            remediation=f"Set agents.{agent_name}.{key} to a non-negative number in {config_path}",
                        )
                    )
        summary[str(agent_name)] = agent_summary

    return {
        "path": str(config_path),
        "exists": True,
        "valid": valid,
        "agents": summary,
        "error": None if valid else "invalid-agent-settings",
    }


def check_host(
    *,
    clients: list[str] | None = None,
    with_agcoord: bool = False,
    strict: bool = False,
    env: Mapping[str, str] | None = None,
    platform: str | None = None,
) -> dict[str, Any]:
    """Perform read-only inspection of host CLIs, broker, plugins, and reserve config."""

    effective_env = _effective_env(env)
    effective_platform = sys.platform if platform is None else platform
    is_linux = effective_platform.startswith("linux")
    home = _effective_home(effective_env)
    config = load_host_config(effective_env)
    findings: list[Finding] = []

    clis: dict[str, dict[str, Any]] = {}
    for spec in config.tools:
        clis[spec.name] = _inspect_cli(
            spec,
            is_linux=is_linux,
            with_agcoord=with_agcoord,
            env=effective_env,
            findings=findings,
        )

    leftover_clis = _inspect_leftover_clis(config, env=effective_env)

    cli_versions = {pkg: info.get("version") for pkg, info in clis.items()}
    broker = _inspect_agcoord_broker(
        clis["agcoord"],
        is_linux=is_linux,
        with_agcoord=with_agcoord,
        env=effective_env,
        findings=findings,
    )

    detected_clients = [name for name in SUPPORTED_CLIENTS if _which(name, effective_env) is not None]
    target_clients = list(clients) if clients is not None else list(detected_clients)

    # A plugin whose hooks run a CLI that is platform-unsupported here is not expected, so it is neither required nor
    # compared with the CLI or with a release.
    unsupported = {
        spec.name
        for spec in config.plugins
        if _plugin_unsupported_here(spec, config, is_linux=is_linux, with_agcoord=with_agcoord)
    }
    released = [
        spec
        for spec in config.plugins
        if spec.channel == RELEASE_CHANNEL
        and spec.name not in unsupported
        and any(client in spec.clients and client in detected_clients for client in target_clients)
    ]
    tags = read_plugin_tags(released, effective_env)
    releases = {
        spec.name: wanted_release(spec, tags[spec.name], cli=clis[spec.cli] if spec.cli is not None else None)
        for spec in released
    }
    for spec in released:
        wanted = releases[spec.name]
        if wanted.release is None:
            findings.append(
                Finding(
                    scope="host",
                    severity="warning",
                    component=f"plugin:{spec.name}",
                    message=f"The release of plugin '{spec.name}' ({spec.source}) is unknown, because {wanted.problem}.",
                    remediation=wanted.remedy,
                )
            )
    marketplaces_root = effective_marketplaces_root(effective_env)
    channels: dict[str, ClientChannels] = {}

    clients_report: dict[str, dict[str, Any]] = {}
    # The leftover-CLI assessment below reads these same lists again, so each client answers once.
    listings: PluginListings = {}
    if not target_clients:
        findings.append(
            Finding(
                scope="host",
                severity="warning",
                component="clients",
                message="No supported coding-agent clients (codex, claude, agy) were detected on PATH.",
                remediation="Install codex, claude, or agy, then run: gardenia host setup",
            )
        )

    for client in target_clients:
        path = _which(client, effective_env)
        if path is None:
            findings.append(
                Finding(
                    scope="host",
                    severity="error",
                    component=client,
                    message=f"Requested agent client '{client}' was not found on PATH.",
                    remediation=f"Install '{client}' or omit it from --clients.",
                )
            )
            clients_report[client] = {
                "installed": False,
                "path": None,
                "version": None,
                "plugins": {},
                "error": "not-on-path",
                "error_command": None,
            }
            continue

        specs = config.plugins_for(client)
        expected = tuple(spec for spec in specs if spec.name not in unsupported)
        channel = channels[client] = ClientChannels(client, expected, root=marketplaces_root, env=effective_env)
        plugins, err = channel.inspect(path, specs=specs, home=home, findings=findings, listings=listings)
        for pkg in unsupported & plugins.keys():
            plugins[pkg] = {**plugins[pkg], "status": "skipped", "reason": "platform-unsupported"}
        for info in plugins.values():
            info["registered_channel"] = None

        if err is None:
            moves: list[Finding] = []
            channel.assess(listings[(client, path)][0], plugins, releases, moves)
            _evaluate_client_plugins(client, plugins, cli_versions, findings, expected, channel)
            findings += moves
        else:
            channel.find_broken(err, findings)

        clients_report[client] = {
            "installed": True,
            "path": path,
            "version": ADAPTERS[client].version(path, effective_env),
            "plugins": plugins,
            "error": err,
            "error_command": ADAPTERS[client].failed_listing_command(path, listings),
        }

    for retired in RETIRED_TOOLS:
        entry = leftover_clis.get(retired.name)
        if entry is None:
            continue
        entry["plugins"] = _retired_plugin_clients(
            retired, config=config, home=home, env=effective_env, listings=listings
        )
        findings.append(_leftover_cli_finding(retired, entry, config_path=config.path))

    agroute_config = _inspect_agroute_config(effective_env, findings)
    ok = compute_ok(findings, strict=strict)

    host_data = {
        "platform": effective_platform,
        "home": str(home),
        "detected_clients": detected_clients,
        "clis": clis,
        "leftover_clis": leftover_clis,
        "broker": broker,
        "plugins": {spec.name: _plugin_report(spec, releases.get(spec.name), unsupported) for spec in config.plugins},
        "clients": clients_report,
        "agroute_config": agroute_config,
        "config": config.to_dict(),
    }

    return {
        "format": CHECK_FORMAT,
        "version": __version__,
        "scope": "host",
        "ok": ok,
        "strict": strict,
        "host": host_data,
        "findings": [f.to_dict() for f in findings],
        "_findings": findings,
        # What setup_host plans the release channel from, so that it reads each repository's tags once.
        "_channels": channels,
        "_tags": tags,
        "_releases": releases,
    }


def _plugin_report(spec: PluginSpec, wanted: WantedRelease | None, unsupported: set[str]) -> dict[str, Any]:
    """Report a plugin's channel and, on the release channel, the tag this host should run or why there is none."""

    tag, status, reason = None, "ok", None
    if wanted is not None and wanted.release is not None:
        tag = wanted.release.tag
    elif wanted is not None:
        status, reason = "unknown", wanted.problem
    elif spec.channel == RELEASE_CHANNEL:
        status, reason = "skipped", "platform-unsupported" if spec.name in unsupported else "no-inspected-client"
    return {"source": spec.source, "channel": spec.channel, "wanted_tag": tag, "status": status, "reason": reason}


def _select_installer(installer: str, env: Mapping[str, str]) -> str:
    if installer == "auto":
        if _which("uv", env):
            return "uv"
        if _which("pipx", env):
            return "pipx"
        raise GardeniaError(
            "Neither 'uv' nor 'pipx' was found on PATH. Install uv (recommended) or pipx first.",
            exit_code=2,
        )
    if installer in ("uv", "pipx"):
        if not _which(installer, env):
            raise GardeniaError(
                f"Requested installer '{installer}' was not found on PATH.",
                exit_code=2,
            )
        return installer
    raise GardeniaError(f"Unsupported installer '{installer}'. Use auto, uv, or pipx.", exit_code=2)


def _uv_upgrade_command(spec: CliSpec) -> list[str]:
    command = ["uv", "tool", "install", "--upgrade"]
    if classify_source(spec.target) == "local":
        # A local checkout can change without a version bump, so force a rebuild.
        command.append("--reinstall")
    return [*command, spec.target]


def _distribution_name(spec: CliSpec) -> str:
    """Return the name ``pipx upgrade`` knows an installed tool by."""

    match = PACKAGE_TARGET_RE.match(spec.target)
    return match["dist"] if match else spec.name


def _render_agroute_reserve_config(
    *,
    reserve_pct: float | None,
    host_reserve_credit: float | None,
    min_remaining_credit: float | None,
) -> str:
    lines = [
        "# Host-wide agroute reserve defaults generated by gardenia host setup.",
        "",
    ]
    for agent in SUPPORTED_CLIENTS:
        lines.append(f"[agents.{agent}]")
        if reserve_pct is not None:
            lines.append(f"host_reserve_pct = {float(reserve_pct):g}")
        if host_reserve_credit is not None:
            lines.append(f"host_reserve_credit_usd = {float(host_reserve_credit):g}")
        if min_remaining_credit is not None:
            lines.append(f"min_remaining_credit_usd = {float(min_remaining_credit):g}")
        lines.append("")
    return "\n".join(lines)


def _plan_after_cli_change(
    plan: Callable[[WantedRelease], Steps],
    plugin: PluginSpec,
    read: TagRead,
    inspect_cli: Callable[[], dict[str, Any]],
) -> Steps:
    """Plan a plugin on the release channel for the version of its CLI that is on the host now."""

    return plan(wanted_release(plugin, read, cli=inspect_cli()))


def _run_steps(steps: Steps, run: Callable[[PlannedAction], bool]) -> bool:
    """Run a group of steps in order up to the first that fails, and return whether none did.

    When the group stops before its install, gardenia's marketplace file goes back to what it was, so that it never names
    a release that was not installed. Once the installed copy is gone, the file stays and the failed step lists the
    commands that finish the group, because then only they, or another run, bring the plugin back. That counts too when
    the step that takes the copy away did so and then reported a failure.
    """

    marketplace, previous = steps.marketplace or (None, "")
    rewritten = removed = False
    failed: PlannedAction | None = None
    try:
        for number, action in enumerate(steps.actions):
            if action.kind == "skip":
                continue
            rewrites = marketplace is not None and action.path == str(marketplace)
            if marketplace is not None and rewrites:
                if read_json(marketplace) is not None:
                    previous = marketplace.read_text(encoding="utf-8")
                rewritten = True
            if not run(action):
                failed = action
                rewritten = rewritten and not rewrites
                if action is steps.removal and steps.is_removed():
                    number, removed, rewritten = number + 1, True, False
                if removed:
                    commands = [shlex.join(later.command) for later in steps.actions[number:] if later.command]
                    action.recovery = commands or None
                return False
            if action is steps.removal:
                removed = True
            if action is steps.removal or action is steps.install:
                rewritten = False
        return True
    finally:
        if marketplace is not None and rewritten:
            try:
                write_text_atomically(marketplace, previous)
            except OSError as exc:
                if failed is not None:
                    failed.stderr = f"{failed.stderr or ''}\nCould not restore {marketplace}: {exc}".strip()


def _run_action(
    action: PlannedAction,
    *,
    steps: Steps,
    env: Mapping[str, str],
    staging_dirs: ExitStack,
    recheck: Callable[[PlannedAction], str | None],
    reserve_text: str | None,
) -> bool:
    """Run one planned command or file write, record its outcome, and return whether it succeeded.

    recheck says why a command must not run after all, or None. reserve_text is for the write that carries no text.
    """

    for clone, install, pkg in steps.staged:
        if action is clone:
            try:
                checkout = tempfile.TemporaryDirectory(prefix=f"gardenia-agy-{pkg}-", dir=env.get("TMPDIR") or None)
            except OSError as exc:
                action.status, action.stderr = "failed", str(exc)
                return False
            stage = str(Path(staging_dirs.enter_context(checkout)) / "repo")
            assert clone.command is not None and install.command is not None
            clone.command[-1] = stage
            install.command[-1] = stage
    if action.kind == "command" and action.command is not None:
        kept = recheck(action)
        if kept is not None:
            action.kind, action.status, action.description, action.command = "skip", "skipped", kept, None
            return True
        res = run_cmd(
            action.command,
            cwd=steps.cwd,
            timeout=SETUP_COMMAND_TIMEOUT_SECONDS,
            env=env if steps.env is None else steps.env,
            errors="replace",
        )
        action.returncode = res.returncode
        action.stdout = res.stdout.strip()
        action.stderr = res.stderr.strip()
        action.status = "executed" if res.ok else "failed"
        return res.ok
    if action.kind == "write_file" and action.path is not None:
        target = Path(action.path)
        if action.text is not None:
            try:
                write_text_atomically(target, action.text)
            except OSError as exc:
                action.status, action.stderr = "failed", str(exc)
                return False
        elif reserve_text is not None:
            target.parent.mkdir(parents=True, exist_ok=True)
            target.write_text(reserve_text, encoding="utf-8")
        action.status = "executed"
    return True


def setup_host(
    *,
    clients: list[str] | None = None,
    installer: str = "auto",
    broker: str = "auto",
    force_broker: bool = False,
    upgrade: bool = False,
    reserve_pct: float | None = None,
    host_reserve_credit: float | None = None,
    min_remaining_credit: float | None = None,
    overwrite_config: bool = False,
    with_agcoord: bool = False,
    validate_existing_config: bool = False,
    dry_run: bool = False,
    env: Mapping[str, str] | None = None,
    platform: str | None = None,
) -> dict[str, Any]:
    """Plan and (unless dry_run) execute per-host CLI, broker, plugin, and reserve setup."""

    if broker not in ("auto", "user", "enforced", "skip"):
        raise GardeniaError(f"Invalid --broker mode '{broker}'. Use auto, user, enforced, or skip.", exit_code=2)
    if reserve_pct is not None and (not is_finite_number(reserve_pct) or not (0.0 <= float(reserve_pct) <= 100.0)):
        raise GardeniaError("--reserve-pct must be a finite number between 0 and 100.", exit_code=2)
    if host_reserve_credit is not None and (not is_finite_number(host_reserve_credit) or float(host_reserve_credit) < 0.0):
        raise GardeniaError("--host-reserve-credit must be a non-negative finite number.", exit_code=2)
    if min_remaining_credit is not None and (not is_finite_number(min_remaining_credit) or float(min_remaining_credit) < 0.0):
        raise GardeniaError("--min-remaining-credit must be a non-negative finite number.", exit_code=2)

    effective_env = _effective_env(env)
    effective_platform = sys.platform if platform is None else platform
    is_linux = effective_platform.startswith("linux")
    config = load_host_config(effective_env)

    report = check_host(
        clients=clients,
        with_agcoord=with_agcoord,
        env=effective_env,
        platform=effective_platform,
    )
    state = report["host"]

    # Validate explicit --clients exist on PATH before mutating anything.
    target_clients = list(clients) if clients is not None else list(state["detected_clients"])
    for client in target_clients:
        if not state["clients"].get(client, {}).get("installed"):
            raise GardeniaError(
                f"Requested client '{client}' is not installed on PATH.",
                exit_code=2,
            )

        if validate_existing_config and state["clients"][client]["error"]:
            inspected: ClientChannels = report["_channels"][client]
            fixes = " and ".join(sorted({f"'{inspected.broken_fix(name)}'" for name in inspected.broken}))
            repair = f" To read them again, run {fixes}." if fixes else ""
            raise GardeniaError(f"Cannot inspect {client} plugins: {state['clients'][client]['error']}{repair}")

    # Validate broker preconditions upfront before any mutation.
    broker_state = state["broker"]
    broker_enforced = bool(broker_state.get("enforced"))
    broker_reachable = bool(broker_state.get("reachable"))
    include_agcoord = is_linux or with_agcoord
    if include_agcoord and broker != "skip" and broker_state.get("reason") == "timeout" and not force_broker:
        raise GardeniaError(
            "Refusing to mutate the AGCoord broker because the 'agc --json list --limit 1' probe timed out, "
            "so its enforcement mode ('cgroup-v2' vs 'admission-only') could not be determined safely. "
            "Retry when host load subsides, pass '--broker skip', or pass '--force-broker' to override.",
            exit_code=2,
        )
    if (
        include_agcoord
        and broker == "user"
        and broker_state.get("reason") == "version-mismatch"
        and broker_state.get("mode") is None
        and not force_broker
    ):
        raise GardeniaError(
            f"Refusing '--broker user': the agc client cannot reach AGCoord broker {broker_state.get('version')} "
            "(different minor release lines), so its enforcement mode ('cgroup-v2' vs 'admission-only') could not "
            "be determined safely. Run 'gardenia host setup' to return the client to the broker's line first, "
            "or pass '--force-broker' to override.",
            exit_code=2,
        )
    if include_agcoord and broker == "user" and broker_enforced and not force_broker:
        raise GardeniaError(
            "Refusing '--broker user': an active cgroup-v2 enforced AGCoord broker is already running "
            "on this host. Use '--broker auto' (to preserve it), '--broker enforced' (to upgrade it), "
            "or pass '--force-broker' to override.",
            exit_code=2,
        )

    # Validate host reserve config overwrite preconditions upfront.
    write_reserve_config = any(
        val is not None for val in (reserve_pct, host_reserve_credit, min_remaining_credit)
    )
    reserve_config_path = effective_agroute_config_path(effective_env)
    reserves = state["agroute_config"]
    if validate_existing_config and reserves["valid"] is False and not (write_reserve_config and overwrite_config):
        raise GardeniaError(f"Invalid host agroute config at {reserve_config_path}: {reserves['error']}")
    if write_reserve_config and reserve_config_path.exists() and not overwrite_config:
        raise GardeniaError(
            f"Refusing to overwrite existing host agroute config at {reserve_config_path}. "
            "Pass --overwrite-config to replace it.",
            exit_code=2,
        )

    actions: list[PlannedAction] = []

    # 1. Python CLI tools.
    target_specs = [
        spec for spec in config.tools if _tool_applies(spec, is_linux=is_linux, with_agcoord=with_agcoord)
    ]

    # The agc client refuses a broker on another minor release line, so unless this run also
    # installs or upgrades the broker, the client stays on the broker's line. When the broker
    # version cannot be read, the client's own line stands in: a reachable broker is proven to
    # be on it, and an unidentified one is at least not moved away from.
    agc_state = state["clis"]["agcoord"]
    broker_version = broker_state.get("version")
    broker_line = _minor_line(broker_version)
    client_line = _minor_line(agc_state.get("version"))
    version_mismatch = broker_line is not None and client_line is not None and client_line != broker_line
    agcoord_targeted = any(spec.name == "agcoord" for spec in target_specs)
    agcoord_changes = agcoord_targeted and (not agc_state["installed"] or agc_state["status"] != "ok" or upgrade)
    refresh_user_broker = (
        include_agcoord
        and broker == "auto"
        and not broker_enforced
        and not version_mismatch
        and (not broker_reachable or upgrade or agcoord_changes)
    )
    broker_changes = include_agcoord and (broker in ("user", "enforced") or refresh_user_broker)
    broker_kept = agcoord_targeted and not broker_changes
    hold_line = (broker_line or client_line) if broker_kept else None
    broker_label = broker_version or "of undetermined version"
    line_owner = "the running AGCoord broker's" if broker_line is not None else "its current"
    client_label = agc_state.get("version") or ("of undetermined version" if agc_state["installed"] else "not installed")
    pair_hint = (
        f"Run '{BROKER_PAIR_UPGRADE_COMMAND}' to upgrade the client and a managed cgroup-v2 broker together "
        "(or pass '--broker user' for a user-mode broker)."
    )
    held_requirement: str | None = None
    held_skip = False
    if broker_kept and hold_line is None and agc_state["installed"] and agcoord_changes:
        raise GardeniaError(
            "Refusing to change the agcoord client: its version and the AGCoord broker's could not be "
            "determined, so the client cannot be kept on the broker's minor release line while this run leaves "
            f"the broker in place. {pair_hint}",
            exit_code=2,
        )
    if hold_line is not None and (agcoord_changes or version_mismatch):
        agc_spec = next(spec for spec in target_specs if spec.name == "agcoord")
        min_line = _minor_line(agc_spec.min_version)
        if min_line is not None and min_line > hold_line:
            raise GardeniaError(
                f"Refusing to change the agcoord client: it must be >= {agc_spec.min_version}, but the running "
                f"AGCoord broker is {broker_label} (client: {client_label}) and this run does not upgrade the "
                f"broker; a client on a newer minor line cannot reach it. {pair_hint}",
                exit_code=2,
            )
        if agc_spec.target != _distribution_name(agc_spec) or classify_source(agc_spec.target) != "package":
            if agc_state["installed"] and agc_state["status"] == "ok" and not version_mismatch:
                held_skip = True
            else:
                raise GardeniaError(
                    f"Refusing to change the agcoord client: its install target '{agc_spec.target}' cannot be held "
                    f"to the {hold_line[0]}.{hold_line[1]} line of the running AGCoord broker {broker_label} "
                    f"(client: {client_label}), and this run does not upgrade the broker. {pair_hint}",
                    exit_code=2,
                )
        else:
            held_requirement = f"{agc_spec.target}{_minor_line_requirement(hold_line, agc_spec.min_version)}"
    # The highest version that this run can give a CLI that it holds back.
    cli_ceilings: dict[str, Version] = {}
    if held_requirement is not None and hold_line is not None:
        cli_ceilings["agcoord"] = (*hold_line, math.inf, 1, "")

    needs_installer = held_requirement is not None or any(
        (not state["clis"][spec.name]["installed"])
        or state["clis"][spec.name]["status"] != "ok"
        or upgrade
        for spec in target_specs
    )
    chosen_installer: str | None = None
    if needs_installer:
        chosen_installer = _select_installer(installer, effective_env)
    elif installer in ("uv", "pipx"):
        chosen_installer = installer
    else:
        chosen_installer = "uv" if _which("uv", effective_env) else ("pipx" if _which("pipx", effective_env) else None)

    changed_clis: set[str] = set()
    for spec in target_specs:
        cli_info = state["clis"][spec.name]
        installed = bool(cli_info["installed"])
        status = cli_info["status"]
        if spec.name == "agcoord" and (held_requirement is not None or held_skip):
            assert hold_line is not None
            line_label = f"{hold_line[0]}.{hold_line[1]}"
            versions = f"broker {broker_label}, client {client_label}"
            move_both = f"run '{BROKER_PAIR_UPGRADE_COMMAND}' to move both to a newer line"
            if held_requirement is None:
                actions.append(
                    PlannedAction(
                        kind="skip",
                        component=spec.name,
                        description=(
                            f"Leaving {spec.name} CLI untouched: its install target cannot be held to the "
                            f"{line_owner.removeprefix('the ')} {line_label} line ({versions}); {move_both}."
                        ),
                        status="skipped",
                    )
                )
                continue
            if chosen_installer == "uv":
                cmd = ["uv", "tool", "install", *(["--upgrade"] if installed else []), held_requirement]
            else:
                cmd = ["pipx", "install", *(["--force"] if installed else []), held_requirement]
            actions.append(
                PlannedAction(
                    kind="command",
                    component=spec.name,
                    description=(
                        f"Move {spec.name} CLI via {chosen_installer} onto {line_owner} {line_label} line "
                        f"({versions}); {move_both}."
                        if version_mismatch
                        else f"{'Upgrade' if installed else 'Install'} {spec.name} CLI via {chosen_installer} within "
                        f"{line_owner} {line_label} line ({versions}); {move_both}."
                    ),
                    command=cmd,
                )
            )
            changed_clis.add(spec.name)
        elif not installed:
            cmd = (
                ["uv", "tool", "install", spec.target]
                if chosen_installer == "uv"
                else ["pipx", "install", spec.target]
            )
            actions.append(
                PlannedAction(
                    kind="command",
                    component=spec.name,
                    description=f"Install {spec.name} CLI via {chosen_installer}.",
                    command=cmd,
                )
            )
            changed_clis.add(spec.name)
        elif upgrade or status != "ok":
            cmd = (
                _uv_upgrade_command(spec)
                if chosen_installer == "uv"
                else ["pipx", "upgrade", _distribution_name(spec)]
            )
            actions.append(
                PlannedAction(
                    kind="command",
                    component=spec.name,
                    description=f"Upgrade {spec.name} CLI via {chosen_installer}.",
                    command=cmd,
                )
            )
            changed_clis.add(spec.name)
        else:
            actions.append(
                PlannedAction(
                    kind="skip",
                    component=spec.name,
                    description=f"{spec.name} {cli_info['version']} already satisfies >= {spec.min_version}.",
                    status="skipped",
                )
            )

    # 2. AGCoord host broker (Linux or --with-agcoord).
    if not include_agcoord or broker == "skip":
        reason = "platform-unsupported" if not include_agcoord else "--broker skip"
        actions.append(
            PlannedAction(
                kind="skip",
                component="agcoord-broker",
                description=f"Skipping AGCoord broker step ({reason}).",
                status="skipped",
            )
        )
    elif broker == "auto":
        if broker_enforced:
            note = (
                "Preserving active cgroup-v2 enforced AGCoord broker untouched "
                "(pass --broker enforced to upgrade a managed enforced broker)."
            )
            actions.append(
                PlannedAction(
                    kind="skip",
                    component="agcoord-broker",
                    description=note,
                    status="skipped",
                )
            )
        elif version_mismatch:
            actions.append(
                PlannedAction(
                    kind="skip",
                    component="agcoord-broker",
                    description=(
                        f"Preserving AGCoord broker {broker_version} untouched; the agcoord client "
                        f"({agc_state.get('version')}) returns to the broker's minor line instead "
                        f"(run '{BROKER_PAIR_UPGRADE_COMMAND}' to upgrade both)."
                    ),
                    status="skipped",
                )
            )
        elif refresh_user_broker:
            actions.append(
                PlannedAction(
                    kind="command",
                    component="agcoord-broker",
                    description="Install or refresh unprivileged user-mode AGCoord broker.",
                    command=["agc", "host", "install", "--user"],
                )
            )
        else:
            actions.append(
                PlannedAction(
                    kind="skip",
                    component="agcoord-broker",
                    description="User-mode AGCoord broker is already reachable.",
                    status="skipped",
                )
            )
    elif broker == "user":
        actions.append(
            PlannedAction(
                kind="command",
                component="agcoord-broker",
                description="Install unprivileged user-mode AGCoord broker.",
                command=["agc", "host", "install", "--user"],
            )
        )
    elif broker == "enforced":
        subcmd = "upgrade" if (upgrade and broker_enforced) else "install"
        actions.append(
            PlannedAction(
                kind="command",
                component="agcoord-broker",
                description=f"Run privileged cgroup-v2 AGCoord broker {subcmd}.",
                command=["agc", "host", subcmd, "--download"],
            )
        )

    groups = [Steps(actions)]

    # 3. Native client plugins across target clients.
    cli_versions = {pkg: info.get("version") for pkg, info in state["clis"].items()}
    # A leftover CLI is removed below, so the plugin whose installed copy may still call it is refreshed first.
    leftover_clis = state["leftover_clis"]
    retiring_plugins = {
        retired.plugin: leftover_clis[retired.name]["plugins"]
        for retired in RETIRED_TOOLS
        if retired.plugin and retired.name in leftover_clis
    }
    releases: dict[str, WantedRelease] = report["_releases"]
    # The plugins on the release channel that this run leaves as they are, by client.
    unmoved: dict[str, set[str]] = {client: set() for client in target_clients}
    for client in target_clients:
        client_state = state["clients"].get(client, {})
        client_plugins = client_state.get("plugins", {})
        channel: ClientChannels = report["_channels"][client]
        groups.append(channel.plan_repairs())
        for plugin in config.plugins_for(client):
            pkg = plugin.name
            if _plugin_unsupported_here(plugin, config, is_linux=is_linux, with_agcoord=with_agcoord):
                description = (
                    f"Skipping {client} plugin '{pkg}' (platform-unsupported): its hooks run the "
                    f"{plugin.cli} CLI, which is skipped on this host."
                )
                groups.append(
                    Steps([PlannedAction(kind="skip", component=f"{client}:{pkg}", description=description, status="skipped")])
                )
                continue
            if client_state.get("error") is not None:
                # The plugin list could not be read, so this plugin's state is unknown and no plugin command is planned.
                # The check reports why, and the command named here is the one that shows it.
                command = client_state["error_command"]
                description = (
                    f"Skipping {client} plugin '{pkg}': its state is unknown because the {client} plugin list "
                    f"could not be read. Run '{command}' to see why."
                )
                groups.append(
                    Steps([PlannedAction(kind="skip", component=f"{client}:{pkg}", description=description, status="skipped")])
                )
                continue
            pinfo = client_plugins.get(pkg, {})
            plugin_ver = pinfo.get("version")
            cli_ver = cli_versions.get(plugin.cli) if plugin.cli is not None else None
            drifted = bool(cli_ver and plugin_ver and cli_ver != plugin_ver)
            # cli_ver predates step 1, so a CLI changed there always needs its linked plugins refreshed.
            # An installed copy that may still call a CLI removed below is refreshed first; a plugin-only one is not.
            record = retiring_plugins.get(pkg, {}).get(client)
            still_calls_cli = record is not None and _setup_refresh_needed(client, record, pkg)
            needs_refresh = upgrade or drifted or plugin.cli in changed_clis or still_calls_cli
            plan = partial(channel.plan, plugin, pinfo, needs_refresh=needs_refresh)
            wanted = releases.get(pkg)
            read: TagRead = report["_tags"].get(pkg, TagRead())
            if not read.tags or plugin.cli not in changed_clis:
                steps = plan(wanted)
            else:
                # The release depends on the CLI version that step 1 installs, so it is chosen again once that is known.
                # Until then the plan names the newest release that the CLI can reach.
                cli_spec = config.tool(plugin.cli)
                assert cli_spec is not None
                steps = plan(wanted_release(plugin, read, ceiling=cli_ceilings.get(cli_spec.name)))
                steps.actions[0].description += (
                    f" This run changes the {cli_spec.name} CLI first, and then chooses the newest release that is not "
                    "above it."
                )
                steps.replan = partial(
                    _plan_after_cli_change,
                    plan,
                    plugin,
                    read,
                    partial(
                        _inspect_cli, cli_spec, is_linux=is_linux, with_agcoord=with_agcoord, env=effective_env, findings=[]
                    ),
                )
            if wanted is not None and all(action.kind == "skip" for action in steps.actions):
                unmoved[client].add(pkg)
            groups.append(steps)

    # 4. Optional host agroute reserve configuration.
    rendered_reserve_toml: str | None = None
    if write_reserve_config:
        rendered_reserve_toml = _render_agroute_reserve_config(
            reserve_pct=reserve_pct,
            host_reserve_credit=host_reserve_credit,
            min_remaining_credit=min_remaining_credit,
        )
        groups.append(
            Steps(
                [
                    PlannedAction(
                        kind="write_file",
                        component="agroute-config",
                        description=f"Write host agroute reserve configuration to {reserve_config_path}.",
                        path=str(reserve_config_path),
                    )
                ]
            )
        )

    # 5. Remove retired CLIs last, once every installed plugin that called them has been refreshed or is plugin-only.
    # Each removal is checked again just before it runs, after the refreshes above have run.
    removal_recheck: dict[int, Any] = {}
    for retired in RETIRED_TOOLS:
        leftover = leftover_clis.get(retired.name)
        if leftover is not None:
            refreshed = [client for client in target_clients if retired.plugin not in unmoved[client]]
            removals = _retired_cli_removal_actions(retired, leftover, target_clients=refreshed, config_path=config.path)
            for removal in removals:
                if removal.kind == "command":
                    removal_recheck[id(removal)] = partial(
                        _recheck_retired_cli, retired, leftover, config=config, env=effective_env
                    )
            groups.append(Steps(removals))

    # Execute unless --dry-run.
    ok = True
    if not dry_run:
        with ExitStack() as staging_dirs:
            for index, steps in enumerate(groups):
                if steps.replan is not None:
                    steps = groups[index] = steps.replan()
                run = partial(
                    _run_action,
                    steps=steps,
                    env=effective_env,
                    staging_dirs=staging_dirs,
                    recheck=lambda action: removal_recheck.get(id(action), lambda: None)(),
                    reserve_text=rendered_reserve_toml,
                )
                ok = _run_steps(steps, run)
                if not ok:
                    break

    return {
        "scope": "host",
        "ok": ok,
        "dry_run": dry_run,
        "installer": chosen_installer,
        "broker_mode": broker,
        "clients": target_clients,
        "actions": [action.to_dict() for steps in groups for action in steps.actions],
        "agroute_config_preview": rendered_reserve_toml if (dry_run and rendered_reserve_toml) else None,
    }


@dataclass(frozen=True)
class SnippetResolution:
    """Outcome of locating one plugin's ``AGENTS.snippet.md`` and parameter schema on this host."""

    name: str
    body: str | None = None
    path: str | None = None
    origin: str | None = None
    installed: bool = False
    error: str | None = None
    # Empty: the plugin declares no params. ``None``: unknown here (unavailable or unusable).
    params_schema: ParamSchema | None = None


class HostInventory:
    """Lazily inspected, cached host state shared across repository verifications."""

    def __init__(self, env: Mapping[str, str] | None = None, *, platform: str | None = None) -> None:
        self.env = _effective_env(env)
        self.platform = sys.platform if platform is None else platform
        self.config = load_host_config(self.env)
        self._clients: dict[str, tuple[dict[str, dict[str, Any]], str | None, list[Finding]]] = {}
        # What the release channel has a part in, for each client whose plugins were read.
        self.channels: dict[str, ClientChannels] = {}
        self._clis: dict[tuple[str, bool], tuple[dict[str, Any], list[Finding]]] = {}

    def client_plugins(self, client: str) -> tuple[dict[str, dict[str, Any]], str | None, list[Finding]]:
        """Return (plugins, error, findings) for one client, reading its plugin state through its adapter."""

        if client not in self._clients:
            findings: list[Finding] = []
            specs = self.config.plugins_for(client)
            adapter = ADAPTERS[client]
            path = _which(client, self.env)
            if path is None and adapter.needs_binary:
                plugins, error = {}, "not-on-path"
            else:
                # As in the host check, the settings of the project that gardenia runs in do not change what is read.
                channel = self.channels[client] = ClientChannels(
                    client, specs, root=effective_marketplaces_root(self.env), env=self.env
                )
                plugins, error = channel.inspect(
                    path, specs=specs, home=_effective_home(self.env), findings=findings, listings={}
                )
            self._clients[client] = (plugins, error, findings)
        return self._clients[client]

    def cli(self, spec: CliSpec, *, with_agcoord: bool = False) -> tuple[dict[str, Any], list[Finding]]:
        key = (spec.name, with_agcoord)
        if key not in self._clis:
            findings: list[Finding] = []
            info = _inspect_cli(
                spec,
                is_linux=self.platform.startswith("linux"),
                with_agcoord=with_agcoord,
                env=self.env,
                findings=findings,
            )
            self._clis[key] = (info, findings)
        return self._clis[key]

    def resolve_snippet(self, name: str) -> SnippetResolution:
        """Locate a configured plugin's ``AGENTS.snippet.md`` and ``gardenia.plugin.toml``.

        Installed plugin roots win (highest version, then ``codex``, ``claude``, ``agy``);
        a local-directory plugin source comes next. A built-in plugin with neither falls back
        to the copy shipped with ``gardenia`` (``origin == "builtin"``). The parameter schema
        comes from the same root as the snippet, or, when no root ships a snippet, from the
        most preferred root that ships a manifest.
        """

        plugin = self.config.plugin(name)
        if plugin is None:
            return SnippetResolution(name=name, error=f"no plugin named '{name}' is configured in {self.config.path}")

        installed = False
        problems: list[str] = []
        ranked: list[tuple[tuple[int, int, int, int, str], int, str, Path]] = []
        for index, client in enumerate(SUPPORTED_CLIENTS):
            if client not in plugin.clients:
                continue
            plugins, error, _ = self.client_plugins(client)
            if error is not None and error != "not-on-path":
                problems.append(f"{client} plugin inspection failed: {error}")
            info = plugins.get(name)
            if not info or not info.get("installed"):
                continue
            installed = True
            if not info.get("install_path"):
                continue
            root = Path(info["install_path"])
            if root.is_dir():
                rank = parse_version(info.get("version")) or (-1, -1, -1, 0, "")
                ranked.append((rank, -index, client, root))

        roots = [(origin, root) for _, _, origin, root in sorted(ranked, key=lambda item: item[:2], reverse=True)]
        if classify_source(plugin.source) == "local" and Path(plugin.source).is_dir():
            roots.append(("local-source", Path(plugin.source)))

        def _first_shipping(filename: str) -> tuple[str, Path] | None:
            return next(((origin, root) for origin, root in roots if (root / filename).is_file()), None)

        snippet_root = _first_shipping(PLUGIN_SNIPPET_FILENAME)
        manifest_root = snippet_root or _first_shipping(PLUGIN_MANIFEST_FILENAME)
        manifest = manifest_root[1] / PLUGIN_MANIFEST_FILENAME if manifest_root is not None else None

        schema: ParamSchema | None = None
        if manifest is not None and manifest.is_file():
            try:
                schema = parse_plugin_manifest(manifest.read_text(encoding="utf-8"), str(manifest))
            except (OSError, UnicodeDecodeError, GardeniaError) as exc:
                message = exc.message if isinstance(exc, GardeniaError) else str(exc)
                return SnippetResolution(name=name, path=str(manifest), installed=installed, error=message)
        elif snippet_root is None and name in BUILTIN_SNIPPETS:
            schema = builtin_param_schema(name)
        elif roots:
            schema = {}

        if snippet_root is None:
            if name in BUILTIN_SNIPPETS:
                return SnippetResolution(
                    name=name,
                    body=normalize_snippet(name, BUILTIN_SNIPPETS[name]),
                    origin="builtin",
                    installed=installed,
                    params_schema=schema,
                )
            reason = (
                f"installed plugin '{name}' ships no {PLUGIN_SNIPPET_FILENAME}"
                if installed
                else f"plugin '{name}' is not installed for any of: {', '.join(plugin.clients)}"
            )
            return SnippetResolution(
                name=name, installed=installed, error="; ".join([reason, *problems]), params_schema=schema
            )
        origin, path = snippet_root[0], snippet_root[1] / PLUGIN_SNIPPET_FILENAME
        try:
            body = normalize_snippet(name, path.read_text(encoding="utf-8"))
        except (OSError, UnicodeDecodeError, GardeniaError) as exc:
            message = exc.message if isinstance(exc, GardeniaError) else str(exc)
            return SnippetResolution(
                name=name, path=str(path), installed=installed, error=message, params_schema=schema
            )
        return SnippetResolution(
            name=name, body=body, path=str(path), origin=origin, installed=installed, params_schema=schema
        )


def resolve_tool_snippets(
    names: tuple[str, ...] | list[str],
    *,
    env: Mapping[str, str] | None = None,
) -> dict[str, SnippetResolution]:
    """Resolve the ``AGENTS.snippet.md`` for each named tool from this host."""

    inventory = HostInventory(env)
    return {name: inventory.resolve_snippet(name) for name in names}


def _sibling_drift_findings(
    name: str,
    inventory: HostInventory,
    agents_text: str,
    values: Mapping[str, Any],
) -> list[Finding]:
    """Compare one committed sibling block with the snippet ``repo init`` would stamp here."""

    resolution = inventory.resolve_snippet(name)
    if resolution.body is None:
        # A missing installation is reported by the host readiness checks instead.
        if not (resolution.installed or resolution.path is not None):
            return []
        return [
            Finding(
                scope="host",
                severity="error",
                component=name,
                message=f"Could not verify the '{name}' AGENTS.md block: {resolution.error}.",
                remediation=(
                    f"Reinstall or upgrade plugin '{name}' so it ships a valid {PLUGIN_SNIPPET_FILENAME} "
                    f"and, if present, {PLUGIN_MANIFEST_FILENAME}"
                ),
            )
        ]
    # Invalid parameters cannot be rendered; ``check_repo`` reports them.
    if resolution.params_schema and param_errors(name, values, resolution.params_schema):
        return []
    try:
        body = render_snippet_body(name, resolution.body, resolution.params_schema, values)
    except GardeniaError:
        return []
    block, _ = extract_sibling_block(agents_text, name)
    if block is None or block == render_sibling_block(name, body):
        return []
    source = "built-in gardenia copy" if resolution.origin == "builtin" else "installed"
    return [
        Finding(
            scope="repo",
            severity="warning",
            component=f"agents-md:{name}",
            message=f"AGENTS.md '{name}' block has drifted from the {source} {PLUGIN_SNIPPET_FILENAME}.",
            remediation="gardenia repo init",
        )
    ]


def verify_builtin_blocks(
    names: list[str] | tuple[str, ...],
    inventory: HostInventory,
    *,
    repo_root: Path,
    stealth: bool = False,
    params: Mapping[str, Mapping[str, Any]] | None = None,
) -> list[Finding]:
    """Detect drift of active built-in sibling blocks against this host's resolved snippets.

    Host readiness of the built-in stack is ``check_host``'s concern, so only block content
    is compared here; stealth repositories keep no tracked block to compare.
    """

    if stealth or not names:
        return []
    agents_path = repo_root / "AGENTS.md"
    agents_text = agents_path.read_text(encoding="utf-8") if agents_path.is_file() else ""
    findings: list[Finding] = []
    for name in names:
        drift = _sibling_drift_findings(name, inventory, agents_text, (params or {}).get(name, {}))
        findings.extend(f for f in drift if f not in findings)
    return findings


def verify_repo_tools(
    tools: list[str] | tuple[str, ...],
    inventory: HostInventory,
    *,
    repo_root: Path,
    stealth: bool = False,
    clients: list[str] | None = None,
    with_agcoord: bool = False,
    params: Mapping[str, Mapping[str, Any]] | None = None,
) -> list[Finding]:
    """Check host readiness and sibling block sync for the tools a repository declares.

    Host findings are worded identically to ``check_host`` so combined reports can
    deduplicate them. Stealth repositories skip the tracked-block comparison.
    """

    findings: list[Finding] = []
    config = inventory.config
    detected = [name for name in SUPPORTED_CLIENTS if _which(name, inventory.env) is not None]
    agents_path = repo_root / "AGENTS.md"
    agents_text = agents_path.read_text(encoding="utf-8") if agents_path.is_file() else ""

    for name in tools:
        plugin = config.plugin(name)
        spec = config.tool(plugin.cli if plugin is not None and plugin.cli else name)
        if plugin is None and spec is None:
            findings.append(
                Finding(
                    scope="host",
                    severity="error",
                    component=name,
                    message=f"Repository declares tool '{name}', but it is not configured on this host.",
                    remediation=f"Add [[tools]] / [[plugins]] entries for '{name}' to {config.path}",
                )
            )
            continue

        cli_version: str | None = None
        if spec is not None:
            info, cli_findings = inventory.cli(spec, with_agcoord=with_agcoord)
            cli_version = info.get("version")
            findings.extend(cli_findings)

        if plugin is None:
            findings.append(
                Finding(
                    scope="host",
                    severity="warning",
                    component=name,
                    message=(
                        f"Tool '{name}' has no [[plugins]] entry on this host, so its AGENTS.md block "
                        "cannot be verified."
                    ),
                    remediation=f"Add a [[plugins]] entry for '{name}' to {config.path}",
                )
            )
            continue

        requested = detected if clients is None else clients
        target_clients = [client for client in requested if client in plugin.clients]
        # An explicit --clients selection that excludes the plugin is intentional.
        if not target_clients and clients is None:
            findings.append(
                Finding(
                    scope="host",
                    severity="warning",
                    component=name,
                    message=f"No target client is available to verify plugin '{name}' installation.",
                    remediation=f"Install one of: {', '.join(plugin.clients)}",
                )
            )
        for client in target_clients:
            if client not in detected:
                findings.append(
                    Finding(
                        scope="host",
                        severity="error",
                        component=client,
                        message=f"Requested agent client '{client}' was not found on PATH.",
                        remediation=f"Install '{client}' or omit it from --clients.",
                    )
                )
                continue
            plugins, error, client_findings = inventory.client_plugins(client)
            findings.extend(client_findings)
            if error is None:
                versions = {spec.name: cli_version} if spec is not None else {}
                _evaluate_client_plugins(client, plugins, versions, findings, (plugin,), inventory.channels[client])

        if not stealth:
            findings.extend(_sibling_drift_findings(name, inventory, agents_text, (params or {}).get(name, {})))

    unique: list[Finding] = []
    for finding in findings:
        if finding not in unique:
            unique.append(finding)
    return unique
