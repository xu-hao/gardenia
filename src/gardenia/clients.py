"""Agent client adapters: the one place that knows a client's name, its CLI, and its plugin commands.

Callers reach a client only through ADAPTERS, which is keyed by the names in SUPPORTED_CLIENTS. Choosing an
adapter by its name is allowed; comparing a client name anywhere else is not, and a test enforces that. An
adapter reads a client's plugin state from what that client's own CLI reports.
"""

from __future__ import annotations

import json
from pathlib import Path
import re
import shlex
import tomllib
from typing import Any, Mapping, Sequence

from gardenia.models import (
    DEFAULT_TIMEOUT_SECONDS,
    Finding,
    PlannedAction,
    PluginSpec,
    classify_source,
    extract_version,
    parse_version,
    run_cmd,
)

# Each client's answer to its plugin list, keyed by client name and binary path, so that one client answers once
# per run. A failed listing is stored as (None, error).
PluginListings = dict[tuple[str, str], tuple[list[Any] | None, str | None]]
StagedAction = tuple[PlannedAction, PlannedAction, str]


def optional_path(value: Any) -> str | None:
    return value if isinstance(value, str) and value.strip() else None


def optional_text(value: Any) -> str | None:
    return value.strip() if isinstance(value, str) and value.strip() else None


def plugin_copy(
    identifier: str, scope: str | None, version: Any, enabled: Any, project_path: str | None
) -> dict[str, Any]:
    return {
        "id": identifier,
        "scope": scope,
        "version": optional_text(version),
        "enabled": bool(enabled),
        "project_path": project_path,
    }


def _command(component: str, description: str, argv: list[str]) -> PlannedAction:
    return PlannedAction(kind="command", component=component, description=description, command=argv)


def _skip(component: str, description: str) -> PlannedAction:
    return PlannedAction(kind="skip", component=component, description=description, status="skipped")


def agy_source(plugin: PluginSpec) -> str:
    """Return the ``agy plugin install`` argument."""

    if classify_source(plugin.source) == "github":
        return f"https://github.com/{plugin.source}"
    return plugin.source.removeprefix("git+")


def agy_needs_git_staging(source: str) -> bool:
    kind = classify_source(source)
    if kind in ("local", "github"):
        return False
    url = source.removeprefix("git+")
    return not bool(re.fullmatch(r"https://github\.com/[A-Za-z0-9][A-Za-z0-9-]*/[A-Za-z0-9._-]+", url) and not url.endswith(".git"))


def agy_git_clone_url(plugin: PluginSpec) -> str:
    return plugin.source.removeprefix("git+")


def _agy_staged_remediation(plugin: PluginSpec, *, refresh: bool) -> str:
    source = shlex.quote(agy_git_clone_url(plugin))
    uninstall = f"agy plugin uninstall {shlex.quote(plugin.name)} && " if refresh else ""
    return (
        "(stage=$(mktemp -d) || exit; trap 'rm -rf \"$stage\"' EXIT; "
        f'git clone --depth 1 {source} "$stage/repo" && '
        f'{uninstall}agy plugin install "$stage/repo")'
    )



def _read_json_version(manifest_path: Path) -> str | None:
    try:
        data = json.loads(manifest_path.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError):
        return None
    if not isinstance(data, dict):
        return None
    raw = data.get("version")
    return str(raw).strip() if isinstance(raw, str) and raw.strip() else None


