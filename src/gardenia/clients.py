"""Agent client adapters: the one place that knows a client's name, its CLI, and its plugin commands.

Callers reach a client only through ADAPTERS, which is keyed by the names in SUPPORTED_CLIENTS. Choosing an
adapter by its name is allowed; spelling a client name as a string literal anywhere else is not, and a test enforces
that. An adapter reads a client's plugin state from what that client's own CLI reports.

A plugin on the release channel reaches a client through gardenia's own directory for that plugin: Codex and Claude Code
register it as a marketplace whose one entry names the release tag, and Antigravity, which reports no source, gets a
record of the tag it was given. due says what a placement needs, for the check and for setup, and plan_channel plans it.
"""

from __future__ import annotations

from dataclasses import dataclass, field, replace
import json
import os
from pathlib import Path
import re
import shlex
from typing import Any, Callable, Literal, Mapping, Sequence

from gardenia.models import (
    DEFAULT_TIMEOUT_SECONDS,
    Finding,
    PLUGIN_LIST_TIMEOUT_SECONDS,
    PlannedAction,
    PluginSpec,
    RELEASE_CHANNEL,
    classify_source,
    extract_version,
    parse_version,
    run_cmd,
    version_lt,
)
from gardenia.releases import Release, release_url, same_repository

# Where gardenia keeps its directory for each plugin, below the user's data directory.
MARKETPLACES = Path("gardenia", "marketplaces")

# Each client's answer to its plugin list, keyed by client name and binary path, so that one client answers once
# per run: (entries, error, command). entries is None when the list could not be read, error says why, and command is
# the plugin list command whose output was read or failed.
PluginListings = dict[tuple[str, str], tuple[list[Any] | None, str | None, str]]
StagedAction = tuple[PlannedAction, PlannedAction, str]


@dataclass
class Steps:
    """A group of setup steps that run in order, and what running them needs."""

    actions: list[PlannedAction] = field(default_factory=list)
    # A clone, the install that reads its checkout, and the plugin: the checkout is made just before the clone.
    staged: list[StagedAction] = field(default_factory=list)
    # Where the commands run. None is the directory gardenia runs in, with its environment.
    cwd: str | None = None
    env: Mapping[str, str] | None = None
    # gardenia's marketplace file, and the text that names no release. When the steps stop before the install, the file
    # goes back to what it held, or to that text, so that it never names a release that was not installed.
    marketplace: tuple[Path, str] | None = None
    # The step that takes the installed copy away. From there the file stays, because the rest of the steps need it.
    removal: PlannedAction | None = None
    # Says whether that step took the copy away although it reported a failure.
    is_removed: Callable[[], bool] = lambda: False
    install: PlannedAction | None = None
    # Plans the group again just before it runs, when an earlier group decides what it has to do.
    replan: Callable[[], Steps] | None = None

    def add(self, action: PlannedAction) -> PlannedAction:
        self.actions.append(action)
        return action


@dataclass(frozen=True)
class Registration:
    """A marketplace as its client reports it: the local directory it is read from, if any, and its source."""

    directory: str | None
    source: str


@dataclass(frozen=True)
class Placement:
    """One plugin on one client: what its channel asks for, and where the installed copy comes from now."""

    plugin: PluginSpec
    state: Mapping[str, Any]
    # gardenia's own directory for the plugin. The client's file in it names the release the client was last given.
    directory: Path
    # The release to install, or None when the plugin's own source is wanted.
    release: Release | None = None
    registration: Registration | None = None
    # The other installed copies that would go away with the plugin's marketplace.
    bystanders: tuple[Mapping[str, Any], ...] = ()


@dataclass(frozen=True)
class Due:
    """What a placement needs, why (a sentence, empty when nothing is wrong), and what keeps setup from doing it."""

    move: Literal["keep", "install", "refresh", "switch"]
    why: str = ""
    # A sentence, and the steps for the user that remove the obstacle, worded to follow "To go on, ".
    blocker: str = ""
    steps: str = ""


def read_json(path: Path) -> Any | None:
    """Return the JSON a file of gardenia's own holds, or None when it is missing or is not JSON."""

    try:
        return json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return None


def json_text(value: Any) -> str:
    return json.dumps(value, indent=2) + "\n"


def _is_same_directory(registered: str | None, path: str) -> bool:
    return registered is not None and os.path.realpath(registered) == os.path.realpath(path)


def _is_release_directory(path: str | None, directory: Path) -> bool:
    """Whether a path is gardenia's directory for a plugin, or the one that it had below another data directory."""

    if path is None:
        return False
    return _is_same_directory(path, str(directory)) or Path(path).parts[-3:] == (*MARKETPLACES.parts, directory.name)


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


