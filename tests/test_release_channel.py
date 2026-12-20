"""The release channel of host plugins: its setting, the tag it chooses, and what setup and the check say about it.

test_release_channel_states.py goes through every state of one client. The tests here cover one rule each.
"""

from __future__ import annotations

import json
import os
from pathlib import Path
import shutil
import signal
import subprocess
import sys
import time
from typing import Any
from unittest import mock

import pytest

import release_fakes
from conftest import make_isolated_env
from release_host import CLIENTS, GIT, PLUGIN, PLUGIN_ID, REPOSITORY, URL, WRITE_ERROR, ReleaseHost, settled

import gardenia
from gardenia import releases

SOURCE = {"PYTHONPATH": str(Path(gardenia.__file__).parents[1])}

INSTALL = {
    "claude": [
        "claude plugin marketplace add <directory>",
        f"claude plugin install {PLUGIN_ID} --scope user",
    ],
    "codex": ["codex plugin marketplace add <directory>", f"codex plugin add {PLUGIN_ID}"],
    "agy": [f"git clone --depth 1 --branch v0.10.0 {URL} <checkout>", "agy plugin install <checkout>"],
}
REFRESH = {
    "claude": [f"claude plugin marketplace update {PLUGIN}", f"claude plugin update {PLUGIN_ID} --scope user"],
    "codex": [f"codex plugin add {PLUGIN_ID}"],
    "agy": INSTALL["agy"],
}
SWITCH = {
    "claude": [f"claude plugin marketplace remove {PLUGIN}", *INSTALL["claude"]],
    "codex": [f"codex plugin marketplace remove {PLUGIN}", *INSTALL["codex"]],
    "agy": INSTALL["agy"],
}
SWITCH_BACK = {
    "claude": [
        f"claude plugin marketplace remove {PLUGIN}",
        f"claude plugin marketplace add {REPOSITORY}",
        f"claude plugin install {PLUGIN_ID} --scope user",
    ],
    "codex": [
        f"codex plugin marketplace remove {PLUGIN}",
        f"codex plugin marketplace add {REPOSITORY}",
        f"codex plugin add {PLUGIN_ID}",
    ],
    "agy": [f"agy plugin install https://github.com/{REPOSITORY}"],
}


def on_default_branch(tmp_path: Path, client: str, **options: Any) -> ReleaseHost:
    """A host that gardenia set up without the setting, and that has the setting now."""

    host = ReleaseHost(tmp_path, client, channel=None, **options)
    host.setup()
    assert host.code == 0 and host.content() == "head"
    host.set_channel("release")
    return host


def by_user(host: ReleaseHost, *lines: str) -> None:
    """Run commands that gardenia printed, and expect that they work."""

    for command in " && ".join(lines).split(" && "):
        assert release_fakes.answer(host.state, command.split()[0], command.split()[1:], "/", str(host.bin))[0] == 0, command


def checkout(path: Path) -> str:
    """Make a local copy of the plugin's repository, which is a marketplace for both clients, and return its path."""

    for name in (".claude-plugin/marketplace.json", ".agents/plugins/marketplace.json", "plugin.json"):
        (path / name).parent.mkdir(parents=True, exist_ok=True)
        plugin = {"name": PLUGIN, "source": "./", "policy": {}, "category": "x"}
        text = {"name": PLUGIN, "version": "0.1.0"} if name == "plugin.json" else {
            "name": PLUGIN, "owner": {"name": "x"}, "plugins": [plugin]
        }
        (path / name).write_text(json.dumps(text), encoding="utf-8")
    return str(path)


def set_in_project(host: ReleaseHost, *, enabled: bool) -> Path:
    """Enable or disable the plugin in the Claude Code settings of the project that gardenia runs in: return their path."""

    settings = host.cwd / ".claude" / "settings.json"
    settings.parent.mkdir()
    known = {PLUGIN: {"source": REPOSITORY}}
    text = json.dumps({"enabledPlugins": {PLUGIN_ID: enabled}, "extraKnownMarketplaces": known})
    settings.write_text(text, encoding="utf-8")
    return settings


# Without the setting.

TODAY = {
    "claude": {
        "list": ["claude plugin list --json"],
        "absent": [f"claude plugin marketplace add {REPOSITORY}", f"claude plugin install {PLUGIN_ID} --scope user"],
        "current": [],
        "upgrade": [f"claude plugin marketplace update {PLUGIN}", f"claude plugin update {PLUGIN_ID} --scope user"],
        "disabled": [f"claude plugin enable {PLUGIN_ID} --scope user"],
    },
    "codex": {
        "list": ["codex plugin list --json --disable remote_plugin"],
        "absent": [f"codex plugin marketplace add {REPOSITORY}", f"codex plugin add {PLUGIN_ID}"],
        "current": [],
        "upgrade": [f"codex plugin marketplace upgrade {PLUGIN}", f"codex plugin add {PLUGIN_ID}"],
        "disabled": [],
    },
    "agy": {
        "list": ["agy plugin list --json"],
        "absent": [f"agy plugin install https://github.com/{REPOSITORY}"],
        "current": [],
        "upgrade": [f"agy plugin uninstall {PLUGIN}", f"agy plugin install https://github.com/{REPOSITORY}"],
        "disabled": [f"agy plugin enable {PLUGIN}"],
    },
}


@pytest.mark.parametrize("channel", [None, "default-branch"])
@pytest.mark.parametrize("state", ["absent", "current", "upgrade", "disabled"])
@pytest.mark.parametrize("client", CLIENTS)
def test_without_the_release_channel_setup_runs_the_commands_it_always_ran(
    tmp_path: Path, client: str, state: str, channel: str | None
) -> None:
    host = ReleaseHost(tmp_path, client, channel=channel)
    if state != "absent":
        host.setup()
        host.copy()["enabled"] = state != "disabled"

    host.setup(*(["--upgrade"] if state == "upgrade" else []))

    assert host.code == 0
    tools = ["uv tool install --upgrade howhard", "uv tool install --upgrade agroute"] if state == "upgrade" else []
    reads = ["howhard --version", "agr --version", *TODAY[client]["list"], f"{client} --version"]
    assert [entry["line"] for entry in host.log] == [*reads, *tools, *TODAY[client][state]]
    assert {entry["cwd"] for entry in host.log} == {str(host.cwd)}
    assert not host.directory.exists()


@pytest.mark.parametrize("readable", [True, False])
def test_a_marketplace_that_is_gone_changes_nothing_without_the_release_channel(tmp_path: Path, readable: bool) -> None:
    host = ReleaseHost(tmp_path, channel=None)
    host.state["claude"]["marketplaces"][PLUGIN] = {"path": str(tmp_path / "gone")}
    copy = {"id": PLUGIN_ID, "scope": "user", "version": "0.9.0", "enabled": True, "content": "local"}
    host.state["claude"]["plugins"].append(copy)
    if not readable:
        host.fail("claude plugin marketplace list", times=100)

    report = host.check()
    plan = host.setup("--dry-run", "--upgrade")

    # Claude Code reports a load error for the plugin, and gardenia looks whether the directory was one of its own.
    reads = [(entry["line"], entry["cwd"]) for entry in host.log if entry["line"].startswith("claude plugin marketplace")]
    assert reads == [("claude plugin marketplace list --json", "/")]
    assert host.findings(report) == host.findings(report, "claude") == []
    assert report["host"]["clients"]["claude"]["plugins"][PLUGIN]["registered_channel"] is None
    assert host.planned(plan)[-2:] == TODAY["claude"]["upgrade"]
    assert host.state["claude"]["plugins"] == [copy]


def test_a_load_error_of_another_plugin_reads_nothing_more(tmp_path: Path) -> None:
    host = ReleaseHost(tmp_path, channel=None)
    host.setup()
    host.state["claude"]["marketplaces"]["other"] = {"path": str(tmp_path / "gone")}
    host.state["claude"]["plugins"].append({"id": "other@other", "scope": "user", "version": "1.0.0", "enabled": True, "content": "x"})

    host.check()

    assert not any("marketplace" in entry["line"] for entry in host.log)


# The setting.


def channels(host: ReleaseHost) -> dict[str, str]:
    return {name: plugin["channel"] for name, plugin in host.check()["host"]["plugins"].items()}


@pytest.mark.parametrize(
    "host_wide, entry, expected",
    [
        (None, "", "default-branch"),
        (None, 'channel = "release"', "release"),
        (None, 'channel = "default-branch"', "default-branch"),
        ("default-branch", 'channel = "release"', "release"),
        ("release", "", "release"),
        ("release", 'channel = "default-branch"', "default-branch"),
        ("release", 'channel = "release"', "release"),
    ],
)
def test_a_plugin_entry_overrides_the_host_wide_channel(
    tmp_path: Path, host_wide: str | None, entry: str, expected: str
) -> None:
    host = ReleaseHost(tmp_path, channel=host_wide, entry=f'source = "{REPOSITORY}"\n{entry}')
    host.builtins["howhard"] += f"\n{entry}"
    host.write_config()

    found = channels(host)

    assert found[PLUGIN] == found["howhard"] == expected
    assert found["agrein"] == (host_wide or "default-branch")
    assert host.check()["host"]["config"]["plugin_channel"] == (host_wide or "default-branch")
    host.setup()
    assert host.content() == ("v0.10.0" if expected == "release" else "head")