def _read_codex_config(
    home: Path, findings: list[Finding]
) -> tuple[dict[str, Any], dict[str, Any], str | None]:
    """Read the ``marketplaces`` and ``plugins`` tables of Codex's ``config.toml``, with the error if it fails."""

    config_path = home / ".codex" / "config.toml"
    marketplaces: dict[str, Any] = {}
    plugins_cfg: dict[str, Any] = {}
    config_error: str | None = None

    if config_path.is_file():
        try:
            parsed = tomllib.loads(config_path.read_text(encoding="utf-8"))
        except (OSError, tomllib.TOMLDecodeError) as exc:
            config_error = str(exc)
            findings.append(
                Finding(
                    scope="host",
                    severity="error",
                    component="codex",
                    message=f"Could not parse Codex configuration at {config_path}: {exc}",
                    remediation=f"Fix TOML syntax in {config_path}",
                )
            )
        else:
            if isinstance(parsed.get("marketplaces"), dict):
                marketplaces = parsed["marketplaces"]
            if isinstance(parsed.get("plugins"), dict):
                plugins_cfg = parsed["plugins"]
    return marketplaces, plugins_cfg, config_error


def _codex_cached_version(home: Path, marketplace: str, pkg: str) -> tuple[str, Path] | None:
    """Return the highest readable version Codex cached for plugin ``pkg`` of ``marketplace``, with its manifest.

    Codex caches ``plugins/cache/<marketplace>/<plugin>/<version>/plugin.json``; a version that does not parse is
    ignored, and a marketplace name that is not one path component names no cache directory.
    """

    if marketplace in ("", ".", "..") or "/" in marketplace or "\\" in marketplace:
        return None
    cache_dir = home / ".codex" / "plugins" / "cache" / marketplace / pkg
    cached_versions: list[tuple[tuple[int, int, int, int, str], str, Path]] = []
    if cache_dir.is_dir():
        for child in sorted(cache_dir.iterdir()):
            if not child.is_dir():
                continue
            manifest = child / "plugin.json"
            if not manifest.is_file():
                continue
            ver = _read_json_version(manifest)
            parsed_ver = parse_version(ver)
            if ver and parsed_ver is not None:
                cached_versions.append((parsed_ver, ver, manifest))
    if not cached_versions:
        return None
    _, version, manifest = max(cached_versions, key=lambda item: item[0])
    return version, manifest


def _codex_plugin_state(
    home: Path, pkg: str, marketplaces: Mapping[str, Any], plugins_cfg: Mapping[str, Any]
) -> dict[str, Any]:
    """Describe plugin ``<pkg>@<pkg>`` from Codex's configuration, its cached manifests, and the marketplace clone."""

    entry = plugins_cfg.get(f"{pkg}@{pkg}")
    configured = isinstance(entry, dict)
    enabled = bool(entry.get("enabled", True)) if configured else False

    version: str | None = None
    version_source: str | None = None
    install_path: str | None = None
    cached = _codex_cached_version(home, pkg, pkg)
    if cached is not None:
        version, manifest = cached
        version_source = str(manifest)
        install_path = str(manifest.parent)
    else:
        tmp_manifest = home / ".codex" / ".tmp" / "marketplaces" / pkg / "plugin.json"
        if tmp_manifest.is_file():
            ver = _read_json_version(tmp_manifest)
            if ver:
                version = ver
                version_source = str(tmp_manifest)

    return {
        "installed": configured,
        "enabled": enabled,
        "version": version,
        "scope": "user" if configured else None,
        "marketplace_present": pkg in marketplaces,
        "version_source": version_source,
        "install_path": install_path,
    }


def _inspect_codex_plugins(
    home: Path,
    findings: list[Finding],
    specs: tuple[PluginSpec, ...],
) -> tuple[dict[str, dict[str, Any]], str | None]:
    """Read Codex plugin configuration and cached manifests without running interactive TUI."""

    marketplaces, plugins_cfg, config_error = _read_codex_config(home, findings)
    results = {spec.name: _codex_plugin_state(home, spec.name, marketplaces, plugins_cfg) for spec in specs}
    return results, config_error


