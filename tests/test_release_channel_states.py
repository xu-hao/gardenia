"""Every state a client can be in when a plugin's channel is set, and every step of the way to that channel failing.

The matrix: the channel that is wanted, where the plugin's marketplace is registered (for Antigravity, what gardenia
recorded), the installed copy, and the step that fails. Each cell runs the real command line against fake clients.
"""

from __future__ import annotations

from pathlib import Path
from typing import Any

import pytest

import release_fakes
from release_host import PLUGIN, PLUGIN_ID, REPOSITORY, WRITE_ERROR, ReleaseHost

OLD, NEW = "v0.9.0", "v0.10.0"
OTHER_REPOSITORY = "another-owner/demo"

# Where the marketplace is registered before the run. The second group is gardenia's own directory, and each of those
# states is reached by running gardenia. So is "former-directory", which is that directory under another XDG_DATA_HOME.
ELSEWHERE = ("unregistered", "default-branch", "pinned-tag", "other-directory", "returned", "former-directory")
OURS = ("old-release", "new-release", "no-release", "other-repository")

COPIES: dict[str, dict[str, Any] | None] = {
    "absent": None,
    "older": {"version": "0.9.0", "content": OLD},
    "at-release": {"version": "0.10.0", "content": NEW},
    # The default branch often carries the version number of the last release.
    "unreleased": {"version": "0.10.0", "content": "head"},
    "newer": {"version": "0.11.0", "content": "head"},
    "disabled": {"version": "0.9.0", "content": OLD, "enabled": False},
    "no-version": {"version": None, "content": OLD},
}
# Copies that setup does not manage, by client. "beside" comes with a managed copy, "instead" without one.
UNMANAGED = {
    "claude": {
        "project-instead": [{"id": PLUGIN_ID, "scope": "project", "projectPath": "/srv/work"}],
        "project-beside": [{"id": PLUGIN_ID, "scope": "project", "projectPath": "/srv/work"}],
        "marketplace-instead": [{"id": f"{PLUGIN}@other", "scope": "user"}],
        "marketplace-beside": [{"id": f"{PLUGIN}@other", "scope": "user"}],
        "neighbour-beside": [{"id": f"helper@{PLUGIN}", "scope": "user"}],
    },
    "codex": {"marketplace-beside": [f"{PLUGIN}@other"], "neighbour-beside": [f"helper@{PLUGIN}"]},
    "agy": {},
}


def place(host: ReleaseHost, registration: str, copy: str) -> None:
    """Bring the fake host into a state of the matrix."""

    client = host.client
    if registration == "former-directory":
        host.set_channel("release")
        data, host.env["XDG_DATA_HOME"] = host.env["XDG_DATA_HOME"], str(host.root / "former")
        host.setup()
        assert host.code == 0, host.log
        host.env["XDG_DATA_HOME"] = data
    elif registration in (*OURS, "returned"):
        host.set_channel("release")
        host.origin["tags"] = [OLD] if registration in ("old-release", "returned") else [OLD, NEW]
        if registration == "other-repository":
            host.add_origin(OTHER_REPOSITORY, PLUGIN, (OLD, NEW))
            host.entry = f'source = "{OTHER_REPOSITORY}"'
            host.write_config()
        if registration == "no-release":
            host.fail("agy plugin install" if client == "agy" else f"{client} plugin {'install' if client == 'claude' else 'add'}")
        host.setup()
        assert host.code == (1 if registration == "no-release" else 0), host.log
        if registration == "returned":
            host.set_channel("default-branch")
            host.setup()
            assert host.code == 0, host.log
        host.entry = f'source = "{REPOSITORY}"'
        host.write_config()
    elif client != "agy" and registration != "unregistered":
        known = {
            "default-branch": {"url": REPOSITORY},
            "pinned-tag": {"url": REPOSITORY, "ref": OLD},
            "other-directory": {"path": str(host.root / "elsewhere")},
        }[registration]
        host.state[client]["marketplaces"][PLUGIN] = known
        for name in (release_fakes.CLAUDE_FILE, release_fakes.CODEX_FILE):
            path = host.root / "elsewhere" / name
            path.parent.mkdir(parents=True, exist_ok=True)
            plugin = f'{{"name": "{PLUGIN}", "source": "./", "policy": {{}}, "category": "x"}}'
            helper = plugin.replace(PLUGIN, "helper")
            path.write_text(f'{{"name": "{PLUGIN}", "owner": {{"name": "x"}}, "plugins": [{plugin}, {helper}]}}', encoding="utf-8")
        (host.root / "elsewhere" / "plugin.json").write_text(f'{{"name": "{PLUGIN}", "version": "0.9.0"}}', encoding="utf-8")
    host.origin["tags"] = [OLD, NEW]
    set_copy(host, copy)


