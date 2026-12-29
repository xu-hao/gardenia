"""Agent client adapters: the one place that knows a client's name, its CLI, and its plugin commands.

Callers reach a client only through ADAPTERS, which is keyed by the names in SUPPORTED_CLIENTS. Choosing an
adapter by its name is allowed; spelling a client name as a string literal anywhere else is not, and a test enforces
that. An adapter reads a client's plugin state from what that client's own CLI reports.
"""

from __future__ import annotations

import contextlib
import json
import ntpath
import os
from pathlib import Path, PureWindowsPath
import re
import tempfile
from typing import Any, Mapping, Sequence

from gardenia.models import (
    DEFAULT_TIMEOUT_SECONDS,
    Finding,
    PLUGIN_LIST_TIMEOUT_SECONDS,
    PlannedAction,
    PluginSpec,
    RELEASE_CHANNEL,
    SETUP_COMMAND_TIMEOUT_SECONDS,
    classify_source,
    expand_user_path,
    extract_version,
    get_env_var,
    is_windows,
    normalize_windows_env,
    outside_repo_cwd,
    quote_shell_arg,
    run_cmd,
)
from gardenia.releases import held_release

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


def _agy_staged_remediation(plugin: PluginSpec, *, refresh: bool, platform: str | None = None) -> str:
    source = quote_shell_arg(agy_git_clone_url(plugin), platform=platform)
    if is_windows(platform):
        uninstall = (
            f"agy plugin uninstall {quote_shell_arg(plugin.name, platform=platform)}; "
            "if ($LASTEXITCODE -eq 0) { agy plugin install (Join-Path $stage 'repo') }"
            if refresh
            else "agy plugin install (Join-Path $stage 'repo')"
        )
        return (
            "$stage = Join-Path ([System.IO.Path]::GetTempPath()) ([System.IO.Path]::GetRandomFileName()); "
            "New-Item -ItemType Directory -Path $stage | Out-Null; "
            f"try {{ git clone --depth 1 {source} (Join-Path $stage 'repo'); "
            f"if ($LASTEXITCODE -eq 0) {{ {uninstall} }} }} "
            "finally { Remove-Item -Recurse -Force $stage -ErrorAction SilentlyContinue }"
        )
    uninstall = f"agy plugin uninstall {quote_shell_arg(plugin.name, platform=platform)} && " if refresh else ""
    return (
        "(stage=$(mktemp -d) || exit; trap 'rm -rf \"$stage\"' EXIT; "
        f'git clone --depth 1 {source} "$stage/repo" && '
        f'{uninstall}agy plugin install "$stage/repo")'
    )


def _join_shell_and(first: str, second: str, *, platform: str | None = None) -> str:
    if is_windows(platform):
        return f"{first}; if ($LASTEXITCODE -eq 0) {{ {second} }}"
    return f"{first} && {second}"


def _resolve_client_path(raw: str, env: Mapping[str, str], *, platform: str | None = None) -> Path:
    """Resolve a non-empty client directory override (tilde, absolute, or relative) for ``platform``."""

    expanded = expand_user_path(raw, env, platform=platform)
    raw_expanded = str(expanded)
    if is_windows(platform):
        win_path = PureWindowsPath(raw_expanded)
        if win_path.is_absolute():
            return Path(ntpath.normpath(raw_expanded))
        if expanded.is_absolute():
            return Path(os.path.normpath(raw_expanded))
        if os.name == "nt":
            return Path(os.path.normpath(os.path.abspath(expanded)))
        parts = [part for part in win_path.parts if part not in ("\\", "/")]
        joined = Path.cwd().joinpath(*parts) if parts else Path.cwd()
        return Path(os.path.normpath(str(joined)))
    if expanded.is_absolute():
        return Path(os.path.normpath(raw_expanded))
    return Path(os.path.normpath(os.path.abspath(expanded)))


def absolute_client_homes(env: Mapping[str, str], *, platform: str | None = None) -> dict[str, str]:
    """Return env with the clients' own directories made absolute, so that a client finds them from any directory."""

    base = normalize_windows_env(env, platform=platform)
    homes: dict[str, str] = {}
    for name in ("CODEX_HOME", "CLAUDE_CONFIG_DIR"):
        raw = base.get(name, "").strip()
        if not raw:
            continue
        homes[name] = str(_resolve_client_path(raw, base, platform=platform))
    return {**base, **homes}