@pytest.mark.parametrize("value", ['"stable"', '"Release"', '""', "true", "1", '["release"]'])
@pytest.mark.parametrize("place", ["plugin_channel", "channel"])
def test_any_other_channel_is_a_configuration_error_before_anything_runs(tmp_path: Path, place: str, value: str) -> None:
    host = ReleaseHost(tmp_path, channel=None)
    if place == "plugin_channel":
        host.tools = f"plugin_channel = {value}"
    else:
        host.entry += f"\nchannel = {value}"
    host.write_config()

    host.run("host", "setup", "--clients", "claude")

    assert host.code == 2 and host.log == []
    label = "'plugin_channel'" if place == "plugin_channel" else f"'channel' for plugin '{PLUGIN}'"
    assert f"{label} must be one of: default-branch, release; got " in host.err


@pytest.mark.parametrize("client", CLIENTS)
@pytest.mark.parametrize("entry, code", [("", 0), ('channel = "default-branch"', 0), ('channel = "release"', 2)])
def test_a_local_plugin_keeps_its_path_and_has_no_release(tmp_path: Path, client: str, entry: str, code: int) -> None:
    host = ReleaseHost(tmp_path, client, entry=f'source = "{checkout(tmp_path / "checkout")}"\n{entry}')

    host.run("host", "setup", "--clients", client)

    assert host.code == code
    if code == 2:
        assert host.log == []
        assert f"plugin '{PLUGIN}' cannot set channel = \"release\": its source is a local path" in host.err
        return
    assert host.content() == "local"
    assert not any(line.startswith("git ls-remote") for line in (entry["line"] for entry in host.log))
    assert channels(host)[PLUGIN] == "local"


# Which tag.


@pytest.mark.parametrize(
    "tags, wanted",
    [
        (("v0.9.0", "v0.10.0"), "v0.10.0"),
        (("v0.10.0", "v0.9.0"), "v0.10.0"),
        (("v1.0.0", "v1.1.0-rc.1", "v2.0.0-alpha"), "v1.0.0"),
        (("v1.0.0", "1.2.0", "v1.3", "v01.4.0", "v1.5.0+build.1", "release-v1.6.0", "vendor/v1.7.0", "V1.8.0"), "v1.0.0"),
        (("v1.0.0-rc.1", "nightly"), None),
        ((), None),
    ],
)
@pytest.mark.parametrize("client", CLIENTS)
def test_the_newest_stable_tag_is_wanted(tmp_path: Path, client: str, tags: tuple[str, ...], wanted: str | None) -> None:
    host = ReleaseHost(tmp_path, client, tags=tags)

    report = host.check()["host"]["plugins"][PLUGIN]
    result = host.setup()

    assert host.code == 0
    assert report["wanted_tag"] == host.content() == host.recorded() == wanted
    if wanted is None:
        assert report["reason"] == "its repository has no vMAJOR.MINOR.PATCH tag"
        assert host.commands == []
        assert [action["kind"] for action in host.actions(result)] == ["skip"]


def with_cli(host: ReleaseHost, version: str | None, index: tuple[str, ...] = ()) -> None:
    host.state["binaries"][PLUGIN], host.state["index"][PLUGIN] = PLUGIN, list(index)
    if version is not None:
        host.add_cli(PLUGIN, version)
    host.tools = f'[[tools]]\nname = "{PLUGIN}"\npackage = "{PLUGIN}"'
    host.entry = f'source = "{REPOSITORY}"\ncli = "{PLUGIN}"'
    host.write_config()


@pytest.mark.parametrize(
    "version, wanted, reason",
    [
        ("0.9.0", "v0.9.0", None),
        ("0.9.7", "v0.9.0", None),
        ("0.10.0-rc.1", "v0.9.0", None),
        ("0.10.0", "v0.10.0", None),
        ("0.11.0", "v0.10.0", None),
        ("0.8.0", None, f"every release is above its CLI '{PLUGIN}' 0.8.0"),
        ("unknown", None, f"the version of its CLI '{PLUGIN}' could not be read"),
        (None, None, f"its CLI '{PLUGIN}' was not found on PATH"),
    ],
)
def test_a_plugin_does_not_pass_its_linked_cli(
    tmp_path: Path, version: str | None, wanted: str | None, reason: str | None
) -> None:
    host = ReleaseHost(tmp_path)
    with_cli(host, version)

    report = host.check()

    assert report["host"]["plugins"][PLUGIN] == {
        "source": REPOSITORY,
        "channel": "release",
        "wanted_tag": wanted,
        "status": "unknown" if reason else "ok",
        "reason": reason,
    }
    assert [finding["message"] for finding in host.findings(report, f"plugin:{PLUGIN}")] == (
        [f"The release of plugin '{PLUGIN}' ({REPOSITORY}) is unknown, because {reason}."] if reason else []
    )


@pytest.mark.parametrize(
    "version, args, index, installed, tag",
    [
        ("0.9.0", (), ("0.10.0",), "0.9.0", "v0.9.0"),
        ("0.9.0", ("--upgrade",), ("0.10.0",), "0.10.0", "v0.10.0"),
        # The package index can lag behind the tags, and the plugin waits for it.
        ("0.8.0", ("--upgrade",), ("0.9.0",), "0.9.0", "v0.9.0"),
        (None, (), ("0.9.0",), "0.9.0", "v0.9.0"),
    ],
)
def test_the_release_follows_the_cli_that_this_run_leaves_installed(
    tmp_path: Path, version: str | None, args: tuple[str, ...], index: tuple[str, ...], installed: str, tag: str
) -> None:
    host = ReleaseHost(tmp_path)
    with_cli(host, version, index)

    plan = host.setup("--dry-run", *args)
    if version is None or args:
        note = f"This run changes the {PLUGIN} CLI first, and then chooses the newest release that is not above it."
        assert host.actions(plan)[0]["description"].endswith(note)
        assert "release v0.10.0" in host.actions(plan)[0]["description"]
    host.setup(*args)

    assert host.code == 0
    assert host.state["clis"][PLUGIN] == installed
    assert host.content() == host.recorded() == tag


def test_a_cli_change_promises_no_release_when_the_tags_are_unreadable(tmp_path: Path) -> None:
    host = ReleaseHost(tmp_path)
    with_cli(host, "0.9.0", ("0.10.0",))
    host.origin["unreadable"] = 3

    skip = host.actions(host.setup("--upgrade", "--dry-run"))[0]["description"]

    assert "the release of example-owner/demo is unknown" in skip and "This run changes" not in skip


def test_a_cli_held_to_the_brokers_line_holds_its_plugin(tmp_path: Path) -> None:
    host = ReleaseHost(tmp_path, platform="linux", entry="", channel=None)
    host.builtins["agcoord"] = 'clients = ["claude"]\nchannel = "release"'
    host.write_config()
    host.add_origin("xu-hao/agcoord", "agcoord", ("v0.14.0", "v0.14.1", "v0.15.0"))
    host.state["index"].update(portula=["0.2.0"], agcoord=["0.14.0", "0.14.1", "0.15.0"])
    for name, version in (("agc", "0.14.0"), ("portula", "0.2.0")):
        host.add_cli(name, version)
    host.add_command("agcoord-broker")

    plan = host.setup("--upgrade", "--dry-run")
    assert "release v0.14.1" in host.actions(plan, "agcoord")[0]["description"]
    host.setup("--upgrade")

    assert host.code == 0, host.log
    assert host.state["clis"]["agc"] == "0.14.1"
    assert [copy["content"] for copy in host.state["claude"]["plugins"]] == ["v0.14.1"]
    assert host.check()["host"]["plugins"]["agcoord"]["wanted_tag"] == "v0.14.1"


def test_a_cli_that_does_not_run_here_holds_nothing_back(tmp_path: Path) -> None:
    host = ReleaseHost(tmp_path, entry="")
    host.builtins["agcoord"] = host.builtins["portula"] = 'clients = ["claude"]'
    host.write_config()
    host.add_origin("xu-hao/agcoord", "agcoord", ("v0.14.1", "v0.15.0"))

    plugins = host.check()["host"]["plugins"]
    host.setup()

    assert plugins["agcoord"]["wanted_tag"] == "v0.15.0"
    assert [plugins["portula"][key] for key in ("wanted_tag", "status", "reason")] == [None, "skipped", "platform-unsupported"]
    assert [plugins["howhard"][key] for key in ("wanted_tag", "status", "reason")] == [None, "skipped", "no-inspected-client"]
    assert [copy["content"] for copy in host.state["claude"]["plugins"]] == ["v0.15.0"]
    text = host.run("host", "check", "--clients", "claude")
    assert "agcoord=release (v0.15.0), howhard=release (no-inspected-client)" in text
    assert "portula=release (platform-unsupported)" in text


# When the tag cannot be read.


@pytest.mark.parametrize("failures", [1, 2])
def test_a_failed_tag_read_is_tried_again(tmp_path: Path, failures: int) -> None:
    host = ReleaseHost(tmp_path)
    host.origin["unreadable"] = failures

    host.setup()

    assert [entry["line"] for entry in host.log if "ls-remote" in entry["line"]] == [f"git ls-remote --tags {URL}"] * (failures + 1)
    assert host.content() == "v0.10.0"


