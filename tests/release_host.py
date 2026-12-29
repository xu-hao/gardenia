"""A fake workstation for the release channel tests: one agent client, its linked CLIs, and real Git repositories.

The client answers inside the test process. It behaves as Claude Code 2.1.353, codex-cli 0.177.4, or agy 1.6.1 did in an
isolated home, as far as gardenia depends on it. Git is the real one, and every address leads to a local repository.
"""

from __future__ import annotations

import contextlib
import copy
import functools
import io
import json
import os
from pathlib import Path
import shlex
import shutil
import subprocess
import sys
import tomllib
from types import SimpleNamespace
from typing import Any
from unittest import mock

from conftest import make_isolated_env

from gardenia import cli, releases
from gardenia.models import rmtree_force

CLIENTS = ("codex", "claude", "agy")
SOURCE = "example-owner/demo"
PLUGIN_ID = "demo@demo"
CLAUDE_FILE, CODEX_FILE = ".claude-plugin/marketplace.json", ".agents/plugins/marketplace.json"
READS = ("--version", "list", "agc --json", "agcoord-broker")
# The variables that name a client's directories: the one for everything, and one for the plugins alone.
STATE = {"claude": ("CLAUDE_CONFIG_DIR", "CLAUDE_CODE_PLUGIN_CACHE_DIR"), "codex": ("CODEX_HOME",)}

# Building the parser takes longer than most runs here.
_parser = functools.cache(cli.build_parser)
_REAL_GIT = shutil.which("git") or "git"


class Refused(Exception):
    """The command fails with this message."""


def git(repository: Path, *arguments: str) -> None:
    identity = {f"GIT_{who}_{what}": "test@example.com" for who in ("AUTHOR", "COMMITTER") for what in ("NAME", "EMAIL")}
    env = {**os.environ, **identity, "GIT_CONFIG_GLOBAL": os.devnull, "GIT_CONFIG_NOSYSTEM": "1"}
    subprocess.run(
        [_REAL_GIT, "-c", "core.symlinks=true", "-c", "core.longpaths=true", *arguments],
        cwd=repository,
        env=env,
        check=True,
        capture_output=True,
    )


def marketplace(source: Any, *, name: str = "demo", plugin: str = "demo", **further: Any) -> dict[str, Any]:
    """A marketplace file with one entry."""

    return {"name": name, "owner": {"name": "x"}, "plugins": [{"name": plugin, "source": source}], **further}


def commit(
    repository: Path,
    version: str,
    content: str,
    *,
    tag: str | None = None,
    folder: str = ".",
    name: str = "demo",
    files: dict[str, Any] | None = None,
) -> None:
    """Commit a version of the plugin, which sits in a folder of its repository. Its content names the commit.

    The files replace or add others by name, and None leaves one out.
    """

    place = "./" if folder == "." else f"./{folder}"
    manifests = {
        f"{folder}/.claude-plugin/plugin.json": {"name": name, "version": version},
        CLAUDE_FILE: marketplace(place, name=name, plugin=name),
        CODEX_FILE: marketplace({"source": "local", "path": place}, name=name, plugin=name),
        f"{folder}/CONTENT": content,
        **(files or {}),
    }
    for path, payload in manifests.items():
        (repository / path).parent.mkdir(parents=True, exist_ok=True)
        if payload is None:
            (repository / path).unlink()
        else:
            (repository / path).write_text(json.dumps(payload), encoding="utf-8")
    git(repository, "add", "-A")
    git(repository, "commit", "-qm", content)
    if tag is not None:
        git(repository, "tag", "-a", tag, "-m", tag)


def make_repository(path: Path, *tags: str, prefix: str = "", folder: str = ".", name: str = "demo") -> Path:
    """Make a repository with a release for each tag. Its default branch has later content under the last version."""

    path.mkdir(parents=True)
    git(path, "init", "-q", "-b", "main", "--template=")
    for tag in tags:
        commit(path, tag.removeprefix("v"), prefix + tag, tag=tag, folder=folder, name=name)
    commit(path, tags[-1].removeprefix("v") if tags else "0.1.0", f"{prefix}main", folder=folder, name=name)
    return path