def _resolve_client_dir(
    env: Mapping[str, str], var: str, default: Path, *, platform: str | None = None
) -> Path:
    value = (get_env_var(env, var, platform=platform) or "").strip()
    if not value:
        return default
    return _resolve_client_path(value, env, platform=platform)


def _codex_home(env: Mapping[str, str], home: Path, *, platform: str | None = None) -> Path:
    """Return Codex's state root: CODEX_HOME when it is set and non-empty, else ~/.codex.

    A relative CODEX_HOME is resolved against the current directory, as Codex resolves it, so the root is absolute.
    """

    return _resolve_client_dir(env, "CODEX_HOME", home / ".codex", platform=platform)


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
    # The files in which the client looks for a marketplace in a directory. The first one that is there counts. A client
    # without marketplaces has none.
    marketplace_files: tuple[str, ...] = ()
    # The variables that name the directories where the client keeps its marketplaces and plugins. A client without them
    # keeps an installed plugin when it refuses another copy, and has no marketplaces that setup could lose.
    state_variables: tuple[str, ...] = ()
    # Whether the client refuses such a file when it does not name an owner.
    marketplace_needs_owner = False

    def instructions_file(self, env: Mapping[str, str], home: Path, *, platform: str | None = None) -> Path | None:
        """Return the user-level instruction file that every session reads, or None when the client has none that
        gardenia writes to and plugin_instructions_file names it per plugin."""

        return None

    def plugin_instructions_file(self, info: Mapping[str, Any]) -> Path | None:
        """Return the always-on rules file inside an installed plugin, for a client without instructions_file."""

        return None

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
        platform: str | None = None,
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
        """Read user plugin state outside projects, once per listings cache; return (entries, error, command)."""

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

        payload, error, command = self._read_json(
            path, env, findings, outside_repo_cwd(), self.list_args, self.list_fallback_args
        )
        if error is not None:
            return None, error, command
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

    def _read_json(
        self,
        path: str,
        env: Mapping[str, str],
        findings: list[Finding],
        cwd: str | None,
        args: tuple[str, ...],
        fallback_args: tuple[str, ...] | None = None,
    ) -> tuple[Any, str | None, str]:
        """Read one of the client's JSON lists, returning (payload, None, command), or (None, error, command) and a finding."""

        try:
            result = run_cmd([path, *args], timeout=PLUGIN_LIST_TIMEOUT_SECONDS, env=env, cwd=cwd)
            if not result.ok and result.returncode is not None and fallback_args is not None:
                args = fallback_args
                result = run_cmd([path, *args], timeout=PLUGIN_LIST_TIMEOUT_SECONDS, env=env, cwd=cwd)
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
        return payload, None, command

    def read_origins(
        self,
        path: str,
        env: Mapping[str, str],
        findings: list[Finding],
        states: Mapping[str, dict[str, Any]],
        checkouts: Path,
    ) -> tuple[str | None, str | None]:
        """Set from_release in the state of each plugin that the client gets from somewhere.

        It is true for the plugin's own checkout in checkouts, gardenia's directory for releases, and false for any other
        source. Returns the error that stopped the read, and the command that showed it.
        """

        payload, error, command = self._read_json(
            path, env, findings, outside_repo_cwd(), ("plugin", "marketplace", "list", "--json")
        )
        if error is not None:
            return error, command
        try:
            sources = self._marketplaces(payload)
        except (AttributeError, KeyError, TypeError):
            msg = f"Unexpected JSON structure from '{command}' (expected a list of named marketplaces)."
            findings.append(Finding(scope="host", severity="error", component=self.name, message=msg, remediation=command))
            return msg, command
        for pkg in sources.keys() & states.keys():
            source = sources[pkg]
            # Codex reports a directory with its symbolic links resolved.
            states[pkg]["from_release"] = (
                isinstance(source, str)
                and os.path.isabs(source)
                and os.path.realpath(source) == os.path.realpath(checkouts / pkg)
            )
        return None, None

    def _marketplaces(self, payload: Any) -> dict[str, Any]:
        """Return the source of each registered marketplace by name: a path for a local directory."""

        raise NotImplementedError

    def unmanaged_copies(self, entries: Any, pkg: str) -> list[str]:
        """Name the installed copies that go away with a plugin's marketplace although setup does not manage them."""

        found = [(item[self.entry_key], optional_text(item.get("scope"))) for item in self._installed_of(entries)]
        return [
            f"{identifier} ({scope} scope)" if scope else identifier
            for identifier, scope in found
            if identifier.partition("@")[2] == pkg and not self.refreshes({"id": identifier, "scope": scope}, pkg)
        ]

    def release_problem(self, directory: Path, pkg: str) -> str | None:
        """Return why the client would not install a plugin from the checkout of its release, or None.

        The marketplace file has to name a directory of the checkout. Any other source has content of its own, which the
        client would install. What the client does not accept, refusal finds out.
        """

        # Unlike Path.is_file, this raises no error for a link whose target is too long.
        name = next((name for name in self.marketplace_files if os.path.isfile(directory / name)), None)
        if name is None:
            return f"it has no {self.marketplace_files[0]}" if self.marketplace_files else None
        # Before Python 3.13, links that lead in a circle are a RuntimeError.
        with contextlib.suppress(OSError, ValueError, LookupError, TypeError, AttributeError, RuntimeError):
            marketplace = json.loads((directory / name).read_text(encoding="utf-8"))
            owner = marketplace.get("owner")
            named = isinstance(owner, dict) and isinstance(owner.get("name"), str) and owner["name"] != ""
            if self.marketplace_needs_owner and not named:
                return f"its {name} has no 'owner' with a 'name'"
            [source] = [entry["source"] for entry in marketplace["plugins"] if entry["name"] == pkg]
            path = self._entry_path(marketplace, source)
            start, *steps = path.split("/")
            folder = (directory / path).resolve()
            # The clients refuse a path that does not start with ./ and one with a further . or .. in it.
            inside = start == "." and not {".", ".."} & {*steps} and folder.is_relative_to(directory.resolve())
            if marketplace["name"] == pkg and inside and folder.is_dir():
                return None
        return f"its {name} names no directory of the release for {pkg}@{pkg}"

    def _entry_path(self, marketplace: Any, source: Any) -> Any:
        """Return the path that is the source of a marketplace entry. For any other source, raise or return no text."""

        raise NotImplementedError

    def refusal(self, plugin: PluginSpec, env: Mapping[str, str]) -> str | None:
        """Return why the client refuses to install a plugin from a directory, or None.

        The client tries it, with temporary directories in the place of its own ones. So all of its rules count, and the
        marketplaces and plugins of the user stay as they are.
        """

        if not self.state_variables:
            return None
        verdict = None
        try:
            # Codex warns about a home in the system's directory for temporary files.
            with tempfile.TemporaryDirectory(prefix=".trial-", dir=Path(plugin.source).parent, ignore_cleanup_errors=True) as trial:
                verdict = self._refusal_in(Path(trial), plugin, env)
        except OSError:
            pass
        return verdict

    def _refusal_in(self, trial: Path, plugin: PluginSpec, env: Mapping[str, str]) -> str | None:
        places = [trial / variable for variable in self.state_variables]
        for place in places:
            place.mkdir()
        env = {**env, **{place.name: str(place) for place in places}}

        def refused(command: list[str]) -> str | None:
            result = run_cmd(command, cwd=outside_repo_cwd(), env=env, timeout=SETUP_COMMAND_TIMEOUT_SECONDS, errors="replace")
            said = " ".join((result.stderr.strip() or result.stdout).split()) or f"exit code {result.returncode}"
            for place in (plugin.source, *places):
                place_str = str(place).rstrip("/\\")
                prefixes = [f"{place_str}{sep}" for sep in dict.fromkeys((os.sep, "/", "\\"))]
                if "\\" in place_str:
                    posix_place = place_str.replace("\\", "/")
                    prefixes.append(f"{posix_place}/")
                for prefix in dict.fromkeys(prefixes):
                    said = said.replace(prefix, "")
            return None if result.ok else said

        marker = "gardenia-trial-" + trial.name.removeprefix(".trial-")
        empty = trial / "empty" / self.marketplace_files[0]
        empty.parent.mkdir(parents=True)
        empty.write_text(json.dumps({"name": marker, "owner": {"name": "gardenia"}, "plugins": []}), encoding="utf-8")
        if not self._trial_marker(trial, places, marker, env):
            return None
        marketplace = [self.name, "plugin", "marketplace"]
        if refused([*marketplace, "add", str(trial / "empty")]) is not None:
            return None
        for command in self._trial_commands(plugin):
            problem = refused(command)
            if problem is not None:
                return problem
        return None

    def _trial_marker(self, trial: Path, places: list[Path], marker: str, env: Mapping[str, str]) -> bool:
        raise NotImplementedError

    def _marker_list(self, command: list[str], env: Mapping[str, str]) -> Any:
        result = run_cmd(command, cwd=outside_repo_cwd(), env=env, timeout=SETUP_COMMAND_TIMEOUT_SECONDS, errors="replace")
        with contextlib.suppress(ValueError, TypeError):
            return json.loads(result.stdout) if result.ok else None
        return None

    def _trial_commands(self, plugin: PluginSpec) -> list[list[str]]:
        return [step.command for step in self.plan_plugin(plugin, {}, needs_refresh=False)[0] if step.command]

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

    def install_remediation(self, plugin: PluginSpec, *, platform: str | None = None) -> str:
        raise NotImplementedError

    def upgrade_remediation(self, plugin: PluginSpec, *, platform: str | None = None) -> str:
        raise NotImplementedError

    def enable_remediation(self, pkg: str, copy: Mapping[str, Any] | None = None) -> str:
        raise NotImplementedError

    def channel_remediation(self, pkg: str, copy: Mapping[str, Any]) -> str:
        """Return what brings an installed copy to its channel."""

        return "gardenia host setup"

    def unrefreshed_copy_step(self, copy: Mapping[str, Any]) -> str:
        raise NotImplementedError

    def plan_plugin(
        self, plugin: PluginSpec, pinfo: Mapping[str, Any], *, needs_refresh: bool, switch: bool = False
    ) -> tuple[list[PlannedAction], list[StagedAction]]:
        """Plan one plugin's steps. A switch moves it to another source, and comes with needs_refresh.

        For a plugin on the release channel, the source is gardenia's checkout of its release.
        """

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
    marketplace_files = (".claude-plugin/marketplace.json",)
    # The second one moves the plugins out of the first one's directory.
    state_variables = ("CLAUDE_CONFIG_DIR", "CLAUDE_CODE_PLUGIN_CACHE_DIR")
    marketplace_needs_owner = True

    def instructions_file(self, env: Mapping[str, str], home: Path, *, platform: str | None = None) -> Path | None:
        return _resolve_client_dir(env, "CLAUDE_CONFIG_DIR", home / ".claude", platform=platform) / "CLAUDE.md"

    def _trial_marker(self, trial: Path, places: list[Path], marker: str, env: Mapping[str, str]) -> bool:
        identifier = f"marker@{marker}"
        settings = places[0] / "settings.json"
        installed = places[1] / "installed_plugins.json"
        settings.write_text(json.dumps({"enabledPlugins": {identifier: True}}), encoding="utf-8")
        installed.write_text(json.dumps({"version": 2, "plugins": {identifier: [
            {"scope": "user", "installPath": str(trial / "absent"), "version": "0"}
        ]}}), encoding="utf-8")
        payload = self._marker_list([self.name, "plugin", "list", "--json"], env)
        settings.unlink()
        installed.unlink()
        return isinstance(payload, list) and any(
            isinstance(item, dict) and item.get("id") == identifier and item.get("enabled") is True for item in payload
        )

    def _marketplaces(self, payload: Any) -> dict[str, Any]:
        return {item["name"]: item.get("path") for item in payload}

    def _entry_path(self, marketplace: Any, source: Any) -> Any:
        # A name without ./ is a directory under pluginRoot.
        if source.startswith("."):
            return source
        root = marketplace["metadata"]["pluginRoot"]
        return f"./{root.removeprefix('./')}/{source}" if root and not root.startswith("/") else None

    def _trial_commands(self, plugin: PluginSpec) -> list[list[str]]:
        commands = super()._trial_commands(plugin)
        marketplace = json.loads(Path(plugin.source, self.marketplace_files[0]).read_text(encoding="utf-8"))
        documents = [marketplace]
        for path in Path(plugin.source).rglob(".claude-plugin/plugin.json"):
            with contextlib.suppress(OSError, ValueError):
                documents.append(json.loads(path.read_text(encoding="utf-8")))
        dependencies = []
        for document in documents:
            entries = [document] if isinstance(document, dict) else []
            if entries and isinstance(document.get("plugins"), list):
                entries.extend(document["plugins"])
            for entry in entries:
                if isinstance(entry, dict) and "dependencies" in entry:
                    dependencies.append(entry["dependencies"])
        for needed in dependencies:
            if isinstance(needed, list) and needed and all(
                (isinstance(item, str) and item.strip()) or (isinstance(item, dict)
                    and isinstance(item.get("name"), str) and item["name"].strip()
                    and isinstance(item.get("marketplace", "default"), str) and item.get("marketplace", "default").strip())
                for item in needed
            ):
                return commands[:1]
        return commands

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
        # Claude Code loads a plugin from a local marketplace in place, and its own copy of that plugin can be old.
        folder = optional_path(copy.get("readFromFolder"))
        return {
            "installed": True,
            "id": copy["id"],
            "enabled": bool(copy.get("enabled", True)),
            "version": optional_text(copy.get("version")),
            "scope": optional_text(copy.get("scope")),
            "install_path": folder if held_release(folder) else optional_path(copy.get("installPath")),
        }

    def refreshes(self, copy: Mapping[str, Any], pkg: str) -> bool:
        # Setup refreshes the user-scoped copy of name@name on Claude Code, and no other copy.
        return copy["id"] == f"{pkg}@{pkg}" and copy["scope"] == "user"

    def install_remediation(self, plugin: PluginSpec, *, platform: str | None = None) -> str:
        pkg = plugin.name
        source = quote_shell_arg(marketplace_source(plugin), platform=platform)
        return _join_shell_and(
            f"claude plugin marketplace add {source}",
            f"claude plugin install {pkg}@{pkg} --scope user",
            platform=platform,
        )

    def upgrade_remediation(self, plugin: PluginSpec, *, platform: str | None = None) -> str:
        pkg = plugin.name
        return _join_shell_and(
            f"claude plugin marketplace update {pkg}",
            f"claude plugin update {pkg}@{pkg} --scope user",
            platform=platform,
        )

    def enable_remediation(self, pkg: str, copy: Mapping[str, Any] | None = None) -> str:
        if copy is None or self.refreshes(copy, pkg):
            return f"claude plugin enable {pkg}@{pkg} --scope user"
        # Another copy is enabled under the id Claude Code lists it with.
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
        self, plugin: PluginSpec, pinfo: Mapping[str, Any], *, needs_refresh: bool, switch: bool = False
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
        if switch:
            loss = " Claude Code also uninstalls the plugin and deletes its saved options and data." if installed else ""
            actions.append(
                _command(
                    component,
                    f"Remove Claude Code marketplace '{pkg}', which has another source.{loss}",
                    ["claude", "plugin", "marketplace", "remove", pkg],
                )
            )
        if not installed or switch:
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
        # Updating preserves the state; a switch installs anew and must restore it.
        if switch and installed and not enabled:
            actions.append(
                _command(
                    component,
                    f"Disable Claude Code plugin '{plugin_id}'.",
                    ["claude", "plugin", "disable", plugin_id, "--scope", "user"],
                )
            )
        elif installed and not needs_refresh:
            state = "is up to date" if enabled else "is disabled and is left as it is"
            actions.append(_skip(component, f"Claude Code plugin '{plugin_id}' ({plugin_ver or 'installed'}) {state}."))
        return actions, []


