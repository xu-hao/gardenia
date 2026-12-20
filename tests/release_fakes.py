"""One script that stands in for every command "gardenia host" runs in the release channel tests.

release_host.py copies it into a test's bin directory once per command, so the name it is called by picks the fake. It
answers in the test process itself for most tests, and as a program of its own for the end-to-end ones. The clients
behave as Claude Code 2.1.353, codex-cli 0.177.4, and agy 1.6.1 did in isolated homes, as far as gardenia depends on it:
what removes or enables a plugin, what a client refuses, and what a broken marketplace directory breaks.

A copy's "content" says where its files came from: a release tag, "head" for the default branch, or "local" for a path.
"""

import fcntl
import json
import os
import re
import shutil
import sys
import time

CLAUDE_FILE = ".claude-plugin/marketplace.json"
CODEX_FILE = ".agents/plugins/marketplace.json"


class Refused(Exception):
    """The command fails with this message."""


class Call:
    """One command run against the fake host's state."""

    def __init__(self, state, name, args, cwd, bin_dir):
        self.state, self.name, self.args, self.cwd, self.bin_dir = state, name, args, cwd, bin_dir
        self.out = []

    def say(self, text):
        self.out.append(text)

    # What a source address leads to.

    def origin(self, url):
        """The fake repository behind any spelling of its address."""

        key = "/".join(re.split(r"[/:]", url.rstrip("/").removesuffix(".git"))[-2:])
        if key not in self.state["origins"]:
            raise Refused(f"fatal: repository '{url}' not found")
        return self.state["origins"][key]

    def content_at(self, url, ref):
        """(version, content) of the plugin at a tag, or on the default branch when ref is None."""

        origin = self.origin(url)
        if ref is None:
            return origin["head"], "head"
        if ref not in origin["tags"]:
            raise Refused(f"fatal: Remote branch {ref} not found in upstream origin")
        return origin["versions"].get(ref, ref[1:]), ref

    # Marketplaces, for Claude Code and Codex.

    def offered(self, marketplace, plugins, name):
        """(version, content) that installing a plugin from a registered marketplace gives."""

        if "path" not in marketplace:
            return self.content_at(marketplace["url"], marketplace.get("ref"))
        plugin = next((item for item in plugins if item["name"] == name), None)
        if plugin is None:
            raise Refused(f"plugin '{name}' not found in marketplace '{name}'")
        if plugin["source"] == "./":
            return read_json(os.path.join(marketplace["path"], "plugin.json"))["version"], "local"
        if plugin.get("policy", {}).get("installation") == "NOT_AVAILABLE":
            raise Refused(f"plugin `{name}` is not available for install in marketplace `{name}`")
        assert plugin["source"]["source"] == "url", plugin
        return self.content_at(plugin["source"]["url"], plugin["source"]["ref"])

    def add_marketplace(self, client, source, refused_prefixes):
        if source.startswith("/"):
            payload = marketplace_in(client, source)
            name, marketplace = payload["name"], {"path": source}
        elif source.startswith(refused_prefixes):
            raise Refused("invalid marketplace source format")
        elif client == "claude" and source.startswith("https://") and not claude_clones(source):
            raise Refused(f"failed to fetch marketplace from {source}: not a marketplace.json file")
        else:
            pinned = re.fullmatch(r"([\w-]+/[\w.-]+)@(.+)", source)
            url, ref = pinned.groups() if pinned else (source, None)
            name, marketplace = self.origin(url)["plugin"], {"url": url, **({"ref": ref} if ref else {})}
        known = self.state[client]["marketplaces"].get(name)
        if known is not None and {**known, "seen": None} != {**marketplace, "seen": None}:
            raise Refused(f"marketplace '{name}' is already added from a different source; remove it first")
        self.state[client]["marketplaces"][name] = marketplace
        return name

    def registered(self, client, name):
        if name not in self.state[client]["marketplaces"]:
            raise Refused(f"marketplace '{name}' is not configured")
        return self.state[client]["marketplaces"][name]

    def unexpected(self):
        raise Refused(f"{self.name}: unexpected arguments: {' '.join(self.args)}")


