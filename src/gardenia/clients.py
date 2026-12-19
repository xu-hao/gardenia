"""Agent client adapters: the one place that knows a client's name, its CLI, and its plugin commands.

Callers reach a client only through ADAPTERS, which is keyed by the names in SUPPORTED_CLIENTS. Choosing an
adapter by its name is allowed; spelling a client name as a string literal anywhere else is not, and a test enforces
that. An adapter reads a client's plugin state from what that client's own CLI reports.
"""

from __future__ import annotations

import json
from pathlib import Path
import re
import shlex
from typing import Any, Mapping, Sequence

from gardenia.models import (
    DEFAULT_TIMEOUT_SECONDS,
    Finding,
    PLUGIN_LIST_TIMEOUT_SECONDS,
    PlannedAction,
    PluginSpec,
    classify_source,
    extract_version,
    run_cmd,
)

# Each client's answer to its plugin list, keyed by client name and binary path, so that one client answers once
# per run: (entries, error, command). entries is None when the list could not be read, error says why, and command is
# the plugin list command whose output was read or failed.
PluginListings = dict[tuple[str, str], tuple[list[Any] | None, str | None, str]]
StagedAction = tuple[PlannedAction, PlannedAction, str]


def optional_path(value: Any) -> str | None:
    return value if isinstance(value, str) and value.strip() else None


def optional_text(value: Any) -> str | None:
    return value.strip() if isinstance(value, str) and value.strip() else None


# A plugin identifier is name@marketplace (Codex pluginId, Claude Code id), with no whitespace. Each part is one or more
# characters other than whitespace and @, so an empty part and a second @ do not fit.
NAME_AT_MARKETPLACE = re.compile(r"[^\s@]+@[^\s@]+")
# A bare plugin name (Antigravity name) has no whitespace and no @.
BARE_NAME = re.compile(r"[^\s@]+")


def _name_part(identifier: str) -> str:
    """Return the plugin name of an identifier: the part before the @, or the whole identifier when there is none."""

    return identifier.partition("@")[0]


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


def _codex_home(env: Mapping[str, str], home: Path) -> Path:
    """Return Codex's state root: CODEX_HOME when it is set and non-empty, else ~/.codex.

    A relative CODEX_HOME is resolved against the current directory, as Codex resolves it, so the root is absolute.
    """

    value = env.get("CODEX_HOME", "")
    return Path.cwd() / value if value else home / ".codex"


def _single_name(value: Any) -> str | None:
    """Return value when it names one path component: a non-empty string that is not '.' or '..' and has no separator."""

    if not isinstance(value, str) or value in ("", ".", "..") or "/" in value or "\\" in value:
        return None
    return value


def _codex_cache_root(codex_home: Path, marketplace: Any, pkg: str, version: str | None) -> str | None:
    """Return the directory where Codex keeps an installed plugin, if that directory exists.

    The plugins page documents the cache as ~/.codex/plugins/cache/$MARKETPLACE_NAME/$PLUGIN_NAME/$VERSION/
    (https://developers.openai.com/plugins/build/plugins.md). The environment-variables page makes CODEX_HOME
    the root of Codex state (https://learn.chatgpt.com/docs/config-file/environment-variables.md), so codex_home
    is that root; the plugins page shows only its default, ~/.codex. The read finds the plugin's
    AGENTS.snippet.md and gardenia.plugin.toml, nothing else.
    """

    # The marketplace and version come from the CLI's output, so each must name one directory under the cache.
    marketplace_name, version_name = _single_name(marketplace), _single_name(version)
    if marketplace_name is None or version_name is None:
        return None
    root = codex_home / "plugins" / "cache" / marketplace_name / pkg / version_name
    return str(root) if root.is_dir() else None