def _codex_plugin_copies(home: Path, spec: PluginSpec) -> tuple[list[dict[str, Any]], str | None]:
    """Read every ``<plugin>@<marketplace>`` entry of the ``plugins`` table in Codex's ``config.toml``.

    Setup installs and refreshes only ``<plugin>@<plugin>``, so an entry from another marketplace is a copy it
    never refreshes. The version of an entry from another marketplace is the one cached in that marketplace's
    own directory, and is unknown (so counts as legacy) when there is none.
    """

    pkg = spec.name
    marketplaces, plugins_cfg, error = _read_codex_config(home, [])
    copies = []
    for plugin_id, entry in plugins_cfg.items():
        if not plugin_id.startswith(f"{pkg}@") or not isinstance(entry, dict):
            continue
        marketplace = plugin_id[len(pkg) + 1 :]
        if marketplace == pkg:
            version = _codex_plugin_state(home, pkg, marketplaces, plugins_cfg)["version"]
        else:
            cached = _codex_cached_version(home, marketplace, pkg)
            version = cached[0] if cached else None
        copies.append(plugin_copy(plugin_id, "user", version, entry.get("enabled", True), None))
    return copies, error



class ClientAdapter:
    """What gardenia needs from one agent client, read only through that client's own CLI."""

    name = ""
    label = ""
    # Whether the plugin state needs the client's binary on PATH. Codex's does not, while it is read from disk.
    needs_binary = True

    def version(self, path: str, env: Mapping[str, str]) -> str | None:
        probe = run_cmd([path, "--version"], timeout=DEFAULT_TIMEOUT_SECONDS, env=env)
        return extract_version(f"{probe.stdout}\n{probe.stderr}") if probe.ok else None

    def inspect_plugins(
        self,
        path: str | None,
        *,
        env: Mapping[str, str],
        home: Path,
        findings: list[Finding],
        specs: Sequence[PluginSpec],
        listings: PluginListings | None = None,
    ) -> tuple[dict[str, dict[str, Any]], str | None]:
        """Return the stack-wide state of each spec (one entry per plugin), and the error that stopped the read."""

        entries, error = self.plugin_listing(path, env, findings, listings)
        if entries is None:
            return {}, error
        return {spec.name: self.plugin_state(entries, spec.name) for spec in specs}, None

    def copies_of(
        self,
        path: str | None,
        *,
        env: Mapping[str, str],
        home: Path,
        spec: PluginSpec,
        listings: PluginListings | None = None,
    ) -> tuple[list[dict[str, Any]], str | None]:
        """Return every installed copy of spec that this client reports, in any scope, and the error that stopped the read."""

        if path is None:
            return [], "not-on-path"
        entries, error = self.plugin_listing(path, env, [], listings)
        if entries is None:
            return [], error
        return self.copies(entries, spec.name), None

    def plugin_listing(
        self,
        path: str,
        env: Mapping[str, str],
        findings: list[Finding],
        listings: PluginListings | None,
    ) -> tuple[list[Any] | None, str | None]:
        key = (self.name, path)
        if listings is not None and key in listings:
            return listings[key]
        result = self._list_plugins(path, env, findings)
        if listings is not None:
            listings[key] = result
        return result

    def _list_plugins(
        self,
        path: str,
        env: Mapping[str, str],
        findings: list[Finding],
    ) -> tuple[list[Any] | None, str | None]:
        """Run the client's plugin list once, returning its entries, or (None, error) after recording a finding."""

        command = f"{self.name} plugin list --json"
        result = run_cmd([path, "plugin", "list", "--json"], timeout=DEFAULT_TIMEOUT_SECONDS, env=env)
        if not result.ok:
            detail = result.stderr.strip() or result.stdout.strip() or f"exit code {result.returncode}"
            findings.append(
                Finding(
                    scope="host",
                    severity="error",
                    component=self.name,
                    message=f"Could not list {self.label} plugins via '{command}': {detail}",
                    remediation=command,
                )
            )
            return None, detail

        try:
            payload = json.loads(result.stdout)
        except json.JSONDecodeError as exc:
            findings.append(
                Finding(
                    scope="host",
                    severity="error",
                    component=self.name,
                    message=f"Invalid JSON returned by '{command}': {exc}",
                    remediation=command,
                )
            )
            return None, str(exc)

        entries = payload.get("plugins") if isinstance(payload, dict) else payload
        if not isinstance(entries, list):
            msg = f"Unexpected JSON structure from '{command}' (expected list)."
            findings.append(Finding(scope="host", severity="error", component=self.name, message=msg, remediation=command))
            return None, msg
        return entries, None

    def copies(self, entries: list[Any], pkg: str) -> list[dict[str, Any]]:
        raise NotImplementedError

    def plugin_state(self, entries: list[Any], pkg: str) -> dict[str, Any]:
        raise NotImplementedError

    def refreshes(self, copy: Mapping[str, Any], pkg: str) -> bool:
        raise NotImplementedError

    def install_remediation(self, plugin: PluginSpec) -> str:
        raise NotImplementedError

    def upgrade_remediation(self, plugin: PluginSpec) -> str:
        raise NotImplementedError

    def enable_remediation(self, pkg: str) -> str:
        raise NotImplementedError

    def unrefreshed_copy_step(self, copy: Mapping[str, Any]) -> str:
        raise NotImplementedError

    def plan_plugin(
        self, plugin: PluginSpec, pinfo: Mapping[str, Any], *, needs_refresh: bool
    ) -> tuple[list[PlannedAction], list[StagedAction]]:
        raise NotImplementedError