def read_json(path):
    try:
        with open(path, encoding="utf-8") as handle:
            return json.load(handle)
    except (OSError, ValueError):
        return None


def version_key(version):
    return tuple(int(part) for part in version.split("."))


def marketplace_in(client, directory):
    """The marketplace a client reads in a local directory. A directory that holds no valid one is refused."""

    candidates = (CLAUDE_FILE,) if client == "claude" else (CODEX_FILE, CLAUDE_FILE)
    present = [name for name in candidates if os.path.exists(os.path.join(directory, name))]
    payload = read_json(os.path.join(directory, present[0])) if present else None
    valid = (
        isinstance(payload, dict)
        and isinstance(payload.get("name"), str)
        and isinstance(payload.get("plugins"), list)
        and (client != "claude" or isinstance((payload.get("owner") or {}).get("name"), str))
        and (
            client != "codex"
            or present[0] != CODEX_FILE
            or all({"policy", "category"} <= plugin.keys() for plugin in payload["plugins"])
        )
    )
    if not valid:
        raise Refused(f"marketplace file not found in {directory}")
    return payload


def claude_clones(address):
    """Whether Claude Code clones an https address. It fetches any other one as a marketplace.json file."""

    host = address.split("/")[2].rpartition("@")[2]
    return host in ("github.com", "gitlab.com") or address.endswith(".git") or "/_git/" in address


def is_broken(client, marketplace):
    """Whether a registered marketplace is a local directory that holds no valid one."""

    try:
        if "path" in marketplace:
            marketplace_in(client, marketplace["path"])
    except Refused:
        return True
    return False


def git(call):
    args = call.args
    if args[:2] == ["ls-remote", "--tags"] and len(args) == 3:
        origin = call.origin(args[2])
        if origin["unreadable"]:
            origin["unreadable"] -= 1
            raise Refused(f"fatal: unable to access '{args[2]}': Could not resolve host")
        for number, tag in enumerate(origin["tags"]):
            call.say(f"{number:040x}\trefs/tags/{tag}")
            call.say(f"{number:040x}\trefs/tags/{tag}^{{}}")
    elif args[:3] == ["clone", "--depth", "1"]:
        ref = args[4] if args[3] == "--branch" else None
        url, target = args[-2:]
        version, content = call.content_at(url, ref)
        os.makedirs(target)
        with open(os.path.join(target, "plugin.json"), "w", encoding="utf-8") as handle:
            json.dump({"name": call.origin(url)["plugin"], "version": version, "content": content}, handle)
    else:
        call.unexpected()