@pytest.mark.parametrize("cause", ["fails", "hangs", "no-git"])
@pytest.mark.parametrize("installed", [None, "default-branch", "release"])
@pytest.mark.parametrize("client", CLIENTS)
def test_an_unreadable_tag_leaves_the_plugin_as_it_is(
    tmp_path: Path, client: str, installed: str | None, cause: str
) -> None:
    host = ReleaseHost(tmp_path, client, channel=installed)
    if installed is not None:
        host.setup()
    host.set_channel("release")
    before = host.snapshot()
    command = f"git ls-remote --tags {URL}"
    if cause == "no-git":
        (host.bin / "git").unlink()
        reason, remedy = "git was not found on PATH", "Install git."
    else:
        host.fail("git ls-remote", "fail" if cause == "fails" else "hang", times=100)
        detail = "git: the test made this command fail" if cause == "fails" else "Command timed out after 15.0s"
        reason, remedy = f"'{command}' failed 3 times: {detail}", f"Run '{command}' to see why."

    result = host.setup("--upgrade") if installed else host.setup()

    assert host.code == 0
    assert [entry["line"] for entry in host.log].count(command) == (0 if cause == "no-git" else 3)
    assert not any(PLUGIN in line for line in host.commands)
    assert host.snapshot() == before
    left = "Setup leaves the plugin as it is." if installed else "Setup does not install it."
    assert [(action["status"], action["description"]) for action in host.actions(result)] == [
        ("skipped", f"Skipping {client} plugin '{PLUGIN}': the release of {REPOSITORY} is unknown, because {reason}. {left} {remedy}")
    ]
    report = host.check()
    # Setup cannot install a plugin whose release is unknown, so the check does not send the user there.
    assert [finding["remediation"] for finding in host.findings(report)] == ([] if installed else [remedy])
    plugin = report["host"]["plugins"][PLUGIN]
    assert (plugin["wanted_tag"], plugin["status"], plugin["reason"]) == (None, "unknown", reason)
    assert host.findings(report, f"plugin:{PLUGIN}") == [
        {
            "scope": "host",
            "severity": "warning",
            "component": f"plugin:{PLUGIN}",
            "message": f"The release of plugin '{PLUGIN}' ({REPOSITORY}) is unknown, because {reason}.",
            "remediation": remedy,
        }
    ]
    assert f"{PLUGIN}=release (unknown)" in host.run("host", "check", "--clients", client)


def test_tags_are_read_without_a_prompt_outside_the_current_repository_with_bounded_retries(tmp_path: Path) -> None:
    host = ReleaseHost(tmp_path)
    runs, pauses = [], []

    def run_cmd(argv: list[str], **options: Any) -> Any:
        runs.append((argv, options["cwd"], options["timeout"], options["env"]["GIT_TERMINAL_PROMPT"]))
        return mock.Mock(ok=False, stderr="fatal:\n  no route.\n", stdout="", returncode=128)

    with mock.patch.object(releases, "run_cmd", run_cmd):
        read = releases.read_release_tags(URL, host.env, pause=pauses.append)

    assert runs == [(["git", "ls-remote", "--tags", URL], "/", 15.0, "0")] * 3
    assert pauses == [1.0, 2.0]
    assert read.problem == f"'git ls-remote --tags {URL}' failed 3 times: fatal: no route"


def test_an_interrupt_ends_the_attempts_that_are_still_to_come(tmp_path: Path) -> None:
    host = ReleaseHost(tmp_path, processes=True)
    host.origin["unreadable"] = 100
    state = Path(host.env["FAKE_HOST_STATE"])
    state.write_text(json.dumps(host.state), encoding="utf-8")
    code = (
        "import sys; from gardenia import cli, releases; releases.TAG_READ_PAUSES_SECONDS = (600.0,); "
        "sys.exit(cli.main(['host', 'check', '--clients', 'claude']))"
    )
    run = subprocess.Popen([sys.executable, "-c", code], env={**host.env, **SOURCE}, cwd=host.cwd, stderr=subprocess.DEVNULL)
    try:
        while not any("ls-remote" in entry["line"] for entry in json.loads(state.read_text(encoding="utf-8"))["log"]):
            assert run.poll() is None
            time.sleep(0.05)
        run.send_signal(signal.SIGINT)
        run.wait(timeout=60)
    finally:
        run.kill()
        run.wait()

    assert run.returncode != 0


def test_the_tags_of_a_real_repository(tmp_path: Path) -> None:
    env, _home, _bin = make_isolated_env(tmp_path)
    origin = tmp_path / "origin"
    identity = ["-c", "user.name=Test", "-c", "user.email=test@example.com"]
    for args in (
        ["init", "-q", str(origin)],
        ["-C", str(origin), *identity, "commit", "-q", "--allow-empty", "-m", "first"],
        ["-C", str(origin), "tag", "v0.9.0"],
        ["-C", str(origin), *identity, "tag", "-a", "v0.10.0", "-m", "annotated"],
        ["-C", str(origin), "tag", "v0.11.0-rc.1"],
        ["-C", str(origin), "branch", "v0.12.0"],
    ):
        subprocess.run([GIT, *args], check=True, env=env)

    read = releases.read_release_tags(origin.as_uri(), env)

    assert sorted(read.tags) == ["v0.10.0", "v0.9.0"] and read.problem == ""
    assert releases.newest_release_tag(read.tags) == "v0.10.0"


# Where the release comes from.


@pytest.mark.parametrize(
    "source, url",
    [
        (REPOSITORY, URL),
        (f"{REPOSITORY}.git", URL),
        (f"https://git.example.com/{REPOSITORY}.git", f"https://git.example.com/{REPOSITORY}.git"),
        (f"git+https://git.example.com/{REPOSITORY}.git", f"https://git.example.com/{REPOSITORY}.git"),
        (f"ssh://git@git.example.com/{REPOSITORY}.git", f"ssh://git@git.example.com/{REPOSITORY}.git"),
        (f"git@git.example.com:{REPOSITORY}.git", f"git@git.example.com:{REPOSITORY}.git"),
        (f"file:///srv/git/{REPOSITORY}.git", f"file:///srv/git/{REPOSITORY}.git"),
    ],
)
@pytest.mark.parametrize("client", CLIENTS)
def test_every_kind_of_git_source_has_releases(tmp_path: Path, client: str, source: str, url: str) -> None:
    host = ReleaseHost(tmp_path, client, entry=f'source = "{source}"')

    host.setup()

    assert host.code == 0 and host.content() == "v0.10.0"
    assert f"git ls-remote --tags {url}" in [entry["line"] for entry in host.log]
    if client == "agy":
        assert host.commands[0] == f"git clone --depth 1 --branch v0.10.0 {url} <checkout>"
        assert json.loads((host.directory / "agy.json").read_text(encoding="utf-8")) == {"url": url, "tag": "v0.10.0"}
    elif client == "claude":
        assert json.loads((host.directory / ".claude-plugin/marketplace.json").read_text(encoding="utf-8")) == {
            "name": PLUGIN,
            "description": f"The release of {PLUGIN} that gardenia host setup installs.",
            "owner": {"name": "gardenia"},
            "plugins": [{"name": PLUGIN, "source": {"source": "url", "url": url, "ref": "v0.10.0"}}],
        }
    else:
        assert json.loads((host.directory / ".agents/plugins/marketplace.json").read_text(encoding="utf-8")) == {
            "name": PLUGIN,
            "plugins": [
                {
                    "name": PLUGIN,
                    "source": {"source": "url", "url": url, "ref": "v0.10.0"},
                    "policy": {"installation": "AVAILABLE", "authentication": "ON_INSTALL"},
                    "category": "Productivity",
                }
            ],
        }


def test_another_spelling_of_the_same_repository_is_not_another_source(tmp_path: Path) -> None:
    host = ReleaseHost(tmp_path)
    host.setup()
    host.entry = f'source = "git@github.com:{REPOSITORY}.git"'
    host.write_config()

    assert [action["kind"] for action in host.actions(host.setup())] == ["skip"]
    assert host.findings(host.check()) == []
    host.origin["tags"].append("v0.11.0")
    host.setup()

    assert host.commands == REFRESH["claude"]
    assert f"git@github.com:{REPOSITORY}.git" in (host.directory / ".claude-plugin/marketplace.json").read_text(encoding="utf-8")


def test_an_address_that_only_git_can_parse_is_compared_as_it_is(tmp_path: Path) -> None:
    # Git accepts a host name in brackets. Python's URL parser accepts only an IP address there.
    host = ReleaseHost(tmp_path, entry=f'source = "ssh://git@[git.example.com]:22/{REPOSITORY}.git"')
    host.setup()
    assert host.code == 0 and host.content() == "v0.10.0"

    assert host.findings(host.check()) == []
    host.setup()
    assert host.commands == []


@pytest.mark.parametrize(
    "value, root", [(None, "home/.local/share"), ("relative/data", "home/.local/share"), ("~/data", "home/data"), ("", "home/.local/share")]
)
def test_the_directory_follows_xdg_data_home(tmp_path: Path, value: str | None, root: str) -> None:
    host = ReleaseHost(tmp_path)
    host.env.pop("XDG_DATA_HOME")
    if value is not None:
        host.env["XDG_DATA_HOME"] = value

    host.setup()

    directory = tmp_path / root / "gardenia" / "marketplaces" / PLUGIN
    assert host.marketplace() == {"path": str(directory)}
    assert (directory / ".claude-plugin" / "marketplace.json").is_file()


# What setup plans.


@pytest.mark.parametrize("client", CLIENTS)
def test_opting_in_then_a_new_release_then_opting_out(tmp_path: Path, client: str) -> None:
    host = on_default_branch(tmp_path, client)
    host.state["claude"]["saved"] = {PLUGIN_ID: "options"}

    host.setup()
    assert (host.code, host.commands) == (0, SWITCH[client])
    assert host.content() == host.recorded() == "v0.10.0"

    host.state["claude"]["saved"] = {PLUGIN_ID: "new options"}
    assert [action["kind"] for action in host.actions(host.setup("--upgrade"))] == ["skip"]

    host.origin["tags"].append("v0.11.0")
    finding = host.findings(host.check())[0]
    assert finding["message"] == f"Plugin '{PLUGIN}' in client '{client}' is 0.10.0, older than its release v0.11.0."
    assert finding["remediation"] == "gardenia host setup"
    host.setup()
    assert host.commands == [line.replace("v0.10.0", "v0.11.0") for line in REFRESH[client]]
    assert host.content() == host.recorded() == "v0.11.0"
    assert host.findings(host.check()) == []
    assert host.state["claude"]["saved"] == {PLUGIN_ID: "new options"}

    host.set_channel("default-branch")
    assert "not " in host.findings(host.check())[0]["message"]
    host.setup()
    assert (host.code, host.commands) == (0, SWITCH_BACK[client])
    assert host.content() == "head" and host.findings(host.check()) == []
    host.setup()
    assert host.commands == []


