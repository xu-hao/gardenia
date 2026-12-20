"""A fake workstation for the release channel tests: its clients, its Git hosting, and its linked CLIs.

It runs the real gardenia command line. By default the commands that gardenia starts are answered inside the test process
(see release_fakes.py), so that a test can go through many states; processes=True runs them as programs of their own.
"""

from __future__ import annotations

import contextlib
import copy
import functools
import io
import json
import os
from pathlib import Path
import shutil
import subprocess
import sys
import threading
from types import SimpleNamespace
from typing import Any, Iterator
from unittest import mock

import release_fakes
from conftest import make_isolated_env

from gardenia import cli, host as gardenia_host, releases
from gardenia.models import write_text_atomically

CLIENTS = ("codex", "claude", "agy")
# The plugin most tests follow. It is not a built-in one, so a test sets its source and its linked CLI freely.
PLUGIN = "demo"
REPOSITORY = "example-owner/demo"
URL = f"https://github.com/{REPOSITORY}.git"
PLUGIN_ID = f"{PLUGIN}@{PLUGIN}"
GIT = shutil.which("git") or "git"
WRITE_ERROR = "the test made this write fail"
READ_ONLY = (" --version", " plugin list", " plugin marketplace list", "git ls-remote", "uv tool list", "agc --json", "agcoord-broker")
Snapshot = tuple[Any, dict[str, str]]


# Building the parser takes longer than most runs, and a test can make a hundred of them.
_parser = functools.cache(cli.build_parser)


def settled(snapshot: Snapshot) -> Snapshot:
    """A snapshot without the records that are empty, which say the same as no record."""

    return snapshot[0], {name: text for name, text in snapshot[1].items() if text != "{}\n"}


