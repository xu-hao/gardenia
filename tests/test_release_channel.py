"""The release channel of host plugins, through the real command line. release_host.py has the clients and repositories."""

from __future__ import annotations

import json
import os
from pathlib import Path
import shlex
import shutil
import sys
import tempfile
from typing import Any, Callable
from unittest import mock

import pytest

from gardenia.models import rmtree_force

from release_host import (
    CLAUDE_FILE,
    CLIENTS,
    CODEX_FILE,
    PLUGIN_ID,
    SOURCE,
    ReleaseHost,
    Refused,
    commit,
    git,
    make_repository,
    marketplace,
)

URL = f"https://github.com/{SOURCE}"
NewHost = Callable[..., ReleaseHost]

ADD = {"claude": "claude plugin marketplace add", "codex": "codex plugin marketplace add", "agy": "agy plugin install"}
INSTALL = {"claude": [f"claude plugin install {PLUGIN_ID} --scope user"], "codex": [f"codex plugin add {PLUGIN_ID}"], "agy": []}
REFRESH = {
    "claude": ["claude plugin marketplace update demo", f"claude plugin update {PLUGIN_ID} --scope user"],
    "codex": [f"codex plugin add {PLUGIN_ID}"],
    "agy": ["agy plugin install <checkout>"],
}
REMOVE = {
    "claude": ["claude plugin marketplace remove demo"],
    "codex": [f"codex plugin remove {PLUGIN_ID}", "codex plugin marketplace remove demo"],
    "agy": [],
}
DISABLE = {"claude": [f"claude plugin disable {PLUGIN_ID} --scope user"], "agy": []}


def install(client: str, source: str = "<checkout>") -> list[str]:
    return [f"{ADD[client]} {source}", *INSTALL[client]]


def from_default_branch(client: str) -> list[str]:
    return install(client, URL if client == "agy" else SOURCE)


@pytest.fixture(scope="session")
def repository(tmp_path_factory: pytest.TempPathFactory) -> Path:
    return make_repository(tmp_path_factory.mktemp("origin") / "demo", "v0.9.0", "v0.10.0")


@pytest.fixture
def new_host(tmp_path: Path, repository: Path) -> NewHost:
    """Make a host for a client, which a test can ask for more than once."""

    made = []

    def make(client: str = "claude", **options: Any) -> ReleaseHost:
        made.append(tmp_path / str(len(made)))
        made[-1].mkdir()
        return ReleaseHost(made[-1], repository, client, **options)

    return make


def on_default_branch(host: ReleaseHost) -> ReleaseHost:
    """Install the plugin without the setting, save data for it, and turn the setting on."""

    host.configure(None)
    host.setup()
    assert (host.code, host.content) == (0, "main")
    host.saved[PLUGIN_ID] = "options"
    host.configure("release")
    return host


def on_release(host: ReleaseHost, tag: str = "v0.10.0") -> ReleaseHost:
    """Install the plugin from a release, which is older than the newest one when a test says so."""

    if tag != "v0.10.0":
        git(host.repository, "tag", "-d", "v0.10.0")
    host.setup()
    assert (host.code, host.content) == (0, tag)
    host.saved[PLUGIN_ID] = "options"
    if tag != "v0.10.0":
        git(host.repository, "tag", "v0.10.0", "main~1")
    return host


def settle(host: ReleaseHost) -> None:
    """Run setup until nothing is left."""

    for _ in range(3):
        host.setup()
        assert host.code == 0, host.err
    assert host.changes == []


# Without the setting.

UNCHANGED = {
    "claude": ("claude plugin list --json", REFRESH["claude"]),
    "codex": (
        "codex plugin list --json --disable remote_plugin",
        ["codex plugin marketplace upgrade demo", f"codex plugin add {PLUGIN_ID}"],
    ),
    "agy": ("agy plugin list --json", ["agy plugin uninstall demo", f"agy plugin install {URL}"]),
}


@pytest.mark.parametrize("channel", [None, "default-branch"])
@pytest.mark.parametrize("client", CLIENTS)
def test_without_the_release_channel_nothing_changes(new_host: NewHost, client: str, channel: str | None) -> None:
    host = new_host(client, channel=channel)
    listing, refresh = UNCHANGED[client]
    reads = ["howhard --version", "agr --version", listing, f"{client} --version"]
    tools = ["uv tool install --upgrade howhard", "uv tool install --upgrade agroute"]

    for arguments, enabled, steps in (
        ([], True, from_default_branch(client)),
        ([], True, []),
        (["--upgrade"], True, [*tools, *refresh]),
        ([], False, []),
    ):
        if host.copy is not None:
            host.copy["enabled"] = enabled
        host.setup(*arguments)
        assert (host.code, [host.plain(line) for line in host.log]) == (0, reads + steps)
        assert (host.git_log, {directory for _, directory in host.plugin_directories}) == ([], {"/"})
    assert host.content == "main"
    assert not host.checkout.parent.exists()


# The setting.


@pytest.mark.parametrize(
    "channel, entry, expected",
    [
        (None, f'source = "{SOURCE}"', "default-branch"),
        (None, f'source = "{SOURCE}"\nchannel = "release"', "release"),
        ("default-branch", f'source = "{SOURCE}"\nchannel = "release"', "release"),
        ("release", f'source = "{SOURCE}"', "release"),
        ("release", f'source = "{SOURCE}"\nchannel = "default-branch"', "default-branch"),
        ("release", 'source = "/somewhere/demo"', "local"),
        ("release", 'source = "/somewhere/demo"\nchannel = "default-branch"', "local"),
    ],
)
def test_a_plugin_follows_its_own_channel_or_the_one_of_the_host(
    new_host: NewHost, channel: str | None, entry: str, expected: str
) -> None:
    host = new_host()
    host.configure(channel, entry)

    report = host.check()

    wanted = "v0.10.0" if expected == "release" else None
    source = json.loads(entry.splitlines()[0].partition(" = ")[2])
    assert report["plugins"]["demo"] == {"source": source, "channel": expected, "wanted_tag": wanted, "reason": None}
    # A built-in plugin has no entry of its own here that sets a channel.
    assert report["plugins"]["agrein"]["channel"] == report["config"]["plugin_channel"] == (channel or "default-branch")
    shown = f"demo={expected} (v0.10.0)" if wanted else f"demo={expected}"
    assert shown in host.run("host", "check", "--clients", "claude")


@pytest.mark.parametrize("client", CLIENTS)
def test_the_setting_alone_installs_a_built_in_plugin_from_its_release(new_host: NewHost, client: str) -> None:
    host = new_host(client)
    host.plugin = "agrein"
    make_repository(host.root / "git/github.com/xu-hao/agrein.git", "v0.9.0", "v0.10.0", name="agrein")
    (host.home / ".config/gardenia/config.toml").write_text('plugin_channel = "release"\n', encoding="utf-8")

    host.setup()

    assert (host.code, host.content) == (0, "v0.10.0")
    assert host.check()["findings"] == []


@pytest.mark.parametrize(
    "channel, entry, message",
    [
        ("latest", f'source = "{SOURCE}"', "'plugin_channel' must be one of: default-branch, release; got 'latest'."),
        (None, f'source = "{SOURCE}"\nchannel = "v1"', "'channel' for plugin 'demo' must be one of"),
        (None, f'source = "{SOURCE}"\nchannel = ["release"]', "'channel' for plugin 'demo' must be one of"),
        (None, 'source = "/somewhere/demo"\nchannel = "release"', "a local path has no releases"),
    ],
)
def test_a_wrong_channel_is_a_configuration_error(new_host: NewHost, channel: str | None, entry: str, message: str) -> None:
    host = new_host()
    host.configure(channel, entry)

    host.run("host", "setup")

    assert (host.code, host.log) == (2, [])
    assert message in host.err


# Which release.


@pytest.mark.parametrize(
    "tags, expected",
    [
        (["v0.9.0", "v0.10.0"], "v0.10.0"),
        (["v0.10.0", "v1.0.0-rc.1", "v1.0.0rc1", "1.0.0", "v1.0", "v01.0.0", "v1.0.0.1", "x/v1.0.0"], "v0.10.0"),
        (["v1.0.0-rc.1"], None),
        ([], None),
    ],
)
def test_the_newest_stable_tag_is_the_release(new_host: NewHost, tags: list[str], expected: str | None) -> None:
    host = on_default_branch(new_host())
    git(host.repository, "tag", "-d", "v0.9.0", "v0.10.0")
    for tag in tags:
        git(host.repository, "tag", tag, "main~1")

    report = host.check()
    action = host.setup()[-1]

    reason = None if expected else f"{URL} has no vMAJOR.MINOR.PATCH tag"
    assert report["plugins"]["demo"] == {"source": SOURCE, "channel": "release", "wanted_tag": expected, "reason": reason}
    assert (host.code, host.content) == (0, "v0.10.0" if expected else "main")
    if reason is not None:
        assert (action["kind"], host.changes, host.saved) == ("skip", [], {PLUGIN_ID: "options"})
        assert f"leaving it as it is: {reason}." in action["description"]