def claude(call):
    args, mine = call.args, call.state["claude"]
    settings_path = os.path.join(call.cwd, ".claude", "settings.json")
    settings = read_json(settings_path) or {}
    if args == ["--version"]:
        call.say("2.1.353 (Claude Code)")
    elif args == ["plugin", "list", "--json"]:
        overrides = settings.get("enabledPlugins", {})
        listed = []
        for copy in mine["plugins"]:
            shown = {key: value for key, value in copy.items() if key != "content"}
            shown["enabled"] = overrides.get(copy["id"], copy["enabled"])
            name = copy["id"].partition("@")[2]
            if shown["enabled"] and is_broken("claude", mine["marketplaces"].get(name, {})):
                shown["errors"] = [f"Marketplace {name} failed to load: cache-miss"]
            listed.append(shown)
        call.say(json.dumps(listed))
    elif args == ["plugin", "marketplace", "list", "--json"]:
        listed = []
        for name, known in mine["marketplaces"].items():
            if "path" in known:
                entry = {"source": "directory", "path": known["path"]}
            elif re.fullmatch(r"[\w-]+/[\w.-]+", known["url"]):
                entry = {"source": "github", "repo": known["url"]}
            else:
                entry = {"source": "git", "url": known["url"]}
            listed.append({"name": name, **entry, **({"ref": known["ref"]} if "ref" in known else {})})
        call.say(json.dumps(listed))
    elif args[:3] == ["plugin", "marketplace", "add"] and len(args) == 4:
        name = call.add_marketplace("claude", args[3], ("ssh://", "file://"))
        refresh_claude_marketplace(call, name)
    elif args[:3] == ["plugin", "marketplace", "update"] and len(args) == 4:
        refresh_claude_marketplace(call, args[3])
    elif args[:3] == ["plugin", "marketplace", "remove"] and len(args) == 4:
        call.registered("claude", args[3])
        del mine["marketplaces"][args[3]]
        for copy in [copy for copy in mine["plugins"] if copy["id"].endswith("@" + args[3])]:
            mine["plugins"].remove(copy)
            mine["saved"].pop(copy["id"], None)
        # Run inside a project, the real command also removes the marketplace from that project's settings.
        if settings.get("extraKnownMarketplaces", {}).pop(args[3], None) is not None:
            with open(settings_path, "w", encoding="utf-8") as handle:
                json.dump(settings, handle)
    elif args[:1] == ["plugin"] and len(args) == 5 and args[3:] == ["--scope", "user"]:
        claude_user_plugin(call, args[1], args[2])
    else:
        call.unexpected()


def refresh_claude_marketplace(call, name):
    # Claude Code offers what a marketplace held when it was last added or updated.
    known = call.registered("claude", name)
    if "path" in known:
        known["seen"] = marketplace_in("claude", known["path"])["plugins"]


def claude_user_plugin(call, verb, identifier):
    mine = call.state["claude"]
    name, _, marketplace = identifier.partition("@")
    copy = next((c for c in mine["plugins"] if c["id"] == identifier and c.get("scope") == "user"), None)
    if verb == "install":
        known = call.registered("claude", marketplace)
        version, content = call.offered(known, known.get("seen"), name)
        if copy is None:
            mine["plugins"].append(
                {"id": identifier, "scope": "user", "version": version, "enabled": True, "content": content}
            )
        return
    if copy is None:
        raise Refused(f"plugin '{identifier}' is not installed at scope user")
    if verb == "update":
        known = call.registered("claude", marketplace)
        version, content = call.offered(known, known.get("seen"), name)
        # Claude Code compares version numbers, so other content under the same number stays.
        if version != copy["version"]:
            copy.update(version=version, content=content)
    elif verb in ("enable", "disable"):
        if copy["enabled"] == (verb == "enable"):
            raise Refused(f"plugin '{identifier}' is already {verb}d at user scope")
        copy["enabled"] = verb == "enable"
    elif verb == "uninstall":
        mine["plugins"].remove(copy)
        mine["saved"].pop(identifier, None)
    else:
        call.unexpected()