class ReleaseHost:
    """A host with one client and one plugin to follow. gardenia runs on it through its real command line."""

    def __init__(self, root: Path, repository: Path, client: str = "claude", *, channel: str | None = "release") -> None:
        self.root, self.client = root, client
        self._real_git = shutil.which("git") or "git"
        self.env, self.home, self.bin = make_isolated_env(root)
        self.env["XDG_DATA_HOME"] = str(root / "data")
        # The plugin that the test looks at.
        self.plugin = "demo"
        self.cwd = root / "project"
        self.cwd.mkdir()
        self.repository = root / "git/github.com/example-owner/demo.git"
        shutil.copytree(repository, self.repository, symlinks=True)
        github_uri = (root / "git/github.com").as_uri() + "/"
        example_uri = (root / "git/git.example.com").as_uri() + "/"
        port_uri = (root / "git/port-8443").as_uri() + "/"
        (self.home / ".gitconfig").write_text(
            "[core]\n  symlinks = true\n  longpaths = true\n"
            + f'[url "{github_uri}"]\n  insteadOf = https://github.com/\n'
            + f'[url "{example_uri}"]\n  insteadOf = https://git.example.com/\n'
            + "  insteadOf = git@git.example.com:\n  insteadOf = ssh://git@git.example.com/\n"
            + f'[url "{port_uri}"]\n  insteadOf = https://git.example.com:8443/\n',
            encoding="utf-8",
        )
        self.clis = {"howhard": "7.3.3", "agr": "0.18.1"}
        # What uv installs: the binary and the version of each package.
        self.index = {"howhard": ("howhard", "7.3.3"), "agroute": ("agr", "0.18.1")}
        for name in (client, "uv", *self.clis):
            self.add_command(name)
        self.platform = "darwin"
        self.broker_version = ""
        # The client's marketplaces by name, its installed plugins, and the data it saved for them.
        self.marketplaces: dict[str, dict[str, Any]] = {}
        self.copies: list[dict[str, Any]] = []
        self.saved: dict[str, str] = {}
        # The number of failures that each start of a command line still has, and the same for the clients in trials.
        self.faults: dict[str, int] = {}
        self.trial_faults: dict[str, int] = {}
        # The clients that the last run started away from the user's directories, by their own one.
        self.trials: dict[Path, ReleaseHost] = {}
        # The variables that a wrapper sets, whatever the client gets from gardenia.
        self.wrapper: dict[str, str] = {}
        # What the last run of gardenia started, and where the commands of the client and of uv ran.
        self.log: list[str] = []
        self.git_log: list[str] = []
        self.directories: set[str] = set()
        self.plugin_directories: list[tuple[str, str]] = []
        # The client's own directory, where a test sets one.
        self.client_homes: set[str] = set()
        # The built-in plugins stay on another client, so that a run plans only the plugin under test.
        elsewhere = next(name for name in CLIENTS if name != client)
        self.config = "".join(
            f'[[plugins]]\nname = "{name}"\nclients = ["{elsewhere}"]\n'
            for name in ("agrein", "agcoord", "howhard", "agroute", "portula")
        )
        self.configure(channel)

    def add_command(self, name: str) -> None:
        (self.bin / name).touch(mode=0o755)

    def configure(self, channel: str | None, entry: str = f'source = "{SOURCE}"', tables: str = "") -> None:
        """Write the host configuration, with an entry for the plugin under test and further tables."""

        setting = f'plugin_channel = "{channel}"\n' if channel is not None else ""
        path = self.home / ".config/gardenia/config.toml"
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(f'{setting}{self.config}[[plugins]]\nname = "demo"\n{entry}\n{tables}', encoding="utf-8")

    def link_cli(self, version: str, *, available: str | None = None, channel: str | None = "release") -> None:
        """Link the plugin to a CLI of some version, of which uv can install another one."""

        self.clis["demo"] = version
        self.index["demo-cli"] = ("demo", available or version)
        self.add_command("demo")
        tool = '[[tools]]\nname = "demo"\ninstall_target = "demo-cli"\nbinary = "demo"\nmin_version = "0.1.0"\n'
        self.configure(channel, f'source = "{SOURCE}"\ncli = "demo"', tool)

    # What a test looks at.

    @property
    def checkout(self) -> Path:
        """gardenia's checkout of the plugin's release."""

        return Path(self.env["XDG_DATA_HOME"]) / "gardenia/releases" / self.plugin

    @property
    def copy(self) -> dict[str, Any] | None:
        """The copy of the plugin that setup manages."""

        wanted = self.plugin if self.client == "agy" else f"{self.plugin}@{self.plugin}"
        return next((copy for copy in self.copies if copy["id"] == wanted and copy["scope"] == "user"), None)

    @property
    def content(self) -> str | None:
        """The content of the plugin that the client loads: the name of a release, or main for the default branch."""

        if self.copy is None:
            return None
        return json.loads((self._loaded_from(self.copy) / "CONTENT").read_text(encoding="utf-8"))

    @property
    def registered(self) -> str | None:
        return self.marketplaces[self.plugin]["source"] if self.plugin in self.marketplaces else None

    @property
    def changes(self) -> list[str]:
        """The commands of the last run that change something. The checkouts are named by what they are."""

        lines = [line for line in self.log if not any(word in line for word in READS)]
        return [self.plain(line) for line in lines]

    def plain(self, line: str) -> str:
        words = ["<checkout>" if word == str(self.checkout) else word for word in shlex.split(line)]
        return " ".join("<clone>" if word.endswith(("/repo", "\\repo")) else word for word in words)

    # Running gardenia.

    def run(self, *arguments: str) -> str:
        """Run gardenia, keep its exit code, the commands it started, and its errors, and return what it printed."""

        out, err = io.StringIO(), io.StringIO()
        self.log, self.git_log, self.directories = [], [], set()
        self.plugin_directories, self.trials = [], {}
        stand_in = SimpleNamespace(run=self._run, TimeoutExpired=subprocess.TimeoutExpired)
        with (
            mock.patch("gardenia.models.subprocess", stand_in),
            mock.patch.object(cli, "build_parser", _parser),
            mock.patch.object(releases, "RETRY_PAUSES_SECONDS", (0.0, 0.0)),
            mock.patch.object(sys, "platform", self.platform),
            mock.patch.dict(os.environ, self.env, clear=True),
            contextlib.chdir(self.cwd),
            contextlib.redirect_stdout(out),
            contextlib.redirect_stderr(err),
        ):
            self.code = cli.main(list(arguments))
        self.err = err.getvalue()
        return out.getvalue()

    def setup(self, *arguments: str) -> list[dict[str, Any]]:
        """Run host setup, and return the actions for the plugin and for its release."""

        result = json.loads(self.run("host", "setup", "--clients", self.client, "--json", *arguments))
        wanted = (f"{self.client}:{self.plugin}", f"release:{self.plugin}")
        return [action for action in result["actions"] if action["component"] in wanted]

    def check(self) -> dict[str, Any]:
        """Run host check, and return its host part with the findings about the plugin."""

        result = json.loads(self.run("host", "check", "--clients", self.client, "--json"))
        wanted = (self.client, f"{self.client}:{self.plugin}", f"plugin:{self.plugin}")
        return {**result["host"], "findings": [item for item in result["findings"] if item["component"] in wanted]}

    def by_hand(self, command: str) -> None:
        """Run commands as a user does, and expect that they work."""

        for line in command.split(" && "):
            result = self._run(shlex.split(line), cwd=str(self.cwd), env=self.env, capture_output=True, text=True)
            assert result.returncode == 0, (line, result.stderr)

    def _run(self, argv: list[str], *, cwd: str | None, env: dict[str, str], **options: Any) -> subprocess.CompletedProcess[str]:
        name, arguments = os.path.basename(argv[0]), argv[1:]
        line = shlex.join([name, *arguments])
        unquoted_line = " ".join([name, *arguments])
        client = self._client_in(name, env, Path(cwd or os.getcwd()))
        fault = next(
            (
                start
                for start, times in client.faults.items()
                if (line.startswith(start) or unquoted_line.startswith(start)) and times > 0
            ),
            None,
        )
        if fault is not None:
            client.faults[fault] -= 1
        if name == "git":
            self.git_log.append(line)
            if fault is None:
                return subprocess.run([self._real_git, *arguments], cwd=cwd, env=env, **options)
        else:
            client.log.append(line)
            if arguments[:1] == ["plugin"]:
                self.plugin_directories.append((line, str(cwd or os.getcwd())))
            self.directories.add(str(cwd or os.getcwd()))
            homes = [env[variable] for variable in ("CLAUDE_CONFIG_DIR", "CODEX_HOME") if variable in env]
            client.client_homes.update(os.path.join(cwd or os.getcwd(), home) for home in homes)
        if fault is not None:
            return subprocess.CompletedProcess(argv, 1, "", "the test made this command fail\n")
        if not (self.bin / name).is_file() and shutil.which(name, path=self.env["PATH"]) is None:
            raise FileNotFoundError(name)
        try:
            answer = getattr(client, f"_{name}", self._linked_cli)
            output = answer([name, *arguments], Path(cwd or os.getcwd())) or ""
            places = self._places(name, env, Path(cwd or os.getcwd())) if name in STATE else []
            if name == "claude" and arguments == ["plugin", "list", "--json"]:
                settings, installed = places[0] / "settings.json", places[1] / "installed_plugins.json"
                enabled = json.loads(settings.read_text()).get("enabledPlugins", {}) if settings.exists() else {}
                markers = json.loads(installed.read_text()).get("plugins", {}) if installed.exists() else {}
                rows = json.loads(output)
                rows.extend({"id": key, "enabled": enabled.get(key, False)} for key in markers)
                output = json.dumps(rows)
            if name == "codex" and arguments == ["plugin", "marketplace", "list", "--json"]:
                config = places[0] / "config.toml"
                if config.exists():
                    rows = json.loads(output)
                    if isinstance(rows, dict) and isinstance(rows.get("marketplaces"), list):
                        rows["marketplaces"].extend({"name": key} for key in tomllib.loads(config.read_text()).get("marketplaces", {}))
                        output = json.dumps(rows)
            return subprocess.CompletedProcess(argv, 0, output, "")
        except Refused as refusal:
            return subprocess.CompletedProcess(argv, 1, "", f"{refusal}\n")

    def _places(self, name: str, env: dict[str, str], cwd: Path) -> list[Path]:
        """The directories where a client keeps its settings and its plugins."""

        env = {**env, **self.wrapper}
        main, *others = STATE[name]
        place = cwd / (env.get(main) or self.home / f".{name}")
        return [place, *(cwd / (env.get(variable) or place / "plugins") for variable in others)]

    def _client_in(self, name: str, env: dict[str, str], cwd: Path) -> ReleaseHost:
        """The host as a client sees it. Away from all of the user's directories, the client starts with nothing."""

        if name not in STATE:
            return self
        own, places = self._places(name, self.env, self.cwd), self._places(name, env, cwd)
        new = [place for place in places if place not in own]
        if len(new) == len(places) and places[0] not in self.trials:
            trial = copy.copy(self)
            trial.client, trial.home, trial.faults = name, places[0], self.trial_faults
            trial.marketplaces, trial.copies, trial.saved, trial.log, trial.client_homes = {}, [], {}, [], set()
            self.trials[places[0]] = trial
        for place in new:
            place.mkdir(exist_ok=True)
            (place / "state").touch()
        return self.trials[places[0]] if len(new) == len(places) else self

    # What Claude Code and Codex share: a marketplace is a directory that names its plugins.

    def _catalog(self, directory: Path) -> dict[str, Any]:
        """The marketplace file that the client reads in a directory. It fails on a directory without one."""

        names = (CLAUDE_FILE,) if self.client == "claude" else (CODEX_FILE, CLAUDE_FILE)
        found_rel = next((name for name in names if (directory / name).is_file()), None)
        if found_rel is None:
            raise Refused(f"no marketplace file in {directory}")
        found = directory / found_rel
        catalog = json.loads(found.read_text(encoding="utf-8"))
        if self.client == "claude":
            owner = catalog.get("owner")
            named = isinstance(owner, dict) and isinstance(owner.get("name"), str) and owner["name"] != ""
            if not named or not isinstance(owner.get("email", ""), str):
                raise Refused(f"Invalid schema: {directory}/{found_rel} owner: Invalid input")
        return catalog

    def _clone(self, source: str, ref: str | None = None) -> Path:
        target = self.root / "clones" / str(len(list((self.root / "clones").glob("*"))))
        url = f"https://github.com/{source}" if source.count("/") == 1 and ":" not in source else source
        command = [self._real_git, "clone", "-q", *(["--branch", ref] if ref else []), url, str(target)]
        done = subprocess.run(command, env=self.env, capture_output=True, text=True, check=False)
        if done.returncode:
            raise Refused(done.stderr)
        return target

    def _add_marketplace(self, source: str) -> None:
        address, _, ref = source.partition("@") if source.count("/") == 1 and not source.startswith("git@") else (source, "", "")
        directory = Path(source) if os.path.isabs(source) else self._clone(address, ref or None)
        name = self._catalog(directory)["name"]
        known = self.marketplaces.get(name)
        if known is not None and known["source"] != source:
            raise Refused(f"marketplace '{name}' is already added from a different source")
        self.marketplaces[name] = {"source": source, "directory": directory}

    def _marketplace(self, name: str) -> dict[str, Any]:
        if name not in self.marketplaces:
            raise Refused(f"marketplace '{name}' is not configured")
        return self.marketplaces[name]

    def _entry(self, identifier: str) -> dict[str, Any]:
        name, _, marketplace_name = identifier.partition("@")
        catalog = self._catalog(self._marketplace(marketplace_name)["directory"])
        entry = next((item for item in catalog["plugins"] if item["name"] == name), None)
        if entry is None:
            raise Refused(f"plugin '{name}' was not found in marketplace '{marketplace_name}'")
        return entry

    def _offered(self, identifier: str) -> Path:
        """The directory that a marketplace entry leads to. The client follows it out of the marketplace too."""

        source = self._entry(identifier)["source"]
        if isinstance(source, dict) and source["source"] != "local":
            return self._clone(source["url"])
        path = source if isinstance(source, str) else source["path"]
        if {".", ".."} & {*path.split("/")[1:]}:
            raise Refused(f"the path of plugin '{identifier}' does not stay inside its marketplace")
        directory = self._marketplace(identifier.partition("@")[2])["directory"]
        if path.startswith("."):
            return directory / path
        root = self._catalog(directory)["metadata"]["pluginRoot"]
        if not root or root.startswith("/"):
            raise Refused("a bare name needs a relative metadata.pluginRoot")
        return directory / root / path

    def _loaded_from(self, copy: dict[str, Any]) -> Path:
        """The directory that the client loads a plugin from. Claude Code reads a local marketplace in place."""

        known = self.marketplaces.get(copy["id"].partition("@")[2])
        if self.client == "claude" and known is not None and os.path.isabs(known["source"]):
            return self._offered(copy["id"])
        return copy["path"]

    def _install(self, identifier: str, files: Path, enabled: bool, *, update: bool = False) -> None:
        manifest = json.loads((files / ".claude-plugin/plugin.json").read_text(encoding="utf-8"))
        name, _, marketplace_name = identifier.partition("@")
        if not isinstance(manifest, dict) and not update:
            raise Refused(f"plugin '{name}' has an invalid manifest file")
        version = manifest["version"] if isinstance(manifest, dict) else "unknown"
        path = self.home / ".codex/plugins/cache" / marketplace_name / name / version
        if not (update and path.exists()):
            rmtree_force(path)
            shutil.copytree(files, path, symlinks=True)
        self.copies = [copy for copy in self.copies if (copy["id"], copy["scope"]) != (identifier, "user")]
        self.copies.append({"id": identifier, "scope": "user", "version": version, "enabled": enabled, "path": path})

    def _named(self, identifier: str) -> dict[str, Any]:
        copy = next((item for item in self.copies if item["id"] == identifier and item["scope"] == "user"), None)
        if copy is None:
            raise Refused(f"plugin '{identifier}' is not installed")
        return copy

    def _find_dependencies(self, dependencies: Any) -> None:
        """Claude Code installs a plugin only when it finds those that its entry depends on, also in other marketplaces."""

        for item in dependencies if isinstance(dependencies, list) else [None]:
            name, place = (item.get("name"), item.get("marketplace", self.plugin)) if isinstance(item, dict) else (item, self.plugin)
            if not isinstance(name, str) or not isinstance(place, str):
                raise Refused("dependencies: Invalid input")
            entry = self._entry(name if "@" in name else f"{name}@{place}")
            self._find_dependencies(entry.get("dependencies", []))

    def _claude(self, command: list[str], cwd: Path) -> str | None:
        # The settings of the project that a command runs in can disable a plugin, and lose a marketplace that is removed.
        settings_path = cwd / ".claude/settings.json"
        settings = json.loads(settings_path.read_text(encoding="utf-8")) if settings_path.exists() else {}
        match command[1:]:
            case ["--version"]:
                return "2.1.353 (Claude Code)"
            case ["plugin", "list", "--json"]:
                overrides = settings.get("enabledPlugins", {})
                listed = []
                for copy in self.copies:
                    entry = {**copy, "enabled": overrides.get(copy["id"], copy["enabled"]), "installPath": str(copy["path"])}
                    with contextlib.suppress(Refused):
                        if self._loaded_from(copy) != copy["path"]:
                            entry["readFromFolder"] = str(self._loaded_from(copy))
                    listed.append({key: value for key, value in entry.items() if key != "path"})
                return json.dumps(listed)
            case ["plugin", "marketplace", "list", "--json"]:
                return json.dumps([
                    {"name": name, "source": "directory", "path": known["source"]}
                    if os.path.isabs(known["source"])
                    else {"name": name, "source": "github", "repo": known["source"]}
                    for name, known in self.marketplaces.items()
                ])
            case ["plugin", "marketplace", "add", source]:
                self._add_marketplace(source)
            case ["plugin", "marketplace", "update", name]:
                known = self._marketplace(name)
                if not os.path.isabs(known["source"]):
                    known["directory"] = self._clone(known["source"])
                self._catalog(known["directory"])
            case ["plugin", "marketplace", "remove", name]:
                self._marketplace(name)
                del self.marketplaces[name]
                gone = {copy["id"] for copy in self.copies if copy["id"].endswith(f"@{name}")}
                self.copies = [copy for copy in self.copies if copy["id"] not in gone]
                self.saved = {identifier: data for identifier, data in self.saved.items() if identifier not in gone}
                if settings.pop("extraKnownMarketplaces", None) is not None:
                    settings_path.write_text(json.dumps(settings), encoding="utf-8")
            case ["plugin", "install", identifier, "--scope", "user"]:
                files = self._offered(identifier)
                self._find_dependencies(self._entry(identifier).get("dependencies", []))
                if all((copy["id"], copy["scope"]) != (identifier, "user") for copy in self.copies):
                    self._install(identifier, files, True)
            case ["plugin", "update", identifier, "--scope", "user"]:
                copy, files = self._named(identifier), self._offered(identifier)
                self._install(identifier, files, copy["enabled"], update=True)
            case ["plugin", ("enable" | "disable") as verb, identifier, "--scope", "user"]:
                copy = self._named(identifier)
                if copy["enabled"] == (verb == "enable"):
                    raise Refused(f"plugin '{identifier}' is already {verb}d")
                copy["enabled"] = verb == "enable"
            case ["plugin", "uninstall", identifier, "--scope", scope]:
                self.copies = [copy for copy in self.copies if (copy["id"], copy["scope"]) != (identifier, scope)]
            case _:
                raise Refused(f"unexpected arguments: {command}")
        return None

    def _codex(self, command: list[str], cwd: Path) -> str | None:
        arguments = [word for word in command[1:] if word not in ("--disable", "remote_plugin")]
        if arguments == ["--version"]:
            return "codex-cli 0.177.4"
        if arguments[:3] != ["plugin", "marketplace", "remove"]:
            for known in self.marketplaces.values():
                self._catalog(known["directory"])  # One broken marketplace breaks every other command.
        sources = {
            name: {"sourceType": "local" if os.path.isabs(known["source"]) else "git", "source": known["source"]}
            for name, known in self.marketplaces.items()
        }
        match arguments:
            case ["plugin", "list", "--json"]:
                listed = [
                    {"pluginId": copy["id"], "marketplaceName": copy["id"].partition("@")[2], "version": copy["version"],
                     "enabled": copy["enabled"], "marketplaceSource": sources[copy["id"].partition("@")[2]]}
                    for copy in self.copies
                    if copy["id"].partition("@")[2] in sources
                ]
                return json.dumps({"installed": listed, "available": []})
            case ["plugin", "marketplace", "list", "--json"]:
                listed = [{"name": name, "root": "/", "marketplaceSource": source} for name, source in sources.items()]
                return json.dumps({"marketplaces": listed})
            case ["plugin", "marketplace", "add", source]:
                self._add_marketplace(source)
            case ["plugin", "marketplace", "upgrade", name]:
                known = self._marketplace(name)
                if os.path.isabs(known["source"]):
                    raise Refused(f"marketplace '{name}' is not configured as a Git marketplace")
                known["directory"] = self._clone(known["source"])
            case ["plugin", "marketplace", "remove", name]:
                self._marketplace(name)
                del self.marketplaces[name]
            case ["plugin", "add", identifier]:
                if self._entry(identifier).get("policy", {}).get("installation") == "NOT_AVAILABLE":
                    raise Refused(f"plugin '{identifier}' is not available for install")
                self._install(identifier, self._offered(identifier), True)
            case ["plugin", "remove", identifier]:
                self.copies = [copy for copy in self.copies if copy["id"] != identifier]
            case _:
                raise Refused(f"unexpected arguments: {command}")
        return None

    def _agy(self, command: list[str], cwd: Path) -> str | None:
        match command[1:]:
            case ["--version"]:
                return "1.6.1"
            case ["plugin", "list", "--json"]:
                return json.dumps([
                    {"name": copy["id"], "enabled": copy["enabled"], "version": copy["version"], "source": "antigravity",
                     "path": str(copy["path"])}
                    for copy in self.copies
                ])
            case ["plugin", "install", source]:
                directory = Path(source) if os.path.isabs(source) else self._clone(source)
                # A plugin at the root is copied with the .git directory, and one in a folder of plugins without it.
                files = directory if (directory / "CONTENT").exists() else directory / "plugins/demo"
                if not (files / "CONTENT").exists():
                    raise Refused(f"no plugin in {source}")
                # An install over a copy keeps it disabled.
                name = json.loads((files / ".claude-plugin/plugin.json").read_text(encoding="utf-8"))["name"]
                self._install(name, files, self.copy is None or self.copy["enabled"])
            case ["plugin", "uninstall", name]:
                self.copies.remove(self._named(name))
            case ["plugin", ("enable" | "disable") as verb, name]:
                self._named(name)["enabled"] = verb == "enable"
            case _:
                raise Refused(f"unexpected arguments: {command}")
        return None

    def _uv(self, command: list[str], cwd: Path) -> str:
        if command[1:] == ["tool", "list"]:
            return "".join(f"{name} v1\n- {binary}\n" for name, (binary, _) in self.index.items())
        # uv tool install [--upgrade] <package>, which can have a version range.
        binary, version = self.index[next(name for name in self.index if command[-1].startswith(name))]
        self.clis[binary] = version
        self.add_command(binary)
        return ""

    def _linked_cli(self, command: list[str], cwd: Path) -> str:
        if command[1:] == ["--version"]:
            return f"{command[0]} {self.clis[command[0]]}"
        bindings = {"cpu": {"backend": "cgroup-v2"}}
        if command[0] == "agcoord-broker":
            return json.dumps({"name": "agcoord-broker", "version": self.broker_version, "protocol": 5})
        if command[1:] == ["--json", "host", "config"]:
            native = {"managed_service": True, "path": str(self.bin / "agcoord-broker")}
            return json.dumps({"bindings": bindings, "native_broker": native})
        return json.dumps({"protocol": 5, "broker_pid": 1, "capacities": {}, "resource_bindings": bindings})