@pytest.mark.parametrize(
    "source, url",
    [
        ("https://git.example.com/team/demo.git", "https://git.example.com/team/demo.git"),
        ("git+https://git.example.com/team/demo.git", "https://git.example.com/team/demo.git"),
        ("ssh://git@git.example.com/team/demo.git", "ssh://git@git.example.com/team/demo.git"),
        ("git@git.example.com:team/demo.git", "git@git.example.com:team/demo.git"),
    ],
)
@pytest.mark.parametrize("client", CLIENTS)
def test_every_kind_of_git_source_has_releases(new_host: NewHost, client: str, source: str, url: str) -> None:
    host = new_host(client)
    shutil.copytree(host.repository, host.root / "git/git.example.com/team/demo.git")
    host.configure("release", f'source = "{source}"')

    host.setup()

    assert (host.code, host.changes, host.content) == (0, install(client), "v0.10.0")
    assert host.git_log[0] == f"git ls-remote --tags {url}"


@pytest.mark.parametrize("failures", [1, 2, 3])
def test_an_unreadable_repository_is_tried_three_times(new_host: NewHost, failures: int) -> None:
    host = on_release(new_host(), "v0.9.0")
    host.faults["git ls-remote"] = failures

    actions = host.setup()

    assert host.code == 0
    if failures < 3:
        assert (host.changes, host.content) == (REFRESH["claude"], "v0.10.0")
        return
    assert (host.git_log, host.content) == ([f"git ls-remote --tags {URL}"] * 3, "v0.9.0")
    reason = f"the tags of {URL} could not be read (the test made this command fail)"
    assert [(a["kind"], a["description"]) for a in actions] == [
        ("skip", f"Skipping claude plugin 'demo' and leaving it as it is: {reason}. Once that is fixed, run: gardenia host setup")
    ]
    host.faults["git ls-remote"] = 3
    report = host.check()
    assert report["plugins"]["demo"]["wanted_tag"] is None
    assert [(f["severity"], f["component"], f["message"], f["remediation"]) for f in report["findings"]] == [
        ("warning", "plugin:demo", f"The release of plugin 'demo' is unknown: {reason}.", f"git ls-remote --tags {URL}")
    ]


@pytest.mark.parametrize(
    "version, expected",
    [
        ("0.10.0", "v0.10.0"),
        ("0.11.0", "v0.10.0"),
        ("0.9.5", "v0.9.0"),
        ("0.10.0.dev1", "v0.9.0"),
        ("0.10.0rc1", "v0.9.0"),
        ("0.10.0-beta.2", "v0.9.0"),
        ("0.10.0.post1", "v0.10.0"),
        ("0.8.0", None),
        ("unknown", None),
        (None, None),
    ],
)
def test_a_plugin_does_not_pass_its_linked_cli(new_host: NewHost, version: str | None, expected: str | None) -> None:
    host = new_host()
    host.link_cli(version or "0.10.0")
    if version is None:
        (host.bin / "demo").unlink()

    report = host.check()

    assert report["plugins"]["demo"]["wanted_tag"] == expected
    if expected is None:
        reason = "the version of its CLI 'demo' could not be read"
        if version == "0.8.0":
            reason = f"every release of {URL} is above its CLI 'demo'"
        unknown = next(finding for finding in report["findings"] if finding["component"] == "plugin:demo")
        assert (report["plugins"]["demo"]["reason"], unknown["remediation"]) == (reason, "gardenia host setup --upgrade")


@pytest.mark.parametrize("installed", [True, False])
@pytest.mark.parametrize(
    "available, expected", [("0.10.0", "v0.10.0"), ("0.9.5", "v0.9.0"), ("0.10.0.dev1", "v0.9.0"), ("0.8.0", None)]
)
def test_the_release_follows_the_cli_that_the_run_leaves_installed(
    new_host: NewHost, installed: bool, available: str, expected: str | None
) -> None:
    host = new_host()
    host.link_cli("0.9.0", available=available)
    if not installed:
        (host.bin / "demo").unlink()
    # A missing CLI is installed by every setup.
    arguments = ["--upgrade"] if installed else []

    planned = host.setup("--dry-run", *arguments)
    actions = host.setup(*arguments)

    assert planned[0]["description"] == (
        f"Fetch release v0.10.0 of plugin 'demo' from {URL}. It is the newest one that the demo CLI can reach. Setup chooses "
        "the release once that CLI is installed."
    )
    assert (host.code, host.content) == (0, expected)
    if expected is None:
        assert {action["kind"] for action in actions} == {"skip"}
    else:
        assert actions[0]["description"] == f"Fetch release {expected} of plugin 'demo' from {URL}."


def test_a_cli_held_to_the_brokers_line_holds_its_plugin(new_host: NewHost) -> None:
    host = new_host(channel="release")
    host.platform, host.broker_version = "linux", "0.9.3"
    host.clis["agc"], host.index["agcoord"], host.index["portula"] = "0.9.0", ("agc", "0.9.3"), ("portula", "0.4.0")
    host.add_command("agc")
    host.add_command("agcoord-broker")
    entry = f'source = "{SOURCE}"\ncli = "agcoord"'
    host.configure("release", entry, '[[tools]]\nname = "agcoord"\nmin_version = "0.9.0"\n')

    planned = host.setup("--dry-run", "--upgrade")
    host.setup("--upgrade")

    assert planned[0]["description"].startswith(f"Fetch release v0.9.0 of plugin 'demo' from {URL}.")
    assert (host.code, host.clis["agc"], host.content) == (0, "0.9.3", "v0.9.0")


# Getting a plugin to its channel.


@pytest.mark.parametrize("enabled", [True, False])
@pytest.mark.parametrize("client", CLIENTS)
def test_opting_in_new_releases_and_opting_out(new_host: NewHost, client: str, enabled: bool) -> None:
    host = on_default_branch(new_host(client))
    git(host.repository, "tag", "-d", "v0.10.0")
    host.copy["enabled"] = enabled
    if client == "codex" and not enabled:
        # Codex cannot install another copy and keep the plugin disabled.
        fix = host.check()["findings"][-1]["remediation"]
        action = host.setup()[-1]
        assert (host.code, action["kind"], host.changes, host.content) == (0, "skip", [], "main")
        assert "is disabled and is left as it is" in action["description"]
        assert fix == f"codex plugin add {PLUGIN_ID}, then run: gardenia host setup"
        assert action["description"].endswith(fix)
        host.by_hand(f"codex plugin add {PLUGIN_ID}")
        host.setup()
        assert (host.code, host.content, host.copy["enabled"]) == (0, "v0.9.0", True)
        return
    disable = [] if enabled else DISABLE[client]

    host.setup()
    assert (host.code, host.changes) == (0, [*REMOVE[client], *install(client), *disable])
    assert (host.content, host.copy["enabled"]) == ("v0.9.0", enabled)
    assert host.saved == ({} if client == "claude" else {PLUGIN_ID: "options"})
    settle(host)
    warnings = [] if enabled else [f"User-scoped plugin 'demo' is installed but disabled in client '{client}'."]
    assert [item["message"] for item in host.check()["findings"]] == warnings

    git(host.repository, "tag", "v0.10.0", "main~1")
    host.saved[PLUGIN_ID] = "options"
    host.setup()
    assert (host.code, host.changes, host.content) == (0, REFRESH[client], "v0.10.0")
    settle(host)
    assert host.saved == {PLUGIN_ID: "options"}

    host.copy["enabled"] = enabled
    host.configure(None)
    host.setup()
    assert (host.code, host.changes) == (0, [*REMOVE[client], *from_default_branch(client), *disable])
    assert (host.content, host.copy["enabled"]) == ("main", enabled)
    settle(host)
    assert (host.content, [item["message"] for item in host.check()["findings"]]) == ("main", warnings)

    # Without the checkout, which no client uses now, the host is like one that never opted in.
    rmtree_force(host.checkout)
    host.setup()
    assert (host.code, host.changes, {directory for _, directory in host.plugin_directories}) == (0, [], {"/"})
    assert not any("marketplace" in line for line in host.log)


@pytest.mark.parametrize("client", CLIENTS)
def test_a_first_install_and_a_downgrade(new_host: NewHost, client: str) -> None:
    host = new_host(client)
    host.setup()
    assert (host.code, host.changes, host.content) == (0, install(client), "v0.10.0")

    git(host.repository, "tag", "-d", "v0.10.0")
    host.setup()

    assert (host.code, host.changes, host.content) == (0, REFRESH[client], "v0.9.0")
    settle(host)