def _write(component: str, description: str, path: Path, text: str) -> PlannedAction:
    return PlannedAction(kind="write_file", component=component, description=description, path=str(path), text=text)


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
    # The file in gardenia's directory for a plugin that names the release this client was last given.
    release_file = ""
    # What a check says about switching a plugin that is installed in this client.
    switch_warning = ""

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
        cwd: str | None = None,
    ) -> tuple[dict[str, dict[str, Any]], str | None]:
        """Return the stack-wide state of each spec (one entry per plugin), and the error that stopped the read."""

        entries, error, _command = self.plugin_listing(path, env, findings, listings, cwd)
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
        cwd: str | None = None,
    ) -> tuple[list[Any] | None, str | None, str | None]:
        """Return (entries, error, command) for the client's plugin list, read once per listings cache."""

        if path is None:
            return None, "not-on-path", None
        key = (self.name, path)
        if listings is not None and key in listings:
            return listings[key]
        result = self._list_plugins(path, env, findings, cwd)
        if listings is not None:
            listings[key] = result
        return result

    def failed_listing_command(self, path: str | None, listings: PluginListings | None) -> str | None:
        """The plugin list command whose output could not be read, or None when the list was read or never ran."""

        if path is None or listings is None:
            return None
        found = listings.get((self.name, path))
        return found[2] if found is not None and found[1] is not None else None

    def _read_list(
        self,
        path: str,
        args: tuple[str, ...],
        fallback_args: tuple[str, ...] | None,
        what: str,
        *,
        env: Mapping[str, str],
        cwd: str | None,
        findings: list[Finding],
    ) -> tuple[Any, str | None, str]:
        """Run one of the client's list commands once, returning (payload, None, command), or (None, error, command) and a finding.

        The command is the one whose output was read. A non-zero exit on args runs fallback_args once instead. A
        timeout is not retried, so a list that hangs is unreadable at once.
        """

        try:
            result = run_cmd([path, *args], cwd=cwd, timeout=PLUGIN_LIST_TIMEOUT_SECONDS, env=env)
            if not result.ok and result.returncode is not None and fallback_args is not None:
                args = fallback_args
                result = run_cmd([path, *args], cwd=cwd, timeout=PLUGIN_LIST_TIMEOUT_SECONDS, env=env)
        except UnicodeDecodeError as exc:
            command = " ".join([self.name, *args])
            findings.append(self._unreadable(command, f"Could not decode the output of '{command}': {exc}"))
            return None, str(exc), command
        command = " ".join([self.name, *args])
        if not result.ok:
            detail = result.stderr.strip() or result.stdout.strip() or f"exit code {result.returncode}"
            findings.append(self._unreadable(command, f"Could not list {self.label} {what} via '{command}': {detail}"))
            return None, detail, command
        try:
            return json.loads(result.stdout), None, command
        except json.JSONDecodeError as exc:
            findings.append(self._unreadable(command, f"Invalid JSON returned by '{command}': {exc}"))
            return None, str(exc), command

    def _unreadable(self, command: str, message: str) -> Finding:
        return Finding(scope="host", severity="error", component=self.name, message=message, remediation=command)

    def _list_plugins(
        self,
        path: str,
        env: Mapping[str, str],
        findings: list[Finding],
        cwd: str | None,
    ) -> tuple[list[Any] | None, str | None, str]:
        """Read the client's plugin list, returning (entries, None, command), or (None, error, command) and a finding."""

        payload, error, command = self._read_list(
            path, self.list_args, self.list_fallback_args, "plugins", env=env, cwd=cwd, findings=findings
        )
        if error is not None:
            return None, error, command
        entries = self._entries_of(payload)
        if entries is None:
            msg = f"Unexpected JSON structure from '{command}' (expected {self.expected_shape})."
            findings.append(self._unreadable(command, msg))
            return None, msg, command
        problem = self._unreadable_entry(entries)
        if problem is not None:
            msg = f"Could not read {self.label} plugins via '{command}': {problem}."
            findings.append(self._unreadable(command, msg))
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

    def outside_projects(self, env: Mapping[str, str]) -> tuple[str | None, Mapping[str, str]]:
        """Return the directory and environment in which the client sees only the user's own configuration."""

        return None, env

    def has_files(self, directory: Path) -> bool:
        """Whether gardenia's directory for a plugin holds a file for this client."""

        return os.path.exists(directory / self.release_file)

    def hints_at_release(self, entries: Any, directory: Path) -> bool:
        """Whether the plugin list alone suggests that a plugin comes from gardenia's directory for it.

        It is for a directory that gardenia does not find, because it is gone or the user's data directory has changed.
        """

        return False

    def read_registrations(
        self, path: str, *, env: Mapping[str, str], cwd: str | None, findings: list[Finding]
    ) -> tuple[dict[str, Registration] | None, str]:
        """Return (registered marketplaces by name, command); the first is None, with a finding, when they are unreadable."""

        return {}, ""

    def bystanders(self, entries: Any, pkg: str) -> tuple[Mapping[str, Any], ...]:
        """Return the installed copies that go away with the plugin's marketplace, apart from the one setup manages."""

        return ()

    def broken_releases(self, error: str, root: Path) -> dict[str, Path]:
        """Return the directories of gardenia's, by plugin, that are why the client could not list its plugins.

        root holds gardenia's directories now. A broken one can also be below another data directory.
        """

        return {}

    def plan_repair(self, pkg: str, directory: Path) -> PlannedAction:
        """Plan the file that lets the client list its plugins again, for a plugin that broken_releases names."""

        raise NotImplementedError

    def unregister_command(self, pkg: str) -> str:
        """Return the command that lets the client list its plugins again when that file cannot be written."""

        raise NotImplementedError

    def recorded_release(self, directory: Path) -> Release | None:
        """Return the release that gardenia's file for this client names."""

        raise NotImplementedError

    def registered_channel(self, at: Placement) -> str | None:
        """Return "release" when the plugin comes from gardenia's directory, "other" when not, None when from nowhere."""

        raise NotImplementedError

    def has_copy(self, at: Placement) -> bool:
        """Whether the client lists the copy that setup manages."""

        return bool(at.state.get("installed"))

    def due(self, at: Placement) -> Due | None:
        """Say what brings a placement to its channel. None means the release channel has no part in it."""

        raise NotImplementedError

    def resumed(self, at: Placement) -> Placement | None:
        """Return the placement that a stopped switch was making, when it can be finished without the newest tag."""

        return None

    def plan_channel(self, at: Placement, *, needs_refresh: bool) -> Steps:
        """Plan the steps for a placement. needs_refresh is for a plugin that the release channel has no part in."""

        raise NotImplementedError

    def _subject(self, at: Placement) -> str:
        return f"Plugin '{at.plugin.name}' in client '{self.name}'"

    def _release_gap(self, at: Placement, recorded: Release | None) -> str:
        """Say how the installed copy differs from the wanted release, or nothing when it does not."""

        assert at.release is not None
        version, tag = at.state.get("version"), at.release.tag
        older = version_lt(version, tag)
        if older is not None and parse_version(version) != parse_version(tag):
            return f"{self._subject(at)} is {version}, {'older' if older else 'newer'} than its release {tag}."
        # A copy whose version cannot be compared is at the release that gardenia last installed.
        if recorded is None:
            return f"{self._subject(at)} has no record of its release {tag}."
        if recorded.tag != tag:
            return f"{self._subject(at)} was last set up from {recorded.tag}, not from its release {tag}."
        return ""

    def _blocked(self, at: Placement, due: Due) -> Steps:
        skip = f"Skipping {self.name} plugin '{at.plugin.name}'. {due.why} {due.blocker}"
        return Steps([_skip(f"{self.name}:{at.plugin.name}", f"{skip} To go on, {due.steps}, then run 'gardenia host setup' again.")])