def set_copy(host: ReleaseHost, copy: str) -> None:
    managed = COPIES.get(copy) if copy in COPIES else (None if copy.endswith("instead") else COPIES["older"])
    others = UNMANAGED[host.client].get(copy, [])
    mine = host.state[host.client]
    if host.client == "claude":
        mine["plugins"] = [{**other, "version": "0.1.0", "enabled": True, "content": "unmanaged"} for other in others]
        mine["saved"] = {}
        if managed is not None:
            mine["plugins"].append({"id": PLUGIN_ID, "scope": "user", "enabled": True, **managed})
            mine["saved"][PLUGIN_ID] = "options and data"
        return
    mine["plugins"] = {other: {"version": "0.1.0", "enabled": True, "content": "unmanaged"} for other in others}
    if f"{PLUGIN}@other" in others:
        mine["marketplaces"]["other"] = {"url": "another-owner/other"}
    if managed is not None:
        mine["plugins"][PLUGIN if host.client == "agy" else PLUGIN_ID] = {"enabled": True, **managed}


def unmanaged(host: ReleaseHost) -> list[Any]:
    plugins = host.state[host.client]["plugins"]
    return [copy for copy in (plugins if host.client == "claude" else plugins.values()) if copy["content"] == "unmanaged"]


def listed(client: str, registration: str, copy: str) -> bool:
    """Whether the client lists a copy that setup manages. Codex leaves out one that no marketplace offers."""

    if copy == "absent" or copy.endswith("instead"):
        return False
    return client != "codex" or registration != "unregistered"


def move(client: str, channel: str, registration: str, copy: str) -> str:
    """What the ticket asks of setup in this state: nothing, an install, a refresh, or a switch, and "blocked" for a skip."""

    installed, ours = listed(client, registration, copy), registration in OURS
    released = ours or registration == "former-directory"
    if client == "agy" and registration == "no-release":
        ours = False  # gardenia has noted that it was installing a release, and not which one it installed.
    if copy.endswith("instead"):
        return "blocked" if channel == "release" or ours else "nothing"
    if channel == "default-branch":
        step = "switch" if released else "today"
        if client == "agy" and released and not installed:
            step = "install"
    elif not ours:
        registered = client != "agy" and registration != "unregistered"
        step = "switch" if installed or registered else "install"
    elif not installed:
        step = "install"
    elif registration == "other-repository":
        step = "switch"
    elif registration == "new-release" and copy in ("at-release", "unreleased", "no-version"):
        step = "nothing"
    else:
        step = "refresh"
    # Removing the marketplace would take these along. Codex lists no neighbour that gardenia's marketplace does not offer.
    beside = copy == "project-beside" or (copy == "neighbour-beside" and not (client == "codex" and released))
    if step == "switch" and beside and registration != "unregistered":
        return "blocked"
    if client == "codex" and installed and copy == "disabled" and step in ("switch", "refresh"):
        return "blocked"
    return step


def cells() -> list[Any]:
    rows = []
    for client in ("claude", "codex", "agy"):
        for channel in ("release", "default-branch"):
            for registration in (*ELSEWHERE, *OURS):
                if client == "agy" and registration in ("pinned-tag", "other-directory", "default-branch", "former-directory"):
                    continue  # Antigravity registers no marketplaces.
                if channel == "default-branch" and registration not in (*OURS, "returned", "former-directory"):
                    continue  # The release channel has no part in these: see test_release_channel.py.
                for copy in (*COPIES, *UNMANAGED[client]):
                    if client == "claude" and registration in (*OURS, "former-directory") and copy == "unreleased":
                        continue  # A copy goes with its marketplace, so one from the default branch is never left there.
                    if channel == "default-branch" and registration == "former-directory":
                        if client != "codex" or not listed(client, registration, copy):
                            continue  # Only Codex's plugin list says where a plugin comes from.
                    if client == "codex" and (registration, copy) == ("unregistered", "disabled"):
                        continue  # Codex does not list the copy, so that it is disabled shows only during the install.
                    rows.append(pytest.param(client, channel, registration, copy, id=f"{client}-{channel}-{registration}-{copy}"))
    return rows