@pytest.mark.parametrize("client", CLIENTS)
def test_a_disabled_plugin_at_its_release_stays_disabled(new_host: NewHost, client: str) -> None:
    host = on_release(new_host(client))
    host.copy["enabled"] = False

    findings = host.check()["findings"]
    host.setup()

    assert host.changes == []
    assert [finding["message"] for finding in findings] == [
        f"User-scoped plugin 'demo' is installed but disabled in client '{client}'."
    ]
    host.by_hand(findings[0]["remediation"])
    assert host.check()["findings"] == []


@pytest.mark.parametrize("client", CLIENTS)
def test_a_new_release_of_a_disabled_plugin(new_host: NewHost, client: str) -> None:
    host = on_release(new_host(client), "v0.9.0")
    host.copy["enabled"] = False

    disabled, old = host.check()["findings"]
    action = host.setup()[-1]

    if client == "codex":
        assert (host.code, action["kind"], host.changes, host.content, host.copy["enabled"]) == (0, "skip", [], "v0.9.0", False)
        assert old["remediation"] == f"{disabled['remediation']}, then run: gardenia host setup"
        host.copy["enabled"] = True
        host.setup()
        assert (host.code, host.changes, host.content) == (0, REFRESH[client], "v0.10.0")
    else:
        assert old["remediation"] == "gardenia host setup"
        assert (host.code, host.changes) == (0, REFRESH[client])
        assert (host.content, host.copy["enabled"]) == ("v0.10.0", False)


@pytest.mark.parametrize("installed", [True, False])
@pytest.mark.parametrize("source", [f"{SOURCE}@v0.9.0", "/another/gardenia/releases/demo"])
@pytest.mark.parametrize("client", ["claude", "codex"])
def test_any_other_marketplace_is_an_ordinary_source(new_host: NewHost, client: str, source: str, installed: bool) -> None:
    """A fixed tag, and a directory of the user's whose path looks like one of gardenia's."""

    host = new_host(client, channel=None)
    if source.startswith("/"):
        source = str(host.root) + source
        shutil.copytree(host.repository, source)
        (host.checkout).mkdir(parents=True)  # The client's marketplaces are read even without the setting.
    host.by_hand(f"{ADD[client]} {shlex.quote(source)}")
    if installed:
        host.by_hand(INSTALL[client][0])
        before = (host.registered, host.content)

        host.setup()

        assert (host.code, host.changes, host.registered, host.content) == (0, [], *before)
        assert host.check()["findings"] == []
    host.configure("release")

    host.setup()

    assert (host.code, host.changes) == (0, [*REMOVE[client], *install(client)])
    assert (host.registered, host.content) == (str(host.checkout), "v0.10.0")


@pytest.mark.parametrize("client", CLIENTS)
def test_another_repository_is_a_refresh_even_with_the_same_version(new_host: NewHost, client: str) -> None:
    host = on_release(new_host(client))
    first = "https://git.example.com/team/demo.git"
    make_repository(host.root / "git/git.example.com/team/demo.git", "v0.10.0", prefix="a-")
    upper_repo = host.root / "git/git.example.com/team/Demo.git"
    if upper_repo.exists():
        upper_repo = host.root / "git/git.example.com-case/team/Demo.git"
        gitconfig = host.home / ".gitconfig"
        gitconfig.write_text(
            gitconfig.read_text(encoding="utf-8")
            + f'[url "{upper_repo.as_uri()}"]\n  insteadOf = https://git.example.com/team/Demo.git\n',
            encoding="utf-8",
        )
    make_repository(upper_repo, "v0.10.0", prefix="b-")
    make_repository(host.root / "git/port-8443/team/Demo.git", "v0.10.0", prefix="c-")

    for source, content in (
        (first, "a-v0.10.0"),
        (first.replace("demo", "Demo"), "b-v0.10.0"),
        (first.replace("demo", "Demo").replace(".com", ".com:8443"), "c-v0.10.0"),
    ):
        host.configure("release", f'source = "{source}"')
        assert [finding["remediation"] for finding in host.check()["findings"]] == ["gardenia host setup"]
        host.setup()
        assert (host.code, host.changes, host.content) == (0, REFRESH[client], content)
        assert host.saved == {PLUGIN_ID: "options"}
        settle(host)


@pytest.mark.parametrize("client", CLIENTS)
def test_a_tag_that_was_moved_is_a_refresh(new_host: NewHost, client: str) -> None:
    host = on_release(new_host(client))
    git(host.repository, "tag", "-f", "v0.10.0", "main")

    findings = host.check()["findings"]
    host.setup()

    assert [finding["remediation"] for finding in findings] == ["gardenia host setup"]
    assert (host.code, host.changes, host.content) == (0, REFRESH[client], "main")
    settle(host)


@pytest.mark.parametrize("source", ["Example-Owner/demo", "https://git.example.com/mirror/demo.git"])
@pytest.mark.parametrize("client", CLIENTS)
def test_the_same_release_at_another_address_is_nothing_new(new_host: NewHost, client: str, source: str) -> None:
    host = on_release(new_host(client))
    owner_alias = host.root / "git/github.com/Example-Owner"
    if not owner_alias.exists():
        owner_alias.symlink_to("example-owner", target_is_directory=True)
    shutil.copytree(host.repository, host.root / "git/git.example.com/mirror/demo.git")
    host.configure("release", f'source = "{source}"')

    assert host.check()["findings"] == []
    host.setup()

    assert (host.code, host.changes) == (0, [])


@pytest.mark.parametrize("client", CLIENTS)
def test_a_plugin_in_a_folder_of_its_repository(new_host: NewHost, client: str) -> None:
    host = new_host(client)
    rmtree_force(host.repository)
    make_repository(host.repository, "v0.9.0", "v0.10.0", folder="plugins/demo")
    on_default_branch(host)

    host.setup()

    assert (host.code, host.content, host.check()["findings"]) == (0, "v0.10.0", [])
    host.setup()
    # Antigravity's copy then says nothing about where it comes from, so it is installed every time.
    assert host.changes == (REFRESH["agy"] if client == "agy" else [])

    git(host.repository, "tag", "-f", "v0.10.0", "main")
    moved = [finding["remediation"] for finding in host.check()["findings"]]
    host.setup()
    # Codex copies only the folder, which does not say which release it is from.
    assert moved == (["gardenia host setup"] if client == "claude" else [])
    assert (host.code, host.content) == (0, "v0.10.0" if client == "codex" else "main")
    files = host.check()["clients"][client]["plugins"]["demo"]["install_path"]
    assert json.loads(Path(files, "CONTENT").read_text(encoding="utf-8")) == host.content
    host.setup("--upgrade")
    assert (host.code, host.content) == (0, "main")


@pytest.mark.parametrize("source, default", [("sha1", "sha256"), ("sha256", "sha1")])
def test_the_object_format_of_a_source_can_differ_from_the_one_of_new_repositories(
    new_host: NewHost, monkeypatch: pytest.MonkeyPatch, source: str, default: str
) -> None:
    host = new_host()
    rmtree_force(host.repository)
    monkeypatch.setenv("GIT_DEFAULT_HASH", source)
    make_repository(host.repository, "v0.10.0")
    host.env["GIT_DEFAULT_HASH"] = default

    host.setup()

    assert (host.code, host.content) == (0, "v0.10.0")


def test_the_tag_is_installed_and_not_a_branch_of_that_name(new_host: NewHost) -> None:
    host = new_host()
    git(host.repository, "branch", "v0.10.0")

    host.setup()

    assert (host.code, host.content) == (0, "v0.10.0")


def test_a_git_hook_that_runs_setup_keeps_its_own_repository(new_host: NewHost) -> None:
    host = new_host()
    git(host.cwd, "init", "-q")
    host.env.update(GIT_DIR=str(host.cwd / ".git"), GIT_INDEX_FILE=str(host.cwd / ".git/index"))
    before = sorted(path.name for path in (host.cwd / ".git").rglob("*"))

    host.setup()

    assert (host.code, host.content) == (0, "v0.10.0")
    assert sorted(path.name for path in (host.cwd / ".git").rglob("*")) == before


@pytest.mark.parametrize("client, variable", [("claude", "CLAUDE_CONFIG_DIR"), ("codex", "CODEX_HOME")])
def test_a_relative_client_home_stays_the_same_directory(new_host: NewHost, client: str, variable: str) -> None:
    host = new_host(client)
    host.env[variable] = "settings"

    host.setup()

    assert (host.code, host.content, host.client_homes) == (0, "v0.10.0", {str(host.cwd / "settings")})