@pytest.mark.parametrize("client", CLIENTS)
def test_the_first_install_comes_from_the_release(tmp_path: Path, client: str) -> None:
    host = ReleaseHost(tmp_path, client)
    missing = host.findings(host.check())
    assert [(finding["severity"], finding["remediation"]) for finding in missing] == [("error", "gardenia host setup")]

    host.setup()

    assert host.commands == INSTALL[client] and host.content() == "v0.10.0"


def test_the_plan_says_what_claude_code_deletes_in_a_switch(tmp_path: Path) -> None:
    host = on_default_branch(tmp_path, "claude")
    reported = host.findings(host.check())
    assert [(finding["message"], finding["remediation"]) for finding in reported] == [
        (
            f"Plugin '{PLUGIN}' in client 'claude' is registered to {REPOSITORY}, not to its release v0.10.0. "
            "The switch deletes the plugin's saved options and data.",
            "gardenia host setup",
        )
    ]

    text = host.run("host", "setup", "--clients", "claude", "--dry-run")

    assert (
        f"  [planned] claude:{PLUGIN}: Remove Claude Code marketplace '{PLUGIN}' ({REPOSITORY}) to change its source. With it, "
        f"Claude Code uninstalls '{PLUGIN_ID}' and deletes the plugin's saved options and data.\n"
        f"    $ claude plugin marketplace remove {PLUGIN}\n"
    ) in text
    assert host.commands == []


@pytest.mark.parametrize("client", ["claude", "codex"])
def test_a_switch_that_would_remove_another_copy_is_skipped_with_the_steps_that_allow_it(tmp_path: Path, client: str) -> None:
    host = on_default_branch(tmp_path, client)
    if client == "claude":
        other = {"id": PLUGIN_ID, "scope": "project", "projectPath": "/srv/work", "version": "0.1.0", "enabled": True, "content": "x"}
        host.state["claude"]["plugins"].append(other)
        named = f"'{PLUGIN_ID}' (project scope, in /srv/work)"
        step = f"run 'claude plugin uninstall {PLUGIN_ID} --scope project' in /srv/work"
    else:
        host.state["codex"]["plugins"][f"helper@{PLUGIN}"] = {"version": "0.1.0", "enabled": True, "content": "x"}
        named, step = f"'helper@{PLUGIN}'", f"run 'codex plugin remove helper@{PLUGIN}'"
    before = host.snapshot()
    why = (
        f"Plugin '{PLUGIN}' in client '{client}' is registered to {REPOSITORY}, not to its release v0.10.0. Setup does not "
        f"switch it, because removing its marketplace would also remove {named}, which setup does not manage."
    )

    result = host.setup()

    assert host.code == 0 and host.commands == [] and host.snapshot() == before
    assert [action["description"] for action in host.actions(result)] == [
        f"Skipping {client} plugin '{PLUGIN}'. {why} To go on, {step}, then run 'gardenia host setup' again."
    ]
    finding = host.findings(host.check())[0]
    assert finding["message"] == why
    assert finding["remediation"] == f"{step[0].upper()}{step[1:]}, then run: gardenia host setup"


def test_a_copy_in_a_project_does_not_hold_back_a_plugin_whose_marketplace_is_gone(tmp_path: Path) -> None:
    host = ReleaseHost(tmp_path)
    host.setup()
    other = {"id": PLUGIN_ID, "scope": "project", "projectPath": "/srv/work", "version": "0.1.0", "enabled": True, "content": "x"}
    host.state["claude"]["plugins"].append(other)
    del host.state["claude"]["marketplaces"][PLUGIN]

    host.setup()

    # Nothing is left to remove that would take the other copy along.
    assert host.code == 0 and host.commands == [f"claude plugin uninstall {PLUGIN_ID} --scope user", *INSTALL["claude"]]
    assert host.content() == "v0.10.0" and other in host.state["claude"]["plugins"]


def test_a_disabled_codex_plugin_is_not_moved_because_that_would_enable_it(tmp_path: Path) -> None:
    host = on_default_branch(tmp_path, "codex")
    host.copy()["enabled"] = False

    result = host.setup()

    assert host.commands == [] and host.copy()["enabled"] is False
    assert (
        f"Setup leaves it, because it is disabled and 'codex plugin add {PLUGIN_ID}', the only command that installs another "
        f"version, would enable it. To go on, set enabled = true under [plugins.\"{PLUGIN_ID}\"] in $CODEX_HOME/config.toml "
        "(~/.codex/config.toml by default), then run 'gardenia host setup' again."
    ) in host.actions(result)[0]["description"]


@pytest.mark.parametrize(
    "client, source, refused",
    [
        ("claude", f"ssh://git@git.example.com/{REPOSITORY}.git", True),
        ("claude", f"file:///srv/git/{REPOSITORY}.git", True),
        # Claude Code takes an https address for that of a marketplace.json file, unless it knows that it can clone it.
        ("claude", f"https://git.example.com/{REPOSITORY}", True),
        ("claude", f"git+https://git.example.com/{REPOSITORY}", True),
        ("claude", f"https://git.example.com/{REPOSITORY}.git", False),
        ("claude", f"https://git.example.com/_git/{REPOSITORY}", False),
        ("claude", f"https://github.com/{REPOSITORY}", False),
        ("claude", f"https://reader@gitlab.com/group/{REPOSITORY}", False),
        ("claude", f"git@git.example.com:{REPOSITORY}.git", False),
        ("codex", f"file:///srv/git/{REPOSITORY}.git", True),
        ("codex", f"https://git.example.com/{REPOSITORY}", False),
        ("codex", f"ssh://git@git.example.com/{REPOSITORY}.git", False),
    ],
)
def test_a_source_the_client_cannot_register_is_not_switched_back_to(
    tmp_path: Path, client: str, source: str, refused: bool
) -> None:
    host = ReleaseHost(tmp_path, client, entry=f'source = "{source}"')
    host.setup()
    host.set_channel("default-branch")

    result = host.setup()

    assert host.code == 0
    assert host.content() == ("v0.10.0" if refused else "head")
    refusal = f"cannot register '{source.removeprefix('git+')}' as a marketplace"
    assert (refusal in host.actions(result)[0]["description"]) == refused


def test_a_release_comes_from_a_source_that_claude_code_cannot_register(tmp_path: Path) -> None:
    host = on_default_branch(tmp_path, "claude")
    host.entry = f'source = "ssh://git@git.example.com/{REPOSITORY}.git"'
    host.write_config()

    host.setup()

    assert (host.code, host.commands, host.content()) == (0, SWITCH["claude"], "v0.10.0")


@pytest.mark.parametrize("client", ["claude", "codex"])
def test_a_marketplace_registered_at_a_fixed_tag_is_switched(tmp_path: Path, client: str) -> None:
    host = ReleaseHost(tmp_path, client)
    host.state[client]["marketplaces"][PLUGIN] = {"url": REPOSITORY, "ref": "v0.9.0"}
    copy = {"version": "0.9.0", "enabled": True, "content": "v0.9.0"}
    if client == "claude":
        host.state[client]["plugins"].append({"id": PLUGIN_ID, "scope": "user", **copy})
        assert f"is registered to {REPOSITORY} at v0.9.0, not to its release" in host.findings(host.check())[0]["message"]
    else:
        host.state[client]["plugins"][PLUGIN_ID] = copy

    host.setup()

    assert host.commands == SWITCH[client] and host.content() == "v0.10.0"


def test_a_project_neither_decides_the_plan_nor_is_changed_by_it(tmp_path: Path) -> None:
    host = on_default_branch(tmp_path, "claude")
    settings = set_in_project(host, enabled=False)
    text = settings.read_text(encoding="utf-8")

    host.setup()

    assert host.commands == SWITCH["claude"]
    assert settings.read_text(encoding="utf-8") == text
    assert {entry["cwd"] for entry in host.log if " plugin " in entry["line"]} == {"/"}
    host.setup()
    assert host.commands == []


def test_both_checks_agree_in_a_project_that_disables_the_plugin(tmp_path: Path) -> None:
    host = ReleaseHost(tmp_path)
    host.setup()
    subprocess.run([GIT, "init", "-q", str(host.cwd)], check=True, env=host.env)
    (host.cwd / "gardenia.toml").write_text(f'tools = ["{PLUGIN}"]\n', encoding="utf-8")
    set_in_project(host, enabled=False)

    for args in (["host", "check"], ["check"]):
        assert host.findings(json.loads(host.run(*args, "--clients", "claude", "--json"))) == [], args


def test_a_missing_plugin_is_reported_once_by_a_check_of_the_host_and_a_repository(tmp_path: Path) -> None:
    host = ReleaseHost(tmp_path)
    subprocess.run([GIT, "init", "-q", str(host.cwd)], check=True, env=host.env)
    (host.cwd / "gardenia.toml").write_text(f'tools = ["{PLUGIN}"]\n', encoding="utf-8")

    findings = host.findings(json.loads(host.run("check", "--clients", "claude", "--json")))

    # Both halves of the check find it, and they name the same fix.
    assert [finding["remediation"] for finding in findings] == ["gardenia host setup"]
    assert "is not installed for client 'claude'" in findings[0]["message"]


