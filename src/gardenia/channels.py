"""The release channel on one host: where each client's plugins come from, and what brings them to their release.

Nothing here spells a client's name, files, or commands. The adapters in clients.py know those.
"""

from __future__ import annotations

from dataclasses import replace
from functools import partial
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
        # The marketplace list command, when its output could not be read.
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

        hinted = [spec for spec in self.specs if self.adapter.hints_at_release(entries, spec.name)]
        if not hinted:
            return
        cwd, env = self.adapter.outside_projects(self.env)
        # A list that cannot be read is no finding, because a host that never used the channel does not need it.
        registrations, _command = self.adapter.read_registrations(path, env=env, cwd=cwd, findings=[])
        found = [Placement(spec, {}, self.root / spec.name, registration=(registrations or {}).get(spec.name)) for spec in hinted]
        self._track(at.plugin.name for at in found if self.adapter.registered_channel(at) == RELEASE_CHANNEL)

    def assess(
        self,
        path: str,
        entries: Any,
        states: Mapping[str, dict[str, Any]],
        releases: Mapping[str, WantedRelease],
        findings: list[Finding],
    ) -> None:
        """Read where each plugin comes from, and report the ones that are not where their channel wants them."""

        if not self.tracked:
            return
        registrations, command = self.adapter.read_registrations(path, env=self.env, cwd=self.cwd, findings=findings)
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
            stopped = self.adapter.resumed(at)
            if stopped is not None:
                self._report(stopped, findings, by_hand=True)

    def _report(self, at: Placement, findings: list[Finding], *, by_hand: bool = False) -> None:
        """Report what a placement needs. by_hand is for one that setup does not make, because its release is unknown."""

        due = self.adapter.due(at)
        if due is None or not due.why:
            return
        message, remediation = due.why, self._commands(at) if by_hand else "gardenia host setup"
        if due.blocker:
            message = f"{due.why} {due.blocker}"
            remediation = f"{due.steps[0].upper()}{due.steps[1:]}, then run: gardenia host setup"
        elif due.move == "switch" and at.state.get("installed") and self.adapter.switch_warning:
            remediation = f"{remediation}  # {self.adapter.switch_warning}"
        findings.append(
            Finding(
                scope="host",
                severity="warning",
                component=f"{self.client}:{at.plugin.name}",
                message=message,
                remediation=remediation,
            )
        )

    def find_broken(self, error: str, findings: list[Finding]) -> None:
        """Report the plugins whose directory of gardenia's is why the client could not list its plugins."""

        self.broken = self.adapter.broken_releases(error)
        for name, directory in self.broken.items():
            findings.append(
                Finding(
                    scope="host",
                    severity="error",
                    component=f"{self.client}:{name}",
                    message=(
                        f"{self.adapter.label} cannot list any plugin, because gardenia's marketplace for '{name}' at "
                        f"{directory} is missing or invalid."
                    ),
                    remediation="gardenia host setup",
                )
            )

    def plan_repairs(self) -> Steps:
        return Steps([self.adapter.plan_repair(name, directory) for name, directory in self.broken.items()])

    def plan(
        self, plugin: PluginSpec, state: Mapping[str, Any], wanted: WantedRelease | None, *, needs_refresh: bool
    ) -> Steps:
        """Plan one plugin's steps. wanted is None for a plugin that is not on the release channel."""

        if wanted is not None and wanted.release is None:
            return self._skip(
                plugin,
                f"the release of {plugin.source} is unknown, because {wanted.problem}. {self._left_as(plugin)} "
                f"{wanted.remedy}",
            )
        if plugin.name in self.tracked and self.unread_command is not None:
            return self._skip(
                plugin,
                f"where it comes from is unknown because the {self.client} marketplace list could not be read. Run "
                f"'{self.unread_command}' to see why.",
            )
        at = self.placements.get(plugin.name)
        if at is None:
            steps = Steps(*self.adapter.plan_plugin(plugin, state, needs_refresh=needs_refresh))
        else:
            at = replace(at, release=wanted.release if wanted else None)
            steps = self.adapter.plan_channel(at, needs_refresh=needs_refresh)
        steps.cwd, steps.env = self.cwd, self.env
        return steps

    def _left_as(self, plugin: PluginSpec) -> str:
        """Say how setup leaves a plugin whose release is unknown."""

        at = self.placements.get(plugin.name)
        stopped = self.adapter.resumed(at) if at is not None else None
        due = self.adapter.due(stopped) if stopped is not None else None
        if stopped is None or due is None or not due.why or due.blocker:
            return "Setup leaves the plugin as it is."
        assert stopped.release is not None
        return f"{due.why} To finish the switch with {stopped.release.tag}, run: {self._commands(stopped)}."

    def _commands(self, at: Placement) -> str:
        """Return the commands of a placement's steps as one line for a shell."""

        steps = self.adapter.plan_channel(at, needs_refresh=False)
        return " && ".join(shlex.join(action.command) for action in steps.actions if action.command)

    def _skip(self, plugin: PluginSpec, reason: str) -> Steps:
        return Steps(
            [
                PlannedAction(
                    kind="skip",
                    component=f"{self.client}:{plugin.name}",
                    description=f"Skipping {self.client} plugin '{plugin.name}': {reason}",
                    status="skipped",
                )
            ]
        )