@pytest.mark.parametrize("client, channel, registration, copy", cells())
def test_every_state_reaches_its_channel_whichever_step_fails(
    tmp_path: Path, client: str, channel: str, registration: str, copy: str
) -> None:
    host = ReleaseHost(tmp_path, client)
    place(host, registration, copy)
    host.set_channel(channel)
    step = move(client, channel, registration, copy)
    start, others = host.snapshot(), unmanaged(host)
    had_options = host.state["claude"]["saved"] != {}
    disabled = copy == "disabled" and listed(client, registration, copy)

    report = host.check()
    reported, fixes = _reports(host, report), {finding["remediation"] for finding in host.findings(report)}
    assert host.commands == []
    # The check reports what setup would change. An install has a finding of its own.
    channel_reports = [text for text in reported if "is not installed for" not in text]
    assert bool(channel_reports) == (step in ("switch", "refresh", "blocked")), (step, reported)
    # Whatever it reports about the plugin, the fix is the one that works.
    if step in ("install", "switch", "refresh"):
        assert fixes == {"gardenia host setup"}
    if step == "blocked":
        assert len(fixes) == 1 and fixes.pop().endswith(", then run: gardenia host setup")

    plan = host.setup("--dry-run")
    assert host.commands == [] and host.snapshot() == start
    result = host.setup()
    assert host.code == 0, result
    assert host.commands == host.planned(plan)
    done, commands = host.snapshot(), list(host.commands)

    removed = [line for line in commands if " remove " in line or " uninstall " in line]
    if step in ("nothing", "blocked"):
        assert [line for line in commands if " enable " not in line] == []
        assert host.state[client] | {"plugins": None} == start[0][client] | {"plugins": None}
        assert [action["status"] for action in host.actions(result)][:1] == ["skipped"]
    if step in ("install", "refresh"):
        assert removed == []
    if step == "switch" and client != "agy":
        assert len(removed) == 1
        # Nothing but a switch loses what Claude Code saved, and both the plan and the check say so.
        for told in ([action["description"] for action in host.actions(plan)], reported):
            assert sum("saved options and data" in text for text in told) == int(client == "claude" and had_options)
    if step not in ("switch", "today") and client == "claude":
        assert host.state["claude"]["saved"] == start[0]["claude"]["saved"]
    if step in ("install", "refresh", "switch"):
        assert host.content() == (NEW if channel == "release" else "head")
        assert host.copy()["enabled"] is not (disabled and step == "switch")
        if client != "agy":
            assert host.marketplace() == ({"path": str(host.directory)} if channel == "release" else {"url": REPOSITORY})
    if channel == "release" and step not in ("nothing", "blocked"):
        assert host.recorded() == NEW
    if channel == "release":
        assert "head" not in {found["content"] for found in _copies(host)} - {found["content"] for found in _copies_of(start, client)}
    assert unmanaged(host) == others

    # A second run changes nothing, except that setup enables a disabled copy on the clients where it always has.
    host.setup()
    enable = [line for line in host.commands if " enable " in line]
    assert host.commands == enable and bool(enable) == (disabled and step == "switch" and client != "codex")

    # Whichever step fails, before or after it took effect, the next run ends where an undisturbed one does.
    writes = [action["path"] for action in plan["actions"] if action["kind"] == "write_file"]
    faults = [(number, mode) for number in range(len(commands)) for mode in ("fail", "fail-after")]
    for number, mode in [*faults, *((number, "write") for number in range(len(writes)))]:
        host.restore(start)
        if mode == "write":
            host.failing_write = number + 1
        else:
            host.fail(commands[number].partition(" <")[0], mode)
        result = host.setup()
        failed = next(action for action in result["actions"] if action["status"] == "failed")
        assert host.code == 1
        if mode == "write":
            assert (failed["path"], failed["stderr"]) == (writes[number], WRITE_ERROR)
            left = commands[len(host.commands) :]
        else:
            assert host.plain(" ".join(failed["command"])) == commands[number] == host.commands[-1]
            left = commands[number:]
            if mode == "fail-after" and left[0] in removed and listed(client, registration, copy):
                left = left[1:]  # The copy is gone, whatever the client says.
        gone = any(line in removed for line in commands[: len(commands) - len(left)])
        assert [host.plain(line) for line in failed.get("recovery", [])] == (left if gone else [])
        if not gone and host.content() != NEW:
            # The copy is still the one that was there, so gardenia's file must not name the release.
            assert host.recorded() == _recorded_in(start, host)
        stopped = host.snapshot()
        if gone:
            # Codex lists the old copy again, so its check reports the switch until the next run. So it does for a
            # disabled plugin in Claude Code, until when enabling it would not last.
            assert bool(_reports(host, host.check())) == (client == "codex" or disabled or stopped[0] != done[0])
            # The commands that the error names finish the switch on their own, and the next run has nothing to add.
            _by_hand(host, failed.get("recovery", []))
            assert host.snapshot()[0] == done[0]
            assert bool(_reports(host, host.check())) == (client == "codex" or disabled)
            host.setup()
            assert host.code == 0 and settled(host.snapshot()) == settled(done)
            assert host.commands == (commands[-1:] if client == "codex" else [])
            host.restore(stopped)
            if channel == "release" and copy in ("older", "disabled"):
                _finish_without_tags(host, done)
                host.restore(stopped)
        host.setup()
        assert host.code == 0
        assert settled(host.snapshot()) == settled(done)
        if step == "switch" and copy in ("older", "disabled"):
            host.restore(stopped)
            _give_up(host, channel, start, disabled)