def codex(call):
    mine = call.state["codex"]
    args = [arg for arg in call.args if arg not in ("--disable", "remote_plugin")]
    if args == ["--version"]:
        call.say("codex-cli 0.177.4")
        return
    if args[:3] == ["plugin", "marketplace", "remove"] and len(args) == 4:
        call.registered("codex", args[3])
        del mine["marketplaces"][args[3]]
        return
    broken = [
        f"- `{name}` at {os.path.realpath(known['path'])}: marketplace root does not contain a supported manifest"
        for name, known in mine["marketplaces"].items()
        if is_broken("codex", known)
    ]
    if broken:
        raise Refused("\n".join(["Error: failed to load configured marketplace snapshot(s):", *broken]))
    if args == ["plugin", "list", "--json"]:
        installed = [
            {
                "pluginId": identifier,
                "name": identifier.partition("@")[0],
                "marketplaceName": identifier.partition("@")[2],
                "version": copy["version"],
                "installed": True,
                "enabled": copy["enabled"],
                "marketplaceSource": codex_source(mine["marketplaces"][identifier.partition("@")[2]]),
            }
            for identifier, copy in mine["plugins"].items()
            if codex_offers(mine["marketplaces"].get(identifier.partition("@")[2]), identifier.partition("@")[0])
        ]
        call.say(json.dumps({"installed": installed, "available": []}))
    elif args == ["plugin", "marketplace", "list", "--json"]:
        listed = []
        for name, known in mine["marketplaces"].items():
            source = codex_source(known)
            listed.append({"name": name, "root": source["source"], "marketplaceSource": source})
        call.say(json.dumps({"marketplaces": listed}))
    elif args[:3] == ["plugin", "marketplace", "add"] and len(args) == 4:
        call.add_marketplace("codex", args[3], ("file://",))
    elif args[:3] == ["plugin", "marketplace", "upgrade"] and len(args) == 4:
        if "path" in call.registered("codex", args[3]):
            raise Refused(f"marketplace '{args[3]}' is not configured as a Git marketplace")
    elif args[:2] == ["plugin", "add"] and len(args) == 3:
        name, _, marketplace = args[2].partition("@")
        known = call.registered("codex", marketplace)
        plugins = marketplace_in("codex", known["path"])["plugins"] if "path" in known else None
        version, content = call.offered(known, plugins, name)
        mine["plugins"][args[2]] = {"version": version, "enabled": True, "content": content}
    else:
        call.unexpected()


def codex_source(marketplace):
    if "path" in marketplace:
        return {"sourceType": "local", "source": os.path.realpath(marketplace["path"])}
    return {"sourceType": "git", "source": marketplace["url"]}


def codex_offers(marketplace, name):
    """Whether Codex lists an installed plugin. It leaves out one whose marketplace is gone or no longer names it."""

    if marketplace is None or "path" not in marketplace:
        return marketplace is not None
    return any(plugin["name"] == name for plugin in marketplace_in("codex", marketplace["path"])["plugins"])


def agy(call):
    args, plugins = call.args, call.state["agy"]["plugins"]
    if args == ["--version"]:
        call.say("1.6.1")
    elif args == ["plugin", "list", "--json"]:
        listed = [
            {"name": name, "enabled": copy["enabled"], "version": copy["version"], "source": "antigravity"}
            for name, copy in plugins.items()
        ]
        call.say(json.dumps(listed))
    elif args[:2] == ["plugin", "install"] and len(args) == 3:
        manifest = read_json(os.path.join(args[2], "plugin.json"))
        if manifest is not None:
            name, version, content = manifest["name"], manifest["version"], manifest.get("content", "local")
        elif re.fullmatch(r"https://github\.com/[\w-]+/[\w.-]+", args[2]):
            name = call.origin(args[2])["plugin"]
            version, content = call.content_at(args[2], None)
        else:
            raise Refused(f"cannot install from {args[2]}")
        # Installing over a copy replaces its files and keeps it disabled.
        enabled = plugins.get(name, {"enabled": True})["enabled"]
        plugins[name] = {"version": version, "enabled": enabled, "content": content}
    elif args[:2] == ["plugin", "uninstall"] and len(args) == 3:
        plugins.pop(args[2], None)
    elif args[:2] in (["plugin", "enable"], ["plugin", "disable"]) and len(args) == 3:
        if args[2] not in plugins:
            raise Refused(f"plugin '{args[2]}' is not installed")
        plugins[args[2]]["enabled"] = args[1] == "enable"
    else:
        call.unexpected()