class AgyAdapter(ClientAdapter):
    """Antigravity (agy): one copy of each plugin, read from agy plugin list --json."""

    name = "agy"
    label = "Antigravity"
    entry_key = "name"
    entry_shape = BARE_NAME
    entry_expected = "a name with no whitespace or @"

    def plugin_instructions_file(self, info: Mapping[str, Any]) -> Path | None:
        # The directory is the one agy plugin list reports; agy 1.6.4 has no variable that moves it. An install
        # replaces the whole directory, so the file is written after the plugin steps.
        root = info.get("install_path")
        return Path(root) / "rules" / "AGENTS.md" if root and os.path.isdir(root) else None

    def read_origins(
        self,
        path: str,
        env: Mapping[str, str],
        findings: list[Finding],
        states: Mapping[str, dict[str, Any]],
        checkouts: Path,
    ) -> tuple[str | None, str | None]:
        # Antigravity does not report where a plugin comes from. It copies the .git directory of a repository along with
        # the plugin at its root, and in gardenia's checkouts that directory says which release they hold.
        for state in states.values():
            copy = state.get("install_path")
            if copy is not None and Path(copy, ".git").exists():
                state["from_release"] = held_release(copy) is not None
        return None, None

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

    def install_remediation(self, plugin: PluginSpec, *, platform: str | None = None) -> str:
        if agy_needs_git_staging(plugin.source):
            return _agy_staged_remediation(plugin, refresh=False, platform=platform)
        return f"agy plugin install {quote_shell_arg(agy_source(plugin), platform=platform)}"

    def upgrade_remediation(self, plugin: PluginSpec, *, platform: str | None = None) -> str:
        if agy_needs_git_staging(plugin.source):
            return _agy_staged_remediation(plugin, refresh=True, platform=platform)
        return _join_shell_and(
            f"agy plugin uninstall {quote_shell_arg(plugin.name, platform=platform) if is_windows(platform) else plugin.name}",
            f"agy plugin install {quote_shell_arg(agy_source(plugin), platform=platform)}",
            platform=platform,
        )

    def enable_remediation(self, pkg: str, copy: Mapping[str, Any] | None = None) -> str:
        return f"agy plugin enable {pkg}"

    def unrefreshed_copy_step(self, copy: Mapping[str, Any]) -> str:
        # Antigravity copies are always refreshed, so no step is needed for one that setup leaves alone.
        return f"update or remove {copy['id']} yourself"

    def plan_plugin(
        self, plugin: PluginSpec, pinfo: Mapping[str, Any], *, needs_refresh: bool, switch: bool = False
    ) -> tuple[list[PlannedAction], list[StagedAction]]:
        pkg = plugin.name
        component = f"agy:{pkg}"
        url = agy_source(plugin)
        installed = bool(pinfo.get("installed"))
        enabled = bool(pinfo.get("enabled"))
        plugin_ver = pinfo.get("version")
        actions: list[PlannedAction] = []
        staged: list[StagedAction] = []
        released = plugin.channel == RELEASE_CHANNEL
        uninstall: list[PlannedAction] = []
        # An install over a copy replaces it in one step and keeps it disabled, so neither a switch nor a release needs this.
        if installed and not switch and not released:
            uninstall.append(
                _command(component, f"Remove previous Antigravity plugin '{pkg}' before reinstall.", ["agy", "plugin", "uninstall", pkg])
            )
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
            actions += [clone, *uninstall, install]
            staged.append((clone, install, pkg))
        elif not installed:
            actions.append(_command(component, f"Install Antigravity plugin '{pkg}'.", ["agy", "plugin", "install", url]))
        elif needs_refresh:
            actions += uninstall
            actions.append(
                _command(component, f"Reinstall Antigravity plugin '{pkg}' from {url}.", ["agy", "plugin", "install", url])
            )
        if uninstall and needs_refresh and not enabled:
            actions.append(_command(component, f"Disable Antigravity plugin '{pkg}'.", ["agy", "plugin", "disable", pkg]))
        elif installed and not needs_refresh:
            state = "is up to date" if enabled else "is disabled and is left as it is"
            actions.append(_skip(component, f"Antigravity plugin '{pkg}' ({plugin_ver or 'installed'}) {state}."))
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
    marketplace_files = (".agents/plugins/marketplace.json", ".claude-plugin/marketplace.json")
    state_variables = ("CODEX_HOME",)

    def instructions_file(self, env: Mapping[str, str], home: Path, *, platform: str | None = None) -> Path | None:
        return _codex_home(env, home, platform=platform) / "AGENTS.md"

    def _trial_marker(self, trial: Path, places: list[Path], marker: str, env: Mapping[str, str]) -> bool:
        config = places[0] / "config.toml"
        config.write_text(f'[marketplaces.{marker}]\nsource_type = "local"\nsource = {json.dumps(str(trial / "empty"))}\n', encoding="utf-8")
        payload = self._marker_list([self.name, "plugin", "marketplace", "list", "--json"], env)
        config.unlink()
        rows = payload.get("marketplaces", []) if isinstance(payload, dict) else []
        return isinstance(rows, list) and any(isinstance(item, dict) and item.get("name") == marker for item in rows)

    def _marketplaces(self, payload: Any) -> dict[str, Any]:
        return {item["name"]: (item.get("marketplaceSource") or {}).get("source") for item in payload["marketplaces"]}

    def _entry_path(self, marketplace: Any, source: Any) -> Any:
        return source["path"] if isinstance(source, dict) and source["source"] == "local" else source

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
        platform: str | None = None,
    ) -> tuple[dict[str, dict[str, Any]], str | None]:
        entries, error, _command = self.plugin_listing(path, env, findings, listings)
        if entries is None:
            return {}, error
        states: dict[str, dict[str, Any]] = {}
        codex_home = _codex_home(env, home, platform=platform)
        for spec in specs:
            state = self.plugin_state(entries, spec.name)
            entry = self._stack_entry(entries, spec.name)
            state["install_path"] = (
                _codex_cache_root(codex_home, entry.get("marketplaceName"), spec.name, state["version"])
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
        # Disabled Codex copies cannot be refreshed without enabling them.
        return copy["id"] == f"{pkg}@{pkg}" and bool(copy.get("enabled", True))

    def install_remediation(self, plugin: PluginSpec, *, platform: str | None = None) -> str:
        source = quote_shell_arg(marketplace_source(plugin), platform=platform)
        return _join_shell_and(
            f"codex plugin marketplace add {source}",
            f"codex plugin add {plugin.name}@{plugin.name}",
            platform=platform,
        )

    def upgrade_remediation(self, plugin: PluginSpec, *, platform: str | None = None) -> str:
        pkg = plugin.name
        return _join_shell_and(
            f"codex plugin marketplace upgrade {pkg}",
            f"codex plugin add {pkg}@{pkg}",
            platform=platform,
        )

    def enable_remediation(self, pkg: str, copy: Mapping[str, Any] | None = None) -> str:
        return f"codex plugin add {pkg}@{pkg}"

    def channel_remediation(self, pkg: str, copy: Mapping[str, Any]) -> str:
        # Setup leaves a disabled plugin as it is, because Codex cannot install another copy and keep it disabled.
        setup = super().channel_remediation(pkg, copy)
        return setup if copy.get("enabled") else f"{self.enable_remediation(pkg, copy)}, then run: {setup}"

    def unrefreshed_copy_step(self, copy: Mapping[str, Any]) -> str:
        # Codex has no per-plugin update: adding the plugin again after upgrading its marketplace refreshes it.
        identifier = copy["id"]
        marketplace = identifier.partition("@")[2]
        return (
            f"run 'codex plugin marketplace upgrade {marketplace}' and 'codex plugin add {identifier}' "
            f"(or 'codex plugin remove {identifier}')"
        )

    def plan_plugin(
        self, plugin: PluginSpec, pinfo: Mapping[str, Any], *, needs_refresh: bool, switch: bool = False
    ) -> tuple[list[PlannedAction], list[StagedAction]]:
        pkg = plugin.name
        component = f"codex:{pkg}"
        plugin_id = f"{pkg}@{pkg}"
        installed = bool(pinfo.get("installed"))
        plugin_ver = pinfo.get("version")
        marketplace_present = bool(pinfo.get("marketplace_present"))
        source = marketplace_source(plugin)
        actions: list[PlannedAction] = []
        released = plugin.channel == RELEASE_CHANNEL
        if installed and not pinfo.get("enabled"):
            note = (
                f"Codex plugin '{plugin_id}' ({plugin_ver or 'installed'}) is disabled and is left as it is, because Codex "
                "has no command that installs another copy and keeps the plugin disabled. "
                f"{self.channel_remediation(pkg, pinfo)}"
            )
            return [_skip(component, note)], []
        if switch:
            actions.append(_command(component, f"Remove Codex plugin '{plugin_id}'.", ["codex", "plugin", "remove", plugin_id]))
            actions.append(
                _command(
                    component,
                    f"Remove Codex marketplace '{pkg}', which has another source.",
                    ["codex", "plugin", "marketplace", "remove", pkg],
                )
            )
        if not installed or switch:
            if switch or not marketplace_present:
                actions.append(
                    _command(component, f"Register Codex marketplace '{source}'.", ["codex", "plugin", "marketplace", "add", source])
                )
            actions.append(_command(component, f"Install Codex plugin '{plugin_id}'.", ["codex", "plugin", "add", plugin_id]))
        elif needs_refresh:
            if not marketplace_present:
                actions.append(
                    _command(component, f"Register Codex marketplace '{source}'.", ["codex", "plugin", "marketplace", "add", source])
                )
            elif not released:
                # Codex reads gardenia's checkout of a release in place, so that marketplace has nothing to upgrade.
                actions.append(
                    _command(component, f"Upgrade Codex marketplace '{pkg}'.", ["codex", "plugin", "marketplace", "upgrade", pkg])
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