class ClientAdapter:
    """What gardenia needs from one agent client, read only through that client's own CLI."""

    name = ""
    label = ""
    expected_shape = "list"
    # The key that names the plugin of each installed entry, the form that value must take, and how a finding describes
    # that form. Every installed entry must carry a value of that form under entry_key.
    entry_key = ""
    entry_shape: re.Pattern[str] = BARE_NAME
    entry_expected = "a name with no whitespace or @"
    # Whether the plugin state needs the client's binary on PATH.
    needs_binary = True
    # The plugin list command. When it exits non-zero (not on a timeout), list_fallback_args, if set, runs once instead.
    list_args: tuple[str, ...] = ("plugin", "list", "--json")
    list_fallback_args: tuple[str, ...] | None = None

    def version(self, path: str, env: Mapping[str, str]) -> str | None:
        try:
            probe = run_cmd([path, "--version"], timeout=DEFAULT_TIMEOUT_SECONDS, env=env)
        except UnicodeDecodeError:
            return None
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

        entries, error, _command = self.plugin_listing(path, env, findings, listings)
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
        entries, error, _command = self.plugin_listing(path, env, [], listings)
        if entries is None:
            return [], error
        return self.copies(entries, spec.name), None

    def plugin_listing(
        self,
        path: str | None,
        env: Mapping[str, str],
        findings: list[Finding],
        listings: PluginListings | None,
    ) -> tuple[list[Any] | None, str | None, str | None]:
        """Return (entries, error, command) for the client's plugin list, read once per listings cache."""

        if path is None:
            return None, "not-on-path", None
        key = (self.name, path)
        if listings is not None and key in listings:
            return listings[key]
        result = self._list_plugins(path, env, findings)
        if listings is not None:
            listings[key] = result
        return result

    def failed_listing_command(self, path: str | None, listings: PluginListings | None) -> str | None:
        """The plugin list command whose output could not be read, or None when the list was read or never ran."""

        if path is None or listings is None:
            return None
        found = listings.get((self.name, path))
        return found[2] if found is not None and found[1] is not None else None

    def _list_plugins(
        self,
        path: str,
        env: Mapping[str, str],
        findings: list[Finding],
    ) -> tuple[list[Any] | None, str | None, str]:
        """Run the client's plugin list once, returning (entries, None, command), or (None, error, command) and a finding.

        The command is the one whose output was read. A non-zero exit on list_args runs list_fallback_args once instead.
        A timeout is not retried, so a list that hangs is unreadable at once.
        """

        args = self.list_args
        try:
            result = run_cmd([path, *args], timeout=PLUGIN_LIST_TIMEOUT_SECONDS, env=env)
            if not result.ok and result.returncode is not None and self.list_fallback_args is not None:
                args = self.list_fallback_args
                result = run_cmd([path, *args], timeout=PLUGIN_LIST_TIMEOUT_SECONDS, env=env)
        except UnicodeDecodeError as exc:
            command = " ".join([self.name, *args])
            findings.append(
                Finding(
                    scope="host",
                    severity="error",
                    component=self.name,
                    message=f"Could not decode the output of '{command}': {exc}",
                    remediation=command,
                )
            )
            return None, str(exc), command
        command = " ".join([self.name, *args])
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
            return None, detail, command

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
            return None, str(exc), command

        entries = self._entries_of(payload)
        if entries is None:
            msg = f"Unexpected JSON structure from '{command}' (expected {self.expected_shape})."
            findings.append(Finding(scope="host", severity="error", component=self.name, message=msg, remediation=command))
            return None, msg, command
        problem = self._unreadable_entry(entries)
        if problem is not None:
            msg = f"Could not read {self.label} plugins via '{command}': {problem}."
            findings.append(Finding(scope="host", severity="error", component=self.name, message=msg, remediation=command))
            return None, msg, command
        return entries, None, command

    def _entries_of(self, payload: Any) -> Any | None:
        entries = payload.get("plugins") if isinstance(payload, dict) else payload
        return entries if isinstance(entries, list) else None

    def _installed_of(self, entries: Any) -> list[Any]:
        """The installed entries, each of which must name its plugin under entry_key."""

        return entries

    def _unreadable_entry(self, entries: Any) -> str | None:
        """Return why an installed entry cannot name its plugin, or None when every installed entry can.

        An installed entry that is not an object, or whose entry_key does not hold a value of the documented shape,
        could be a copy of a plugin that is still installed. Leaving it out would read as no copy, so the whole listing
        is unreadable.
        """

        for number, item in enumerate(self._installed_of(entries), start=1):
            if not isinstance(item, dict):
                return f"installed entry {number} is not an object"
            value = item.get(self.entry_key)
            if not isinstance(value, str) or self.entry_shape.fullmatch(value) is None:
                return f"installed entry {number} has no usable '{self.entry_key}' (expected {self.entry_expected})"
        return None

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

    def enable_remediation(self, pkg: str, copy: Mapping[str, Any] | None = None) -> str:
        raise NotImplementedError

    def unrefreshed_copy_step(self, copy: Mapping[str, Any]) -> str:
        raise NotImplementedError

    def plan_plugin(
        self, plugin: PluginSpec, pinfo: Mapping[str, Any], *, needs_refresh: bool
    ) -> tuple[list[PlannedAction], list[StagedAction]]:
        raise NotImplementedError


def _preferred_claude_copy(entries: list[Any], pkg: str) -> Mapping[str, Any] | None:
    # The copy the Claude Code state reports, as it was before the adapters: a copy whose name part is pkg, preferring
    # the exact id, then the user scope, then an enabled copy. Setup decides from that copy whether it manages it.
    exact_id = f"{pkg}@{pkg}"
    named = [item for item in entries if _name_part(item["id"]) == pkg]
    if not named:
        return None
    return max(
        named,
        key=lambda item: (
            item["id"] == exact_id,
            optional_text(item.get("scope")) == "user",
            bool(item.get("enabled", False)),
        ),
    )