class MarketplaceAdapter(ClientAdapter):
    """A client that installs a plugin from a marketplace registered under the plugin's name.

    For the release channel that marketplace is gardenia's directory for the plugin. The client reads it in place, so
    moving to the next release means rewriting the tag in it. Neither client changes the source of a marketplace that
    is already registered, so a change of channel removes the marketplace and adds it again.
    """

    # The environment variable that moves the client's configuration directory.
    home_variable = ""
    marketplace_list_args = ("plugin", "marketplace", "list", "--json")
    # The file beside the marketplace that notes a switch until it is finished.
    switch_file = ""

    def has_files(self, directory: Path) -> bool:
        return super().has_files(directory) or os.path.exists(directory / self.switch_file)

    def outside_projects(self, env: Mapping[str, str]) -> tuple[str | None, Mapping[str, str]]:
        # Both clients merge the settings of the project they run in: they list that project's enabled state, and Claude
        # Code's marketplace remove also edits the project's settings.
        configured = env.get(self.home_variable, "")
        if configured and not os.path.isabs(configured):
            env = {**env, self.home_variable: os.path.abspath(configured)}
        return os.sep, env

    def read_registrations(
        self, path: str, *, env: Mapping[str, str], cwd: str | None, findings: list[Finding]
    ) -> tuple[dict[str, Registration] | None, str]:
        payload, error, command = self._read_list(
            path, self.marketplace_list_args, None, "marketplaces", env=env, cwd=cwd, findings=findings
        )
        if error is not None:
            return None, command
        entries = self._marketplaces_of(payload)
        if not isinstance(entries, list) or not all(
            isinstance(item, dict) and isinstance(item.get("name"), str) for item in entries
        ):
            message = f"Unexpected JSON structure from '{command}' (expected a list of named marketplaces)."
            findings.append(self._unreadable(command, message))
            return None, command
        return {item["name"]: self._registration(item) for item in entries}, command

    def _marketplaces_of(self, payload: Any) -> Any:
        raise NotImplementedError

    def _registration(self, item: Mapping[str, Any]) -> Registration:
        raise NotImplementedError

    def _marketplace_text(self, pkg: str, release: Release | None) -> str:
        """Return the marketplace file that offers the plugin at a release, or offers nothing."""

        raise NotImplementedError

    def recorded_release(self, directory: Path) -> Release | None:
        payload = read_json(directory / self.release_file)
        try:
            source = payload["plugins"][0]["source"]
            url, tag = source["url"], source["ref"]
        except (KeyError, IndexError, TypeError):
            return None
        return Release(url, tag) if isinstance(url, str) and isinstance(tag, str) else None

    def registered_channel(self, at: Placement) -> str | None:
        if at.registration is None:
            return None
        return RELEASE_CHANNEL if self._is_released(at) else "other"

    def _is_ours(self, at: Placement) -> bool:
        """Whether the registered marketplace is gardenia's directory for the plugin."""

        return at.registration is not None and _is_same_directory(at.registration.directory, str(at.directory))

    def _is_released(self, at: Placement) -> bool:
        """Whether it is that directory, or the one that gardenia had below another data directory."""

        return at.registration is not None and _is_release_directory(at.registration.directory, at.directory)

    def _is_own_source(self, at: Placement) -> bool:
        """Whether the registered marketplace is the plugin's own source, as a switch to the default branch leaves it."""

        assert at.registration is not None
        source = marketplace_source(at.plugin)
        if classify_source(source) == "local":
            return _is_same_directory(at.registration.directory, source)
        return same_repository(release_url(at.registration.source), release_url(source))

    def due(self, at: Placement) -> Due | None:
        due = self._channel_due(at)
        if self._unfinished_switch(at) is None or (due is not None and due.move == "switch"):
            return due
        return self._unfinished_due(at, due)

    def resumed(self, at: Placement) -> Placement | None:
        # gardenia's file names the release that the switch was to install, as long as the source is still the same.
        recorded = self.recorded_release(at.directory)
        if self._unfinished_switch(at) is None or recorded is None:
            return None
        return replace(at, release=recorded) if same_repository(recorded.url, release_url(at.plugin.source)) else None

    def _unfinished_due(self, at: Placement, due: Due | None) -> Due | None:
        """Say what finishes a switch that stopped after the marketplace was changed. due is what is wanted otherwise."""

        raise NotImplementedError

    def _channel_due(self, at: Placement) -> Due | None:
        registration, released = at.registration, self._is_released(at)
        if at.release is None and not released:
            # The release channel has no part in the plugin, unless a switch back from it stopped at a source that has
            # been corrected since.
            if registration is None or self._unfinished_switch(at) is None or self._is_own_source(at):
                return None
        unmanaged = self._unmanaged(at)
        if unmanaged is not None:
            return unmanaged
        recorded = self.recorded_release(at.directory)
        installed = bool(at.state.get("installed"))
        why = ""
        if at.release is None and released:
            given = f" at {recorded.tag}" if recorded else ""
            why = f"{self._subject(at)} is still registered to gardenia's release marketplace{given}, not to {at.plugin.source}."
        elif registration is not None and at.release is None:
            why = f"{self._subject(at)} is registered to {registration.source}, not to {at.plugin.source}."
        elif registration is not None and not self._is_ours(at):
            why = f"{self._subject(at)} is registered to {registration.source}, not to its release {at.release.tag}."
        elif installed and registration is None:
            why = f"{self._subject(at)} has no registered marketplace, so it does not follow its release {at.release.tag}."
        elif installed and recorded is not None and not same_repository(recorded.url, at.release.url):
            why = f"{self._subject(at)} is a release of {recorded.url}, not of {at.release.url}."
        if why:
            blocker, steps = self._switch_blocker(at)
            return Due("switch", why, blocker, steps)
        if not installed:
            return Due("install")
        gap = self._release_gap(at, recorded)
        if not gap:
            return Due("keep")
        blocker, steps = self._refresh_blocker(at)
        return Due("refresh", gap, blocker, steps)

    def _unmanaged(self, at: Placement) -> Due | None:
        """Say why setup leaves the listed copy alone, when it is not the copy that setup manages."""

        return None

    def _switch_blocker(self, at: Placement) -> tuple[str, str]:
        """Return why the marketplace must not be removed, and what the user can do, or two empty strings."""

        source = marketplace_source(at.plugin)
        if at.release is None and not self._registers(source):
            return (
                f"Setup does not switch it, because {self.label} cannot register '{source}' as a marketplace.",
                "give the plugin a 'source' that it can, such as user@host:path or an https URL that ends in .git",
            )
        # A marketplace that is gone already takes nothing with it.
        if at.bystanders and at.registration is not None:
            names = ", ".join(self._copy_label(copy) for copy in at.bystanders)
            steps = " and ".join(self._uninstall_step(copy) for copy in at.bystanders)
            return (
                f"Setup does not switch it, because removing its marketplace would also remove {names}, which setup "
                "does not manage.",
                steps,
            )
        return self._refresh_blocker(at)

    def _refresh_blocker(self, at: Placement) -> tuple[str, str]:
        """Return why a new release must not be installed over the copy, and what the user can do, or two empty strings."""

        return "", ""

    def _registers(self, source: str) -> bool:
        """Whether the client can register a source as a marketplace, as far as the form of the source tells."""

        return not source.startswith("file://")

    def _copy_label(self, copy: Mapping[str, Any]) -> str:
        return f"'{copy['id']}'"

    def _uninstall_step(self, copy: Mapping[str, Any]) -> str:
        raise NotImplementedError

    def _origin(self, at: Placement) -> dict[str, Any]:
        """Say where the plugin comes from now: what is registered, and the release if that is gardenia's directory."""

        recorded = self.recorded_release(at.directory) if self._is_ours(at) else None
        return {
            "source": at.registration.source if at.registration is not None else None,
            "release": [recorded.url, recorded.tag] if recorded is not None else None,
        }

    def _switch_note(self, at: Placement) -> Mapping[str, Any] | None:
        """Return the note that a switch keeps from before its first step until its last one."""

        note = read_json(at.directory / self.switch_file)
        return note if isinstance(note, dict) and isinstance(note.get("disabled"), bool) else None

    def _unfinished_switch(self, at: Placement) -> Mapping[str, Any] | None:
        """Return the note of a switch that stopped, unless it stopped before it took the plugin away."""

        note = self._switch_note(at)
        untouched = note is not None and self.has_copy(at) and note.get("from") == self._origin(at)
        return None if untouched else note

    def _unfinished_why(self, at: Placement) -> str:
        return f"{self._subject(at)} is not installed, because an earlier switch stopped halfway."

    def _start_switch(self, steps: Steps, at: Placement, *, disabled: bool) -> None:
        """Note what a switch takes away, for the run that finishes the switch if this one stops.

        While the plugin still comes from where the note says, nothing was taken away. A run that goes on with a stopped
        switch leaves that out, because the plugin is gone, or was installed again, by then.
        """

        pkg = at.plugin.name
        note = {"disabled": disabled, "from": None if self._unfinished_switch(at) is not None else self._origin(at)}
        what = f"Note that {self.label} plugin '{pkg}@{pkg}' is being switched."
        steps.add(_write(f"{self.name}:{pkg}", what, at.directory / self.switch_file, json_text(note)))

    def _end_switch(self, steps: Steps, at: Placement) -> None:
        """Clear the note of a switch, if there is one by now."""

        pkg, path = at.plugin.name, at.directory / self.switch_file
        if self._switch_note(at) is not None or any(action.path == str(path) for action in steps.actions):
            what = f"Clear the note of a switch of {self.label} plugin '{pkg}@{pkg}'."
            steps.add(_write(f"{self.name}:{pkg}", what, path, json_text({})))

    def _add_marketplace_file(self, steps: Steps, at: Placement) -> None:
        """Point gardenia's marketplace at the wanted release, if one is wanted."""

        if at.release is None:
            return
        pkg, path = at.plugin.name, at.directory / self.release_file
        steps.marketplace = (path, self._marketplace_text(pkg, None))
        steps.add(
            _write(
                f"{self.name}:{pkg}",
                f"Point gardenia's {self.label} marketplace for '{pkg}' at release {at.release.tag} of {at.release.url}.",
                path,
                self._marketplace_text(pkg, at.release),
            )
        )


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


