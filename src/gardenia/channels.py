"""The release channel on one host: where each client's plugins come from, and what brings them to their release.

Nothing here spells a client's name, files, or commands. The adapters in clients.py know those.
"""

from __future__ import annotations

from dataclasses import replace
from functools import partial
import os
from pathlib import Path
import shlex
from typing import Any, Iterable, Mapping, Sequence

from gardenia.clients import ADAPTERS, Placement, PluginListings, Steps
from gardenia.models import RELEASE_CHANNEL, Finding, PlannedAction, PluginSpec
from gardenia.releases import WantedRelease


class ClientChannels:
    """One client's plugins, as far as the release channel has a part in them.

    It has a part in a plugin on the release channel, and in one that this client was once given from a release. A host
    that never used the channel has neither, so the same commands run as without it.
    """

    def __init__(self, client: str, specs: Sequence[PluginSpec], *, root: Path, env: Mapping[str, str]) -> None:
        self.client = client
        self.adapter = ADAPTERS[client]
        self.specs = specs
        self.root = root
        # Where the client's commands run, and with what environment.
        self.cwd: str | None = None
        self.env = env
        # The plugins that the channel has a part in. Without any, nothing more is read for this client.
        self.tracked: frozenset[str] = frozenset()
        self._track(
            spec.name for spec in specs if spec.channel == RELEASE_CHANNEL or self.adapter.has_files(root / spec.name)
        )
        self.placements: dict[str, Placement] = {}
        # What to do about each plugin that is not where its channel wants it. The client's own commands would fail, or
        # install something else.
        self.remedies: dict[str, str] = {}
        # The client's command, and its marketplace list command when the output of that could not be read.
        self.path = ""
        self.unread_command: str | None = None
        # The directories of gardenia's, by plugin, that keep the client from listing any plugin.
        self.broken: dict[str, Path] = {}

    def _track(self, names: Iterable[str]) -> None:
        self.tracked = frozenset(names)
        if self.tracked:
            self.cwd, self.env = self.adapter.outside_projects(self.env)

    def inspect(
        self,
        path: str | None,
        *,
        specs: Sequence[PluginSpec],
        home: Path,
        findings: list[Finding],
        listings: PluginListings,
    ) -> tuple[dict[str, dict[str, Any]], str | None]:
        """Read the state of each spec from the client's plugin list, and return it with the error that stopped the read.

        When the channel has a part in any plugin, the list is read outside projects, like every other command then.
        """

        self.path = path or ""
        read = partial(self.adapter.inspect_plugins, path, home=home, findings=findings, specs=specs, listings=listings)
        states, error = read(env=self.env, cwd=self.cwd)
        if path is not None and error is None and not self.tracked:
            self._recognize(path, listings[(self.client, path)][0])
            if self.tracked:
                del listings[(self.client, path)]
                states, error = read(env=self.env, cwd=self.cwd)
        return states, error

    def _recognize(self, path: str, entries: Any) -> None:
        """Track the plugins that still come from a directory of gardenia's which is gone, or is not used any more.

        The plugin list hints at them, and only then is the marketplace list read, which confirms it.
        """

        hinted = [spec for spec in self.specs if self.adapter.hints_at_release(entries, self.root / spec.name)]
        if not hinted:
            return
        cwd, env = self.adapter.outside_projects(self.env)
        # A list that cannot be read is no finding, because a host that never used the channel does not need it.
        registrations, _command = self.adapter.read_registrations(path, env=env, cwd=cwd, findings=[])
        found = [Placement(spec, {}, self.root / spec.name, registration=(registrations or {}).get(spec.name)) for spec in hinted]
        self._track(at.plugin.name for at in found if self.adapter.registered_channel(at) == RELEASE_CHANNEL)

    def assess(
        self,
        entries: Any,
        states: Mapping[str, dict[str, Any]],
        releases: Mapping[str, WantedRelease],
        findings: list[Finding],
    ) -> None:
        """Read where each plugin comes from, and report the ones that are not where their channel wants them."""

        if not self.tracked:
            return
        registrations, command = self.adapter.read_registrations(self.path, env=self.env, cwd=self.cwd, findings=findings)
        if registrations is None:
            self.unread_command = command
            return
        for spec in self.specs:
            at = Placement(
                plugin=spec,
                state=states[spec.name],
                directory=self.root / spec.name,
                registration=registrations.get(spec.name),
                bystanders=self.adapter.bystanders(entries, spec.name),
            )
            self.placements[spec.name] = at
            states[spec.name]["registered_channel"] = self.adapter.registered_channel(at)
            wanted = releases.get(spec.name)
            if wanted is None or wanted.release is not None:
                self._report(replace(at, release=wanted.release if wanted else None), findings)
                continue
            # An unknown release is reported once for the plugin, not for each client. What a stopped switch left is not.
            stopped = self._stopped(at, wanted)
            if stopped is not None:
                self._report(stopped, findings, by_hand=True)
            elif not at.state.get("installed"):
                self.remedies[spec.name] = wanted.remedy

    def _stopped(self, at: Placement, wanted: WantedRelease) -> Placement | None:
        """Return the placement that a stopped switch was making, if its own commands may finish it now."""

        return self.adapter.resumed(at) if wanted.resumable else None

    def _report(self, at: Placement, findings: list[Finding], *, by_hand: bool = False) -> None:
        """Report what a placement needs. by_hand is for one that setup does not make, because its release is unknown."""

        due = self.adapter.due(at)
        if due is None or (due.move == "keep" and not due.why):
            return
        message, remedy = due.why, self._commands(at) if by_hand else "gardenia host setup"
        if due.blocker:
            message = f"{due.why} {due.blocker}"
            remedy = f"{due.steps[0].upper()}{due.steps[1:]}, then run: gardenia host setup"
        elif due.move == "switch" and at.state.get("installed") and self.adapter.switch_warning:
            message = f"{due.why} {self.adapter.switch_warning}"
        if not remedy:
            return  # Nothing is left to do by hand, and the note of the switch goes once the release is known.
        self.remedies[at.plugin.name] = remedy
        if not due.why:
            return
        findings.append(
            Finding(
                scope="host",
                severity="warning",
                component=f"{self.client}:{at.plugin.name}",
                message=message,
                remediation=remedy,
            )
        )

    def remedy(self, name: str) -> str | None:
        """Return what installs a plugin or brings it up to date, or None when the client's own commands do."""

        if name in self.tracked and not self.placements:
            # A repository check does not assess, and an unreadable list cannot be assessed.
            return self.unread_command or "gardenia host setup"
        return self.remedies.get(name)

    def find_broken(self, error: str, findings: list[Finding]) -> None:
        """Report the plugins whose directory of gardenia's is why the client could not list its plugins."""

        self.broken = self.adapter.broken_releases(error, self.root)
        for name, directory in self.broken.items():
            findings.append(
                Finding(
                    scope="host",
                    severity="error",
                    component=f"{self.client}:{name}",
                    message=f"{self._broken_why(name, directory)}.",
                    remediation=self.broken_fix(name),
                )
            )

    def broken_fix(self, name: str) -> str:
        """Return the command after which a directory of gardenia's no longer keeps the client from listing plugins."""

        if self._can_repair(self.broken[name]):
            return "gardenia host setup"
        return self.adapter.unregister_command(name)

    def plan_repairs(self) -> Steps:
        steps = Steps()
        for name, directory in self.broken.items():
            if self._can_repair(directory):
                steps.add(self.adapter.plan_repair(name, directory))
                continue
            step = f"To go on, run '{self.broken_fix(name)}', then run 'gardenia host setup' again."
            steps.actions += self._skip(
                name, f"{self._broken_why(name, directory)}, and setup cannot write there. {step}"
            ).actions
        return steps

    def _broken_why(self, name: str, directory: Path) -> str:
        return (
            f"{self.adapter.label} cannot list any plugin, because gardenia's marketplace for '{name}' at {directory} is "
            "missing or invalid"
        )

    def _can_repair(self, directory: Path) -> bool:
        """Whether setup can write gardenia's file in a directory, or make the directory first."""

        parent = (directory / self.adapter.release_file).parent
        while not os.path.lexists(parent):
            parent = parent.parent
        return os.path.isdir(parent) and os.access(parent, os.W_OK | os.X_OK)

    def plan(
        self, plugin: PluginSpec, state: Mapping[str, Any], wanted: WantedRelease | None, *, needs_refresh: bool
    ) -> Steps:
        """Plan one plugin's steps. wanted is None for a plugin that is not on the release channel."""

        if wanted is not None and wanted.release is None:
            unknown = f"the release of {plugin.source} is unknown, because {wanted.problem}."
            unfinished = self._left_by_a_stopped_switch(plugin, wanted)
            if unfinished:
                return self._skip(plugin.name, f"{unknown} {wanted.remedy} {unfinished}")
            left = "Setup leaves the plugin as it is." if state.get("installed") else "Setup does not install it."
            return self._skip(plugin.name, f"{unknown} {left} {wanted.remedy}")
        if plugin.name in self.tracked and self.unread_command is not None:
            return self._skip(
                plugin.name,
                f"where it comes from is unknown because the {self.client} marketplace list could not be read. Run "
                f"'{self.unread_command}' to see why.",
            )
        at = self.placements.get(plugin.name)
        if at is None:
            steps = Steps(*self.adapter.plan_plugin(plugin, state, needs_refresh=needs_refresh))
        else:
            at = replace(at, release=wanted.release if wanted else None)
            steps = self.adapter.plan_channel(at, needs_refresh=needs_refresh)
            if self.adapter.has_copy(at):
                steps.is_removed = partial(self._is_removed, plugin.name)
        steps.cwd, steps.env = self.cwd, self.env
        return steps

    def _is_removed(self, name: str) -> bool:
        """Whether the client does not list its own copy of a plugin any more."""

        entries, error, _command = self.adapter.plugin_listing(self.path, self.env, [], None, self.cwd)
        if entries is None or error is not None:
            return False
        return not any(self.adapter.refreshes(copy, name) for copy in self.adapter.copies(entries, name))

    def _left_by_a_stopped_switch(self, plugin: PluginSpec, wanted: WantedRelease) -> str:
        """Say what finishes a stopped switch while the release is unknown, or nothing. The commands come last."""

        at = self.placements.get(plugin.name)
        stopped = self._stopped(at, wanted) if at is not None else None
        due = self.adapter.due(stopped) if stopped is not None else None
        if stopped is None or stopped.release is None or due is None or not due.why or due.blocker:
            return ""
        commands = self._commands(stopped)
        return f"{due.why} To finish the switch with {stopped.release.tag}, run: {commands}" if commands else ""

    def _commands(self, at: Placement) -> str:
        """Return the commands of a placement's steps as one line for a shell."""

        steps = self.adapter.plan_channel(at, needs_refresh=False)
        return " && ".join(shlex.join(action.command) for action in steps.actions if action.command)

    def _skip(self, name: str, reason: str) -> Steps:
        return Steps(
            [
                PlannedAction(
                    kind="skip",
                    component=f"{self.client}:{name}",
                    description=f"Skipping {self.client} plugin '{name}': {reason}",
                    status="skipped",
                )
            ]
        )