class ClaudeAdapter(ClientAdapter):
    """Claude Code: plugins in user, project, local, or managed scope, read from claude plugin list --json."""

    name = "claude"
    label = "Claude Code"

    def _candidates(self, entries: list[Any], pkg: str) -> list[dict[str, Any]]:
        exact_id = f"{pkg}@{pkg}"
        return [
            item
            for item in entries
            if isinstance(item, dict) and (item.get("id") == exact_id or str(item.get("id", "")).startswith(f"{pkg}@"))
        ]

    def copies(self, entries: list[Any], pkg: str) -> list[dict[str, Any]]:
        return [
            plugin_copy(
                str(item.get("id")),
                # A copy that reports no scope is not known to be a user-scoped one: setup would not refresh it.
                optional_text(item.get("scope")),
                item.get("version"),
                item.get("enabled", True),
                optional_path(item.get("projectPath")),
            )
            for item in self._candidates(entries, pkg)
        ]

    def plugin_state(self, entries: list[Any], pkg: str) -> dict[str, Any]:
        exact_id = f"{pkg}@{pkg}"
        candidates = self._candidates(entries, pkg)
        # Prefer exact id + user scope when multiple entries exist.
        candidates.sort(
            key=lambda item: (
                item.get("id") == exact_id,
                item.get("scope") == "user",
                bool(item.get("enabled", False)),
            ),
            reverse=True,
        )
        entry = candidates[0] if candidates else None
        if entry is None:
            return {"installed": False, "enabled": False, "version": None, "scope": None}
        raw_scope = entry.get("scope")
        return {
            "installed": True,
            "enabled": bool(entry.get("enabled", True)),
            "version": optional_text(entry.get("version")),
            "scope": str(raw_scope) if raw_scope is not None else None,
            "install_path": optional_path(entry.get("installPath")),
        }

    def refreshes(self, copy: Mapping[str, Any], pkg: str) -> bool:
        # Setup refreshes the user-scoped copy of name@name on Claude Code, and no other copy.
        return copy["id"] == f"{pkg}@{pkg}" and copy["scope"] == "user"

    def install_remediation(self, plugin: PluginSpec) -> str:
        pkg = plugin.name
        return f"claude plugin marketplace add {marketplace_source(plugin)} && claude plugin install {pkg}@{pkg} --scope user"

    def upgrade_remediation(self, plugin: PluginSpec) -> str:
        pkg = plugin.name
        return f"claude plugin marketplace update {pkg} && claude plugin update {pkg}@{pkg} --scope user"

    def enable_remediation(self, pkg: str) -> str:
        return f"claude plugin enable {pkg}@{pkg}"

    def unrefreshed_copy_step(self, copy: Mapping[str, Any]) -> str:
        scope, identifier = copy["scope"], copy["id"]
        if scope is None:
            return (
                f"update or remove the copy of {identifier} that 'claude plugin list --json' reports without a scope "
                "yourself"
            )
        if scope == "managed":
            # An administrator installs a managed copy: it can be updated here but only they can remove it.
            return f"run 'claude plugin update {identifier} --scope managed', or ask whoever manages it to remove it"
        if scope not in ("user", "project", "local"):
            return f"update or remove the {scope}-scoped copy of {identifier} yourself"
        step = (
            f"run 'claude plugin update {identifier} --scope {scope}' "
            f"(or 'claude plugin uninstall {identifier} --scope {scope}')"
        )
        if scope != "user":
            # Claude Code acts on the project it runs in, so the command belongs in the project that owns the copy.
            step += f" in {copy['project_path'] or 'the project that uses it'}"
        return step

    def plan_plugin(
        self, plugin: PluginSpec, pinfo: Mapping[str, Any], *, needs_refresh: bool
    ) -> tuple[list[PlannedAction], list[StagedAction]]:
        pkg = plugin.name
        component = f"claude:{pkg}"
        plugin_id = f"{pkg}@{pkg}"
        source = marketplace_source(plugin)
        installed = bool(pinfo.get("installed"))
        enabled = bool(pinfo.get("enabled"))
        plugin_ver = pinfo.get("version")
        actions: list[PlannedAction] = []
        if not installed:
            actions.append(
                _command(component, f"Register Claude Code marketplace '{source}'.", ["claude", "plugin", "marketplace", "add", source])
            )
            actions.append(
                _command(
                    component,
                    f"Install Claude Code user plugin '{plugin_id}'.",
                    ["claude", "plugin", "install", plugin_id, "--scope", "user"],
                )
            )
        elif needs_refresh:
            actions.append(
                _command(component, f"Refresh Claude Code marketplace '{pkg}'.", ["claude", "plugin", "marketplace", "update", pkg])
            )
            actions.append(
                _command(
                    component,
                    f"Update Claude Code user plugin '{plugin_id}'.",
                    ["claude", "plugin", "update", plugin_id, "--scope", "user"],
                )
            )
        # Updating a disabled plugin leaves it disabled, so enable it after any refresh. Setup touches only
        # the user scope, so a copy that exists only in another scope, or in none that Claude Code reports,
        # is left as it is.
        if installed and not enabled and pinfo.get("scope") == "user":
            actions.append(_command(component, f"Enable Claude Code plugin '{plugin_id}'.", ["claude", "plugin", "enable", plugin_id]))
        elif installed and not enabled:
            scope = pinfo.get("scope")
            where = f"{scope} scope" if scope else "a scope that Claude Code does not report"
            actions.append(
                _skip(
                    component,
                    f"Claude Code plugin '{plugin_id}' ({plugin_ver or 'installed'}) is disabled in {where}; "
                    "setup touches only the user scope, so it stays disabled.",
                )
            )
        elif installed and not needs_refresh:
            actions.append(
                _skip(component, f"Claude Code plugin '{plugin_id}' ({plugin_ver or 'installed'}) is up to date.")
            )
        return actions, []