# The https addresses that Claude Code clones. It takes any other one for the address of a marketplace.json file, as its
# CLI reference says under plugin marketplace add (https://code.claude.com/docs/en/plugins/cli-reference).
CLAUDE_CLONED_URL = re.compile(r"https://(?:(?:[^/@]+@)?git(?:hub|lab)\.com/.+|.+\.git(?:#.+)?|.+/_git/.+)")


def _at_release(at: Placement) -> str:
    return f" {at.release.tag}" if at.release is not None else ""


def _claude_copy_note(copy: Mapping[str, Any], plugin_id: str) -> str:
    # Names the copy by its own id, scope, and version, and says which copy setup manages.
    scope = f"{copy['scope']} scope" if copy.get("scope") else "no scope reported"
    version = f"version {copy['version']}" if copy.get("version") else "no version reported"
    state = "enabled" if copy.get("enabled") else "disabled"
    return (
        f"Claude Code copy '{copy['id']}' ({version}, {state}, {scope}) is left as it is: "
        f"setup manages only '{plugin_id}' in the user scope."
    )


class ClaudeAdapter(MarketplaceAdapter):
    """Claude Code: plugins from claude plugin list --json. Setup manages only the name@name copy in the user scope."""

    name = "claude"
    label = "Claude Code"
    entry_key = "id"
    entry_shape = NAME_AT_MARKETPLACE
    entry_expected = "name@marketplace with no whitespace"
    home_variable = "CLAUDE_CONFIG_DIR"
    release_file = ".claude-plugin/marketplace.json"
    switch_file = "claude.json"
    switch_warning = "The switch deletes the plugin's saved options and data."

    def hints_at_release(self, entries: list[Any], directory: Path) -> bool:
        # Claude Code reports a load error for a plugin whose marketplace directory is gone, and not which directory.
        return any(item["id"] == f"{directory.name}@{directory.name}" and item.get("errors") for item in entries)

    def _registers(self, source: str) -> bool:
        if source.startswith("https://"):
            return CLAUDE_CLONED_URL.fullmatch(source) is not None
        return super()._registers(source) and not source.startswith("ssh://")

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

    def _marketplaces_of(self, payload: Any) -> Any:
        return payload

    def _registration(self, item: Mapping[str, Any]) -> Registration:
        directory = optional_path(item.get("path"))
        source = optional_text(item.get("repo")) or optional_text(item.get("url")) or directory or "another source"
        ref = optional_text(item.get("ref"))
        return Registration(directory, f"{source} at {ref}" if ref else source)

    def _marketplace_text(self, pkg: str, release: Release | None) -> str:
        source = {"source": "url", "url": release.url, "ref": release.tag} if release else None
        return json_text(
            {
                "name": pkg,
                "description": f"The release of {pkg} that gardenia host setup installs.",
                "owner": {"name": "gardenia"},
                "plugins": [{"name": pkg, "source": source}] if source else [],
            }
        )

    def bystanders(self, entries: list[Any], pkg: str) -> tuple[Mapping[str, Any], ...]:
        # Removing a marketplace uninstalls every plugin from it, in every scope and in every project.
        copies = (self._copy(item) for item in entries if item["id"].partition("@")[2] == pkg)
        return tuple(copy for copy in copies if not self.refreshes(copy, pkg))

    def _copy_label(self, copy: Mapping[str, Any]) -> str:
        scope = f"{copy['scope']} scope" if copy["scope"] else "no scope reported"
        return f"'{copy['id']}' ({scope}{', in ' + copy['project_path'] if copy['project_path'] else ''})"

    def _uninstall_step(self, copy: Mapping[str, Any]) -> str:
        scope, identifier = copy["scope"], copy["id"]
        if scope not in ("user", "project", "local"):
            return f"remove the copy of {identifier} with {scope + ' scope' if scope else 'no reported scope'} yourself"
        step = f"run 'claude plugin uninstall {identifier} --scope {scope}'"
        return step if scope == "user" else f"{step} in {copy['project_path'] or 'the project that uses it'}"

    def _unmanaged(self, at: Placement) -> Due | None:
        pkg, state = at.plugin.name, at.state
        if not state.get("installed") or self.refreshes(state, pkg):
            return None
        listed = {"project_path": None, **state}
        copy = next((c for c in at.bystanders if (c["id"], c["scope"]) == (state["id"], state["scope"])), listed)
        note = _claude_copy_note(state, f"{pkg}@{pkg}")
        return Due("keep", note, "It does not follow the plugin's channel.", self._uninstall_step(copy))

    def has_copy(self, at: Placement) -> bool:
        return bool(at.state.get("installed")) and self.refreshes(at.state, at.plugin.name)

    def _managed(self, at: Placement) -> Placement:
        # An unfinished switch has removed the copy that setup manages, so another copy that is listed now is not it.
        if not self.has_copy(at) and self._unfinished_switch(at) is not None:
            return replace(at, state={"installed": False, "enabled": False, "version": None, "scope": None})
        return at

    def due(self, at: Placement) -> Due | None:
        return super().due(self._managed(at))

    def _unfinished_due(self, at: Placement, due: Due | None) -> Due | None:
        if not at.state.get("installed"):
            return Due("install", self._unfinished_why(at))
        # The plugin went with its marketplace, so a copy that is listed was installed again, which enables it. (Not if
        # the run was killed just before the removal. A changed source is the one switch that this can go wrong for.)
        note = self._unfinished_switch(at)
        if note is not None and note["disabled"] and (due is None or not due.why):
            found = "is enabled, but was disabled" if at.state.get("enabled") else "is disabled, as it was"
            return Due("keep", f"{self._subject(at)} {found} before a switch that stopped halfway.")
        return due

    def plan_channel(self, at: Placement, *, needs_refresh: bool) -> Steps:
        at = self._managed(at)
        pkg = at.plugin.name
        component, plugin_id = f"claude:{pkg}", f"{pkg}@{pkg}"
        due = self.due(at)
        if due is not None and due.blocker:
            return self._blocked(at, due)
        installed = bool(at.state.get("installed"))
        enabled = bool(at.state.get("enabled"))
        switching = due is not None and due.move == "switch"
        # A switch removes the plugin, and with it the disabled state. Both are noted first, for the run that finishes a
        # switch that stopped. A copy that such a switch installed is enabled, whatever the plugin was before it.
        unfinished = self._unfinished_switch(at)
        stays_disabled = unfinished is not None and unfinished["disabled"]
        if switching and installed:
            stays_disabled = stays_disabled or not enabled
        steps = Steps()
        if due is None or (due.move == "keep" and at.release is None):
            # The release channel has no part in the plugin, apart from what an unfinished switch left to do.
            state = {**at.state, "enabled": enabled or stays_disabled}
            steps.actions, _staged = self.plan_plugin(at.plugin, state, needs_refresh=needs_refresh)
        else:
            if due.move != "keep":
                if unfinished is not None or switching:
                    self._start_switch(steps, at, disabled=stays_disabled)
                self._add_marketplace_file(steps, at)
            if switching:
                steps.removal = steps.add(self._removal(at))
            if switching or at.registration is None:
                source = str(at.directory) if at.release is not None else marketplace_source(at.plugin)
                steps.add(
                    _command(component, f"Register Claude Code marketplace '{source}'.", ["claude", "plugin", "marketplace", "add", source])
                )
            elif due.move != "keep":
                steps.add(
                    _command(component, f"Refresh Claude Code marketplace '{pkg}'.", ["claude", "plugin", "marketplace", "update", pkg])
                )
            if switching or not installed:
                steps.install = steps.add(
                    _command(
                        component,
                        f"Install Claude Code user plugin '{plugin_id}'{_at_release(at)}.",
                        ["claude", "plugin", "install", plugin_id, "--scope", "user"],
                    )
                )
            elif due.move == "refresh":
                steps.install = steps.add(
                    _command(
                        component,
                        f"Move Claude Code user plugin '{plugin_id}' to its release{_at_release(at)}.",
                        ["claude", "plugin", "update", plugin_id, "--scope", "user"],
                    )
                )
        if stays_disabled and (enabled or switching or not installed):
            steps.add(
                _command(
                    component,
                    f"Disable Claude Code plugin '{plugin_id}' again, as it was before the switch.",
                    ["claude", "plugin", "disable", plugin_id, "--scope", "user"],
                )
            )
        elif due is not None and installed and not enabled and not stays_disabled:
            steps.add(
                _command(
                    component,
                    f"Enable Claude Code plugin '{plugin_id}'.",
                    ["claude", "plugin", "enable", plugin_id, "--scope", "user"],
                )
            )
        if not steps.actions:
            steps.add(_skip(component, f"Claude Code plugin '{plugin_id}' is at its release{_at_release(at)}."))
        self._end_switch(steps, at)
        return steps

    def _removal(self, at: Placement) -> PlannedAction:
        pkg = at.plugin.name
        component, plugin_id = f"claude:{pkg}", f"{pkg}@{pkg}"
        loss = "and deletes the plugin's saved options and data"
        if at.registration is None:
            return _command(
                component,
                f"Uninstall Claude Code plugin '{plugin_id}', whose marketplace is gone. Claude Code removes the plugin {loss}.",
                ["claude", "plugin", "uninstall", plugin_id, "--scope", "user"],
            )
        consequence = f" With it, Claude Code uninstalls '{plugin_id}' {loss}." if at.state.get("installed") else ""
        return _command(
            component,
            f"Remove Claude Code marketplace '{pkg}' ({at.registration.source}) to change its source.{consequence}",
            ["claude", "plugin", "marketplace", "remove", pkg],
        )