@pytest.mark.parametrize("channel", [None, "release"])
def test_a_project_neither_changes_the_plan_nor_gets_edited(new_host: NewHost, channel: str | None) -> None:
    host = on_default_branch(new_host())
    project = host.cwd / ".claude/settings.json"
    project.parent.mkdir()
    settings = json.dumps({"enabledPlugins": {PLUGIN_ID: False}, "extraKnownMarketplaces": {"demo": {}}})
    project.write_text(settings, encoding="utf-8")

    host.configure(channel)
    assert not any("disabled" in item["message"] for item in host.check()["findings"])
    host.setup("--dry-run")
    assert host.changes == []
    host.setup()

    expected = [*REMOVE["claude"], *install("claude")] if channel == "release" else []
    assert (host.code, host.changes) == (0, expected)
    assert (host.copy["enabled"], project.read_text(encoding="utf-8")) == (True, settings)
    host.setup("--upgrade")  # Commands as well as reads must leave the project alone.
    assert host.code == 0
    assert project.read_text(encoding="utf-8") == settings
    assert {directory for _, directory in host.plugin_directories} == {"/"}


# Steps that cannot run, or that fail.


@pytest.mark.parametrize("state", ["first install", "opting in", "new release", "opting out"])
@pytest.mark.parametrize("client", CLIENTS)
def test_a_failed_step_names_what_is_left_and_the_next_run_does_it(new_host: NewHost, client: str, state: str) -> None:
    def prepared() -> ReleaseHost:
        host = new_host(client)
        if state == "opting in":
            return on_default_branch(host)
        if state != "first install":
            on_release(host, "v0.9.0" if state == "new release" else "v0.10.0")
        if state == "opting out":
            host.configure(None)
        return host

    expected = "main" if state == "opting out" else "v0.10.0"
    done = prepared()
    done.setup()
    assert (done.code, done.content) == (0, expected)
    for number in range(len(done.changes)):
        for finish in ("setup", "commands"):
            host = prepared()
            command = done.changes[number].replace("<checkout>", str(host.checkout))
            host.faults[command] = 2

            action = next(action for action in host.setup() if action["status"] == "failed")
            assert (host.code, [host.plain(line) for line in action["recovery"]]) == (1, done.changes[number:])
            if host.copy is None:
                # The second run fails in the same place, and has to say the same.
                again = next(action for action in host.setup() if action["status"] == "failed")
                assert (host.code, again["recovery"]) == (1, action["recovery"])
            host.faults.clear()
            if finish == "commands":
                host.by_hand(" && ".join(action["recovery"]))
            settle(host)
            assert (host.content, host.check()["findings"]) == (expected, [])


def test_the_commands_that_are_left_are_ready_for_a_shell(new_host: NewHost) -> None:
    host = new_host()
    host.env["XDG_DATA_HOME"] = str(host.root / "my data")
    host.faults["claude plugin marketplace add"] = 2

    planned = host.run("host", "setup", "--clients", "claude", "--dry-run")
    failed = host.run("host", "setup", "--clients", "claude")

    assert host.code == 1
    commands = [f"claude plugin marketplace add '{host.checkout}'", *INSTALL["claude"]]
    assert all(f"\n    $ {command}\n" in planned for command in commands)
    assert "Run 'gardenia host setup' again, or run what is left:\n    $ " + "\n    $ ".join(commands) in failed


@pytest.mark.parametrize("client", CLIENTS)
def test_an_install_from_a_temporary_clone_can_be_finished_by_hand(new_host: NewHost, client: str) -> None:
    host = new_host(client)
    shutil.copytree(host.repository, host.root / "git/git.example.com/team/demo.git")
    entry = 'source = "git@git.example.com:team/demo.git"'
    host.configure("release", entry)
    on_release_content = (host.setup(), host.content)[1]
    host.configure(None, entry)
    host.faults[ADD[client]] = 1

    action = next(action for action in host.setup() if action["status"] == "failed")
    host.by_hand(" && ".join(action["recovery"]))

    assert (on_release_content, host.content) == ("v0.10.0", "main")


@pytest.mark.parametrize("problem", ["tag deleted", "file in the way"])
@pytest.mark.parametrize("client", CLIENTS)
def test_a_release_that_cannot_be_fetched_leaves_the_old_copy(new_host: NewHost, client: str, problem: str) -> None:
    host = on_default_branch(new_host(client))
    if problem == "tag deleted":
        run = host._run

        def delete_after_listing(argv: list[str], **options: Any) -> Any:
            result = run(argv, **options)
            if "ls-remote" in argv:
                git(host.repository, "tag", "-d", "v0.10.0")
            return result

        host._run = delete_after_listing
        reason = f"release v0.10.0 of {URL} could not be fetched (fatal: couldn't find remote ref refs/tags/v0.10.0)"
    else:
        host.checkout.parent.parent.mkdir(parents=True)
        host.checkout.parent.touch()
        reason = f"release v0.10.0 of {URL} could not be put in {host.checkout} ("

    actions = host.setup()

    assert (host.code, host.changes, host.content, host.saved) == (0, [], "main", {PLUGIN_ID: "options"})
    assert [(action["component"], action["kind"], action["command"]) for action in actions] == [
        ("release:demo", "skip", None),
        (f"{client}:demo", "skip", None),
    ]
    assert actions[-1]["description"].startswith(f"Skipping {client}:demo: {reason}")
    if problem == "file in the way":
        assert any(
            token in actions[-1]["description"]
            for token in ("[Errno 17] File exists", "[WinError 183]", "file already exists")
        )
    assert actions[-1]["description"].endswith("Nothing was changed for it. Once that is fixed, run: gardenia host setup")


ELSEWHERE = {"source": "url", "url": "https://git.example.com/team/demo.git"}
WITHOUT_OWNER = {"name": "demo", "plugins": [{"name": "demo", "source": "./plugins/demo"}]}
MANIFEST = "plugins/demo/.claude-plugin/plugin.json"
# What the clients say themselves.
WRONG_OWNER = f"Invalid schema: {CLAUDE_FILE} owner: Invalid input"
WRONG_ROOT = "a bare name needs a relative metadata.pluginRoot"
WRONG_MANIFEST = "plugin 'demo' has an invalid manifest file"
WRONG_DEPENDENCIES = "dependencies: Invalid input"
NOT_AVAILABLE = f"plugin '{PLUGIN_ID}' is not available for install"


def publish(host: ReleaseHost, files: dict[str, Any]) -> None:
    """Release v0.11.0 with the plugin in plugins/demo, these marketplace files, and links that lead out and nowhere."""

    outside = make_repository(host.root / "git/git.example.com/team/demo.git", "v0.11.0", prefix="other-")
    (host.repository / "links").mkdir()
    (host.repository / "links/demo").symlink_to(outside)
    (host.repository / "links/loop").symlink_to("loop")
    (host.repository / "demo").mkdir()
    (host.repository / "demo/CONTENT").write_text("present", encoding="utf-8")
    commit(host.repository, "0.11.0", "v0.11.0", tag="v0.11.0", folder="plugins/demo", files=files)


def bare_name(root: str) -> dict[str, Any]:
    """A marketplace file with a source that Claude Code looks up under this root."""

    return marketplace("demo", metadata={"pluginRoot": root})


def entry(**fields: Any) -> dict[str, Any]:
    """A marketplace file whose entry for the plugin has further fields."""

    return {**marketplace(None), "plugins": [{"name": "demo", "source": "./plugins/demo", **fields}]}


def no_directory(name: str) -> str:
    return f"its {name} names no directory of the release for {PLUGIN_ID}"


