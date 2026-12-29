# Creating a tool

A tool can run on its own and still participate in a `gardenia` workspace. This guide
uses `hotgate` as an illustrative name: replace it with your tool's name consistently.
There is no runtime dependency on `gardenia`, no callback to implement, and no need to
import its Python package. Integration uses ordinary executables and static files.

## Choose the pieces you need

| Optional piece | Purpose | Consumer |
| --- | --- | --- |
| CLI binary | Executes work, exposes a version, and can be installed independently | People, agents, and `gardenia host check` |
| `skills/<skill>/SKILL.md` plus three-host manifests | Makes procedures available on demand in Codex, Claude Code, and Antigravity | Each agent client's native plugin loader |
| `AGENTS.snippet.md` | Supplies short repository-scoped triggers for `AGENTS.md` | `gardenia repo init` and `gardenia repos upgrade` |
| `gardenia.plugin.toml` | Declares typed inputs for snippet placeholders | Gardenia's profile validation and snippet renderer |

A skills-only plugin needs no CLI. A CLI can ship without an agent plugin. A plugin
needs a snippet if a repository selects it in `tools` and expects a managed instruction
block; otherwise `repo init` reports it as unresolved. A snippet without parameters
needs no `gardenia.plugin.toml`.

A repository with all four pieces can look like this:

```text
hotgate/
├── pyproject.toml
├── src/hotgate/cli.py
├── skills/hotgate/SKILL.md
├── .codex-plugin/plugin.json
├── .agents/plugins/marketplace.json
├── .claude-plugin/plugin.json
├── .claude-plugin/marketplace.json
├── .antigravity-plugin/plugin.json
├── AGENTS.snippet.md
├── gardenia.plugin.toml
└── scripts/check-plugins.py
```

Keep `skills/`, the snippet, and the optional parameter manifest in each installed plugin
payload. Include a README explaining setup and usage and your chosen license.
A manifest that installs successfully but drops its skills or root snippet is
an incomplete distribution. The plugin repository's own contributor `AGENTS.md` is not
its consumer snippet and should not be copied into a client payload.

## Give the CLI a stable version contract

For a Python CLI, declare the executable in `pyproject.toml`:

```toml
[project]
name = "hotgate"
version = "0.1.0"
requires-python = ">=3.11"

[project.scripts]
hotgate = "hotgate.cli:main"
```

Implement `hotgate --version` so it exits successfully and promptly, without network
access, authentication, or persistent writes, and prints a semantic version such as:

```text
hotgate 0.1.0
```

`gardenia host check` runs the configured binary with `--version`, extracts the first
`MAJOR.MINOR.PATCH` version (optionally prefixed with `v` or followed by a prerelease or
build suffix), and compares it with the host entry's `min_version`. An unparseable version
cannot establish that requirement. Keep the CLI and all plugin manifest versions aligned;
host checks also report CLI/plugin version drift. Other implementation languages work as
long as the binary follows the same contract.

## Package the same skills for three hosts

Use the same plugin and marketplace name everywhere. Both Codex and Claude Code install
`hotgate@hotgate`; a marketplace named differently will not match Gardenia's install
request. Antigravity installs from the plugin source directly.

### Codex