class AgyAdapter(ClientAdapter):
    """Antigravity (agy): one copy of each plugin, read from agy plugin list --json."""

    name = "agy"
    label = "Antigravity"
    entry_key = "name"
    entry_shape = BARE_NAME
    entry_expected = "a name with no whitespace or @"
    release_file = "agy.json"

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

    def recorded_release(self, directory: Path) -> Release | None:
        payload = read_json(directory / self.release_file)
        url, tag = (payload.get("url"), payload.get("tag")) if isinstance(payload, dict) else (None, None)
        return Release(url, tag) if isinstance(url, str) and isinstance(tag, str) else None

    def _stopped_move(self, at: Placement) -> str | None:
        """Return the move whose install was noted but not recorded, because setup stopped in between."""

        payload = read_json(at.directory / self.release_file)
        return optional_text(payload.get("installing")) if isinstance(payload, dict) else None

    def _record(self, release: Release | None) -> dict[str, Any]:
        return {"url": release.url, "tag": release.tag} if release is not None else {}

    def registered_channel(self, at: Placement) -> str | None:
        if not at.state.get("installed"):
            return None
        return RELEASE_CHANNEL if self.recorded_release(at.directory) is not None else "other"

    def due(self, at: Placement) -> Due | None:
        recorded, stopped = self.recorded_release(at.directory), self._stopped_move(at)
        if at.release is None and recorded is None and not stopped:
            return None
        if not at.state.get("installed"):
            return Due("install")
        if at.release is None:
            if stopped or recorded is None:
                why = f"may be at a release, not at {at.plugin.source}, because an install of it stopped."
            else:
                why = f"is still at release {recorded.tag}, not at {at.plugin.source}."
            return Due("switch", f"{self._subject(at)} {why}")
        if recorded is None:
            return Due("switch", f"{self._subject(at)} has no record of a release, so it may not be {at.release.tag}.")
        if not same_repository(recorded.url, at.release.url):
            return Due("switch", f"{self._subject(at)} is a release of {recorded.url}, not of {at.release.url}.")
        why = self._release_gap(at, recorded)
        if stopped and not why:
            why = f"{self._subject(at)} may not be at its release {at.release.tag}, because an install of it stopped."
        if not why:
            return Due("keep")
        # Going back on a switch that stopped is a switch too, which keeps a disabled plugin disabled.
        return Due("switch" if stopped == "switch" else "refresh", why)

    def plan_channel(self, at: Placement, *, needs_refresh: bool) -> Steps:
        pkg = at.plugin.name
        component = f"agy:{pkg}"
        due = self.due(at)
        if due is None:
            return Steps(*self.plan_plugin(at.plugin, at.state, needs_refresh=needs_refresh))
        disabled = bool(at.state.get("installed")) and not at.state.get("enabled")
        steps = Steps()
        if due.move != "keep":
            # Antigravity installs over the copy it has, so the plugin is never gone, not even when the install fails.
            self._add_install(steps, at, due.move)
        if disabled:
            verb = "disable" if due.move == "switch" else "enable"
            again = " again, as it was before the switch" if due.move == "switch" else ""
            steps.add(
                _command(component, f"{verb.capitalize()} Antigravity plugin '{pkg}'{again}.", ["agy", "plugin", verb, pkg])
            )
        if due.move != "keep":
            # Last, so that a run that stops before it is started over by the next one.
            what = f"Record that Antigravity plugin '{pkg}' is at {f'release {at.release.tag}' if at.release else 'no release'}."
            steps.add(_write(component, what, at.directory / self.release_file, json_text(self._record(at.release))))
        if not steps.actions:
            steps.add(_skip(component, f"Antigravity plugin '{pkg}' is at its release{_at_release(at)}."))
        return steps

    def _add_install(self, steps: Steps, at: Placement, move: str) -> None:
        pkg = at.plugin.name
        component = f"agy:{pkg}"
        if at.release is None and not agy_needs_git_staging(at.plugin.source):
            url = agy_source(at.plugin)
            self._add_note(steps, at, move)
            steps.add(_command(component, f"Install Antigravity plugin '{pkg}' from {url}.", ["agy", "plugin", "install", url]))
            return
        stage = "<temporary checkout>/repo"
        source = agy_git_clone_url(at.plugin) if at.release is None else at.release.url
        branch = [] if at.release is None else ["--branch", at.release.tag]
        clone = steps.add(
            _command(
                component,
                f"Shallow-clone{_at_release(at)} of the source for Antigravity plugin '{pkg}' into a temporary checkout."
                if at.release is not None
                else f"Shallow-clone the source for Antigravity plugin '{pkg}' into a temporary checkout.",
                ["git", "clone", "--depth", "1", *branch, source, stage],
            )
        )
        self._add_note(steps, at, move)
        install = steps.add(
            _command(component, f"Install Antigravity plugin '{pkg}' from the temporary checkout.", ["agy", "plugin", "install", stage])
        )
        steps.staged.append((clone, install, pkg))

    def _add_note(self, steps: Steps, at: Placement, move: str) -> None:
        """Note that the next step may replace the copy, beside the release that the copy has until then.

        Antigravity does not say where a plugin comes from, so nothing else shows that an install that stopped did that.
        """

        pkg, path = at.plugin.name, at.directory / self.release_file
        note = {**self._record(self.recorded_release(at.directory)), "installing": move}
        steps.add(_write(f"agy:{pkg}", f"Note that Antigravity plugin '{pkg}' is being installed.", path, json_text(note)))