def test_a_relative_client_home_still_means_the_same_directory(tmp_path: Path) -> None:
    host = ReleaseHost(tmp_path)
    host.env["CLAUDE_CONFIG_DIR"] = "claude-home"
    seen = []
    answer = host._answer

    def record(argv: list[str], *, env: dict[str, str], **options: Any) -> Any:
        if Path(argv[0]).name == "claude" and argv[1] == "plugin":
            seen.append(env["CLAUDE_CONFIG_DIR"])
        return answer(argv, env=env, **options)

    with mock.patch.object(host, "_answer", record):
        host.setup()

    assert set(seen) == {str(host.cwd / "claude-home")}


# When a step fails.


def test_a_failed_switch_names_the_commands_that_finish_it(tmp_path: Path) -> None:
    host = on_default_branch(tmp_path, "claude")
    host.copy()["enabled"] = False
    host.fail("claude plugin install")

    text = host.run("host", "setup", "--clients", "claude")

    assert host.code == 1 and host.content() is None
    assert (
        f"  [failed] claude:{PLUGIN}: Install Claude Code user plugin '{PLUGIN_ID}' v0.10.0.\n"
        f"    $ claude plugin install {PLUGIN_ID} --scope user\n"
        "    claude: the test made this command fail\n"
        "    The switch is not finished. Run 'gardenia host setup' again, or run:\n"
        f"    $ claude plugin install {PLUGIN_ID} --scope user\n"
        f"    $ claude plugin disable {PLUGIN_ID} --scope user\n"
    ) in text
    messages = [finding["message"] for finding in host.findings(host.check())]
    assert f"Plugin '{PLUGIN}' in client 'claude' is not installed, because an earlier switch stopped halfway." in messages

    host.setup()

    assert host.code == 0 and host.content() == "v0.10.0" and host.copy()["enabled"] is False


@pytest.mark.parametrize("client", ["claude", "codex"])
def test_a_failed_removal_took_nothing_away_as_far_as_an_unreadable_list_tells(tmp_path: Path, client: str) -> None:
    host = on_default_branch(tmp_path, client)
    host.fail(f"{client} plugin marketplace remove")
    answer = host._answer

    def unreadable_after_the_removal(argv: list[str], **options: Any) -> Any:
        result = answer(argv, **options)
        if argv[1:4] == ["plugin", "marketplace", "remove"]:
            host.fail(f"{client} plugin list", times=2)
        return result

    with mock.patch.object(host, "_answer", unreadable_after_the_removal):
        failed = next(action for action in host.actions(host.setup()) if action["status"] == "failed")

    # The old copy may still be there, so gardenia's file must not name the release.
    assert host.code == 1 and "recovery" not in failed and host.recorded() is None
    host.state["faults"] = []
    host.setup()
    assert host.code == 0 and host.content() == host.recorded() == "v0.10.0"


@pytest.mark.parametrize("channel", ["release", "default-branch"])
def test_a_plugin_that_a_stopped_switch_left_enabled_is_reported_and_disabled_again(tmp_path: Path, channel: str) -> None:
    host = ReleaseHost(tmp_path, channel="release" if channel == "default-branch" else None)
    host.setup()
    host.copy()["enabled"] = False
    host.set_channel(channel)
    host.fail("claude plugin disable")
    host.setup()
    assert host.code == 1 and host.copy()["enabled"] is True

    reported = [(finding["message"], finding["remediation"]) for finding in host.findings(host.check())]
    host.setup()

    why = "is enabled, but was disabled before a switch that stopped halfway."
    assert reported == [(f"Plugin '{PLUGIN}' in client 'claude' {why}", "gardenia host setup")]
    assert host.code == 0 and host.commands == [f"claude plugin disable {PLUGIN_ID} --scope user"]
    assert host.copy()["enabled"] is False


def test_a_disabled_plugin_stays_disabled_after_the_user_finishes_its_switch(tmp_path: Path) -> None:
    host = on_default_branch(tmp_path, "claude")
    host.copy()["enabled"] = False
    host.fail("claude plugin install")
    failed = next(action for action in host.actions(host.setup()) if action["status"] == "failed")
    by_user(host, *failed["recovery"])
    assert host.copy()["enabled"] is False

    # While the note of the switch is there, the next setup would turn off again what the user turns on.
    assert {finding["remediation"] for finding in host.findings(host.check())} == {"gardenia host setup"}
    host.setup()
    assert host.commands == [] and host.copy()["enabled"] is False

    disabled = host.findings(host.check())
    assert len(disabled) == 1 and "is installed but disabled" in disabled[0]["message"]
    by_user(host, disabled[0]["remediation"])
    host.setup()
    assert host.commands == [] and host.copy()["enabled"] is True and host.findings(host.check()) == []


@pytest.mark.parametrize("channel", ["release", "default-branch"])
def test_a_disabled_plugin_stays_disabled_when_its_switch_stops_twice(tmp_path: Path, channel: str) -> None:
    host = on_default_branch(tmp_path, "claude")
    host.copy()["enabled"] = False
    host.fail("claude plugin install" if channel == "release" else "claude plugin marketplace add")
    host.setup()
    assert host.code == 1

    host.set_channel(channel)
    host.fail("claude plugin disable")
    host.setup()
    assert host.code == 1 and host.copy()["enabled"] is True
    host.setup()

    assert host.code == 0 and host.commands == [f"claude plugin disable {PLUGIN_ID} --scope user"]
    assert host.content() == ("v0.10.0" if channel == "release" else "head")


def test_a_new_release_is_installed_where_a_stopped_switch_left_the_plugin_enabled(tmp_path: Path) -> None:
    host = on_default_branch(tmp_path, "claude")
    host.copy()["enabled"] = False
    host.fail("claude plugin disable")
    host.setup()
    host.origin["tags"].append("v0.11.0")

    messages = [finding["message"] for finding in host.findings(host.check())]
    host.setup()

    assert messages == [f"Plugin '{PLUGIN}' in client 'claude' is 0.10.0, older than its release v0.11.0."]
    assert host.commands == [*REFRESH["claude"], f"claude plugin disable {PLUGIN_ID} --scope user"]
    assert (host.content(), host.copy()["enabled"]) == ("v0.11.0", False)


@pytest.mark.parametrize("channel, content", [("release", "v0.10.0"), ("default-branch", "head")])
def test_codex_installs_the_plugin_again_after_a_switch_that_stopped(tmp_path: Path, channel: str, content: str) -> None:
    host = ReleaseHost(tmp_path, "codex", channel="release" if channel == "default-branch" else None)
    host.origin["head"] = "0.10.0"  # The same version number as the release.
    host.setup()
    host.set_channel(channel)
    host.fail("codex plugin add")
    host.setup()
    # Codex lists the old copy again, and its version does not tell it from the new one.
    assert host.code == 1 and host.copy()["version"] == "0.10.0" and host.content() != content
    assert "may still be the copy from before a switch" in host.findings(host.check())[0]["message"]

    host.setup()

    assert host.code == 0 and host.commands == [f"codex plugin add {PLUGIN_ID}"] and host.content() == content
    assert host.findings(host.check()) == []


@pytest.mark.parametrize(
    "client, failing, by_hand",
    [
        ("claude", "claude plugin marketplace add", INSTALL["claude"]),
        ("claude", "claude plugin install", REFRESH["claude"][:1] + INSTALL["claude"][1:]),
        ("codex", "codex plugin marketplace add", INSTALL["codex"]),
        ("codex", "codex plugin add", REFRESH["codex"]),
    ],
)
def test_a_stopped_switch_is_not_hidden_by_a_release_that_became_unknown(
    tmp_path: Path, client: str, failing: str, by_hand: list[str]
) -> None:
    host = on_default_branch(tmp_path, client)
    host.fail(failing)
    host.setup()
    assert host.code == 1
    host.origin["unreadable"] = 100
    stopped = host.snapshot()

    finding = host.findings(host.check())[-1]
    result = host.setup()

    assert host.code == 0 and host.commands == [] and host.snapshot() == stopped
    assert "a switch that stopped halfway" in finding["message"] or "an earlier switch stopped halfway" in finding["message"]
    commands = finding["remediation"].split(" && ")
    assert [host.plain(command) for command in commands] == by_hand
    skip = host.actions(result)[0]["description"]
    assert "the release of example-owner/demo is unknown, because 'git ls-remote" in skip
    assert "Setup leaves the plugin as it is" not in skip
    assert skip.endswith(f"{finding['message']} To finish the switch with v0.10.0, run: {finding['remediation']}")
    by_user(host, finding["remediation"])
    assert host.content() == "v0.10.0"


@pytest.mark.parametrize("change", ["another-source", "older-cli"])
def test_a_stopped_switch_is_not_finished_with_a_release_that_is_not_wanted_any_more(tmp_path: Path, change: str) -> None:
    host = ReleaseHost(tmp_path, channel=None)
    with_cli(host, "0.10.0")
    host.setup()
    host.set_channel("release")
    host.fail("claude plugin install")
    host.setup()
    assert host.code == 1 and host.recorded() == "v0.10.0"
    if change == "another-source":
        host.add_origin("another-owner/demo", PLUGIN, ("v0.10.0",))["unreadable"] = 100
        host.entry = f'source = "another-owner/demo"\ncli = "{PLUGIN}"'
    else:
        host.state["clis"][PLUGIN] = "0.8.0"
    host.write_config()

    report, result = host.check(), host.setup()

    assert host.code == 0 and host.commands == []
    assert "To finish the switch" not in host.actions(result)[0]["description"]
    assert not any("claude plugin" in finding["remediation"] for finding in host.findings(report))