def _claude_copy_note(copy: Mapping[str, Any], plugin_id: str) -> str:
    # Names the copy by its own id, scope, and version, and says which copy setup manages.
    scope = f"{copy['scope']} scope" if copy.get("scope") else "no scope reported"
    version = f"version {copy['version']}" if copy.get("version") else "no version reported"
    state = "enabled" if copy.get("enabled") else "disabled"
    return (
        f"Claude Code copy '{copy['id']}' ({version}, {state}, {scope}) is left as it is: "
        f"setup manages only '{plugin_id}' in the user scope."
    )


class ClaudeAdapter(ClientAdapter):
    """Claude Code: plugins from claude plugin list --json. Setup manages only the name@name copy in the user scope."""

    name = "claude"
    label = "Claude Code"
    entry_key = "id"
    entry_shape = NAME_AT_MARKETPLACE
    entry_expected = "name@marketplace with no whitespace"

    def _named(self, entries: list[Any], pkg: str) -> list[Any]:
        # The removal guard counts a copy whose name differs only in case; refresh and state stay exact.
        return [item for item in entries if _name_part(item["id"]).casefold() == pkg.casefold()]

    def _copy(self, item: Mapping[str, Any]) -> dict[str, Any]:
        return plugin_copy(
            item["id"],
            # A copy that reports no scope is not known to be a user-scoped one: setup would not refresh it.
            optional_text(item.get("scope")),
            item.get("version"),
            item.get("enabled", True),
            optional_path(item.get("projectPath")),
        )

    def copies(self, entries: list[Any], pkg: str) -> list[dict[str, Any]]:
        return [self._copy(item) for item in self._named(entries, pkg)]

    def plugin_state(self, entries: list[Any], pkg: str) -> dict[str, Any]:
        # Reports the copy _preferred_claude_copy picks, whatever its marketplace or scope. plan_plugin decides from
        # that copy whether setup manages it.
        copy = _preferred_claude_copy(entries, pkg)
        if copy is None:
            return {"installed": False, "enabled": False, "version": None, "scope": None}
        return {
            "installed": True,
            "id": copy["id"],
            "enabled": bool(copy.get("enabled", True)),
            "version": optional_text(copy.get("version")),
            "scope": optional_text(copy.get("scope")),
            "install_path": optional_path(copy.get("installPath")),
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

    def enable_remediation(self, pkg: str, copy: Mapping[str, Any] | None = None) -> str:
        if copy is None or self.refreshes(copy, pkg):
            return f"claude plugin enable {pkg}@{pkg} --scope user"
        # Another copy is enabled under the id Claude Code lists it with. Setup enables only the user-scoped copy.
        return f"claude plugin enable {copy['id']}"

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
        if installed and not self.refreshes(pinfo, pkg):
            # The copy listed is not the one setup manages (name@name in the user scope): setup plans no install,
            # update, or enable for it, and records one skip that names it.
            return [_skip(component, _claude_copy_note(pinfo, plugin_id))], []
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
        # Updating a disabled plugin leaves it disabled, so the enable comes after any refresh.
        if installed and not enabled:
            actions.append(
                _command(
                    component,
                    f"Enable Claude Code plugin '{plugin_id}'.",
                    ["claude", "plugin", "enable", plugin_id, "--scope", "user"],
                )
            )
        elif installed and not needs_refresh:
            actions.append(_skip(component, f"Claude Code plugin '{plugin_id}' ({plugin_ver or 'installed'}) is up to date."))
        return actions, []


class AgyAdapter(ClientAdapter):
    """Antigravity (agy): one copy of each plugin, read from agy plugin list --json."""

    name = "agy"
    label = "Antigravity"
    entry_key = "name"
    entry_shape = BARE_NAME
    entry_expected = "a name with no whitespace or @"

    def copies(self, entries: list[Any], pkg: str) -> list[dict[str, Any]]:
        # Antigravity keeps one copy of each plugin. Its name is compared without regard to case, for the removal guard.
        return [
            plugin_copy(item["name"], "user", item.get("version"), item.get("enabled", True), None)
            for item in entries
            if item["name"].casefold() == pkg.casefold()
        ]

    def plugin_state(self, entries: list[Any], pkg: str) -> dict[str, Any]:
        matches = [item for item in entries if item["name"] == pkg]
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
        # Setup reinstalls the one copy whose name is the plugin's name exactly. A copy that differs only in case stays.
        return copy["id"] == pkg

    def install_remediation(self, plugin: PluginSpec) -> str:
        if agy_needs_git_staging(plugin.source):
            return _agy_staged_remediation(plugin, refresh=False)
        return f"agy plugin install {agy_source(plugin)}"

    def upgrade_remediation(self, plugin: PluginSpec) -> str:
        if agy_needs_git_staging(plugin.source):
            return _agy_staged_remediation(plugin, refresh=True)
        return f"agy plugin uninstall {plugin.name} && agy plugin install {agy_source(plugin)}"

    def enable_remediation(self, pkg: str, copy: Mapping[str, Any] | None = None) -> str:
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
    """Codex: plugin state from codex plugin list --json --disable remote_plugin, whose installed and available arrays
    name marketplaces. The plain list is read only when that command exits non-zero."""

    name = "codex"
    label = "Codex"
    entry_key = "pluginId"
    entry_shape = NAME_AT_MARKETPLACE
    entry_expected = "name@marketplace with no whitespace"
    expected_shape = "installed and available lists of objects"
    # The remote plugin catalog is left out: a large catalog download made this list take minutes. A Codex that does
    # not know the feature exits non-zero, and the plain list is read instead.
    list_args = ("plugin", "list", "--json", "--disable", "remote_plugin")
    list_fallback_args = ("plugin", "list", "--json")

    def _entries_of(self, payload: Any) -> Any | None:
        if not isinstance(payload, dict):
            return None
        installed, available = payload.get("installed"), payload.get("available", [])
        if not isinstance(installed, list) or not isinstance(available, list):
            return None
        # Marketplace presence is read from every available entry, so one that is not an object is not skipped.
        if not all(isinstance(item, dict) for item in available):
            return None
        return {"installed": installed, "available": available}

    def _installed_of(self, entries: Any) -> list[Any]:
        return entries["installed"]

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
        entries, error, _command = self.plugin_listing(path, env, findings, listings)
        if entries is None:
            return {}, error
        states: dict[str, dict[str, Any]] = {}
        for spec in specs:
            state = self.plugin_state(entries, spec.name)
            entry = self._stack_entry(entries, spec.name)
            state["install_path"] = (
                _codex_cache_root(_codex_home(env, home), entry.get("marketplaceName"), spec.name, state["version"])
                if entry is not None
                else None
            )
            states[spec.name] = state
        return states, None

    def _stack_entry(self, entries: Any, pkg: str) -> dict[str, Any] | None:
        """Return the installed entry for the stack's own name@name plugin, if Codex lists it."""

        return next((item for item in entries["installed"] if item.get("pluginId") == f"{pkg}@{pkg}"), None)

    def copies(self, entries: Any, pkg: str) -> list[dict[str, Any]]:
        # Codex reports no scope, so every copy is user-scoped, as its plugins table always was. A copy is matched by
        # its plugin id, because Codex's entry need not carry a name. The name part is compared without regard to case,
        # so Agrein@agrein is a copy for the removal guard; refresh and state stay exact.
        return [
            plugin_copy(item["pluginId"], "user", item.get("version"), item.get("enabled", True), None)
            for item in entries["installed"]
            if _name_part(item["pluginId"]).casefold() == pkg.casefold()
        ]

    def plugin_state(self, entries: Any, pkg: str) -> dict[str, Any]:
        marketplaces = {
            str(item["marketplaceName"])
            for item in entries["installed"] + entries["available"]
            if item.get("marketplaceName")
        }
        entry = self._stack_entry(entries, pkg)
        if entry is None:
            return {
                "installed": False,
                "enabled": False,
                "version": None,
                "scope": None,
                "marketplace_present": pkg in marketplaces,
                "install_path": None,
            }
        return {
            "installed": True,
            "enabled": bool(entry.get("enabled", True)),
            "version": optional_text(entry.get("version")),
            "scope": "user",
            "marketplace_present": pkg in marketplaces,
            "install_path": None,
        }

    def refreshes(self, copy: Mapping[str, Any], pkg: str) -> bool:
        # Setup refreshes the name@name entry, whatever its scope (Codex reports none).
        return copy["id"] == f"{pkg}@{pkg}"

    def install_remediation(self, plugin: PluginSpec) -> str:
        return f"codex plugin marketplace add {marketplace_source(plugin)} && codex plugin add {plugin.name}@{plugin.name}"

    def upgrade_remediation(self, plugin: PluginSpec) -> str:
        pkg = plugin.name
        return f"codex plugin marketplace upgrade {pkg} && codex plugin add {pkg}@{pkg}"

    def enable_remediation(self, pkg: str, copy: Mapping[str, Any] | None = None) -> str:
        return f'Enable [plugins."{pkg}@{pkg}"] in $CODEX_HOME/config.toml (~/.codex/config.toml by default) or run: codex plugin add {pkg}@{pkg}'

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


# The one adapter per client. Callers choose an adapter by its name; nothing else spells a client name.
ADAPTERS: dict[str, ClientAdapter] = {
    "codex": CodexAdapter(),
    "claude": ClaudeAdapter(),
    "agy": AgyAdapter(),
}