class AgyAdapter(ClientAdapter):
    """Antigravity (agy): one copy of each plugin, read from agy plugin list --json."""

    name = "agy"
    label = "Antigravity"

    def copies(self, entries: list[Any], pkg: str) -> list[dict[str, Any]]:
        return [
            plugin_copy(pkg, "user", item.get("version"), item.get("enabled", True), None)
            for item in entries
            if isinstance(item, dict) and item.get("name") == pkg
        ]

    def plugin_state(self, entries: list[Any], pkg: str) -> dict[str, Any]:
        matches = [item for item in entries if isinstance(item, dict) and item.get("name") == pkg]
        # The last listed entry with the name wins.
        entry = matches[-1] if matches else None
        if entry is None:
            return {"installed": False, "enabled": False, "version": None, "scope": None}
        return {
            "installed": True,
            "enabled": bool(entry.get("enabled", True)),
            "version": optional_text(entry.get("version")),
            "scope": "user",
            "install_path": optional_path(entry.get("path")),
        }

    def refreshes(self, copy: Mapping[str, Any], pkg: str) -> bool:
        # Antigravity keeps one copy of each plugin, and setup reinstalls it.
        return True

    def install_remediation(self, plugin: PluginSpec) -> str:
        if agy_needs_git_staging(plugin.source):
            return _agy_staged_remediation(plugin, refresh=False)
        return f"agy plugin install {agy_source(plugin)}"

    def upgrade_remediation(self, plugin: PluginSpec) -> str:
        if agy_needs_git_staging(plugin.source):
            return _agy_staged_remediation(plugin, refresh=True)
        return f"agy plugin uninstall {plugin.name} && agy plugin install {agy_source(plugin)}"

    def enable_remediation(self, pkg: str) -> str:
        return f"agy plugin enable {pkg}"

    def unrefreshed_copy_step(self, copy: Mapping[str, Any]) -> str:
        # Antigravity copies are always refreshed, so no step is needed for one that setup leaves alone.
        return f"update or remove {copy['id']} yourself"

    def plan_plugin(
        self, plugin: PluginSpec, pinfo: Mapping[str, Any], *, needs_refresh: bool
    ) -> tuple[list[PlannedAction], list[StagedAction]]:
        pkg = plugin.name
        component = f"agy:{pkg}"
        url = agy_source(plugin)
        installed = bool(pinfo.get("installed"))
        enabled = bool(pinfo.get("enabled"))
        plugin_ver = pinfo.get("version")
        actions: list[PlannedAction] = []
        staged: list[StagedAction] = []
        if (not installed or needs_refresh) and agy_needs_git_staging(plugin.source):
            stage = "<temporary checkout>/repo"
            clone = PlannedAction(
                kind="command",
                component=component,
                description=f"Shallow-clone the source for Antigravity plugin '{pkg}' into a temporary checkout.",
                command=["git", "clone", "--depth", "1", agy_git_clone_url(plugin), stage],
            )
            install = PlannedAction(
                kind="command",
                component=component,
                description=f"Install Antigravity plugin '{pkg}' from the temporary checkout.",
                command=["agy", "plugin", "install", stage],
            )
            actions.append(clone)
            if installed:
                actions.append(
                    _command(component, f"Remove previous Antigravity plugin '{pkg}' before reinstall.", ["agy", "plugin", "uninstall", pkg])
                )
            actions.append(install)
            staged.append((clone, install, pkg))
        elif not installed:
            actions.append(_command(component, f"Install Antigravity plugin '{pkg}'.", ["agy", "plugin", "install", url]))
        elif needs_refresh:
            actions.append(
                _command(component, f"Remove previous Antigravity plugin '{pkg}' before reinstall.", ["agy", "plugin", "uninstall", pkg])
            )
            actions.append(
                _command(component, f"Reinstall Antigravity plugin '{pkg}' from {url}.", ["agy", "plugin", "install", url])
            )
        elif not enabled:
            actions.append(_command(component, f"Enable Antigravity plugin '{pkg}'.", ["agy", "plugin", "enable", pkg]))
        else:
            actions.append(
                _skip(component, f"Antigravity plugin '{pkg}' ({plugin_ver or 'installed'}) is up to date.")
            )
        return actions, staged