def test_a_codex_plugin_that_was_disabled_after_a_stopped_switch_stays_disabled(tmp_path: Path) -> None:
    host = on_default_branch(tmp_path, "codex")
    host.fail("codex plugin add")
    host.setup()
    assert host.code == 1
    host.copy()["enabled"] = False  # Codex lists the old copy again, and the user turns it off.

    for unreadable in (0, 100):
        host.origin["unreadable"] = unreadable
        fixes = [finding["remediation"] for finding in host.findings(host.check())]
        skip = host.actions(host.setup())[0]["description"]

        assert host.code == 0 and host.commands == [] and host.copy()["enabled"] is False
        assert len(fixes) == 2 and all(fix.startswith("Set enabled = true under ") for fix in fixes)
        assert "codex plugin add demo@demo" not in skip.partition(" To go on, ")[2]
        assert "To finish the switch" not in skip


def test_a_plugin_that_was_disabled_after_its_switch_was_finished_is_left_alone(tmp_path: Path) -> None:
    host = on_default_branch(tmp_path, "claude")
    host.fail("claude plugin install")
    failed = next(action for action in host.actions(host.setup()) if action["status"] == "failed")
    by_user(host, *failed["recovery"], f"claude plugin disable {PLUGIN_ID} --scope user")
    host.origin["unreadable"] = 100

    skip = host.actions(host.setup())[0]["description"]

    # Only gardenia's note of the switch is left, and enabling the plugin would not finish anything.
    assert host.code == 0 and host.commands == [] and host.copy()["enabled"] is False
    assert "Setup leaves the plugin as it is." in skip and "To finish the switch" not in skip


@pytest.mark.parametrize("channel", ["release", None])
def test_a_switch_that_never_removed_the_plugin_leaves_nothing_to_finish(tmp_path: Path, channel: str | None) -> None:
    host = on_default_branch(tmp_path, "claude")
    host.copy()["enabled"] = False
    host.fail("claude plugin marketplace remove")
    host.setup()
    assert host.code == 1 and host.copy()["enabled"] is False

    # The user enables the plugin, and either opts out again or lets the next run switch it.
    host.copy()["enabled"] = True
    host.set_channel(channel)
    assert not any("stopped" in finding["message"] for finding in host.findings(host.check()))
    host.setup()

    assert host.code == 0 and host.copy()["enabled"] is True
    assert host.commands == (SWITCH["claude"] if channel else [])
    host.setup()
    assert host.commands == [] and [action["kind"] for action in host.actions(host.setup())] == ["skip"]


@pytest.mark.parametrize("local", [False, True])
@pytest.mark.parametrize("client", ["claude", "codex"])
def test_a_switch_that_stopped_at_the_wrong_source_is_finished_with_the_right_one(tmp_path: Path, client: str, local: bool) -> None:
    host = ReleaseHost(tmp_path, client)
    host.setup()
    host.add_origin("wrong-owner/demo", PLUGIN, ())
    wrong, right = (checkout(tmp_path / name) for name in ("wrong", "right")) if local else ("wrong-owner/demo", REPOSITORY)
    install = "claude plugin install" if client == "claude" else "codex plugin add"
    host.entry = f'source = "{wrong}"'
    host.set_channel("default-branch")
    host.fail(install)
    host.setup()
    assert host.code == 1 and host.marketplace() == {"path" if local else "url": wrong}

    host.entry = f'source = "{right}"'
    host.write_config()
    message = host.findings(host.check())[-1]["message"]
    host.fail(install)
    host.setup()

    assert message == f"Plugin '{PLUGIN}' in client '{client}' is registered to {wrong}, not to {right}."
    assert (host.code, host.commands) == (1, [line.replace(REPOSITORY, right) for line in SWITCH_BACK[client]])
    host.setup()
    assert host.code == 0 and not any(" remove " in line for line in host.commands)
    assert host.content() == ("local" if local else "head") and host.findings(host.check()) == []


@pytest.mark.parametrize("moved", ["channel", "source"])
def test_antigravity_distrusts_its_record_after_an_install_that_stopped(tmp_path: Path, moved: str) -> None:
    host = ReleaseHost(tmp_path, "agy")
    host.origin["head"] = "0.10.0"  # Unreleased content often has the version number of the last release.
    host.setup()
    if moved == "channel":
        host.set_channel("default-branch")
    else:
        host.add_origin("another-owner/demo", PLUGIN, ("v0.10.0",))
        host.entry = 'source = "another-owner/demo"'
        host.write_config()
    host.fail("agy plugin install", "fail-after")
    host.setup()
    assert host.code == 1

    host.entry = f'source = "{REPOSITORY}"'
    host.set_channel("release")
    finding = host.findings(host.check())[0]
    host.setup()

    why = "may not be at its release v0.10.0, because an install of it stopped."
    assert finding["message"] == f"Plugin '{PLUGIN}' in client 'agy' {why}"
    assert (host.code, host.commands, host.content()) == (0, INSTALL["agy"], "v0.10.0")
    assert host.findings(host.check()) == []


def test_antigravity_remembers_a_release_that_it_may_have_been_given(tmp_path: Path) -> None:
    host = on_default_branch(tmp_path, "agy")
    host.fail("agy plugin install", "fail-after")
    host.setup()
    assert host.code == 1 and host.content() == "v0.10.0"

    host.set_channel("default-branch")
    reported = [(finding["message"], finding["remediation"]) for finding in host.findings(host.check())]
    host.setup()

    why = f"may be at a release, not at {REPOSITORY}, because an install of it stopped."
    assert reported == [(f"Plugin '{PLUGIN}' in client 'agy' {why}", "gardenia host setup")]
    assert (host.code, host.commands, host.content()) == (0, SWITCH_BACK["agy"], "head")
    assert host.findings(host.check()) == []


@pytest.mark.parametrize("channel", ["release", "default-branch"])
def test_a_temporary_directory_that_cannot_be_used_is_a_failed_step(tmp_path: Path, channel: str) -> None:
    host = ReleaseHost(tmp_path, "agy", channel=channel, entry=f'source = "{URL}"')
    host.env["TMPDIR"] = str(tmp_path / "gone")

    result = host.setup()

    assert host.code == 1 and host.commands == []
    failed = [action for action in host.actions(result) if action["status"] == "failed"]
    assert len(failed) == 1 and failed[0]["command"][:2] == ["git", "clone"] and str(tmp_path / "gone") in failed[0]["stderr"]


@pytest.mark.parametrize("client", ["claude", "codex"])
def test_a_data_directory_that_cannot_be_used_stops_the_switch_before_the_removal(tmp_path: Path, client: str) -> None:
    host = on_default_branch(tmp_path, client)
    before = host.snapshot()[0]
    (tmp_path / "data").write_text("not a directory", encoding="utf-8")

    result = host.setup()

    assert host.code == 1 and host.commands == [] and host.snapshot()[0] == before
    failed = host.actions(result)[0]
    assert (failed["kind"], failed["status"]) == ("write_file", "failed")
    assert "Not a directory" in failed["stderr"] or "File exists" in failed["stderr"]


def test_an_error_says_when_gardenias_file_could_not_be_put_back(tmp_path: Path) -> None:
    host = ReleaseHost(tmp_path, tags=("v0.9.0",))
    host.setup()
    host.origin["tags"].append("v0.10.0")
    host.fail("claude plugin update")
    host.failing_write = 2  # The first one points the file at v0.10.0.

    failed = host.actions(host.setup())[-1]

    assert host.code == 1 and host.recorded() == "v0.10.0"
    path = host.directory / ".claude-plugin" / "marketplace.json"
    assert failed["stderr"] == f"claude: the test made this command fail\nCould not restore {path}: {WRITE_ERROR}"
    host.setup()
    assert host.code == 0 and host.content() == "v0.10.0"


def test_a_marketplace_file_that_cannot_be_written_stops_the_refresh_once(tmp_path: Path) -> None:
    host = ReleaseHost(tmp_path, tags=("v0.9.0",))
    host.setup()
    host.origin["tags"].append("v0.10.0")
    closed = host.directory / ".claude-plugin"
    closed.chmod(0o500)
    try:
        failed = host.actions(host.setup())[0]
    finally:
        closed.chmod(0o700)

    assert host.code == 1 and host.commands == [] and host.recorded() == host.content() == "v0.9.0"
    # Nothing was written, so there is nothing to put back either.
    assert "Permission denied" in failed["stderr"] and "Could not restore" not in failed["stderr"]


def test_a_marketplace_file_that_is_not_text_is_replaced(tmp_path: Path) -> None:
    host = ReleaseHost(tmp_path)
    host.setup()
    path = host.directory / ".claude-plugin" / "marketplace.json"
    path.write_bytes(b"\xff")
    host.fail("claude plugin marketplace update")

    host.setup()

    # What was there cannot be put back, so the file names no release until one is installed.
    assert host.code == 1 and json.loads(path.read_text(encoding="utf-8"))["plugins"] == []
    host.setup()
    assert host.code == 0 and host.recorded() == "v0.10.0" and host.findings(host.check()) == []


@pytest.mark.parametrize("stopped_at", ["plugin marketplace add", "plugin install"])
def test_an_interrupted_switch_is_finished_by_the_next_run(tmp_path: Path, stopped_at: str) -> None:
    host = on_default_branch(tmp_path, "claude")
    answer = host._answer

    def interrupt(argv: list[str], **options: Any) -> Any:
        if " ".join(argv[1:]).startswith(stopped_at):
            raise KeyboardInterrupt
        return answer(argv, **options)

    with mock.patch.object(host, "_answer", interrupt), pytest.raises(KeyboardInterrupt):
        host.setup()
    assert host.content() is None

    host.setup()

    assert host.code == 0 and host.content() == "v0.10.0"