class CodexAdapter(MarketplaceAdapter):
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
    home_variable = "CODEX_HOME"
    release_file = ".agents/plugins/marketplace.json"
    switch_file = "codex.json"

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
        cwd: str | None = None,
    ) -> tuple[dict[str, dict[str, Any]], str | None]:
        entries, error, _command = self.plugin_listing(path, env, findings, listings, cwd)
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

    def _marketplaces_of(self, payload: Any) -> Any:
        return payload.get("marketplaces") if isinstance(payload, dict) else None

    def _registration(self, item: Mapping[str, Any]) -> Registration:
        registered = item.get("marketplaceSource")
        source = optional_path(registered.get("source")) if isinstance(registered, dict) else None
        local = isinstance(registered, dict) and registered.get("sourceType") == "local"
        return Registration(source if local else None, source or "another source")

    def _marketplace_text(self, pkg: str, release: Release | None) -> str:
        # Codex lists an installed plugin only while its marketplace names it, so the entry stays without a release, as
        # one that cannot be installed.
        entry = {
            "name": pkg,
            "source": {"source": "url", "url": release.url, "ref": release.tag}
            if release
            else {"source": "local", "path": "./no-release"},
            "policy": {"installation": "AVAILABLE" if release else "NOT_AVAILABLE", "authentication": "ON_INSTALL"},
            "category": "Productivity",
        }
        return json_text({"name": pkg, "plugins": [entry]})

    def hints_at_release(self, entries: Any, directory: Path) -> bool:
        # An installed entry names its marketplace in the same form as the marketplace list.
        entry = self._stack_entry(entries, directory.name) or {}
        return _is_release_directory(self._registration(entry).directory, directory)

    def broken_releases(self, error: str, root: Path) -> dict[str, Path]:
        # Codex lists no plugin at all while the file of any registered directory is missing or invalid. Its error has a
        # line for each of them: the marketplace name in backticks, then the directory, with symbolic links resolved.
        broken: dict[str, Path] = {}
        for line in error.splitlines():
            named = re.search(r"`([^`/]+)`", line)
            found = re.search(rf"(?<!\S)/.*/{re.escape(named[1])}(?=[\s:]|$)", line) if named is not None else None
            if named is None or found is None or not _is_release_directory(found[0], root / named[1]):
                continue
            if not self._is_intact(named[1], Path(found[0])):
                broken[named[1]] = Path(found[0])
        return broken

    def _is_intact(self, pkg: str, directory: Path) -> bool:
        """Whether gardenia's file is as gardenia writes it. Codex then refuses it for a reason that no new file removes."""

        try:
            text = (directory / self.release_file).read_text(encoding="utf-8")
        except (OSError, ValueError):
            return False
        return text == self._marketplace_text(pkg, self.recorded_release(directory))

    def plan_repair(self, pkg: str, directory: Path) -> PlannedAction:
        return _write(
            f"codex:{pkg}",
            f"Restore gardenia's Codex marketplace for '{pkg}', without which Codex cannot list any plugin. Then run "
            "'gardenia host setup' again for the plugins themselves.",
            directory / self.release_file,
            self._marketplace_text(pkg, None),
        )

    def unregister_command(self, pkg: str) -> str:
        return f"codex plugin marketplace remove {pkg}"

    def bystanders(self, entries: Any, pkg: str) -> tuple[Mapping[str, Any], ...]:
        # Codex keeps the files of a plugin whose marketplace is removed, but no longer lists or loads the plugin.
        return tuple(
            plugin_copy(item["pluginId"], "user", item.get("version"), item.get("enabled", True), None)
            for item in entries["installed"]
            if item["pluginId"].partition("@")[2] == pkg and item["pluginId"] != f"{pkg}@{pkg}"
        )

    def _uninstall_step(self, copy: Mapping[str, Any]) -> str:
        return f"run 'codex plugin remove {copy['id']}'"

    def _refresh_blocker(self, at: Placement) -> tuple[str, str]:
        if not at.state.get("installed") or at.state.get("enabled"):
            return "", ""
        plugin_id = f"{at.plugin.name}@{at.plugin.name}"
        return (
            f"Setup leaves it, because it is disabled and 'codex plugin add {plugin_id}', the only command that "
            "installs another version, would enable it.",
            f"set enabled = true under [plugins.\"{plugin_id}\"] in $CODEX_HOME/config.toml (~/.codex/config.toml by default)",
        )

    def _may_hide_copy(self, at: Placement) -> bool:
        """Whether Codex may hold a release that it does not list, because the marketplace was removed by hand."""

        return at.registration is None and self.recorded_release(at.directory) is not None

    def _channel_due(self, at: Placement) -> Due | None:
        due = super()._channel_due(at)
        return Due("install") if due is None and self._may_hide_copy(at) else due

    def _unfinished_due(self, at: Placement, due: Due | None) -> Due | None:
        if not at.state.get("installed"):
            return Due("install", self._unfinished_why(at))
        # Codex keeps the old copy of a plugin whose marketplace changes, and lists it again once the new one is there.
        # Nothing it reports tells that copy from a new one, so the plugin is installed again.
        why = f"{self._subject(at)} may still be the copy from before a switch that stopped halfway."
        return Due("refresh", why, *self._refresh_blocker(at))

    def plan_channel(self, at: Placement, *, needs_refresh: bool) -> Steps:
        pkg = at.plugin.name
        component, plugin_id = f"codex:{pkg}", f"{pkg}@{pkg}"
        due = self.due(at)
        if due is not None and due.blocker:
            return self._blocked(at, due)
        steps = Steps()
        if due is None:
            steps.actions = self.plan_plugin(at.plugin, at.state, needs_refresh=needs_refresh)[0]
        elif due.move == "keep":
            steps.add(_skip(component, f"Codex plugin '{plugin_id}' is at its release{_at_release(at)}."))
        else:
            switching = due.move == "switch"
            if switching or self._may_hide_copy(at):
                # A plugin that Codex lists as disabled never gets here, because the install would enable it.
                self._start_switch(steps, at, disabled=False)
            self._add_marketplace_file(steps, at)
            if switching and at.registration is not None:
                steps.removal = steps.add(
                    _command(
                        component,
                        f"Remove Codex marketplace '{pkg}' ({at.registration.source}) to change its source.",
                        ["codex", "plugin", "marketplace", "remove", pkg],
                    )
                )
            if switching or at.registration is None:
                source = str(at.directory) if at.release is not None else marketplace_source(at.plugin)
                steps.add(
                    _command(component, f"Register Codex marketplace '{source}'.", ["codex", "plugin", "marketplace", "add", source])
                )
            steps.install = steps.add(
                _command(component, f"Install Codex plugin '{plugin_id}'{_at_release(at)}.", ["codex", "plugin", "add", plugin_id])
            )
        self._end_switch(steps, at)
        return steps


def marketplace_source(plugin: PluginSpec) -> str:
    """Return the plugin marketplace add argument for a plugin's source."""

    return plugin.source.removeprefix("git+")


# The one adapter per client. Callers choose an adapter by its name; nothing else spells a client name.
ADAPTERS: dict[str, ClientAdapter] = {
    "codex": CodexAdapter(),
    "claude": ClaudeAdapter(),
    "agy": AgyAdapter(),
}