class CodexAdapter(ClientAdapter):
    """Codex. Its plugin state is still read from its files; the next step reads it from codex plugin list --json."""

    name = "codex"
    label = "Codex"
    needs_binary = False

    def inspect_plugins(
        self,
        path: str | None,
        *,
        env: Mapping[str, str],
        home: Path,
        findings: list[Finding],
        specs: Sequence[PluginSpec],
        listings: PluginListings | None = None,
    ) -> tuple[dict[str, dict[str, Any]], str | None]:
        return _inspect_codex_plugins(home, findings, specs)

    def copies_of(
        self,
        path: str | None,
        *,
        env: Mapping[str, str],
        home: Path,
        spec: PluginSpec,
        listings: PluginListings | None = None,
    ) -> tuple[list[dict[str, Any]], str | None]:
        return _codex_plugin_copies(home, spec)

    def refreshes(self, copy: Mapping[str, Any], pkg: str) -> bool:
        # Setup refreshes the name@name entry, whatever its scope (Codex reports none).
        return copy["id"] == f"{pkg}@{pkg}"

    def install_remediation(self, plugin: PluginSpec) -> str:
        return f"codex plugin marketplace add {marketplace_source(plugin)} && codex plugin add {plugin.name}@{plugin.name}"

    def upgrade_remediation(self, plugin: PluginSpec) -> str:
        pkg = plugin.name
        return f"codex plugin marketplace upgrade {pkg} && codex plugin add {pkg}@{pkg}"

    def enable_remediation(self, pkg: str) -> str:
        return f'Enable [plugins."{pkg}@{pkg}"] in ~/.codex/config.toml or run: codex plugin add {pkg}@{pkg}'

    def unrefreshed_copy_step(self, copy: Mapping[str, Any]) -> str:
        # Codex has no per-plugin update: adding the plugin again after upgrading its marketplace refreshes it.
        identifier = copy["id"]
        marketplace = identifier.partition("@")[2]
        return (
            f"run 'codex plugin marketplace upgrade {marketplace}' and 'codex plugin add {identifier}' "
            f"(or 'codex plugin remove {identifier}')"
        )

    def plan_plugin(
        self, plugin: PluginSpec, pinfo: Mapping[str, Any], *, needs_refresh: bool
    ) -> tuple[list[PlannedAction], list[StagedAction]]:
        pkg = plugin.name
        component = f"codex:{pkg}"
        plugin_id = f"{pkg}@{pkg}"
        installed = bool(pinfo.get("installed"))
        plugin_ver = pinfo.get("version")
        marketplace_present = bool(pinfo.get("marketplace_present"))
        source = marketplace_source(plugin)
        actions: list[PlannedAction] = []
        if not installed:
            if not marketplace_present:
                actions.append(
                    _command(component, f"Register Codex marketplace '{source}'.", ["codex", "plugin", "marketplace", "add", source])
                )
            actions.append(_command(component, f"Install Codex plugin '{plugin_id}'.", ["codex", "plugin", "add", plugin_id]))
        elif needs_refresh:
            if marketplace_present:
                actions.append(
                    _command(component, f"Upgrade Codex marketplace '{pkg}'.", ["codex", "plugin", "marketplace", "upgrade", pkg])
                )
            else:
                actions.append(
                    _command(component, f"Register Codex marketplace '{source}'.", ["codex", "plugin", "marketplace", "add", source])
                )
            actions.append(_command(component, f"Refresh Codex plugin '{plugin_id}'.", ["codex", "plugin", "add", plugin_id]))
        else:
            actions.append(
                _skip(component, f"Codex plugin '{plugin_id}' ({plugin_ver or 'installed'}) is up to date.")
            )
        return actions, []


def marketplace_source(plugin: PluginSpec) -> str:
    """Return the plugin marketplace add argument for a plugin's source."""

    return plugin.source.removeprefix("git+")


# The one adapter per client. Callers choose an adapter by its name; nothing else compares a client name.
ADAPTERS: dict[str, ClientAdapter] = {
    "codex": CodexAdapter(),
    "claude": ClaudeAdapter(),
    "agy": AgyAdapter(),
}