This uses the supported `.codex-plugin` compatibility layout. See OpenAI's
[plugin packaging reference](https://developers.openai.com/plugins/build/plugins)
for that layout and marketplace path resolution.

`.codex-plugin/plugin.json`:

```json
{
  "name": "hotgate",
  "version": "0.1.0",
  "description": "Verify repository changes before landing.",
  "skills": "./skills/"
}
```

`.agents/plugins/marketplace.json`:

```json
{
  "name": "hotgate",
  "plugins": [
    {
      "name": "hotgate",
      "source": {"source": "local", "path": "./"},
      "policy": {"installation": "AVAILABLE", "authentication": "ON_INSTALL"},
      "category": "Productivity"
    }
  ]
}
```

The local source points to the plugin root in the repository, where `.codex-plugin/`
and `skills/` live. Installed caches may expose the selected manifest as `plugin.json`
at the installed root; do not confuse that cache layout with the source layout above.

### Claude Code

`.claude-plugin/plugin.json`:

```json
{
  "name": "hotgate",
  "version": "0.1.0",
  "description": "Verify repository changes before landing.",
  "author": {"name": "hotgate contributors"}
}
```

`.claude-plugin/marketplace.json`:

```json
{
  "name": "hotgate",
  "description": "Repository verification skills.",
  "owner": {"name": "hotgate contributors"},
  "plugins": [{"name": "hotgate", "source": "./"}]
}
```

Keep the shared skills in the conventional root `skills/` directory, outside the manifest
directory. Claude Code discovers each `skills/<skill>/SKILL.md` there.

### Antigravity

`.antigravity-plugin/plugin.json`:

```json
{
  "$schema": "https://antigravity.google/schemas/v1/plugin.json",
  "name": "hotgate",
  "displayName": "hotgate",
  "version": "0.1.0",
  "description": "Verify repository changes before landing.",
  "author": {"name": "hotgate contributors"}
}
```

Use the same root `skills/` layout. Antigravity does not need a marketplace file.

### Write the procedure once

`skills/hotgate/SKILL.md`:

```markdown
---
name: hotgate
description: Verify repository changes before preparing a merge.
---

Read the repository's selected verification profile from AGENTS.md. Run
`hotgate verify --profile <profile>`, inspect the result, and resolve any failed
checks before proceeding to the repository's configured landing workflow.
```

Make the description a useful trigger. Put command sequences, error handling, examples,
and supporting references in the skill. Keep paths within the installed payload and
avoid assumptions about the developer's checkout location.

## Separate repository triggers from on-demand procedures

`AGENTS.snippet.md` is short, always-loaded trigger prose after Gardenia stamps it into
a repository. For example:

```markdown
Use the installed hotgate skill before preparing a merge. Verify with profile
`{{profile}}` and follow this repository's landing workflow.
```

Gardenia wraps that body in `<!-- hotgate:begin -->` and `<!-- hotgate:end -->`, leaving
project-specific prose outside the markers alone. You may ship those same outer markers
in the snippet, but no other managed marker, nested block, or empty body is allowed.
`SKILL.md` holds the detailed procedure and is loaded on demand.

Do not put repository-scoped rules in a plugin's global `rules/` directory. User-scoped
plugins are available across repositories; global instructions would apply even where
the project has not opted in. The snippet plus `gardenia.toml` selection makes the rule
reviewable in Git and limits it to the repositories that choose it.

A rule that a workstation owner wants everywhere is the owner's choice, not the plugin's: they set
[`host_snippet = true`](reference.md#host-snippets) in their `[[plugins]]` entry, and the same snippet
and parameter manifest are used for their user-level instructions. Ship no `rules/AGENTS.md` for this;
`gardenia` writes it into the installed Antigravity plugin.

### Declare typed placeholders

At the plugin root, `gardenia.plugin.toml` describes parameters, not repository values:

```toml
[params.profile]
type = "str"
default = "standard"
choices = ["standard", "strict"]
```

A consuming repository sets values under the plugin name:

```toml
tools = ["agrein", "agroute", "agcoord", "hotgate"]

[params.hotgate]
profile = "strict"
```

Gardenia validates the value and substitutes `{{profile}}` in this plugin's snippet.
The tool still owns what the parameter means. Supported types are `bool`, `int`, `float`,
`str`, and `list[str]`; schemas can declare `required`, `default`, and string/integer
`choices`. A required parameter cannot also have a default. See the
[parameter reference](reference.md#typed-plugin-parameters) for substitution formatting
and validation behavior. Placeholders are text substitution, not shell escaping: design
command-valued parameters and quoting accordingly.

## Verify isolated payloads

Add `scripts/check-plugins.py` to the tool's own check gate. It should build the exact
payload for each client in a temporary directory, validate names, versions, marketplace
sources and skill paths, and run available native validators against those payloads.
A successful JSON parse alone does not prove that a client can load the plugin.

The following pattern checks the three layouts above and runs Claude Code and
Antigravity's native validators. For Codex it checks the manifest, marketplace contract,
and shipped skills offline; keep these checks aligned with the Codex version you support.
Native validation requires `claude` and `agy` on `PATH` and fails explicitly if missing.
It does not install plugins or start agent sessions.

```python
import json
import os
from pathlib import Path
import shutil
import subprocess
import tempfile

root = Path(__file__).resolve().parents[1]
native = {name: shutil.which(name) for name in ("claude", "agy")}
if not all(native.values()):
    raise SystemExit("Native validation requires claude and agy on PATH")

layouts = {
    "codex": (".codex-plugin", ".agents/plugins"),
    "claude": (".claude-plugin",),
    "agy": (".antigravity-plugin",),
}
versions = set()
with tempfile.TemporaryDirectory(prefix="hotgate-plugins-") as directory:
    scratch = Path(directory)
    for client, directories in layouts.items():
        payload = scratch / client / "payload"
        payload.mkdir(parents=True)
        for relative in (*directories, "skills"):
            shutil.copytree(root / relative, payload / relative)
        for filename in ("AGENTS.snippet.md", "gardenia.plugin.toml", "README.md", "LICENSE"):
            if (root / filename).exists():
                shutil.copy2(root / filename, payload / filename)
        manifest = json.loads((payload / directories[0] / "plugin.json").read_text())
        assert manifest["name"] == "hotgate"
        versions.add(manifest["version"])
        skills = list((payload / "skills").glob("*/SKILL.md"))
        assert skills and all(skill.read_text().startswith("---\n") for skill in skills)
        if client in ("codex", "claude"):
            market_dir = ".agents/plugins" if client == "codex" else ".claude-plugin"
            market = json.loads((payload / market_dir / "marketplace.json").read_text())
            assert market["name"] == "hotgate"
            entry, = market["plugins"]
            assert entry["name"] == "hotgate"
            expected = {"source": "local", "path": "./"} if client == "codex" else "./"
            assert entry["source"] == expected
        if client == "codex":
            assert manifest["skills"] == "./skills/"

        # Do not inherit client homes or XDG overrides from the invoking machine.
        home = scratch / client / "home"
        home.mkdir()
        env = {key: os.environ[key] for key in ("PATH", "LANG") if key in os.environ}
        env.update({
            "HOME": str(home), "CODEX_HOME": str(home / ".codex"),
            "CLAUDE_CONFIG_DIR": str(home / ".claude"),
            "XDG_CONFIG_HOME": str(home / ".config"),
            "XDG_STATE_HOME": str(home / ".local/state"),
            "XDG_CACHE_HOME": str(home / ".cache"), "TMPDIR": str(home),
        })
        if client in native:
            command = [native[client], "plugin", "validate", str(payload), "--strict"]
            subprocess.run(command, cwd=payload, env=env, check=True, timeout=60)
assert len(versions) == 1, "All client payloads must ship the same version"
```

Extend the assertions to cover your actual skill frontmatter, referenced files, version
source, snippets, and parameter schemas. Retain complete validator output and fail the
gate on nonzero status. Any separate install/load smoke test must also use disposable
client homes, remove what it creates, and never mutate the real `~/.codex`, `~/.claude`,
or `~/.gemini`. Do not run `gardenia host setup` against your real home as a test.

## Tag releases

Give each release a `vMAJOR.MINOR.PATCH` tag on a commit whose manifests carry the same version. A
host on [the release channel](reference.md#the-release-channel) installs the plugin at the newest such
tag, and ignores pre-release tags. It does not go past the version of the plugin's CLI on that host.
It skips a release whose marketplace file is missing for one of its clients, or names another
repository instead of a directory in the release. Hosts on the default branch do not need tags.

## Register the tool on a host and select it per repository

In host `config.toml` (`${XDG_CONFIG_HOME:-~/.config}/gardenia/config.toml`):

```toml
[[tools]]
name = "hotgate"
install_target = "git+ssh://git@github.com/<owner>/hotgate.git"
binary = "hotgate"
min_version = "0.1.0"

[[plugins]]
name = "hotgate"
source = "git@github.com:<owner>/hotgate.git"
clients = ["codex", "claude", "agy"]
cli = "hotgate"
```

For a skills-only plugin, omit `[[tools]]` and the plugin's `cli`. A local directory
`source` is useful while developing snippets. Use your normal Git credentials for private
sources; do not embed secrets in configuration. Host installation is an explicit operator
step: run `gardenia host setup`, then `gardenia host check` to verify it.

In each consuming repository's `gardenia.toml`:

```toml
gate = "bash scripts/check"
claude_symlink = true
tools = ["agrein", "agroute", "agcoord", "hotgate"]

[params.hotgate]
profile = "strict"
```

Run `gardenia repo init` to stamp the selected blocks and `gardenia repo check --strict`
to check repository policy. Alternatively, `gardenia repo init --tool hotgate --save-config`
adds the plugin to the existing selection. `--tools` replaces the list and `--no-tools`
clears it. With no explicit list, fresh `gardenia repo init` profiles select `agrein`,
`agroute`, and `agcoord` on Linux and macOS, or `agrein` and `agroute` on Windows (whereas
top-level `gardenia init` defaults to `agrein` and `agroute` on Windows and macOS unless
`--with-agcoord` is passed); `tools = []` opts out of all plugin blocks. Selecting
`agcoord` requires `agc`; omit it for direct gates. Choose only one of `agroute` and
`howhard`.

Use `gardenia check` or `gardenia repos check` when you also want host availability and
snippet drift diagnostics. The [host/repository boundary](host-vs-repo.md) and
[CLI reference](reference.md) cover installation scope, offline fallback, and cleanup.
