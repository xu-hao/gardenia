"""The release channel on one host: where each client's plugins come from, and what brings them to their release.

Nothing here spells a client's name, files, or commands. The adapters in clients.py know those.
"""

from __future__ import annotations

from dataclasses import replace
import os
from pathlib import Path
from typing import Any, Mapping, Sequence

from gardenia.clients import ADAPTERS, Placement, Steps
from gardenia.models import RELEASE_CHANNEL, Finding, PlannedAction, PluginSpec
from gardenia.releases import WantedRelease


class ClientChannels:
    """One client's plugins, as far as the release channel has a part in them.

    It has a part in a plugin on the release channel, and in one that this client was once given from a release. A host
    that never used the channel has neither, so nothing more is read and the same commands run as without it.
    """

    def __init__(self, client: str, specs: Sequence[PluginSpec], *, root: Path, env: Mapping[str, str]) -> None:
        self.client = client
        self.adapter = ADAPTERS[client]
        self.root = root
        self.tracked = {
            spec.name: spec
            for spec in specs
            if spec.channel == RELEASE_CHANNEL or os.path.exists(root / spec.name / self.adapter.release_file)
        }
        # Where the client's commands run, and with what environment.
        self.cwd, self.env = self.adapter.outside_projects(env) if self.tracked else (None, env)
        self.placements: dict[str, Placement] = {}
        # The marketplace list command, when its output could not be read.
        self.unread_command: str | None = None
        # The plugins whose directory of gardenia's keeps the client from listing any plugin.
        self.broken: list[str] = []

    def assess(
        self,
        path: str,
        entries: Any,
        states: Mapping[str, dict[str, Any]],
        releases: Mapping[str, WantedRelease],
        findings: list[Finding],
    ) -> None:
        """Read where each tracked plugin comes from, and report the ones that are not where their channel wants them."""

        if not self.tracked:
            return
        registrations, command = self.adapter.read_registrations(path, env=self.env, cwd=self.cwd, findings=findings)
        if registrations is None:
            self.unread_command = command
            return
        for name, spec in self.tracked.items():
            at = Placement(
                plugin=spec,
                state=states[name],
                directory=self.root / name,
                registration=registrations.get(name),
                bystanders=self.adapter.bystanders(entries, name),
            )
            self.placements[name] = at
            states[name]["registered_channel"] = self.adapter.registered_channel(at)
            wanted = releases.get(name)
            # An unknown release is reported once for the plugin, not for each client.
            if wanted is None or wanted.release is not None:
                self._report(replace(at, release=wanted.release if wanted else None), findings)

    def _report(self, at: Placement, findings: list[Finding]) -> None:
        due = self.adapter.due(at)
        if due is None or not due.why:
            return
        message, remediation = due.why, "gardenia host setup"
        if due.blocker:
            message = f"{due.why} {due.blocker}"
            remediation = f"{due.steps[0].upper()}{due.steps[1:]}, then run: gardenia host setup"
        elif due.move == "switch" and at.state.get("installed") and self.adapter.switch_warning:
            remediation = f"gardenia host setup  # {self.adapter.switch_warning}"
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

        self.broken = self.adapter.broken_releases(error, self.root)
        for name in self.broken:
            findings.append(
                Finding(
                    scope="host",
                    severity="error",
                    component=f"{self.client}:{name}",
                    message=(
                        f"{self.adapter.label} cannot list any plugin, because gardenia's marketplace for '{name}' at "
                        f"{self.root / name} is missing or invalid."
                    ),
                    remediation="gardenia host setup",
                )
            )

    def plan_repairs(self) -> Steps:
        return Steps([self.adapter.plan_repair(name, self.root / name) for name in self.broken])

    def plan(
        self, plugin: PluginSpec, state: Mapping[str, Any], wanted: WantedRelease | None, *, needs_refresh: bool
    ) -> Steps:
        """Plan one plugin's steps. wanted is None for a plugin that is not on the release channel."""

        if wanted is not None and wanted.release is None:
            return self._skip(
                plugin,
                f"the release of {plugin.source} is unknown, because {wanted.problem}. Setup leaves the plugin as it is. "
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