@pytest.mark.parametrize("state", [on_default_branch, on_release])
@pytest.mark.parametrize(
    "client, files, reason",
    [
        ("claude", {CLAUDE_FILE: None}, f"it has no {CLAUDE_FILE}"),
        ("claude", {CLAUDE_FILE: "text"}, no_directory(CLAUDE_FILE)),
        ("claude", {CLAUDE_FILE: marketplace(ELSEWHERE)}, no_directory(CLAUDE_FILE)),
        ("claude", {CLAUDE_FILE: marketplace({"source": "local", "path": "./plugins/demo"})}, no_directory(CLAUDE_FILE)),
        ("claude", {CLAUDE_FILE: marketplace("demo")}, no_directory(CLAUDE_FILE)),
        ("claude", {CLAUDE_FILE: bare_name("")}, no_directory(CLAUDE_FILE)),
        ("claude", {CLAUDE_FILE: bare_name("/plugins")}, no_directory(CLAUDE_FILE)),
        ("claude", {CLAUDE_FILE: bare_name("./links")}, no_directory(CLAUDE_FILE)),
        ("claude", {CLAUDE_FILE: marketplace("./links/demo")}, no_directory(CLAUDE_FILE)),
        ("claude", {CLAUDE_FILE: marketplace("./links/loop")}, no_directory(CLAUDE_FILE)),
        ("claude", {CLAUDE_FILE: marketplace("./../demo")}, no_directory(CLAUDE_FILE)),
        ("claude", {CLAUDE_FILE: marketplace("./links/../plugins/demo")}, no_directory(CLAUDE_FILE)),
        ("claude", {CLAUDE_FILE: marketplace("./.")}, no_directory(CLAUDE_FILE)),
        ("claude", {CLAUDE_FILE: marketplace("./missing")}, no_directory(CLAUDE_FILE)),
        ("claude", {CLAUDE_FILE: marketplace("./plugins/demo", name="other")}, no_directory(CLAUDE_FILE)),
        ("claude", {CLAUDE_FILE: marketplace("./plugins/demo", plugin="other")}, no_directory(CLAUDE_FILE)),
        ("claude", {CLAUDE_FILE: WITHOUT_OWNER}, f"its {CLAUDE_FILE} has no 'owner' with a 'name'"),
        ("claude", {CLAUDE_FILE: marketplace("./plugins/demo", owner="team")}, f"its {CLAUDE_FILE} has no 'owner' with a 'name'"),
        ("claude", {CLAUDE_FILE: marketplace("./plugins/demo", owner={"name": ""})}, f"its {CLAUDE_FILE} has no 'owner' with a 'name'"),
        ("claude", {CLAUDE_FILE: marketplace("./plugins/demo", owner={"name": "x", "email": 5})}, WRONG_OWNER),
        ("claude", {MANIFEST: "text"}, WRONG_MANIFEST),
        ("codex", {CODEX_FILE: None, CLAUDE_FILE: None}, f"it has no {CODEX_FILE}"),
        ("codex", {CODEX_FILE: marketplace(ELSEWHERE)}, no_directory(CODEX_FILE)),
        ("codex", {CODEX_FILE: marketplace({"source": "local", "path": "./links/demo"})}, no_directory(CODEX_FILE)),
        ("codex", {CODEX_FILE: marketplace({"source": "local", "path": "plugins/demo"})}, no_directory(CODEX_FILE)),
        ("codex", {CODEX_FILE: marketplace({"source": "local", "path": "./."})}, no_directory(CODEX_FILE)),
        ("codex", {CODEX_FILE: None, CLAUDE_FILE: marketplace(ELSEWHERE)}, no_directory(CLAUDE_FILE)),
        ("codex", {CODEX_FILE: None, CLAUDE_FILE: bare_name("./plugins")}, no_directory(CLAUDE_FILE)),
        ("codex", {CODEX_FILE: entry(policy={"installation": "NOT_AVAILABLE"})}, NOT_AVAILABLE),
        ("codex", {MANIFEST: "text"}, WRONG_MANIFEST),
    ],
)
def test_a_release_that_a_client_cannot_use_changes_nothing(
    new_host: NewHost, client: str, files: dict[str, Any], reason: str, state: Callable[[ReleaseHost], ReleaseHost]
) -> None:
    host = state(new_host(client))
    before = (host.content, host.registered, dict(host.saved), host.checkout.exists() and (host.checkout / ".git/gardenia-release").read_text())
    publish(host, files)

    action = host.setup()[-1]

    assert (host.code, action["kind"], host.changes) == (0, "skip", [])
    label = "Claude Code" if client == "claude" else "Codex"
    assert action["description"] == (
        f"Skipping {client}:demo: release v0.11.0 of {URL} cannot be installed in {label} ({reason}). To leave a client out, "
        "set 'clients' in the plugin's [[plugins]] entry. Nothing was changed for it. Once that is fixed, run: gardenia host setup"
    )
    # The client still works with what it has, and another run says the same.
    assert (host.content, host.registered, host.saved, host.checkout.exists() and (host.checkout / ".git/gardenia-release").read_text()) == before
    assert host.check()["clients"][client]["error"] is None
    assert host.setup()[-1]["description"] == action["description"]


@pytest.mark.parametrize(
    "client, files, content",
    [
        ("claude", {CLAUDE_FILE: bare_name("./plugins")}, "v0.11.0"),
        ("claude", {CLAUDE_FILE: bare_name("plugins")}, "v0.11.0"),
        ("claude", {CLAUDE_FILE: marketplace(".")}, "main"),  # What the root of the repository has.
        ("codex", {CODEX_FILE: marketplace("./plugins/demo")}, "v0.11.0"),
        ("codex", {CODEX_FILE: None}, "v0.11.0"),
        ("codex", {CODEX_FILE: None, CLAUDE_FILE: WITHOUT_OWNER}, "v0.11.0"),  # Only Claude Code asks for an owner.
    ],
)
def test_a_release_can_name_its_directory_in_every_documented_form(
    new_host: NewHost, client: str, files: dict[str, Any], content: str
) -> None:
    host = on_release(new_host(client))
    publish(host, files)

    host.setup()

    assert (host.code, host.changes, host.content) == (0, REFRESH[client], content)


@pytest.mark.parametrize(
    "file, problem",
    [(None, f"it has no {CLAUDE_FILE}"), (marketplace("./", owner={"name": "x", "email": 5}), WRONG_OWNER)],
    ids=["missing", "refused"],
)
def test_a_release_has_to_serve_every_client_that_gets_the_plugin(new_host: NewHost, file: Any, problem: str) -> None:
    host = on_release(new_host("codex"))
    host.add_command("claude")
    commit(host.repository, "0.11.0", "v0.11.0", tag="v0.11.0", files={CLAUDE_FILE: file})

    action = host.setup()[-1]

    assert (host.code, action["kind"], host.changes, host.content) == (0, "skip", [], "v0.10.0")
    reason = f"cannot be installed in Claude Code ({problem})"
    assert reason in action["description"]

    # What the reason says helps.
    host.configure("release", f'source = "{SOURCE}"\nclients = ["codex"]')
    host.setup()
    assert (host.code, host.changes, host.content) == (0, REFRESH["codex"], "v0.11.0")

    # The checkout is there already when the plugin gets another client, and is looked at again.
    host.by_hand(f"codex plugin remove {PLUGIN_ID}")
    host.configure("release")
    action = host.setup()[-1]
    assert (host.code, action["kind"], host.changes, host.git_log) == (0, "skip", [], [f"git ls-remote --tags {URL}"])
    assert reason in action["description"]

    # The reason names that release, also when the run installs a CLI that could have reached a newer one.
    commit(host.repository, "0.12.0", "v0.12.0", tag="v0.12.0")
    host.link_cli("0.9.0", available="0.11.5")
    actions = host.setup("--upgrade")
    assert {action["kind"] for action in actions} == {"skip"}
    assert all(f"release v0.11.0 of {URL} {reason}" in action["description"] for action in actions)


def test_a_marketplace_file_that_cannot_be_looked_up_is_missing(new_host: NewHost) -> None:
    host = new_host("codex")
    commit(host.repository, "0.11.0", "v0.11.0", folder="plugins/demo", files={CLAUDE_FILE: None})
    (host.repository / CLAUDE_FILE).symlink_to("x" * (180 if sys.platform == "win32" else 300))
    git(host.repository, "add", "-A")
    git(host.repository, "commit", "-qm", "a link to a name that is too long")
    git(host.repository, "tag", "v0.11.0")
    host.setup()
    assert (host.code, host.content) == (0, "v0.11.0")

    host.add_command("claude")
    action = host.setup("--upgrade")[-1]

    assert (host.code, action["kind"], host.content) == (0, "skip", "v0.11.0")
    assert f"cannot be installed in Claude Code (it has no {CLAUDE_FILE})" in action["description"]


@pytest.mark.parametrize(
    "client, variable",
    [
        ("claude", None),
        ("claude", "CLAUDE_CONFIG_DIR"),
        ("claude", "CLAUDE_CODE_PLUGIN_CACHE_DIR"),
        ("codex", None),
        ("codex", "CODEX_HOME"),
    ],
)
def test_a_client_tries_a_release_away_from_what_the_user_has(new_host: NewHost, client: str, variable: str | None) -> None:
    host = new_host(client)
    if variable is not None:
        host.env[variable] = str(host.root / "own")
    on_release(host, "v0.9.0")

    host.setup()

    assert (host.code, host.changes, host.content) == (0, REFRESH[client], "v0.10.0")
    [(directory, trial)] = host.trials.items()
    assert trial.changes[-1:] == INSTALL[client]
    assert (directory.exists(), os.listdir(host.checkout.parent)) == (False, ["demo"])

    # A checkout that the client uses already has been tried.
    host.setup("--upgrade")
    assert (host.code, host.changes[-len(REFRESH[client]) :], host.trials) == (0, REFRESH[client], {})