def uv(call):
    args, state = call.args, call.state
    if args == ["tool", "list"]:
        for package, binary in state["binaries"].items():
            if binary in state["clis"]:
                call.say(f"{package} v{state['clis'][binary]}\n- {binary}")
    elif args[:2] == ["tool", "uninstall"] and len(args) == 3:
        binary = state["binaries"][args[2]]
        del state["clis"][binary]
        os.unlink(os.path.join(call.bin_dir, binary))
    elif args[:2] == ["tool", "install"]:
        package, floor, below = re.fullmatch(r"([\w-]+)(?:>=([\d.]+),<([\d.]+))?", args[-1]).groups()
        releases = [
            version
            for version in state["index"][package]
            if floor is None or version_key(floor) <= version_key(version) < version_key(below)
        ]
        state["clis"][state["binaries"][package]] = max(releases, key=version_key)
        path = os.path.join(call.bin_dir, state["binaries"][package])
        if not os.path.lexists(path):
            shutil.copy(os.path.join(call.bin_dir, "uv"), path)
    else:
        call.unexpected()


def linked_cli(call):
    args, broker = call.args, call.state["broker"]
    if args == ["--version"]:
        call.say(f"{call.name} {call.state['clis'][call.name]}")
    elif call.name == "agc" and args == ["--json", "host", "config"]:
        native = {"managed_service": True, "path": os.path.join(call.bin_dir, "agcoord-broker")}
        call.say(json.dumps({"bindings": broker["bindings"], "native_broker": native}))
    elif call.name == "agc" and args[:2] == ["--json", "list"]:
        if call.state["clis"]["agc"].split(".")[:2] != broker["version"].split(".")[:2]:
            raise Refused(f"error: native broker version is unsupported by this client: {broker['version']}")
        payload = {"protocol": 5, "broker_pid": 1, "capacities": {}, "resource_bindings": broker["bindings"]}
        call.say(json.dumps(payload))
    else:
        call.unexpected()


def agcoord_broker(call):
    call.say(json.dumps({"name": "agcoord-broker", "version": call.state["broker"]["version"], "protocol": 5}))


FAKES = {"git": git, "claude": claude, "codex": codex, "agy": agy, "uv": uv, "agcoord-broker": agcoord_broker}


def answer(state, name, args, cwd, bin_dir):
    """Run one command against the state, and return (exit code or None for a hang, stdout, stderr).

    A fault in the state matches the start of a command line, as often as its "times" says. "fail" stops the command
    before it does anything, "fail-after" reports a failure once it is done, "garbage" prints text that is not JSON,
    and "hang" never ends.
    """

    call = Call(state, name, args, cwd, bin_dir)
    line = " ".join([name, *args])
    state["log"].append({"line": line, "cwd": cwd})
    fault = next((f for f in state["faults"] if line.startswith(f["command"]) and f["times"] > 0), None)
    mode = "run"
    if fault is not None:
        fault["times"] -= 1
        mode = fault["mode"]
    if mode == "hang":
        return None, "", ""
    if mode == "garbage":
        return 0, "this is not JSON\n", ""
    if mode in ("run", "fail-after"):
        try:
            FAKES.get(name, linked_cli)(call)
        except Refused as refusal:
            return 1, "", f"{refusal}\n"
    stdout = "".join(f"{text}\n" for text in call.out)
    return (0, stdout, "") if mode == "run" else (1, stdout, f"{name}: the test made this command fail\n")


def main():
    state_path, bin_dir = os.environ["FAKE_HOST_STATE"], os.path.dirname(os.path.abspath(sys.argv[0]))
    with open(state_path + ".lock", "w", encoding="utf-8") as lock:
        # gardenia reads the tags of several repositories at once.
        fcntl.flock(lock, fcntl.LOCK_EX)
        state = read_json(state_path)
        code, stdout, stderr = answer(state, os.path.basename(sys.argv[0]), sys.argv[1:], os.getcwd(), bin_dir)
        with open(state_path + ".new", "w", encoding="utf-8") as handle:
            json.dump(state, handle)
        os.replace(state_path + ".new", state_path)
    if code is None:
        time.sleep(60)  # Killed by the caller's timeout.
    sys.stdout.write(stdout)
    sys.stderr.write(stderr)
    sys.exit(code)


if __name__ == "__main__":
    main()