def _by_hand(host: ReleaseHost, commands: list[str]) -> None:
    """Run commands that gardenia printed, as a user does."""

    for command in commands:
        release_fakes.answer(host.state, command.split()[0], command.split()[1:], "/", str(host.bin))


def _finish_without_tags(host: ReleaseHost, done: tuple[Any, dict[str, str]]) -> None:
    """After a switch that stopped, let the tags be unreadable: setup waits, and its skip has the commands that finish."""

    stopped = host.snapshot()
    host.origin["unreadable"] = 6  # The attempts of one check and one setup.
    reported = [finding for finding in host.findings(host.check()) if "stopped" in finding["message"]]
    skip = host.actions(host.setup())[0]
    assert host.code == 0 and host.commands == [] and host.snapshot() == stopped and skip["status"] == "skipped"
    assert bool(reported) == (host.client == "codex" or stopped[0] != done[0])
    assert ("To finish the switch" in skip["description"]) == bool(reported)
    for finding in reported:
        # The commands come last, so that they can be copied as they are.
        assert skip["description"].endswith(f"{finding['message']} To finish the switch with {NEW}, run: {finding['remediation']}")
        _by_hand(host, finding["remediation"].split(" && "))
    assert host.snapshot()[0] == done[0]


def _give_up(host: ReleaseHost, channel: str, start: tuple[Any, dict[str, str]], disabled: bool) -> None:
    """After a switch that stopped, set the channel back, and expect setup to bring the plugin back to where it was."""

    # Antigravity registers nothing. There, gardenia notes an install just before it.
    noted = any('"installing": ' in text for text in host.snapshot()[1].values())
    moved = noted if host.client == "agy" else host.marketplace() != _marketplace_in(start, host)
    host.set_channel("release" if channel == "default-branch" else "default-branch")
    host.setup()
    assert host.code == 0
    if moved:
        assert host.content() == ("head" if channel == "release" else NEW)
    if moved and host.client != "agy":
        assert host.marketplace() == ({"url": REPOSITORY} if channel == "release" else {"path": str(host.directory)})
        assert host.copy()["enabled"] is not disabled
    assert _reports(host, host.check()) == []
    host.setup()
    assert [line for line in host.commands if " enable " not in line] == []
    host.set_channel(channel)


def settled(snapshot: tuple[Any, dict[str, str]]) -> tuple[Any, dict[str, str]]:
    """A snapshot without the records that are empty, which say the same as no record."""

    return snapshot[0], {name: text for name, text in snapshot[1].items() if text != "{}\n"}


def _reports(host: ReleaseHost, report: dict[str, Any]) -> list[str]:
    """What the check says about the plugin, apart from a copy that is disabled."""

    messages = [finding["message"] for finding in host.findings(report)]
    return [message for message in messages if "is installed but disabled" not in message]


def _marketplace_in(snapshot: tuple[Any, dict[str, str]], host: ReleaseHost) -> dict[str, Any] | None:
    known = snapshot[0][host.client]["marketplaces"].get(PLUGIN)
    return {key: value for key, value in known.items() if key != "seen"} if known is not None else None


def _copies(host: ReleaseHost) -> list[dict[str, Any]]:
    return _copies_of(host.snapshot(), host.client)


def _copies_of(snapshot: tuple[Any, dict[str, str]], client: str) -> list[dict[str, Any]]:
    plugins = snapshot[0][client]["plugins"]
    return plugins if client == "claude" else list(plugins.values())


def _recorded_in(snapshot: tuple[Any, dict[str, str]], host: ReleaseHost) -> str | None:
    now = host.snapshot()
    host.restore(snapshot)
    recorded = host.recorded()
    host.restore(now)
    return recorded