@pytest.mark.parametrize("client", ["claude", "codex"])
@pytest.mark.parametrize("steps", [INSTALL], ids=["the-plugin"])
def test_a_client_that_is_new_to_a_checkout_tries_it_before_anything_is_removed(
    new_host: NewHost, client: str, steps: dict[str, Any]
) -> None:
    host = on_release(new_host(client))
    on_default_branch(host)
    host.trial_faults["".join(steps[client])] = 1

    action = host.setup()[-1]

    assert (host.code, action["kind"], host.changes, host.content) == (0, "skip", [], "main")
    assert (host.saved, host.git_log) == ({PLUGIN_ID: "options"}, [f"git ls-remote --tags {URL}"])
    assert "(the test made this command fail)" in action["description"]
    settle(host)
    assert host.content == "v0.10.0"


def test_a_release_that_cannot_be_tried_uses_existing_checks(new_host: NewHost) -> None:
    host = on_release(new_host())
    on_default_branch(host)
    with mock.patch.object(tempfile, "TemporaryDirectory", side_effect=OSError("no space left")):
        host.setup()
    assert host.content == "v0.10.0"


@pytest.mark.parametrize("needed", ["helper@other", {"name": "helper", "marketplace": "other"}])
def test_a_release_can_depend_on_a_plugin_that_only_the_user_has(new_host: NewHost, needed: Any) -> None:
    host = on_default_branch(new_host())
    other = host.root / "other" / CLAUDE_FILE
    other.parent.mkdir(parents=True)
    other.write_text(json.dumps(marketplace("./", name="other", plugin="helper")), encoding="utf-8")
    host.by_hand(f"claude plugin marketplace add {shlex.quote(str(host.root / 'other'))}")
    publish(host, {CLAUDE_FILE: entry(dependencies=[needed])})

    host.setup()

    assert (host.code, host.changes, host.content) == (0, [*REMOVE["claude"], *install("claude")], "v0.11.0")


@pytest.mark.parametrize("local", [True, False])
@pytest.mark.parametrize("client", CLIENTS)
def test_the_default_branch_is_read_before_a_release_is_removed(new_host: NewHost, client: str, local: bool) -> None:
    host = on_release(new_host(client))
    path = host.root / "plugin"
    host.configure("release" if local else None, f"source = {json.dumps(str(path))}" if local else f'source = "{SOURCE}"')
    host.faults["git ls-remote"] = 3

    action = host.setup()[-1]

    assert (host.code, action["kind"], host.changes, host.content) == (0, "skip", [], "v0.10.0")
    assert (f"{path} is not a directory" if local else f"the default branch of {URL} could not be read") in action["description"]
    shutil.copytree(host.repository, path)
    host.setup()
    assert (host.code, host.content) == (0, "main")


@pytest.mark.parametrize(
    "client, other",
    [
        ("claude", {"id": PLUGIN_ID, "scope": "project"}),
        ("claude", {"id": "other@demo", "scope": "user"}),
        ("codex", {"id": "other@demo"}),
    ],
)
def test_a_switch_does_not_remove_what_setup_does_not_manage(new_host: NewHost, client: str, other: dict[str, str]) -> None:
    host = on_default_branch(new_host(client))
    host.copies.append({**host.copy, **other})

    finding = host.check()["findings"][-1]
    action = host.setup()[-1]

    assert (host.code, action["kind"], host.changes, host.content) == (0, "skip", [], "main")
    assert finding["message"] == f"Plugin 'demo' in client '{client}' does not come from its release."
    assert finding["remediation"].startswith(f"Uninstall {other['id']}")
    assert finding["remediation"] in action["description"]
    host.copies.pop()
    settle(host)
    assert host.content == "v0.10.0"


def test_a_copy_that_setup_does_not_manage_stays(new_host: NewHost) -> None:
    host = new_host()
    host.by_hand(f"claude plugin marketplace add {SOURCE} && {INSTALL['claude'][0]}")
    host.copies[0]["id"] = "demo@elsewhere"
    del host.marketplaces["demo"]

    action = host.setup()[-1]

    assert (host.code, action["kind"], host.changes) == (0, "skip", [])
    assert "Claude Code copy 'demo@elsewhere'" in action["description"]


def test_the_old_agrein_cli_stays_while_the_release_of_its_plugin_is_unknown(new_host: NewHost) -> None:
    host = new_host()
    host.clis["agrein"], host.index["agrein"] = "0.8.0", ("agrein", "0.8.0")
    host.add_command("agrein")
    host.copies.append({"id": "agrein@agrein", "scope": "user", "version": "0.8.0", "enabled": True, "path": host.repository})
    host.config = host.config.replace('"agrein"\nclients = ["codex"]', '"agrein"\nclients = ["claude"]')
    host.configure("release")

    actions = json.loads(host.run("host", "setup", "--clients", "claude", "--json"))["actions"]

    assert (host.code, host.copies[0]["version"], [line for line in host.log if "uninstall" in line]) == (0, "0.8.0", [])
    kept = next(action for action in actions if action["component"] == "agrein")
    assert (kept["kind"], kept["description"].partition(" at ")[0]) == ("skip", "Keeping agrein CLI 0.8.0")


@pytest.mark.parametrize("command", ["plugin list", "plugin marketplace list"])
@pytest.mark.parametrize("client", ["claude", "codex"])
def test_a_list_that_cannot_be_read_stops_the_plugins_of_that_client(new_host: NewHost, client: str, command: str) -> None:
    host = on_default_branch(new_host(client))
    host.faults[f"{client} {command}"] = 100

    report = host.check()
    action = host.setup()[-1]

    assert (host.code, action["kind"], host.changes, host.content) == (0, "skip", [], "main")
    assert report["clients"][client]["error_command"].startswith(f"{client} {command}")
    assert report["clients"][client]["error_command"] in action["description"]
    assert [finding["component"] for finding in report["findings"]] == [client]


@pytest.mark.parametrize("payload", ["[1]", '[{"path": "/"}]', '{"marketplaces": [{"name": "demo", "marketplaceSource": "x"}]}'])
@pytest.mark.parametrize("client", ["claude", "codex"])
def test_marketplaces_of_an_unknown_shape_are_unreadable(new_host: NewHost, client: str, payload: str) -> None:
    host = on_default_branch(new_host(client))
    answer = getattr(host, f"_{client}")

    def changed(command: list[str], cwd: Path) -> str | None:
        return payload if "marketplace" in command else answer(command, cwd)

    with mock.patch.object(host, f"_{client}", changed):
        report = host.check()
        host.setup()

    assert (host.code, host.changes, host.content) == (0, [], "main")
    assert [finding["component"] for finding in report["findings"]] == [client]
    assert "expected a list of named marketplaces" in report["clients"][client]["error"]


# The checkout.


@pytest.mark.parametrize("client", CLIENTS)
def test_an_interrupted_replacement_of_the_checkout(new_host: NewHost, client: str) -> None:
    host = on_release(new_host(client), "v0.9.0")
    rename = Path.rename

    def fail_once(path: Path, target: Path) -> Path:
        if path.name == "new":
            raise OSError("no space left")
        return rename(path, target)

    with mock.patch.object(Path, "rename", fail_once):
        action = host.setup()[0]
    assert (host.code, action["kind"], host.content) == (0, "skip", "v0.9.0")
    assert "could not be put in" in action["description"]
    assert [path.name for path in host.checkout.parent.iterdir()] == ["demo"]
    assert host.check()["clients"][client]["error"] is None

    # A run that was killed between the two renames, and then a checkout that someone deleted.
    for changes in (REFRESH[client], []):
        host.checkout.rename(host.checkout.parent / f".demo-{len(changes)}")
        if client == "codex":
            # Codex lists no plugin at all while the directory is gone, so one run only brings it back.
            host.setup()
            assert (host.code, host.changes) == (0, [])
        host.setup()
        assert (host.code, host.changes, host.content, host.checkout.is_dir()) == (0, changes, "v0.10.0", True)


def test_the_old_checkout_stays_until_the_new_one_is_complete(new_host: NewHost) -> None:
    host = on_release(new_host(), "v0.9.0")
    seen = []
    run = host._run

    def look(argv: list[str], **options: Any) -> Any:
        if argv[0] == "git" and "ls-remote" not in argv:
            seen.append(json.loads((host.checkout / "CONTENT").read_text(encoding="utf-8")))
        return run(argv, **options)

    with mock.patch.object(host, "_run", look):
        host.setup()

    assert (seen, host.content) == (["v0.9.0"] * 3, "v0.10.0")


@pytest.mark.parametrize(
    "value, expected", [("~/elsewhere", "home/elsewhere"), ("relative", "home/.local/share"), ("", "home/.local/share")]
)
def test_the_checkout_follows_xdg_data_home(new_host: NewHost, value: str, expected: str) -> None:
    host = new_host()
    host.env["XDG_DATA_HOME"] = value

    host.setup()

    assert (host.code, host.registered) == (0, str(host.root / expected / "gardenia/releases/demo"))


# What the check says.