def test_an_interrupted_refresh_does_not_leave_the_file_naming_the_new_release(tmp_path: Path) -> None:
    host = ReleaseHost(tmp_path, tags=("v0.9.0",))
    host.setup()
    host.origin["tags"].append("v0.10.0")
    answer = host._answer

    def interrupt(argv: list[str], **options: Any) -> Any:
        if argv[1:3] == ["plugin", "update"]:
            assert host.recorded() == "v0.10.0"
            raise KeyboardInterrupt
        return answer(argv, **options)

    with mock.patch.object(host, "_answer", interrupt), pytest.raises(KeyboardInterrupt):
        host.setup()

    assert host.content() == host.recorded() == "v0.9.0"


@pytest.mark.parametrize("client", CLIENTS)
@pytest.mark.parametrize("move", ["install", "refresh", "switch", "switch-back"])
def test_a_run_that_was_killed_is_finished_by_the_next_one(tmp_path: Path, client: str, move: str) -> None:
    host = ReleaseHost(tmp_path, client, tags=("v0.9.0",))
    if move != "install":
        host.setup()
    if move == "switch":
        # gardenia's file stays, and names the release that was installed before.
        host.set_channel("default-branch")
        host.setup()
    if move != "switch-back":
        host.origin["tags"].append("v0.10.0")
    former = host.channel
    host.set_channel("default-branch" if move == "switch-back" else "release")

    states = host.killed_before_each_command()
    done = host.snapshot()
    assert host.code == 0 and len(states) == len(host.commands) > 0

    for state in states:
        host.restore(state)
        assert host.findings(host.check()) != []
        host.setup()
        assert host.code == 0 and settled(host.snapshot()) == settled(done)
        host.setup()
        assert host.commands == [] and host.findings(host.check()) == []
    if move in ("switch", "switch-back") and client != "agy":
        # Nothing was taken away before the first command, so nothing is left to finish for a user who changes their mind.
        host.restore(states[0])
        host.set_channel(former)
        assert host.findings(host.check()) == []
        host.setup()
        assert host.commands == [] and host.snapshot()[0] == states[0][0]


def test_one_client_that_fails_does_not_undo_what_another_was_given(tmp_path: Path) -> None:
    host = ReleaseHost(tmp_path, "codex")
    host.add_command("claude")
    host.fail("claude plugin install")

    host.run("host", "setup", "--clients", "codex,claude")

    assert host.code == 1
    assert host.content("codex") == host.recorded("codex") == "v0.10.0"
    assert host.content("claude") is None and host.recorded("claude") is None


# When a client cannot be read.


@pytest.mark.parametrize("mode, says", [("fail", "the test made this command fail"), ("garbage", "Invalid JSON"), ("hang", "timed out")])
@pytest.mark.parametrize("client", ["claude", "codex"])
def test_an_unreadable_marketplace_list_changes_nothing(tmp_path: Path, client: str, mode: str, says: str) -> None:
    host = on_default_branch(tmp_path, client)
    before = host.snapshot()
    command = f"{client} plugin marketplace list --json"
    host.fail(command, mode, times=100)

    result = host.setup()

    assert host.code == 0 and host.commands == [] and host.snapshot() == before
    assert [action["description"] for action in host.actions(result)] == [
        f"Skipping {client} plugin '{PLUGIN}': where it comes from is unknown because the {client} marketplace list could "
        f"not be read. Run '{command}' to see why."
    ]
    report = host.check()
    finding = host.findings(report, client)[0]
    assert says in finding["message"] and (finding["severity"], finding["remediation"]) == ("error", command)
    assert report["host"]["clients"][client]["plugins"][PLUGIN]["registered_channel"] is None


def test_an_unreadable_marketplace_list_holds_back_only_the_plugins_on_the_channel(tmp_path: Path) -> None:
    host = ReleaseHost(tmp_path, channel=None, entry=f'source = "{REPOSITORY}"\nchannel = "release"')
    host.builtins["howhard"] = f'source = "{REPOSITORY}"\nclients = ["claude"]'
    host.write_config()
    host.fail("claude plugin marketplace list", times=100)

    fixes = {finding["component"]: finding["remediation"] for finding in host.check()["findings"]}
    plan = host.setup("--dry-run")

    assert fixes[f"claude:{PLUGIN}"] == "claude plugin marketplace list --json"
    assert fixes["claude:howhard"] == f"claude plugin marketplace add {REPOSITORY} && claude plugin install howhard@howhard --scope user"
    assert [action["kind"] for action in host.actions(plan)] == ["skip"]
    assert [action["kind"] for action in host.actions(plan, "howhard")] == ["command", "command"]


@pytest.mark.skipif(os.geteuid() == 0, reason="root can read every directory")
@pytest.mark.parametrize("client", CLIENTS)
def test_a_closed_data_directory_is_no_obstacle_without_the_setting(tmp_path: Path, client: str) -> None:
    host = ReleaseHost(tmp_path, client, channel=None)
    (tmp_path / "data").mkdir(mode=0o000)
    try:
        report = host.check()
        plan = host.setup("--dry-run")
    finally:
        (tmp_path / "data").chmod(0o700)

    assert [finding["message"] for finding in host.findings(report)] == [
        f"User-scoped plugin 'demo' is not installed for client '{client}'."
    ]
    assert host.planned(plan) == TODAY[client]["absent"]


@pytest.mark.parametrize("mode", ["fail", "garbage", "hang"])
@pytest.mark.parametrize("client", CLIENTS)
def test_an_unreadable_plugin_list_changes_nothing(tmp_path: Path, client: str, mode: str) -> None:
    host = on_default_branch(tmp_path, client)
    before = host.snapshot()
    host.fail(f"{client} plugin list", mode, times=100)

    result = host.setup()

    assert host.code == 0 and host.commands == [] and host.snapshot() == before
    assert [action["kind"] for action in host.actions(result)] == ["skip"]
    assert f"its state is unknown because the {client} plugin list could not be read" in host.actions(result)[0]["description"]
    assert [finding["severity"] for finding in host.findings(host.check(), client)] == ["error"]


@pytest.mark.parametrize("client", CLIENTS)
def test_no_tag_is_read_for_a_client_that_is_not_on_path(tmp_path: Path, client: str) -> None:
    host = ReleaseHost(tmp_path, client)
    (host.bin / client).unlink()

    report = json.loads(host.run("host", "check", "--json"))
    assert report["host"]["plugins"][PLUGIN]["reason"] == "no-inspected-client"
    assert not any("git ls-remote" in entry["line"] for entry in host.log)
    host.run("host", "setup", "--clients", client)

    assert host.code == 2 and host.commands == []


@pytest.mark.parametrize("linked", [False, True])
def test_codex_is_repaired_when_gardenias_directory_is_gone(tmp_path: Path, linked: bool) -> None:
    host = ReleaseHost(tmp_path, "codex")
    directory = host.directory
    if linked:
        # Codex reports directories with symbolic links resolved.
        directory = tmp_path / "kept elsewhere" / "marketplaces" / PLUGIN
        (tmp_path / "kept elsewhere").mkdir()
        (tmp_path / "data").mkdir()
        (tmp_path / "data" / "gardenia").symlink_to(tmp_path / "kept elsewhere")
    host.setup()
    shutil.rmtree(directory.parent)

    finding = host.findings(host.check())[0]
    assert finding["severity"] == "error" and finding["remediation"] == "gardenia host setup"
    assert finding["message"] == (
        f"Codex cannot list any plugin, because gardenia's marketplace for '{PLUGIN}' at {directory} is missing or invalid."
    )
    host.run("init", "--clients", "codex", "--no-default-reserves")
    assert host.code == 2 and "To read them again, run 'gardenia host setup'." in host.err

    result = host.setup()
    assert host.code == 0 and host.commands == [] and host.recorded() is None
    assert [action["kind"] for action in host.actions(result)] == ["write_file", "skip"]
    # The restored file keeps the plugin listed, and offers nothing to install until a release is chosen.
    assert release_fakes.answer(host.state, "codex", ["plugin", "add", PLUGIN_ID], "/", str(host.bin))[0] == 1

    host.setup()
    assert host.code == 0 and host.content() == host.recorded() == "v0.10.0"
    assert host.findings(host.check()) == []


def test_a_disabled_codex_plugin_stays_disabled_when_gardenias_directory_is_restored(tmp_path: Path) -> None:
    host = ReleaseHost(tmp_path, "codex")
    host.setup()
    host.copy()["enabled"] = False
    shutil.rmtree(tmp_path / "data")

    host.setup()
    host.setup()

    assert host.code == 0 and host.commands == []
    assert (host.copy()["enabled"], host.content()) == (False, "v0.10.0")


@pytest.mark.skipif(os.geteuid() == 0, reason="root can write to every directory")
def test_a_codex_directory_that_cannot_be_restored_holds_back_only_codex(tmp_path: Path) -> None:
    host = ReleaseHost(tmp_path, "codex")
    host.add_command("claude")
    former, host.env["XDG_DATA_HOME"] = host.env["XDG_DATA_HOME"], str(tmp_path / "former")
    host.setup()
    shutil.rmtree(tmp_path / "former" / "gardenia")
    host.env["XDG_DATA_HOME"] = former
    (tmp_path / "former").chmod(0o500)
    command = f"codex plugin marketplace remove {PLUGIN}"
    try:
        finding = host.findings(host.check())[0]
        host.run("init", "--clients", "codex", "--no-default-reserves")
        assert host.code == 2 and f"To read them again, run '{command}'." in host.err
        result = json.loads(host.run("host", "setup", "--clients", "codex,claude", "--json"))
    finally:
        (tmp_path / "former").chmod(0o700)

    assert "Codex cannot list any plugin" in finding["message"] and finding["remediation"] == command
    assert host.code == 0 and host.content("claude") == "v0.10.0"
    assert f"setup cannot write there. To go on, run '{command}', then run 'gardenia host setup' again." in (
        host.actions(result)[0]["description"]
    )
    by_user(host, finding["remediation"])
    host.setup()
    assert host.code == 0 and host.content() == "v0.10.0" and host.findings(host.check()) == []