class ReleaseHost:
    """A host with one client and one plugin to follow, unless a test asks for more."""

    def __init__(
        self,
        root: Path,
        client: str = "claude",
        *,
        channel: str | None = "release",
        tags: tuple[str, ...] = ("v0.9.0", "v0.10.0"),
        entry: str = f'source = "{REPOSITORY}"',
        processes: bool = False,
        platform: str = "darwin",
    ) -> None:
        self.root, self.client, self.processes, self.platform = root, client, processes, platform
        self.env, self.home, self.bin = make_isolated_env(root)
        self.env.update(TMPDIR=str(root / "tmp"), FAKE_HOST_STATE=str(root / "state.json"), XDG_DATA_HOME=str(root / "data"))
        (root / "tmp").mkdir(exist_ok=True)
        self.cwd = root / "work"
        self.cwd.mkdir(exist_ok=True)
        (self.bin / "git").unlink()
        self.state: dict[str, Any] = {
            "origins": {},
            "clis": {"howhard": "6.0.0", "agr": "0.7.0"},
            "binaries": {"howhard": "howhard", "agroute": "agr", "agcoord": "agc", "portula": "portula", "agrein": "agrein"},
            "index": {"howhard": ["6.0.0"], "agroute": ["0.7.0"]},
            "broker": {"version": "0.14.1", "bindings": {"cpu": {"backend": "cgroup-v2"}}},
            "claude": {"marketplaces": {}, "plugins": [], "saved": {}},
            "codex": {"marketplaces": {}, "plugins": {}},
            "agy": {"plugins": {}},
            "faults": [],
            "log": [],
        }
        self.add_origin(REPOSITORY, PLUGIN, tags)
        for name in ("git", "uv", client):
            self.add_command(name)
        for name in self.state["clis"]:
            self.add_command(name)
        # The built-in plugins stay on another client, so that only the plugin under test is planned.
        elsewhere = next(name for name in CLIENTS if name != client)
        self.builtins = {name: f'clients = ["{elsewhere}"]' for name in ("agrein", "agcoord", "howhard", "agroute", "portula")}
        self.tools = ""
        self.entry = entry
        # The number of the file write of the next run that fails, when one does.
        self.failing_write = 0
        self.set_channel(channel)

    # What the host looks like.

    def add_origin(self, repository: str, plugin: str, tags: tuple[str, ...], head: str = "0.11.0") -> dict[str, Any]:
        origin = {"plugin": plugin, "tags": list(tags), "head": head, "versions": {}, "unreadable": 0}
        self.state["origins"][repository] = origin
        return origin

    def add_command(self, name: str) -> None:
        source = Path(release_fakes.__file__).read_text(encoding="utf-8")
        path = self.bin / name
        path.write_text(f"#!{sys.executable} -IS\n{source}", encoding="utf-8")
        path.chmod(0o755)

    def add_cli(self, name: str, version: str) -> None:
        self.state["clis"][name] = version
        self.add_command(name)

    def set_channel(self, channel: str | None) -> None:
        self.channel = channel
        self.write_config()

    def write_config(self) -> None:
        lines = [f'plugin_channel = "{self.channel}"'] if self.channel is not None else []
        lines.append(self.tools)
        for name, entry in self.builtins.items():
            lines += ["[[plugins]]", f'name = "{name}"', entry]
        if self.entry:
            lines += ["[[plugins]]", f'name = "{PLUGIN}"', self.entry]
        path = self.home / ".config" / "gardenia" / "config.toml"
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text("\n".join(lines) + "\n", encoding="utf-8")

    @property
    def origin(self) -> dict[str, Any]:
        return self.state["origins"][REPOSITORY]

    @property
    def directory(self) -> Path:
        """gardenia's own directory for the plugin."""

        return self.root / "data" / "gardenia" / "marketplaces" / PLUGIN

    def recorded(self, client: str | None = None) -> str | None:
        """The release tag that gardenia's file for the client names."""

        name = {"codex": release_fakes.CODEX_FILE, "claude": release_fakes.CLAUDE_FILE, "agy": "agy.json"}[client or self.client]
        payload = release_fakes.read_json(self.directory / name)
        if payload is None:
            return None
        if (client or self.client) == "agy":
            return payload.get("tag")
        return payload["plugins"][0]["source"].get("ref") if payload["plugins"] else None

    def copy(self, client: str | None = None) -> dict[str, Any] | None:
        """The copy of the plugin that setup manages on the client."""

        mine = self.state[client or self.client]["plugins"]
        if (client or self.client) == "claude":
            return next((c for c in mine if c["id"] == PLUGIN_ID and c.get("scope") == "user"), None)
        return mine.get(PLUGIN if (client or self.client) == "agy" else PLUGIN_ID)

    def content(self, client: str | None = None) -> str | None:
        """Where the files of that copy came from: a tag, "head", or "local"."""

        found = self.copy(client)
        return found["content"] if found is not None else None

    def marketplace(self, client: str | None = None) -> dict[str, Any] | None:
        known = self.state[client or self.client]["marketplaces"].get(PLUGIN)
        return {key: value for key, value in known.items() if key != "seen"} if known is not None else None

    def fail(self, command: str, mode: str = "fail", times: int = 1) -> None:
        self.state["faults"].append({"command": command, "mode": mode, "times": times})

    # Running gardenia.

    def _write(self, path: Path, text: str) -> None:
        self.failing_write -= 1
        if self.failing_write == 0:
            raise OSError(WRITE_ERROR)
        write_text_atomically(path, text)

    def _answer(self, argv: list[str], *, cwd: Any = None, timeout: float = 0, **_: Any) -> subprocess.CompletedProcess[str]:
        name = os.path.basename(argv[0])
        if shutil.which(argv[0], path=self.env["PATH"]) is None:
            raise FileNotFoundError(argv[0])
        if name == "git" and argv[1] not in ("ls-remote", "clone"):
            # What gardenia check asks about the repository it runs in, which is a real one.
            return subprocess.run([GIT, *argv[1:]], cwd=cwd, env=self.env, capture_output=True, text=True, check=False)
        with self._lock:
            code, stdout, stderr = release_fakes.answer(self.state, name, argv[1:], str(cwd or os.getcwd()), str(self.bin))
        if code is None:
            raise subprocess.TimeoutExpired(argv, timeout)
        return subprocess.CompletedProcess(argv, code, stdout, stderr)

    @contextlib.contextmanager
    def _commands(self) -> Iterator[None]:
        state_path = Path(self.env["FAKE_HOST_STATE"])
        if self.processes:
            state_path.write_text(json.dumps(self.state), encoding="utf-8")
            yield
            self.state = json.loads(state_path.read_text(encoding="utf-8"))
        else:
            self._lock = threading.Lock()
            answers = SimpleNamespace(run=self._answer, TimeoutExpired=subprocess.TimeoutExpired)
            with mock.patch("gardenia.models.subprocess", answers):
                yield

    def run(self, *args: str) -> str:
        """Run gardenia, keep its exit code, the commands it ran, and its error output, and return what it printed."""

        out, err = io.StringIO(), io.StringIO()
        self.state["log"] = []
        with (
            self._commands(),
            mock.patch.object(cli, "build_parser", _parser),
            mock.patch.dict(os.environ, self.env, clear=True),
            mock.patch.object(sys, "platform", self.platform),
            mock.patch.object(releases, "TAG_READ_PAUSES_SECONDS", (0.0, 0.0)),
            mock.patch.object(gardenia_host, "write_text_atomically", self._write),
            contextlib.chdir(self.cwd),
            contextlib.redirect_stdout(out),
            contextlib.redirect_stderr(err),
        ):
            self.code = cli.main(list(args))
        self.err = err.getvalue()
        self.log = self.state["log"]
        return out.getvalue()

    def setup(self, *args: str) -> dict[str, Any]:
        """Run host setup for the client under test, and return its JSON."""

        return json.loads(self.run("host", "setup", "--clients", self.client, "--json", *args))

    def check(self, *args: str) -> dict[str, Any]:
        return json.loads(self.run("host", "check", "--clients", self.client, "--json", *args))

    def killed_before_each_command(self) -> list[Snapshot]:
        """Run host setup to its end, and return what it would have left if it was killed just before each command.

        A killed process puts nothing back, so that is what the host looks like when the command starts.
        """

        states, answer = [], self._answer

        def keep(argv: list[str], **options: Any) -> subprocess.CompletedProcess[str]:
            if self._changes(" ".join([os.path.basename(argv[0]), *argv[1:]])):
                states.append(self.snapshot())
            return answer(argv, **options)

        with mock.patch.object(self, "_answer", keep):
            self.setup()
        return states

    @property
    def commands(self) -> list[str]:
        """The commands of the last run that change something, with the changing parts of their arguments named."""

        return [self.plain(entry["line"]) for entry in self.log if self._changes(entry["line"])]

    def _changes(self, line: str) -> bool:
        return not any(text in line for text in READ_ONLY)

    def plain(self, line: str) -> str:
        words = ["<checkout>" if word.startswith(str(self.root / "tmp")) else word for word in line.split(" ")]
        return " ".join("<directory>" if word == str(self.directory) else word for word in words)

    def planned(self, result: dict[str, Any]) -> list[str]:
        """The commands of a setup result, as in commands."""

        lines = [" ".join(action["command"]) for action in result["actions"] if action["command"]]
        return [self.plain(line).replace("<temporary checkout>/repo", "<checkout>") for line in lines]

    def actions(self, result: dict[str, Any], plugin: str = PLUGIN) -> list[dict[str, Any]]:
        return [action for action in result["actions"] if action["component"] == f"{self.client}:{plugin}"]

    def findings(self, result: dict[str, Any], component: str | None = None) -> list[dict[str, Any]]:
        wanted = component or f"{self.client}:{PLUGIN}"
        return [finding for finding in result["findings"] if finding["component"] == wanted]

    def snapshot(self) -> Snapshot:
        """The clients' state and gardenia's files, to compare or to go back to."""

        files = {str(p.relative_to(self.root)): p.read_text(encoding="utf-8") for p in (self.root / "data").rglob("*") if p.is_file()}
        return copy.deepcopy({key: self.state[key] for key in CLIENTS}), files

    def restore(self, snapshot: Snapshot) -> None:
        state, files = snapshot
        self.state.update(copy.deepcopy(state), faults=[])
        self.failing_write = 0
        shutil.rmtree(self.root / "data", ignore_errors=True)
        for name, text in files.items():
            (self.root / name).parent.mkdir(parents=True, exist_ok=True)
            (self.root / name).write_text(text, encoding="utf-8")