@pytest.mark.parametrize("readable", [True, False])
@pytest.mark.parametrize("client", CLIENTS)
def test_the_check_names_a_wrong_channel_and_an_old_copy(new_host: NewHost, client: str, readable: bool) -> None:
    def problems(host: ReleaseHost) -> list[str]:
        host.faults["git ls-remote"] = 0 if readable else 3
        found = [finding for finding in host.check()["findings"] if finding["component"] == f"{client}:demo"]
        assert {finding["remediation"] for finding in found} <= {"gardenia host setup"}
        return [finding["message"].removeprefix(f"Plugin 'demo' in client '{client}' ") for finding in found]

    host = new_host(client)
    missing = f"User-scoped plugin 'demo' is not installed for client '{client}'."
    assert problems(host) == [missing]
    on_default_branch(host)
    assert problems(host) == ["does not come from its release."]
    host.configure(None)
    assert problems(host) == []

    host = on_release(new_host(client), "v0.9.0")
    old = f"reports version 0.9.0, but its release is v0.10.0 of {SOURCE}."
    assert problems(host) == ([old] if readable else [])
    host.configure(None)
    assert problems(host) == [f"comes from a release instead of {SOURCE}."]


@pytest.mark.parametrize("client", CLIENTS)
def test_a_release_that_installs_another_version_is_reported(new_host: NewHost, client: str) -> None:
    host = new_host(client)
    commit(host.repository, "0.10.0", "not bumped", tag="v0.11.0")

    host.setup()

    assert (host.code, host.content) == (0, "not bumped")
    assert [finding["message"] for finding in host.check()["findings"]] == [
        f"Plugin 'demo' in client '{client}' reports version 0.10.0, but its release is v0.11.0 of {SOURCE}."
    ]


def test_a_release_below_the_cli_is_no_drift(new_host: NewHost) -> None:
    host = new_host()
    host.link_cli("0.10.5")
    host.setup()
    assert (host.content, host.check()["findings"]) == ("v0.10.0", [])

    host.link_cli("0.10.5", channel=None)
    host.setup()

    assert host.content == "main"
    assert [finding["message"] for finding in host.check()["findings"]] == [
        "Version drift in client 'claude' for 'demo': plugin is 0.10.0 while host CLI is 0.10.5."
    ]


def test_the_plan_says_what_claude_code_deletes(new_host: NewHost) -> None:
    host = on_default_branch(new_host())

    planned = host.run("host", "setup", "--clients", "claude", "--dry-run")

    assert "uninstalls the plugin and deletes its saved options and data" in planned
    assert (host.changes, host.content, host.checkout.exists()) == ([], "main", False)


@pytest.mark.parametrize("client", CLIENTS)
@pytest.mark.parametrize("channel", [None, "release"])
@pytest.mark.parametrize("due", [False, True], ids=["current", "due"])
@pytest.mark.parametrize("upgrade", [False, True], ids=["normal", "upgrade"])
def test_setup_keeps_a_disabled_plugin_disabled(new_host: NewHost, client: str, channel: str | None, due: bool, upgrade: bool) -> None:
    host = new_host(client, channel=channel)
    if channel == "release":
        on_release(host, "v0.9.0" if due else "v0.10.0")
    else:
        host.link_cli("0.10.0", channel=None)
        host.setup()
        if due:
            host.copy["version"] = "0.9.0"
    host.copy["enabled"] = False
    arguments = ["--upgrade"] if upgrade else []
    refresh = due or upgrade
    before = host.content

    planned = host.setup("--dry-run", *arguments)
    assert host.changes == []
    assert host.copy["enabled"] is False
    assert not any("enable" in (action["command"] or []) for action in planned)
    actions = host.setup(*arguments)
    assert host.code == 0, host.err
    assert host.copy["enabled"] is False
    commands = [host.plain(shlex.join(action["command"])) for action in actions if action["kind"] == "command"]
    if client == "codex" or not refresh:
        skips = [action for action in actions if action["component"] == f"{client}:demo"]
        assert len(skips) == 1 and skips[0]["kind"] == "skip"
        assert "disabled" in skips[0]["description"] and "left" in skips[0]["description"]
        assert commands == []
        assert host.content == before
        if client == "codex" and refresh:
            assert "codex plugin add demo@demo" in skips[0]["description"]
            assert "keeps the plugin disabled" in skips[0]["description"]
    else:
        expected = REFRESH[client] if channel == "release" else UNCHANGED[client][1]
        if client == "agy" and channel is None:
            expected = [*expected, "agy plugin disable demo"]
        assert commands == expected
    host.setup()  # Once settled, a normal second run leaves the copy and its state alone.
    assert (host.code, host.changes, host.copy["enabled"]) == (0, [], False)
    warning = next(item for item in host.check()["findings"] if "disabled" in item["message"])
    assert warning["remediation"] == {
        "claude": "claude plugin enable demo@demo --scope user",
        "agy": "agy plugin enable demo",
        "codex": "codex plugin add demo@demo",
    }[client]
    host.by_hand(warning["remediation"])
    assert host.copy["enabled"] is True


def test_a_failed_disable_after_antigravity_refresh_names_the_command(new_host: NewHost) -> None:
    host = new_host("agy", channel=None)
    host.setup()
    host.copy["enabled"] = False
    host.faults["agy plugin disable demo"] = 1
    failed = next(action for action in host.setup("--upgrade") if action["status"] == "failed")
    assert (host.code, failed["recovery"]) == (1, ["agy plugin disable demo"])
    host.by_hand(failed["recovery"][0])
    host.setup()
    assert (host.changes, host.copy["enabled"]) == ([], False)


@pytest.mark.parametrize("client", ["agy", "claude"])
@pytest.mark.parametrize("enabled", [False, True], ids=["disabled", "enabled"])
def test_failed_plugin_recovery_message_keeps_the_previous_state(new_host: NewHost, client: str, enabled: bool) -> None:
    host = on_default_branch(new_host(client))
    if client == "agy":
        host.configure(None)  # An ordinary refresh uninstalls and reinstalls the copy.
    host.copy["enabled"] = enabled
    fault = "agy plugin disable demo" if client == "agy" and not enabled else f"{client} plugin install"
    host.faults[fault] = 1

    output = host.run("host", "setup", "--clients", client, *(["--upgrade"] if client == "agy" else []))

    assert host.code == 1, output
    failure = output.split("    This step failed.", 1)[1]
    commands = []
    for line in failure.splitlines()[1:]:
        if not line.startswith("    $ "):
            break  # Later unexecuted plan steps are printed after the recovery block.
        commands.append(line.removeprefix("    $ "))
    if enabled:
        assert "Run 'gardenia host setup' again, or run what is left:" in failure
        assert "another setup run would leave the plugin enabled" not in failure.lower()
    else:
        assert "Run 'gardenia host setup' again" not in failure
        assert "another setup run would leave the plugin enabled" in failure.lower()
    expected = [f"claude plugin install {PLUGIN_ID} --scope user"] if client == "claude" else []
    if enabled and client == "agy":
        expected = [f"agy plugin install {URL}"]
    if not enabled:
        expected += [f"claude plugin disable {PLUGIN_ID} --scope user" if client == "claude" else "agy plugin disable demo"]
    assert [host.plain(command) for command in commands] == expected
    host.by_hand(" && ".join(commands))
    assert host.copy is not None and host.copy["enabled"] is enabled
    assert host.content == ("main" if client == "agy" else "v0.10.0")


@pytest.mark.parametrize("client", CLIENTS)
@pytest.mark.parametrize("channel", [None, "release"])
def test_cli_install_keeps_the_callers_directory_and_plugin_steps_use_root(
    new_host: NewHost, client: str, channel: str | None
) -> None:
    host = new_host(client, channel=channel)
    host.clis["howhard"] = "5.0.0"  # Install the CLI that is below its minimum as well as the missing plugin.
    run = host._run
    calls: list[tuple[list[str], str]] = []

    def record(argv: list[str], **options: Any) -> Any:
        calls.append((argv, str(options.get("cwd") or Path.cwd())))
        return run(argv, **options)

    host._run = record
    host.setup()

    assert host.code == 0, host.err
    cli_installs = [where for argv, where in calls if argv[1:3] == ["tool", "install"]]
    plugin_steps = [where for argv, where in calls if argv[1:2] == ["plugin"] and "list" not in argv]
    assert cli_installs == [str(host.cwd)]
    assert plugin_steps and set(plugin_steps) == {"/"}
    assert host.copy is not None and host.copy["enabled"] is True

@pytest.mark.parametrize("client,variables", [
    ("claude", ["CLAUDE_CONFIG_DIR"]),
    ("claude", ["CLAUDE_CODE_PLUGIN_CACHE_DIR"]),
    ("claude", ["CLAUDE_CONFIG_DIR", "CLAUDE_CODE_PLUGIN_CACHE_DIR"]),
    ("codex", ["CODEX_HOME"]),
])
def test_redirected_client_is_not_probed(new_host: NewHost, client: str, variables: list[str]) -> None:
    host = new_host(client)
    host.wrapper = {variable: str(host.root / variable) for variable in variables}
    host.setup()
    assert host.changes == install(client)
    assert host.content == "v0.10.0"