def test_codex_gets_the_default_branch_although_it_still_holds_the_release(tmp_path: Path) -> None:
    host = ReleaseHost(tmp_path, "codex")
    host.origin["head"] = "0.10.0"
    host.setup()
    by_user(host, f"codex plugin marketplace remove {PLUGIN}")
    host.set_channel("default-branch")
    host.fail("codex plugin add")
    host.setup()
    # The marketplace is the right one by now, and Codex lists the release that it kept.
    assert host.code == 1 and host.marketplace() == {"url": REPOSITORY} and host.content() == "v0.10.0"

    host.setup()

    assert (host.code, host.commands, host.content()) == (0, [f"codex plugin add {PLUGIN_ID}"], "head")
    assert host.findings(host.check()) == []


@pytest.mark.parametrize("channel, content", [("release", "v0.10.0"), ("default-branch", "head")])
@pytest.mark.parametrize("moved", [True, False])
def test_codex_follows_when_the_data_directory_changes(tmp_path: Path, moved: bool, channel: str, content: str) -> None:
    host = ReleaseHost(tmp_path, "codex")
    host.setup()
    former = host.directory
    host.env["XDG_DATA_HOME"] = str(tmp_path / "other data")
    if moved:
        (tmp_path / "data").rename(tmp_path / "other data")
        host.set_channel(channel)
        # Codex reads a marketplace in place, so it lists nothing while the directory it knows is gone.
        assert f"gardenia's marketplace for '{PLUGIN}' at {former} is missing" in host.findings(host.check())[0]["message"]
        host.setup()
        assert host.code == 0 and host.commands == []
    host.set_channel(channel)

    message = host.findings(host.check())[0]["message"]
    host.setup()

    assert "gardenia's release marketplace" in message if channel != "release" else str(former) in message
    assert host.code == 0 and host.content() == content
    path = tmp_path / "other data" / "gardenia" / "marketplaces" / PLUGIN
    assert host.marketplace() == ({"path": str(path)} if channel == "release" else {"url": REPOSITORY})
    assert host.findings(host.check()) == []


@pytest.mark.parametrize("client", ["claude", "codex"])
def test_opting_out_after_gardenias_directory_is_gone(tmp_path: Path, client: str) -> None:
    host = ReleaseHost(tmp_path, client)
    host.setup()
    shutil.rmtree(tmp_path / "data")
    host.set_channel("default-branch")
    if client == "codex":
        host.setup()  # Restores the file, without which Codex lists nothing.

    finding = host.findings(host.check())[0]
    host.setup()

    why = f"is still registered to gardenia's release marketplace, not to {REPOSITORY}."
    loss = " The switch deletes the plugin's saved options and data." if client == "claude" else ""
    assert finding["message"] == f"Plugin '{PLUGIN}' in client '{client}' {why}{loss}"
    assert (host.code, host.commands) == (0, SWITCH_BACK[client])
    assert host.content() == "head" and host.findings(host.check()) == []


@pytest.mark.parametrize("stops", [False, True])
def test_opting_out_after_the_directory_is_gone_reads_the_users_own_settings(tmp_path: Path, stops: bool) -> None:
    host = ReleaseHost(tmp_path)
    host.setup()
    host.copy()["enabled"] = False
    shutil.rmtree(tmp_path / "data")
    host.set_channel("default-branch")
    set_in_project(host, enabled=True)  # Only here does Claude Code load the plugin, and report that it cannot.
    expected = SWITCH_BACK["claude"]
    if stops:
        host.fail("claude plugin install")
        host.setup()
        # Only the note of the switch is left to tell that the plugin was on the release channel, and disabled.
        assert host.code == 1 and [path.name for path in host.directory.iterdir()] == ["claude.json"]
        expected = [f"claude plugin marketplace update {PLUGIN}", SWITCH_BACK["claude"][-1]]

    host.setup()

    assert host.commands == [*expected, f"claude plugin disable {PLUGIN_ID} --scope user"]
    assert (host.content(), host.copy()["enabled"]) == ("head", False)


def test_a_directory_that_is_gone_is_written_again_for_claude_code(tmp_path: Path) -> None:
    host = ReleaseHost(tmp_path)
    host.setup()
    host.state["claude"]["saved"] = {PLUGIN_ID: "options"}
    shutil.rmtree(tmp_path / "data")

    host.setup()

    assert (host.code, host.commands, host.recorded()) == (0, REFRESH["claude"], "v0.10.0")
    assert host.state["claude"]["saved"] == {PLUGIN_ID: "options"} and host.findings(host.check()) == []


# What the check says.


@pytest.mark.parametrize("client", CLIENTS)
def test_the_check_shows_the_channel_the_release_and_where_the_copy_comes_from(tmp_path: Path, client: str) -> None:
    host = on_default_branch(tmp_path, client)
    before = host.check()["host"]["clients"][client]["plugins"][PLUGIN]
    host.setup()
    after = host.check()["host"]
    text = host.run("host", "check", "--clients", client)

    assert (before["registered_channel"], before["version"]) == ("other", "0.11.0")
    assert after["clients"][client]["plugins"][PLUGIN]["registered_channel"] == "release"
    assert after["plugins"][PLUGIN]["wanted_tag"] == "v0.10.0" and after["plugins"][PLUGIN]["status"] == "ok"
    assert "  Plugin channels: " in text and f"{PLUGIN}=release (v0.10.0)" in text


def test_the_check_warns_about_a_copy_newer_than_its_release(tmp_path: Path) -> None:
    host = ReleaseHost(tmp_path)
    host.setup()
    host.origin["tags"].remove("v0.10.0")

    assert [finding["message"] for finding in host.findings(host.check())] == [
        f"Plugin '{PLUGIN}' in client 'claude' is 0.10.0, newer than its release v0.9.0."
    ]
    assert host.check("--strict")["ok"] is False
    host.setup()
    assert host.content() == host.recorded() == "v0.9.0"


@pytest.mark.parametrize("channel", ["release", "default-branch"])
def test_a_released_plugin_is_compared_with_its_release_and_not_with_its_cli(tmp_path: Path, channel: str) -> None:
    host = ReleaseHost(tmp_path, channel=channel)
    with_cli(host, "0.10.7")
    host.setup()
    subprocess.run([GIT, "init", "-q", str(host.cwd)], check=True, env=host.env)
    (host.cwd / "gardenia.toml").write_text(f'tools = ["{PLUGIN}"]\n', encoding="utf-8")

    for args in (["host", "check"], ["check"]):
        report = json.loads(host.run(*args, "--clients", "claude", "--json"))
        assert bool(host.findings(report)) == (channel == "default-branch"), args


@pytest.mark.parametrize("client", CLIENTS)
def test_every_fix_of_the_check_is_the_switch_while_one_is_due(tmp_path: Path, client: str) -> None:
    host = ReleaseHost(tmp_path, client)
    with_cli(host, "0.10.7")
    host.setup()
    host.copy()["enabled"] = client == "codex"  # Codex plugins that are disabled stay where they are.
    host.set_channel("default-branch")

    findings = host.findings(host.check())

    # The client's own commands would refresh the plugin from gardenia's marketplace, or enable it before it moves.
    assert any("Version drift" in finding["message"] for finding in findings)
    assert len(findings) == (2 if client == "codex" else 3)
    assert {finding["remediation"] for finding in findings} == {"gardenia host setup"}
    host.setup()
    assert host.code == 0 and host.content() == "head"


# The CLI that agrein left behind.


@pytest.mark.parametrize("readable", [True, False])
def test_the_retired_cli_stays_until_a_release_has_replaced_the_plugin_that_runs_it(tmp_path: Path, readable: bool) -> None:
    host = ReleaseHost(tmp_path, entry="")
    host.builtins["agrein"] = 'clients = ["claude"]'
    host.write_config()
    host.add_origin("xu-hao/agrein", "agrein", ("v0.9.0",))["unreadable"] = 0 if readable else 100
    host.add_cli("agrein", "0.8.0")
    host.state["claude"]["marketplaces"]["agrein"] = {"url": "xu-hao/agrein"}
    host.state["claude"]["plugins"] = [
        {"id": "agrein@agrein", "scope": "user", "version": "0.8.0", "enabled": True, "content": "head"}
    ]

    result = host.setup()

    assert host.code == 0
    assert ("agrein" in host.state["clis"]) is not readable
    if not readable:
        kept = next(action for action in result["actions"] if action["component"] == "agrein")
        assert kept["status"] == "skipped" and "This run does not refresh it there" in kept["description"]


# With real processes.


@pytest.mark.parametrize("client", CLIENTS)
def test_the_whole_way_with_commands_run_as_programs(tmp_path: Path, client: str) -> None:
    host = on_default_branch(tmp_path, client, processes=True)

    host.setup()
    assert (host.code, host.commands) == (0, SWITCH[client]), host.err
    host.origin["tags"].append("v0.11.0")
    host.origin["unreadable"] = 1
    host.setup()
    assert host.commands == [line.replace("v0.10.0", "v0.11.0") for line in REFRESH[client]]
    assert host.content() == host.recorded() == "v0.11.0"
    host.set_channel("default-branch")
    host.setup()

    assert (host.code, host.commands) == (0, SWITCH_BACK[client])
    assert host.content() == "head"
    assert list((tmp_path / "tmp").iterdir()) == []