def test_refused_control_does_not_reject_release(new_host: NewHost) -> None:
    host = new_host()
    host.trial_faults["claude plugin marketplace add"] = 1
    host.setup()
    assert host.content == "v0.10.0"


def test_transitive_external_dependency_is_not_tried_in_empty_home(new_host: NewHost) -> None:
    host = on_default_branch(new_host())
    other = host.root / "other" / CLAUDE_FILE
    other.parent.mkdir(parents=True)
    other.write_text(json.dumps(marketplace("./", name="other", plugin="helper")), encoding="utf-8")
    host.by_hand(f"claude plugin marketplace add {shlex.quote(str(host.root / 'other'))}")
    catalog = entry(dependencies=["mid"])
    catalog["plugins"].append({"name": "mid", "source": "./plugins/demo", "dependencies": ["helper@other"]})
    publish(host, {CLAUDE_FILE: catalog})
    host.setup()
    assert host.content == "v0.11.0"


@pytest.mark.parametrize("file", [WITHOUT_OWNER, bare_name("/plugins")])
def test_fallback_keeps_main_release_checks(new_host: NewHost, file: Any) -> None:
    host = on_default_branch(new_host())
    host.wrapper = {"CLAUDE_CONFIG_DIR": str(host.root / "fixed")}
    publish(host, {CLAUDE_FILE: file})
    assert host.setup()[-1]["kind"] == "skip"
    assert host.saved == {PLUGIN_ID: "options"}


def test_control_name_does_not_collide_with_release(tmp_path: Path) -> None:
    repository = make_repository(tmp_path / "source", "v0.9.0", "v0.10.0", name="gardenia-trial")
    root = tmp_path / "host"
    root.mkdir()
    host = ReleaseHost(root, repository, "codex")
    host.plugin = "gardenia-trial"
    config = host.home / ".config/gardenia/config.toml"
    config.write_text(config.read_text().replace('name = "demo"', 'name = "gardenia-trial"'))
    host.setup()
    assert host.code == 0 and host.content == "v0.10.0"


def test_external_dependency_in_manifest_is_not_tried_in_empty_home(new_host: NewHost) -> None:
    host = on_default_branch(new_host())
    host.trial_faults["claude plugin install"] = 1
    manifest = {"name": "demo", "version": "0.11.0", "dependencies": ["helper@other"], "plugins": []}
    publish(host, {"plugins/demo/.claude-plugin/plugin.json": manifest})
    host.setup()
    assert host.content == "v0.11.0"


def test_cleanup_error_does_not_erase_a_client_refusal(new_host: NewHost) -> None:
    host = on_release(new_host())
    before = (host.content, dict(host.saved), (host.checkout / ".git/gardenia-release").read_text())
    publish(host, {CLAUDE_FILE: marketplace("./plugins/demo", owner={"name": "x", "email": 5})})
    original = tempfile.TemporaryDirectory._rmtree

    def cleanup(name: str, **kwargs: Any) -> None:
        original(name, **kwargs)
        if Path(name).name.startswith(".trial-"):
            raise OSError("Directory not empty")

    with mock.patch.object(tempfile.TemporaryDirectory, "_rmtree", side_effect=cleanup):
        action = host.setup()[-1]

    assert action["kind"] == "skip" and WRONG_OWNER in action["description"]
    assert host.changes == []
    assert (host.content, host.saved, (host.checkout / ".git/gardenia-release").read_text()) == before


def test_final_checkout_refusal_keeps_working_plugin(new_host: NewHost) -> None:
    host = on_default_branch(new_host())
    before = (host.content, host.registered, dict(host.saved))
    original = ReleaseHost._add_marketplace

    def add(client: ReleaseHost, source: str) -> None:
        if Path(source) == host.checkout:
            raise Refused("the final directory is blocked")
        original(client, source)

    with mock.patch.object(ReleaseHost, "_add_marketplace", add):
        action = host.setup()[-1]

    assert action["kind"] == "skip" and "the final directory is blocked" in action["description"]
    assert host.changes == []
    assert (host.content, host.registered, host.saved) == before


def test_same_marketplace_dependency_needs_user_client(new_host: NewHost) -> None:
    host = on_default_branch(new_host())
    host.trial_faults["claude plugin install"] = 1
    catalog = entry(dependencies=["helper"])
    catalog["plugins"].append({"name": "helper", "source": "./plugins/demo"})
    publish(host, {CLAUDE_FILE: catalog})
    host.setup()
    assert host.code == 0 and host.content == "v0.11.0"


def test_a_missing_dependency_can_fail_after_the_switch(new_host: NewHost) -> None:
    host = on_default_branch(new_host())
    publish(host, {CLAUDE_FILE: entry(dependencies=["gone"])})
    action = host.setup()[-1]
    assert host.code == 1 and action["status"] == "failed"
    assert "plugin 'gone' was not found" in action["stderr"]
    assert host.saved == {}


@pytest.mark.parametrize("dependencies", [5, [{"name": "x", "marketplace": 5}]])
@pytest.mark.parametrize("state", [on_default_branch, on_release])
def test_malformed_dependencies_are_refused_before_replacement(new_host: NewHost, dependencies: Any, state: Callable) -> None:
    host = state(new_host())
    before = (host.content, host.registered, dict(host.saved))
    publish(host, {CLAUDE_FILE: entry(dependencies=dependencies)})
    action = host.setup()[-1]
    assert action["kind"] == "skip" and WRONG_DEPENDENCIES in action["description"]
    assert host.changes == [] and (host.content, host.registered, host.saved) == before


def test_final_refusal_names_release_chosen_after_cli_upgrade(new_host: NewHost) -> None:
    host = on_default_branch(new_host())
    host.link_cli("0.9.0", available="0.9.5")
    original = ReleaseHost._add_marketplace
    def add(client: ReleaseHost, source: str) -> None:
        if Path(source) == host.checkout:
            raise Refused("the final directory is blocked")
        original(client, source)
    with mock.patch.object(ReleaseHost, "_add_marketplace", add):
        action = host.setup("--upgrade")[-1]
    assert action["kind"] == "skip" and "release v0.9.0" in action["description"]
    assert (host.checkout / ".git/gardenia-release").read_text().startswith("v0.9.0 ")


def test_final_checkout_is_tried_once_per_client(new_host: NewHost) -> None:
    host = new_host("claude")
    host.add_command("codex")
    result = json.loads(host.run("host", "setup", "--clients", "claude,codex", "--json"))
    assert host.code == 0 and all(a["status"] != "failed" for a in result["actions"])
    trials = [trial.client for trial in host.trials.values() if trial.marketplaces.get("demo", {}).get("source") == str(host.checkout)]
    assert sorted(trials) == ["claude", "codex"]


@pytest.mark.parametrize("dependency", ["helper", "helper@demo", {"name": "helper"}, {"name": "helper", "marketplace": "demo"}])
def test_valid_dependency_forms_use_the_user_client(new_host: NewHost, dependency: Any) -> None:
    host = on_default_branch(new_host())
    host.trial_faults["claude plugin install"] = 1
    catalog = entry(dependencies=[dependency])
    catalog["plugins"].append({"name": "helper", "source": "./plugins/demo"})
    publish(host, {CLAUDE_FILE: catalog})
    host.setup()
    assert host.code == 0 and host.content == "v0.11.0"


def test_malformed_unrelated_entry_does_not_block_valid_dependency(new_host: NewHost) -> None:
    host = on_default_branch(new_host())
    host.trial_faults["claude plugin install"] = 1
    catalog = entry(dependencies=["helper"])
    catalog["plugins"].extend([{"name": "helper", "source": "./plugins/demo"}, {"name": "unused", "source": "./plugins/demo", "dependencies": 5}])
    publish(host, {CLAUDE_FILE: catalog})
    host.setup()
    assert host.code == 0 and host.content == "v0.11.0"


def test_final_refusal_stops_both_clients_before_install(new_host: NewHost) -> None:
    host = new_host("claude")
    host.add_command("codex")
    original = ReleaseHost._add_marketplace
    def add(client: ReleaseHost, source: str) -> None:
        if client.client == "claude" and Path(source) == host.checkout:
            raise Refused("the final directory is blocked")
        original(client, source)
    with mock.patch.object(ReleaseHost, "_add_marketplace", add):
        result = json.loads(host.run("host", "setup", "--clients", "claude,codex", "--json"))
    actions = [a for a in result["actions"] if a["component"] in ("claude:demo", "codex:demo")]
    assert len(actions) == 2 and all(a["kind"] == "skip" for a in actions)
    assert host.changes == []
