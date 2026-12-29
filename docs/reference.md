# CLI and schema reference

`gardenia` ships a single console script named `gardenia` (equivalent to
`python -m gardenia`) with zero third-party runtime dependencies.

## Exit codes

| Exit code | Meaning |
| ---: | --- |
| `0` | Success; checks found no errors (and no warnings when `--strict` is set). |
| `1` | Check found one or more errors (or warnings under `--strict`), or a host setup command failed. |
| `2` | Invalid CLI usage, invalid configuration, or safety precondition refusal (for example: invalid host `config.toml`, `--stealth` over a tracked profile, non-Git directory, linked worktree without `--allow-worktree`, invalid [plugin params](#typed-plugin-parameters), `--broker user` against an active `cgroup-v2` enforced broker without `--force-broker`, broker mutation when the `agc --json list --limit 1` probe timed out without `--broker skip` or `--force-broker`, an `agcoord` client change that cannot stay on the [running broker's minor line](#agcoord-client-and-broker-release-line), or overwriting an existing `~/.config/agroute/config.toml` without `--overwrite-config`). |

## Global options

```sh
gardenia --version
```

Prints `gardenia 0.9.0` and exits `0`.

Running bare `gardenia` prints an onboarding overview and command cheat sheet and exits 0.

## `gardenia init`

Set up the workstation and the selected repository together. With no `--repo`, init
uses the current Git checkout if present. Outside Git it performs host setup alone.
An explicit non-Git target is a usage error. Init previews the repository and validates
the host plan before applying either. After host installation it resolves plugin
snippets again, so a plugin missing from the preview can supply its installed instructions.

| Options | Behavior |
| --- | --- |
| `--repo PATH`, `--skip-host` | Select the repository or skip workstation setup. |
| `--clients LIST`, `--installer auto\|uv\|pipx`, `--upgrade` | Configure detected or selected clients and install or upgrade host tools. |
| `--broker auto\|user\|enforced\|skip`, `--force-broker`, `--with-agcoord` | Select the broker strategy, override broker refusal, or include AGCoord on non-Linux. |
| `--reserve-pct N`, `--host-reserve-credit N`, `--min-remaining-credit N` | Set explicit reserves for each client. Specifying any one disables automatic defaults for the others. |
| `--no-default-reserves`, `--overwrite-config` | Suppress automatic first-run reserves or allow replacement when writing explicit reserves. |
| `--gate COMMAND`, `--param PLUGIN.KEY=VALUE` | Override the gate or set a typed plugin parameter (repeatable). |
| `--tools NAMES`, `--tool NAME`, `--no-tools` | Replace the tool list (comma-separated or repeated), append a tool, or select none. |
| `--claude-symlink`, `--no-claude-symlink`, `--force-claude-symlink` | Enable or disable the managed link, or replace a conflicting file. |
| `--stealth`, `--save-config`, `--no-save-config` | Store a local stealth profile, explicitly persist a tracked profile, or skip writing the tracked config. |
| `--allow-worktree`, `--register`, `--no-register` | Permit tracked edits in a linked worktree or control host registry enrollment. Primary checkouts register by default. Linked worktrees cannot register. |
| `--dry-run`, `--json` | Preview both phases or emit the structured result. |

Host setup creates initial reserves of 5% quota, $20 host reserve credit, and $5
minimum remaining credit when no reserve flags were supplied. An existing config
is preserved. The effective path is `$AGROUTE_USER_CONFIG` if set, otherwise
`$XDG_CONFIG_HOME/agroute/config.toml` when `XDG_CONFIG_HOME` is set, `%APPDATA%\agroute\config.toml`
(falling back to `%USERPROFILE%\AppData\Roaming\agroute\config.toml`) on Windows, or
`~/.config/agroute/config.toml` on POSIX.

For a repository without a profile, the first matching row determines the gate.

| File or target | Gate (POSIX) |
| --- | --- |
| `scripts/check` | `bash scripts/check` |
| `pyproject.toml`, `pytest.ini`, or `setup.py` | `pytest` |
| `Cargo.toml` | `cargo test` |
| `package.json` | `npm test` |
| `go.mod` | `go test ./...` |
| `Makefile` with a `check:` target, then a `test:` target | `make check` or `make test` |
| No match | `bash scripts/check` |

On Windows (`win32`), native and cross-platform markers are checked in order:
`scripts/check.ps1` (`powershell -NoProfile -File scripts/check.ps1`),
`scripts/check.cmd` (`scripts\check.cmd`), `scripts/check.py` (`python scripts/check.py`),
`pyproject.toml` / `pytest.ini` / `setup.py` (`pytest`), `Cargo.toml` (`cargo test`),
`package.json` (`npm test`), `go.mod` (`go test ./...`), `Makefile` (`make check` or
`make test`), and `scripts/check` (`bash scripts/check`), falling back to
`powershell -NoProfile -File scripts/check.ps1`.

Without `CHANGELOG.md`, init sets `gardenia.changelog=false` unless explicitly set via
`--param`. With no selection flags, new profiles use `agrein` and `agroute` (includes
`howhard`), plus `agcoord` on Linux or with `--with-agcoord`. Init preserves an existing
profile's gate, tools, and params unless explicitly overridden. Tracked mode saves
`gardenia.toml` by default. A profile in `[tool.gardenia]` stays in `pyproject.toml`
unless `--save-config` is explicit. Stealth profiles stay in Git’s local common directory.

### `gardenia-init-v1` JSON

The object contains `format` (`gardenia-init-v1`), `version` (Gardenia version),
`ok` and `dry_run` (booleans), `host` (host setup result or null), `repo` (repo init
result or null), and `warnings` (combined list of strings). Each completed or previewed
phase includes its ordered `actions`. A failed host command returns exit 1 and skips
repo execution. A precondition refusal returns exit 2 with `ok: false`, `error`, and
`exit_code`.

## Host tool and plugin configuration (`config.toml`)

The built-in tools and plugins can be extended or overridden per host. The path resolves as:

1. `$GARDENIA_HOST_CONFIG` (when set and non-empty), else
2. `${XDG_CONFIG_HOME}/gardenia/config.toml` (when `XDG_CONFIG_HOME` is set), else
3. on Windows: `%APPDATA%\gardenia\config.toml` (falling back to `%USERPROFILE%\AppData\Roaming\gardenia\config.toml` when `APPDATA` is unset); on POSIX: `${HOME}/.config/gardenia/config.toml`.

A missing file means built-in defaults only. Unknown keys, wrong types, duplicate names,
and unsupported sources fail with exit code `2` before any host mutation. See the
[`hotgate` example](host-vs-repo.md#custom-and-private-tools) and the
[Creating a tool guide](creating-a-tool.md).

An entry whose `name` matches a built-in (`howhard`, `agroute`, `agcoord`, `portula` tools;
`agrein`, `agcoord`, `howhard`, `agroute`, `portula` plugins) overrides only the keys it sets,
including `min_version`. Any other entry is added after the built-ins. Names use letters,
digits, `.`, `_`, and `-`, start with a letter or digit, and cannot be `gardenia`.

`agrein` is a built-in plugin with no CLI (see [Plugin-only agrein](#plugin-only-agrein-and-leftover-clis)),
so a `[[tools]]` entry named `agrein` is not an override. It defines a tool of your own that
needs an `install_target`, and `host setup` leaves its CLI in place. A host config that still
carries the old built-in override (a `[[tools]]` entry `name = "agrein"` with only `min_version`, or a
`[[plugins]]` entry with `cli = "agrein"`) fails with exit code `2` until that entry is deleted.

### `plugin_channel`

| Value | Where plugins come from |
| --- | --- |
| `"default-branch"` (default) | The default branch of each plugin's repository, which can hold changes that are not released yet. |
| `"release"` | The newest release tag of each plugin's repository. See [the release channel](#the-release-channel). |

`plugin_channel` applies to built-in and configured plugins, and `channel` in a `[[plugins]]` entry overrides it for that plugin. Any other value fails with exit code `2`. As a top-level key, it goes before the first `[[tools]]` or `[[plugins]]` table:

```toml
plugin_channel = "release"

[[plugins]]
name = "hotgate"
source = "git@github.com:<owner>/hotgate.git"
channel = "default-branch"
```

A plugin whose `source` is a local path has no release. It keeps installing from its path whatever `plugin_channel` says, and `channel = "release"` in its own entry fails with exit code `2`.

### `[[tools]]`

| Key | Required | Default | Description |
| --- | --- | --- | --- |
| `name` | yes | | Tool name. `pipx upgrade` uses it for Git and path installs, so match the distribution name. |
| `install_target` or `package` | for new tools | | Install source; set only one. There is no default, so a private name is never installed from a public index by accident. |
| `binary` | no | `name` | Executable looked up on `PATH`. `<binary> --version` must print a `MAJOR.MINOR.PATCH` version. |
| `min_version` | no | `0.0.0` | Minimum accepted version. |
| `linux_only` | no | `false` | Skip the tool on non-Linux hosts. |

Accepted install sources:

| Form | Example | Passed to the installer as |
| --- | --- | --- |
| PyPI name, optionally with extras or one version clause | `my-tool`, `my-tool[extra]>=1.0` | unchanged |
| Git over SSH or HTTPS | `git+ssh://git@github.com/<owner>/repo.git`, `git+https://...` | unchanged (`git+` is added to `ssh://` URLs and `https://...git` URLs) |
| `user@host:path` | `git@github.com:<owner>/repo.git` | `git+ssh://user@host/path` |
| GitHub `owner/repo` | `<owner>/repo` | `git+https://github.com/<owner>/repo.git` |
| Local path starting with `/`, `./`, `../`, `~/`, or a Windows drive (`C:\...`, `C:/...`), UNC (`\\server\share\...`), or backslash (`\...`, `.\...`, `..\...`, `~\...`) path | `../repo`, `C:\dev\repo` | absolute path (relative paths resolve against the config file's directory); upgrades add `--reinstall` under `uv` |

### `[[plugins]]`

| Key | Required | Default | Description |
| --- | --- | --- | --- |
| `name` | yes | | Plugin name, also its Claude Code and Codex marketplace name (`<name>@<name>`). |
| `source` | for new plugins | | Git URL (`git+ssh://`, `git+https://`, `git+file://`, `ssh://`, `https://`, `file://`, or `user@host:path`), GitHub `owner/repo`, or a local path as above. A PyPI name is rejected. |
| `clients` | no | `["codex", "claude", "agy"]` | Clients that should have the plugin. |
| `cli` | no | unset | Name of a built-in or configured tool, used for CLI-vs-plugin version drift and to refresh the plugin when `host setup` installs or upgrades that tool. A plugin without `cli`, such as the built-in `agrein` plugin, is installed and refreshed like any other and its version is never compared with a CLI. |
| `channel` | no | [`plugin_channel`](#plugin_channel) | `"default-branch"` or `"release"`, for this plugin only. |
| `host_snippet` | no | `false` | Keep the plugin's snippet block in each listed client's [user-level instructions](#host-snippets). |
| `params` | no | `{}` | Values for the plugin's [typed parameters](#typed-plugin-parameters) in that host block, as a `[plugins.params]` table after the entry. Repository blocks never use them. |

From the default branch or a local path, `claude` and `codex` receive `source` with any `git+` prefix removed. `agy` installs local directories and GitHub `owner/repo` or bare `https://github.com/<owner>/<repo>` URLs directly. Other Git URLs, including `.git` URLs, are shallow-cloned into a temporary directory for installation. On refresh the clone completes before the existing plugin is uninstalled, and the checkout is removed afterward. Dry runs only plan these commands. When reporting manual remediation commands (`install` / `upgrade` findings and failed-step recovery), gardenia formats POSIX shell commands on POSIX hosts and PowerShell commands (with single-quoted arguments and `try` / `finally` staging for `agy`) on Windows.

### `AGENTS.snippet.md` resolution

For a repository tool or an active built-in plugin, `gardenia` reads
`<plugin_root>/AGENTS.snippet.md` from the configured plugin of the same name. It never
runs the tool's own binary.

| Client | Installed plugin root |
| --- | --- |
| `codex` | The directory `$CODEX_HOME/plugins/cache/<marketplace>/<name>/<version>/` (`CODEX_HOME` defaults to `~/.codex`, or `%USERPROFILE%\.codex` on Windows) for the `<name>@<name>` entry that `codex plugin list --json --disable remote_plugin` reports (or the plain `codex plugin list --json`, when the first command exits non-zero), when it exists. The marketplace and the version must each be one path component (not empty, `.`, or `..`, and without `/` or `\`); otherwise nothing is read. A relative `CODEX_HOME` is resolved against the directory `gardenia` runs in, so the path it reports is absolute. |
| `claude` | `installPath` from `claude plugin list --json`, or its `readFromFolder` when that is in gardenia's checkout of [a release](#the-release-channel). |
| `agy` | `path` from `agy plugin list --json`. |

Among installed copies that ship the file, the highest version wins; ties follow the order
`codex`, `claude`, `agy`. When none provides it, a plugin whose `source` is a local
directory is read from that directory. When neither exists, a built-in plugin (`agrein`,
`agroute`, `howhard`, `agcoord`) falls back to the verbatim copy of its snippet shipped
inside `gardenia`, so an offline host stamps the same block every time. A snippet file
that exists but is invalid is reported instead of replaced by the fallback.

### Host snippets

```toml
[[plugins]]
name = "house-rules"
source = "git@github.com:<owner>/house-rules.git"
clients = ["codex", "claude", "agy"]
host_snippet = true

[plugins.params]        # optional; belongs to the [[plugins]] entry above it
profile = "strict"
```

With `host_snippet = true`, `gardenia host setup` renders the plugin's
[`AGENTS.snippet.md`](#agentssnippetmd-resolution), substitutes `params`, and keeps the result
between `<!-- <name>:begin -->` and `<!-- <name>:end -->` in a file that every session on the
workstation reads:

| Client | File |
| --- | --- |
| `codex` | `$CODEX_HOME/AGENTS.md` (`CODEX_HOME` defaults to `~/.codex`, or `%USERPROFILE%\.codex` on Windows) |
| `claude` | `$CLAUDE_CONFIG_DIR/CLAUDE.md` (`CLAUDE_CONFIG_DIR` defaults to `~/.claude`, or `%USERPROFILE%\.claude` on Windows) |
| `agy` | `rules/AGENTS.md` under the installed plugin's `path` from `agy plugin list --json` |

- A block is written only for a client that lists the plugin as installed, enabled or not. Blocks are
  written after the plugin steps, and not at all when one of those steps failed.
- Only the block changes. Text around it, the file's CRLF line ends and permissions, and a symbolic
  link to the file are kept. A missing file is created with just the block.
- Malformed markers are reported and the file is left as it is.
- Setup refuses a file that leads to an `AGENTS.md` or `CLAUDE.md` at the root of a Git repository,
  so a host block never reaches a repository's own instructions. `repo init` and `repo check` ignore
  `host_snippet`.
- `params` must satisfy the plugin's `gardenia.plugin.toml`; a plugin without one takes none. A wrong
  type in `config.toml` is exit `2` for every command that reads it. A value the installed plugin
  rejects is an `error` in `host check`, and `host setup` exits `2` before changing anything. When the
  same run installs or updates that plugin, setup checks the new copy afterwards and fails the block
  (exit `1`) instead.
- To remove a block, set `host_snippet = false` (or take the client out of `clients`) and run
  `gardenia host setup`. Only plugins with a `[[plugins]]` entry are looked at, so do this before
  deleting an entry: afterwards its block is yours to delete.
- An Antigravity install replaces the plugin's directory. When the new copy has no `rules/AGENTS.md`,
  setup puts back the text that was around the block; when it ships one, that file replaces the old
  text. Keep your own rules outside plugin directories.
- Codex reads `AGENTS.override.md` in the same directory instead of `AGENTS.md` when that file exists;
  `gardenia` writes and checks only `AGENTS.md`.

### Typed plugin parameters

A plugin can accept per-repository arguments without `gardenia` knowing what they mean. It
declares them in an optional `<plugin_root>/gardenia.plugin.toml`, and each repository sets
values in `[params.<plugin>]`.

```toml
# <plugin_root>/gardenia.plugin.toml
[params.command]
type = "str"
required = true

[params.level]
type = "int"
default = 1
choices = [1, 2, 3]

[params.paths]
type = "list[str]"
default = ["src"]
```

| Schema key | Required | Description |
| --- | --- | --- |
| `type` | yes | `"bool"`, `"int"`, `"float"`, `"str"`, or `"list[str]"`. |
| `required` | no | Boolean, default `false`. |
| `default` | no | A value of `type`. Not allowed when `required = true`. |
| `choices` | no | Non-empty list of allowed values; `"str"` and `"int"` only. A `default` must be one of them. |

Parameter names use letters, digits, `_`, and `-`, and start with a letter or digit. The
manifest accepts no other top-level keys. A plugin with no manifest, or with one that
declares nothing, accepts no parameters.

**Where the schema comes from.** It is read from the same plugin root as the
[snippet](#agentssnippetmd-resolution), so a newer installed copy without a manifest declares
no parameters. When no root ships a snippet, the most preferred root that ships a manifest
supplies the schema. A built-in plugin with neither uses the manifest shipped inside
`gardenia`; none of `agrein`, `agroute`, `howhard`, or `agcoord` declares parameters there.
An invalid installed manifest is handled like an invalid snippet: `repo init` leaves the
block unchanged, warns, and lists the plugin in `unresolved_tools`, while `gardenia check`
and `repos check` report a `host` error for its block.

**Setting values.** Use `[params.<plugin>]` in `gardenia.toml`, `[tool.gardenia.params.<plugin>]`
in `pyproject.toml`, or the same table in a stealth profile. Quote a plugin name that
contains a dot (`[params."acme.gate"]`). The repeatable
`--param <plugin>.<key>=<value>` flag on `repo init` and `repo render` merges over the
profile one key at a time; a repeated key takes its last value. The key is everything
after the last `.` before the first `=`. A `str` parameter takes the value verbatim. Every
other type needs a TOML literal (JSON arrays of strings qualify):

```sh
gardenia repo init --tool hotgate --save-config \
  --param "hotgate.command=make check" \
  --param hotgate.level=2 \
  --param 'hotgate.paths=["src", "tests"]' \
  --param gardenia.changelog=false
```

Only explicit values are saved; defaults stay in the schema. As with other profile flags,
add `--save-config` (or use a stealth profile) to persist them.

**Validation.** `params` are accepted for `gardenia`, active built-in plugins, and declared
`tools`. `repo init` and `repo render` exit `2`, writing nothing, on any other plugin name
(including an inactive built-in), an unknown parameter, a missing required parameter, a
wrong type (a boolean is not an `int` or `float`; an integer is a valid `float`; `nan` and
`inf` are rejected), or a value outside `choices`. `repo check` reports the same problems
as `"scope": "repo"` errors with component `params:<plugin>`. Errors that need no schema
from the host, such as an invalid `[params.gardenia]` value or an unsupported value type,
make the whole profile invalid (component `gardenia-config`).

When this host cannot determine a plugin's schema (a custom plugin that is not configured
or installed, an invalid installed manifest, or an unreadable host `config.toml`), its
params are not validated: `repo check` adds an `info` finding that never fails the check,
and `repo init` / `repo render` add a warning. `--param` then keeps a value that parses as
a supported TOML literal typed, and treats anything else as a string. CI without a private
plugin therefore still passes.

**Substitution.** When a plugin declares parameters, stamping its `AGENTS.snippet.md`
replaces each exact `{{<key>}}` placeholder for a declared key with the explicit value or
default. Booleans render as `true` / `false`, lists are joined with `, `, and a declared
key with neither value nor default renders as empty text. Substitution is a single pass.
Undeclared names, spaced forms such as `{{ key }}`, and every placeholder in a plugin that
declares no parameters stay verbatim. A result that is empty or contains a block marker is
rejected as a `params:<plugin>` error. `gardenia check` and `repos check` compare committed
blocks against the substituted text.

#### Built-in `[params.gardenia]`

These shape the managed `gardenia` block:

| Parameter | Type | Default | Effect when `false` |
| --- | --- | --- | --- |
| `changelog` | `bool` | `true` | The block asks for canonical docs without a `CHANGELOG.md` entry, and `CHANGELOG.md` is no longer a documentation-exempt path. |
| `docs_exemption` | `bool` | `true` | The block omits the documentation-only exemption, and `repos upgrade` treats no regular documentation change as exempt (pure managed-block policy syncs of `AGENTS.md` / `CLAUDE.md` remain exempt via `policy_sync`). |

### Managed `AGENTS.md` blocks

`gardenia` owns one `<!-- gardenia:begin --> ... <!-- gardenia:end -->` block plus one
sibling `<!-- <name>:begin --> ... <!-- <name>:end -->` block per active plugin or tool:

| Block | Present when | Content |
| --- | --- | --- |
| `gardenia` | always (outside stealth mode) | Rendered from the repository profile alone: canonical docs and optional `CHANGELOG.md` entries (`[params.gardenia] changelog`), hermetic test isolation, the documentation-only exemption (`[params.gardenia] docs_exemption`), the direct merge-gate fallback (`gate`, emitted only when `agcoord` is absent from `tools`), and public-repository privacy guardrails. |
| `agrein`, `agroute`, `howhard`, `agcoord` | listed in `tools` | The plugin's `AGENTS.snippet.md`, with an offline built-in fallback. |
| `<tool>` | listed in `tools` | The tool plugin's `AGENTS.snippet.md` (no built-in fallback). |

The default selection is `["agrein", "agroute", "agcoord"]` (or `["agrein", "agroute"]`
when `repo init`, `repo render`, or `repo check` evaluates an unconfigured repository on
Windows; `repo render` outside a Git repository keeps `["agrein", "agroute", "agcoord"]`).
Explicit `tools` replaces that list, including `tools = []`. Names must be unique, and `agroute` and `howhard`
cannot be selected together because `agroute` already wraps `howhard`. Sibling names
follow the list order. Tool usage, CLI flags, procedures, and workflow or
release-readiness rules (issue tracking, isolated worktrees, failing-test-first bug
fixes, live approvals, and release milestones) live in the installed workflow plugin's
and tool plugins' skills. Gate resource claims belong in `agcoord.toml`.

The `portula` plugin ships no `AGENTS.snippet.md`, so it has no block and is not in the
default selection: it is a host-level tool only. Listing it in `tools` asks for a block that
no host can stamp, which `repo check` reports as an error like any other custom name.

When `agcoord` is in `tools`, the `gardenia` block omits the direct gate bullet because the
`agcoord` sibling block owns `agc run` and `agc land` (with no automatic fallback to a
direct gate when `agc` is missing or unavailable).

When `agcoord` is absent from `tools`, the `gardenia` block emits the configured `gate`:

```markdown
- Run `bash scripts/check` before every merge, and merge via the forge only after it passes.
```

## `gardenia host check`

Read-only workstation inspection. Never mutates files, installs packages, or starts
daemons.

```sh
gardenia host check [--clients codex,claude,agy] [--with-agcoord] [--strict] [--json]
```

| Flag | Description |
| --- | --- |
| `--clients LIST` | Comma-separated subset of `codex`, `claude`, `agy` (default: auto-detect clients on `PATH`). |
| `--with-agcoord` | Inspect `agc` and its broker even on non-Linux platforms (otherwise skipped as `platform-unsupported`). |
| `--strict` | Exit `1` on warnings (such as CLI-vs-plugin version drift) as well as errors. |
| `--json` | Emit `gardenia-check-v1` JSON output. |

Checks performed (items 1, 4, 5, 7, and 8 also cover [configured tools and
plugins](#host-tool-and-plugin-configuration-configtoml), each plugin only for its listed
`clients`):

1. Host CLIs on `PATH`: `howhard` (`>= 7.3.3`), `agr` (`>= 0.18.1`), `portula` (`>= 0.4.0`)
   on Linux and Windows (skipped on macOS), and `agc` (`>= 0.10.0`) on Linux (or with
   `--with-agcoord`). An `agrein` CLI is not expected any more: one found on
   `PATH` is a [leftover](#plugin-only-agrein-and-leftover-clis), reported as a `warning`
   (component `agrein`) that names the clients, and the scope and project of a project-scoped
   copy, whose installed agrein plugin still runs it and the command that deals with them
   (a `gardenia host setup` run, or a `claude plugin` or `codex plugin` command for a copy
   setup does not refresh), unless a host config defines a tool of that name.
2. Platform terminal multiplexer (`host.multiplexer`, component `multiplexer`) whenever
   `portula` applies on the host platform:
   - On Linux: requires `tmux` on `PATH`; missing `tmux` emits a `host`-scope `error`.
   - On Windows: requires native `zellij >= 0.44.0` on `PATH` (probed via `zellij --version`
     with no fallback multiplexer); missing, unreadable, or `< 0.44.0` `zellij` emits a
     `host`-scope `error` with actionable Windows remediation.
   - On macOS (`darwin`) or whenever `portula` does not apply (for example when overridden to
     `linux_only = true` on Windows): reported as `status: "skipped"`,
     `reason: "platform-unsupported"` with zero findings.
3. Linux `agcoord` broker status via `agc --json list --limit 1` (`30s` timeout),
   classifying `resource_bindings` into `cgroup-v2` (enforced) vs. `admission-only`
   (user mode) and distinguishing probe timeouts (`reason: "timeout"`, non-destructive
   `agc --json list --limit 1` remediation) from missing or stopped brokers. The broker
   version (`host.broker.version`) comes from the broker executable named by
   `agc --json host config` (`<path> identity --json`); a client and broker on different
   minor release lines are an error (`reason: "version-mismatch"`), because the client
   refuses such a broker and every `agc` command fails. The remediation names the
   reinstall command for the host's installer (`uv`, or `pipx` when `uv` is absent).
4. User-scoped plugins (`agrein`, `agcoord`, `howhard`, `agroute`, `portula`) per target client:
   - `agy`: `agy plugin list --json`.
   - `claude`: `claude plugin list --json`.
   - `codex`: `codex plugin list --json --disable remote_plugin`, the `<pkg>@<pkg>` entry of its `installed` list. Its
     version is the one Codex reports. Codex is inspected only while `codex` is on `PATH`, as the
     other clients are.
   - The Codex command runs with `--disable remote_plugin`, which turns off OpenAI's remote plugin catalog for that command. If Codex exits non-zero for it, `codex plugin list --json` runs once instead, and a timeout is not retried. Plugins that exist only in that catalog are not seen; see [client interface limitations](#client-interface-limitations).
   - Each client's plugin list command has a 30-second timeout, and every other probe keeps its 5-second timeout. On [the release channel](#the-release-channel), a client's marketplace list has 30 seconds too, and each attempt to read a repository's tags has 15 seconds.
   - A plugin whose hooks run a CLI that is skipped as `platform-unsupported` is not
     expected: its entry in `host.clients.<client>.plugins` carries `"status": "skipped"`
     and `"reason": "platform-unsupported"`, and it is never reported as missing, disabled, or
     drifted. Only the `portula` plugin is one (see [portula](#portula)).
5. CLI-vs-plugin version drift (`howhard`, `agroute`, `agcoord`, `portula`) and
   disabled/missing plugins. The `agrein` plugin has no CLI, so its version is not compared
   with one. A plugin on [the release channel](#the-release-channel) is compared with its release
   instead of with its CLI.
6. Host `agroute` reserve configuration at `${XDG_CONFIG_HOME:-~/.config}/agroute/config.toml`
   (on Windows, `%APPDATA%\agroute\config.toml`, falling back to
   `%USERPROFILE%\AppData\Roaming\agroute\config.toml`; overridden by `AGROUTE_USER_CONFIG`
   then `XDG_CONFIG_HOME`): TOML syntax, numeric bounds, and per-agent
   summary (`plan`, `enabled`, `host_reserve_pct`, `host_reserve_credit_usd`,
   `min_remaining_credit_usd`, `max_session_used_pct`, `max_weekly_used_pct`,
   `max_tier_used_pct`).
7. The channel of each plugin and, on [the release channel](#the-release-channel), the tag it should be at. A
   `warning` names an installed copy whose version is not the one of that tag, or that still comes from the other
   channel, and says how to fix it. When the tag is unknown, a `warning` with component `plugin:<name>` gives the
   reason, and the plugin is not reported as up to date.
8. The [host snippet](#host-snippets) block of each plugin with its own `[[plugins]]` entry, under component
   `host-snippet:<client>:<plugin>`: an `error` when it is missing, its markers are malformed, or it cannot be
   rendered or read, and a `warning` when it has drifted or is left over although `host_snippet` is off.

## `gardenia host setup`

Idempotent workstation bootstrapper and upgrader. Validates all safety preconditions
before executing any mutation.

```sh
gardenia host setup \
  [--clients codex,claude,agy] \
  [--installer auto|uv|pipx] \
  [--broker auto|user|enforced|skip] \
  [--force-broker] \
  [--upgrade] \
  [--reserve-pct FLOAT] \
  [--host-reserve-credit FLOAT] \
  [--min-remaining-credit FLOAT] \
  [--overwrite-config] \
  [--with-agcoord] \
  [--dry-run] \
  [--json]
```

| Flag | Description |
| --- | --- |
| `--clients LIST` | Comma-separated clients to configure (default: detected clients on `PATH`). |
| `--installer MODE` | `auto` (prefers `uv`, falls back to `pipx`), `uv`, or `pipx`. |
| `--broker MODE` | `auto` (preserves active `cgroup-v2` enforced broker; installs user broker only when confirmed missing/stopped; refuses with exit `2` if broker probe times out unless `--force-broker`), `user` (refuses with exit `2` if enforced broker active or probe times out unless `--force-broker`), `enforced` (`agc host install --download` or `upgrade --download`; refuses with exit `2` if probe times out unless `--force-broker`), or `skip`. |
| `--force-broker` | Allow `--broker user` over an active `cgroup-v2` enforced broker, or override broker mutation refusal when the `agc --json list --limit 1` probe times out. |
| `--upgrade` | Upgrade already-installed CLIs and refresh plugins across target clients. The `agcoord` client stays on the [running broker's minor line](#agcoord-client-and-broker-release-line) unless the same run upgrades the broker. |
| `--reserve-pct FLOAT` | Write `host_reserve_pct` (`0..100`) for `codex`, `claude`, and `agy` in `~/.config/agroute/config.toml` (Windows: `%APPDATA%\agroute\config.toml`). |
| `--host-reserve-credit FLOAT` | Write `host_reserve_credit_usd` (`>= 0`) for each agent. |
| `--min-remaining-credit FLOAT` | Write `min_remaining_credit_usd` (`>= 0`) for each agent. |
| `--overwrite-config` | Permit replacing an existing `agroute` user `config.toml`. |
| `--dry-run` | Return the ordered action plan without executing commands or writing files. |
| `--json` | Emit structured JSON result including the ordered `actions` list. |

Without `--upgrade`, setup still installs missing CLIs, upgrades CLIs below their minimum
version, and refreshes an installed plugin when its version differs from its linked CLI or
when the same run installs or upgrades that CLI. `--dry-run` plans the same refreshes. A plugin on
[the release channel](#the-release-channel) follows its release instead.

Setup manages one Claude Code copy of a plugin: `<plugin>@<plugin>` in the user scope. It leaves that copy disabled when the user disabled it, refreshes it under `--upgrade`, and installs it when no copy of the plugin is listed. `gardenia` reads one listed copy of a plugin, chosen by the id `<plugin>@<plugin>` first, then the user scope, then an enabled copy. When that copy is not `<plugin>@<plugin>` in the user scope (for example a `project` or `local` copy, or a copy from another marketplace such as `<plugin>@fork`), setup plans no install, no update, and no enable for the plugin, and its plan carries one `skip` action that names that copy's id, scope, and version and says that setup manages only `<plugin>@<plugin>` in the user scope. When the user-scoped `<plugin>@<plugin>` copy is listed beside another copy, setup plans it as usual and adds no action for the other copy.

Setup also stamps, refreshes, or removes [host snippet](#host-snippets) blocks, after the plugin steps.

Setup leaves installed plugins disabled on every client, with and without `--upgrade`. Claude Code updates preserve that state. When an Antigravity refresh uninstalls and reinstalls a disabled plugin, setup runs `agy plugin disable <plugin>` afterward; an install over the existing copy preserves the state itself. Codex cannot install another version while keeping a plugin disabled, so setup skips its refresh and says why, naming `codex plugin add <plugin>@<plugin>` to enable and update it. When there is nothing else to do, the plugin gets one `skip` that says it is disabled and was left that way. Missing plugins are still installed and enabled. `host check` reports a disabled plugin and names the client's command to enable it: `claude plugin enable <plugin>@<plugin> --scope user`, `agy plugin enable <plugin>`, or `codex plugin add <plugin>@<plugin>` (which also updates it from its registered marketplace).

Gardenia reads user plugin state and runs client plugin steps outside any project, from `/` on POSIX or the drive root on Windows, on every channel. Project settings therefore neither change the plan or report nor get edited. Steps that install, upgrade, or remove a CLI, or set up the broker, keep the caller's directory.

When a client's plugin list cannot be read (the command fails or times out, or its output is malformed), setup plans no plugin command for that client. Each managed plugin gets a `skip` action that says its state is unknown and names the command that shows why, for example `Run 'claude plugin list --json' to see why.` A readable list with no plugins still gets its installs. This holds with and without `--upgrade`, and for any `--clients` subset. A leftover agrein CLI is kept as well.

### The release channel

A plugin on the release channel ([`plugin_channel`](#plugin_channel), or `channel` in its own entry) runs the newest release of its repository. Every `gardenia host setup` brings it there, with and without `--upgrade`. A plugin with a linked CLI does not pass that CLI, though, and without `--upgrade` setup leaves an installed CLI as it is unless it is below its minimum version. Such a plugin gets a new release from the `--upgrade` that upgrades its CLI.

**Which release.** Setup and `host check` read the repository's tags with `git ls-remote --tags`. Only `vMAJOR.MINOR.PATCH` tags count, and they are compared as versions: `v0.10.0` is newer than `v0.9.0`. A plugin with a linked `cli` gets the newest release that is not above the version of that CLI on this host, so a CLI that is held back, such as `agc` on [the broker's minor line](#agcoord-client-and-broker-release-line), holds its plugin back too. A CLI at `0.10.0.dev1` is below `v0.10.0`. When a run installs or upgrades the CLI, it chooses the release after that step; a `--dry-run` names the newest release that the CLI can reach and says that the choice comes later. A CLI that is skipped as `platform-unsupported` holds nothing back.

**When the release is unknown.** Git gets three attempts of at most 15 seconds each, with pauses of 1 and 2 seconds and its own prompts turned off. If all of them fail, setup plans a `skip` that names the plugin, the address, and the reason, and leaves the installed copy as it is. It does the same when the repository has no release tag, when the linked CLI is missing or its version cannot be read, and when every release is above that CLI. It never installs the default branch instead. A GitHub `owner/repo` source is read over HTTPS; if Git reaches the repository only over SSH, use its `git@github.com:<owner>/<repo>.git` form as the `source`.

**How a client gets it.** Gardenia keeps one checkout for each such plugin, `${XDG_DATA_HOME:-~/.local/share}/gardenia/releases/<name>/` (on Windows, `%LOCALAPPDATA%\gardenia\releases\<name>\`, falling back to `%USERPROFILE%\AppData\Local\gardenia\releases\<name>\`; an absolute `XDG_DATA_HOME` overrides), and every client installs from that directory. Setup fetches exactly the tag, also with three attempts, and checks that the clients can use it. Two renames then put the new checkout in the place of the old one. All of that happens before any plugin step. If it fails, setup skips the plugin with the reason, and nothing has been removed or replaced. The plugin is still `<name>@<name>`, from the marketplace file in its own repository.

**Which releases the clients can use.** Claude Code reads `.claude-plugin/marketplace.json` in the release. Codex reads `.agents/plugins/marketplace.json`, or `.claude-plugin/marketplace.json` when that one does not exist. The file has to give the marketplace the name of the plugin, and name a directory inside the release as the `source` of the plugin. A `source` that leads elsewhere, such as to another repository, would not install what was tagged. Claude Code and Codex then install the release on trial, in an empty temporary directory instead of in your own configuration. When a trial can judge a release and refuses it, setup keeps the working release. Before a switch or first install, it also tries the final checkout directory before removing anything. A release has to serve every client on `PATH` that should have the plugin, also one that `--clients` leaves out, because all of them read the same checkout. A refusal of the staged release keeps the old checkout; a refusal of the final directory leaves the fetched checkout in place. In either case setup skips the plugin before removal and names the client and its reason. To go on without that client, leave it out of `clients` in the plugin's [`[[plugins]]`](#plugins) entry. Setup tries a release after it has fetched it, so `--dry-run` does not show such a skip. [Trial installs](#client-interface-limitations) have a few limits.

| Client | First install | Newer release | Switch from the default branch |
| --- | --- | --- | --- |
| Claude Code | `claude plugin marketplace add <directory>`, `claude plugin install <name>@<name> --scope user` | `claude plugin marketplace update <name>`, `claude plugin update <name>@<name> --scope user` | `claude plugin marketplace remove <name>`, then a first install |
| Codex | `codex plugin marketplace add <directory>`, `codex plugin add <name>@<name>` | `codex plugin add <name>@<name>` | `codex plugin remove <name>@<name>`, `codex plugin marketplace remove <name>`, then a first install |
| Antigravity | `agy plugin install <directory>` | the same | the same |

- A copy that is newer than its release moves down to it, for example after its CLI was downgraded.
- A changed `source`, and a tag that was moved to another commit, is a new release like any other, also when the version stays the same.
- When a plugin is in a subdirectory of its repository, the copies in Codex and Antigravity do not say which release they are from. Codex then keeps its copy after such a change, as long as the version is the same, until `gardenia host setup --upgrade`. Antigravity gets the plugin again on every run, and goes back to the default branch only with `--upgrade`.
- When the files of a release carry another version than its tag, `host check` says so, and every setup installs the release again.
- Claude Code reads the plugin from the checkout in place. A new release takes effect when a session starts or runs `/reload-plugins`, also when `--clients` left Claude Code out of that setup. Claude Code does not install Node.js packages for such a plugin.
- Keep the directory while a client uses it. Without it, Claude Code cannot load the plugin, and Codex cannot list any plugin at all. For a plugin on the release channel, `gardenia host setup` fetches it again; for Codex, run it twice. For a plugin that has left the channel, run `codex plugin marketplace remove <name>` before setup.
- The path is part of what a client has registered. Put the plugins back on the default branch before you change `XDG_DATA_HOME`. Gardenia treats a directory under the old value as a source of your own. A path that is a symbolic link to the checkout counts as the checkout.
- The directory stays when you leave the release channel, and while it is there, setup and `host check` still read the marketplace lists of Claude Code and Codex. You can delete it once no client uses it. Without any such directory, the host behaves as one that never opted in.

**Switching an installed plugin.** The first setup after a plugin's channel changed switches the installed copy, in either direction. In Claude Code and Codex it removes the registered marketplace, adds the wanted one, and installs the plugin again. Later runs remove nothing.

- With its marketplace, Claude Code uninstalls the plugin and deletes the plugin's saved options and data. The plan and `--dry-run` say so.
- A plugin that is disabled in Claude Code or Antigravity stays disabled through the switch. Later runs leave it disabled too. Codex has no command that installs another copy and keeps a plugin disabled. Setup therefore skips refreshes of a disabled Codex plugin, including switches and new releases. Setup and `host check` name `codex plugin add <plugin>@<plugin>` to enable and update it from its registered marketplace; run setup afterward to finish a channel switch.
- Setup skips the switch, and names what to uninstall first, when removing the marketplace would also remove something that setup does not manage: a Claude Code copy in another scope or project, or another plugin from the same marketplace.
- Before a switch to the default branch or a local path removes anything, setup checks that Git can read the source, or that the directory exists.
- When a step for a plugin fails, setup exits with `1`, and the action lists the commands that are left for that plugin. If they include `claude plugin disable` or `agy plugin disable`, run what is left to restore the disabled state. The message warns that another `gardenia host setup` would leave the plugin enabled, because it cannot know the earlier state. Otherwise, the message offers another setup run or the remaining commands. If a failed switch left the plugin disabled, `host check` names the client's enable command.
- A client can refuse a source every time, for example when an administrator allows only certain marketplaces, or when Git can read an address whose form the client does not accept. A trial can detect a refusal when its temporary directories and source are allowed; otherwise setup proceeds with the existing release checks. On the way back to the default branch or a local path, the step fails after the removal. Then set the channel back and run `gardenia host setup`.

### portula

`portula` requires the `agroute` (`agr`) and `howhard` CLIs and both plugins on every
client that runs its plugin. When narrowing either companion's `clients`, narrow
`portula` to the same clients or a subset. Gardenia rejects incompatible coverage
when loading the host configuration, even for a check restricted by `--clients`.

In `host check --json`, each `host.clis.<name>.requires_tools` and
`host.clients.<client>.plugins.<name>.requires_plugins` lists the built-in
dependencies. These arrays are read-only. A companion finding names the dependent
and retains the repair command and severity. See [companion checks](companions.md).

`portula` takes over coordinator continuity and is part of the default stack. Setup installs
its CLI (`>= 0.4.0`, Linux and Windows) with the selected installer, and its plugin on every
target client: from the `portula` marketplace as `portula@portula` on Codex and Claude Code,
and from the GitHub repository on Antigravity. The plugin version equals the CLI version, so a
drifted plugin is refreshed like the `howhard` or `agcoord` plugin. `--with-agcoord` does not
affect `portula`. On macOS (`darwin`), or if overridden to `linux_only = true` on a non-Linux
host, the CLI is skipped as `platform-unsupported`, and so is its plugin on every client,
because the plugin's hooks run `portula`: the plan has a `skip` action per client that names
the reason and installs nothing, and `gardenia host check` reports the plugin as skipped
instead of missing. Whenever `portula` applies, `gardenia host check` also verifies the
platform terminal multiplexer (`tmux` on Linux, native `zellij >= 0.44.0` on Windows with no
fallback multiplexer, reported in `host.multiplexer` and failing with a `host`-scope `error`
when missing, unreadable, or below minimum); `gardenia` checks but does not install the
multiplexer. Because `portula` applies on both Linux and Windows, narrowing `agroute` or
`howhard` to `linux_only = true` is rejected unless `portula` is also set to
`linux_only = true`.

### Plugin-only agrein and leftover CLIs

`agrein` is plugin-only from 0.9.0: skills, an `AGENTS.snippet.md`, and plugin manifests, with
no `agrein` command. The agrein plugin is installed and refreshed like any other plugin, and
its version is never compared with a CLI. An `agrein` CLI from 0.8.0 or earlier is a leftover,
and `gardenia host setup` removes it so that `agrein coord` cannot start a second coordinator
beside `portula`, but only once no installed agrein plugin still runs it:

- Setup looks for `agrein` on `PATH` and asks both `uv` and `pipx` (`uv tool list`,
  `pipx list --json`, regardless of `--installer`) whether they installed it.
- An installed agrein 0.8.0 plugin runs `agrein hook` on every session start, and fails once
  the CLI is gone. Setup therefore plans the removal only when **every installed copy of the
  agrein plugin, on every client that can be read, in every scope (`user`, `project`, and
  `local`) and from every marketplace, enabled or disabled,** either gets refreshed earlier in
  the same run or already runs a plugin-only version (0.9.0 or later). A client without the
  plugin does not matter. A copy whose version is older, missing, or not a recognizable version
  counts as still running the CLI, and so does a client whose plugin list cannot be read.
- Setup reads every client found on `PATH`, not only the `--clients` selection, each through its
  own `plugin list --json`. Every installed `agrein@<marketplace>` entry that Codex lists, enabled
  or not, is a copy, at the version Codex reports, or at an unknown version, which counts as older,
  when it reports none. A client whose command is not on `PATH`, Codex included, is not inspected,
  so its copies are not counted and do not keep the CLI.
  `claude plugin list --json` reports every installation, with the project of a `project` or
  `local` copy, so a copy that only another project uses counts as well (see the
  [limitations](#client-interface-limitations)).
- Setup refreshes only `agrein@agrein`, and on Claude Code only its user scope:
  `claude plugin update agrein@agrein --scope user`. A target client's older agrein plugin is
  refreshed first even without `--upgrade`, while a plugin-only one is left alone unless
  `--upgrade` is given. The exception is a client that the agrein
  [`[[plugins]]` entry](#host-tool-and-plugin-configuration-configtoml) in the host config
  leaves out of its `clients`. A failed refresh stops the run, so the CLI stays. It stays too when
  setup skips an older agrein plugin on [the release channel](#the-release-channel), or when
  a disabled Codex copy cannot be refreshed. Enable that copy with `codex plugin add agrein@agrein`
  before running setup again.
- Setup never touches a copy it does not refresh: on Claude Code, a copy outside the `user` scope
  (`project`, `local`, `managed`, or any other scope, and a copy that lists no scope, which is
  never taken for a user-scoped one), and on Claude Code and Codex, a copy installed from another
  marketplace (`agrein@<marketplace>`). While one is older than 0.9.0, unversioned, or has a
  version that cannot be read, setup keeps the CLI. The `skip` action and the `host check`
  remediation name the copy with its scope, version, and project path where Claude Code reports
  them, and its `agrein@<marketplace>` id where that is not `agrein@agrein`, and give the command
  to run. On Claude Code, run it in the project that owns the copy: either
  `claude plugin update agrein@agrein --scope project` or
  `claude plugin uninstall agrein@agrein --scope project` (`--scope local` for a local copy). On
  Codex, run `codex plugin marketplace upgrade <marketplace>` and then
  `codex plugin add agrein@<marketplace>`, or run `codex plugin remove agrein@<marketplace>`.
  Then run `gardenia host setup` again.
- Otherwise setup keeps the CLI and plans a `skip` action for it that names each client with
  the scope, version, and project of the copies that still run it. A client left out of
  `--clients` needs `gardenia host setup --upgrade --clients <client>`. A client whose agrein
  plugin the host config does not manage (a `[[plugins]]` entry for `agrein` whose `clients` leave
  it out) cannot be refreshed by setup at all: update or uninstall the plugin there yourself, or
  add the client to `clients`. A client that is not on `PATH` is not inspected, so an old agrein
  plugin there does not keep the CLI. Put the client on `PATH` before the run to have it checked;
  for Codex, see [client interface limitations](#client-interface-limitations). Once no installed
  copy runs the CLI, the next `gardenia host setup` removes it.
- The removal runs `uv tool uninstall agrein`, `pipx uninstall agrein`, or both when both list
  the CLI, as the last step of the plan. `--dry-run` shows the refreshes and the removal, or the
  kept CLI, without running anything.
- When neither lists it, setup leaves the file and says where it is. Remove it with the tool
  that installed it, once no installed agrein plugin runs it.
- A host config `[[tools]]` entry named `agrein` means you manage that CLI yourself: it is
  checked like any tool, and never removed.

`gardenia host check` reports the same assessment in its `warning` (component `agrein`) and in
`host.leftover_clis.agrein.plugins`, which lists every installed copy with its scope, so it shows a
left-out client even under `--clients`.

Without the CLI, a stale 0.8.0 plugin is no longer detected as drifted, so refresh it with
`gardenia host setup --upgrade`.

### AGCoord client and broker release line

The `agc` client refuses a broker on a different minor release line, so `gardenia host
setup` never leaves the two on different lines:

- When the run installs or upgrades the broker (`--broker enforced`, `--broker user`, or
  a user-mode broker refreshed under `--broker auto`), the client is upgraded freely and
  the broker follows it in the same run. `gardenia host setup --upgrade --broker enforced`
  is the command that moves the client and a managed `cgroup-v2` broker to a newer line
  together.
- When the run leaves the broker in place (an enforced broker preserved under
  `--broker auto`, or `--broker skip`), the client is installed or upgraded only within
  the broker's minor line, for example
  `uv tool install --upgrade 'agcoord>=0.14.0,<0.15.0'` for a `0.14.0` broker (with
  `pipx`: `pipx install --force 'agcoord>=0.14.0,<0.15.0'`). The planned action names
  both versions.
- A client already on another line than the broker is returned to the broker's line,
  even without `--upgrade`, and the broker is left untouched.
- Setup refuses with exit `2` before any mutation, naming both versions and the command
  above, when the client cannot be kept on the broker's line: the configured
  `min_version` lies on a newer line, or the client needs a change and its install
  target is not a bare PyPI name (a Git URL, a local path, or a name with extras or a
  version clause). A healthy client with such a target that is already on the broker's
  line is left untouched instead.

When the broker version cannot be read (`agc --json host config` fails or names no
executable, or the executable does not answer `identity --json`), setup does not upgrade
the client freely while the broker stays in place:

- The client is held to its own current minor line instead. A broker the client reaches
  is proven to be on that line, and an unidentified broker is at least not moved away
  from.
- A client that refuses the broker still names the broker's version in its refusal, and
  setup uses that version.
- When the installed client's version is unknown as well, setup refuses with exit `2`.
- A client that is not installed is installed without a constraint, because no broker can
  be identified without it; if that leaves it on another line than an existing broker,
  `gardenia host check` reports the mismatch and the next `gardenia host setup` returns
  the client to the broker's line.

While the client cannot reach a broker on another line, the broker's enforcement mode is
taken from `agc --json host config` (`native_broker.managed_service` and `cgroup-v2`
`bindings`), so `--broker enforced --upgrade` still runs `agc host upgrade --download`
and `--broker user` is still refused over an enforced broker. If the mode cannot be
determined either, `--broker user` is refused with exit `2` unless `--force-broker` is
passed.

The broker version is read from the installed broker executable, not from the running
process, so a broker whose executable was replaced without a restart is reported at the
executable's version.

`gardenia host setup` installs configured tools from their install source and registers
configured plugins from their `source` in the same ordered plan as the built-ins. In JSON,
each `host.clis` entry is keyed by tool name and includes `install_target`, each client
plugin entry includes `install_path`, and `host.config` reports `path`, `exists`,
`plugin_channel`, `user_tools`, and `user_plugins`.

## Client interfaces

Gardenia runs each agent client only through that client's command line, with [one adapter per client](architecture.md#agent-client-adapters). A client whose command is not on `PATH` is not inspected.

The commands gardenia runs for each client are:

- `codex`: `codex --version`, `codex plugin list --json --disable remote_plugin` (and `codex plugin list --json` once when that exits non-zero), `codex plugin add <name>@<name>`, `codex plugin marketplace add <source>`, and `codex plugin marketplace upgrade <name>`. Its remediation text also names `codex plugin remove` with the id of a copy from another marketplace, which gardenia does not run.
- `claude`: `claude --version`, `claude plugin list --json`, `claude plugin marketplace add <source>`, `claude plugin marketplace update <name>`, and `claude plugin install`, `update`, or `disable <name>@<name> --scope user`. Its remediation text names `claude plugin enable` with a copy's own id, and `claude plugin update` or `uninstall` with the copy's own scope, which gardenia does not run.
- `agy`: `agy --version`, `agy plugin list --json`, `agy plugin install <source>`, `agy plugin uninstall <name>`, and `agy plugin disable <name>`. Its disabled-plugin remediation names `agy plugin enable <name>`. A plugin from a Git source is cloned with `git` into a temporary checkout and installed from there.

For a plugin on [the release channel](#the-release-channel), and for one whose checkout is still there, gardenia also runs:

- `codex`: `codex plugin marketplace list --json`, `codex plugin marketplace remove <name>`, and `codex plugin remove <name>@<name>` ([developer commands](https://learn.chatgpt.com/docs/developer-commands.md?surface=cli)).
- `claude`: `claude plugin marketplace list --json`, `claude plugin marketplace remove <name>`, and `claude plugin disable <name>@<name> --scope user` ([CLI reference](https://code.claude.com/docs/en/plugins/cli-reference)).
- `codex` and `claude`, for a [trial install](#client-interface-limitations): list a marker in temporary client directories, add an empty control marketplace, then attempt the release's first-install commands. `CODEX_HOME`, or `CLAUDE_CONFIG_DIR` and `CLAUDE_CODE_PLUGIN_CACHE_DIR`, name temporary directories for these commands.
- `git`, with [`GIT_TERMINAL_PROMPT=0`](https://git-scm.com/docs/git): [`git ls-remote --tags <url>`](https://git-scm.com/docs/git-ls-remote), `git ls-remote --exit-code <url> HEAD` before a switch to the default branch, and, for the checkout, `git init`, [`git fetch --depth 1 <url> refs/tags/<tag>`](https://git-scm.com/docs/git-fetch), and `git checkout FETCH_HEAD`.

### Files gardenia reads

Gardenia reads no client's own files for its state. The table lists every other file or directory it reads outside the repository, the owner documentation that defines it, and the decision taken in the audit.

| Path or command | Used for | Owner documentation | Decision |
| --- | --- | --- | --- |
| `GARDENIA_HOST_CONFIG`, or `${XDG_CONFIG_HOME:-~/.config}/gardenia/config.toml` (Windows: `%APPDATA%\gardenia\config.toml`) | Host tools and plugins | This reference (host configuration) | Kept: gardenia's own configuration |
| `GARDENIA_REPOS_CONFIG`, or `${XDG_CONFIG_HOME:-~/.config}/gardenia/repos.toml` (Windows: `%APPDATA%\gardenia\repos.toml`) | Registry of managed repositories | This reference (registry schema) | Kept: gardenia's own configuration |
| `AGROUTE_USER_CONFIG`, or `${XDG_CONFIG_HOME:-~/.config}/agroute/config.toml` (Windows: `%APPDATA%\agroute\config.toml`) | Host reserves: read by `host check`, written by `host setup --reserve-*` | [agroute configuration](https://github.com/xu-hao/agroute/blob/main/docs/configuration.md) | Kept |
| `${XDG_DATA_HOME:-~/.local/share}/gardenia/releases/<plugin>/` (Windows: `%LOCALAPPDATA%\gardenia\releases\<plugin>\`) | The checkout that clients install a release from, see [the release channel](#the-release-channel). Written and read by `host setup`, read by `host check`. Its `.git/gardenia-release` holds the tag and the id of the tag's Git object. Setup also reads the marketplace files of the release there. For a [trial install](#client-interface-limitations), it makes temporary directories for the client beside the checkout, and writes and removes its own marker there to check whether the client uses them. A relative `XDG_DATA_HOME` is ignored, as the [XDG Base Directory Specification](https://specifications.freedesktop.org/basedir-spec/latest/) asks | This reference; [Claude Code marketplace reference](https://code.claude.com/docs/en/plugins/marketplace-reference) and [Codex plugins](https://developers.openai.com/plugins/build/plugins.md) (marketplace files) | Kept: gardenia's own |
| `.git/gardenia-release` in the directory of an installed plugin (that directory is listed below for each client), and for Antigravity whether that directory has a `.git` | Which release a client's copy holds, for [the release channel](#the-release-channel) only | This reference. That a client copies `.git` along is not documented, see the limitations below | Kept: gardenia's own file |
| `<git-common-dir>/gardenia/gardenia.toml` | Stealth profile of an untracked repository | [Host and repository files](host-vs-repo.md) | Kept: gardenia's own profile |
| `${XDG_STATE_HOME:-~/.local/state}/gardenia/logs` (Windows: `%LOCALAPPDATA%\gardenia\logs`), or `GARDENIA_LOG_DIR` | Failure logs that `repos upgrade` writes | This reference | Kept: gardenia's own state |
| `GARDENIA_WORKTREE_ROOT`, or `/var/tmp` on POSIX (`%TEMP%` / `%TMP%` on Windows, else the system temporary directory) | Gate worktrees and scratch checkouts that gardenia creates and removes | This reference | Kept: gardenia's own |
| Repository files: `gardenia.toml`, `pyproject.toml`, `AGENTS.md`, `CLAUDE.md`, `scripts/check.ps1`, `scripts/check.cmd`, `scripts/check.py`, `scripts/check`, `pytest.ini`, `setup.py`, `Cargo.toml`, `package.json`, `go.mod`, `Makefile`, `CHANGELOG.md`, `docs/requirements.txt`, `uv.lock`, `Cargo.lock`, and the optional `agrein.toml`, `agcoord.toml`, `howhard.toml`, and `agroute.toml` | Repository checks, gate inference, and the leftover `agrein.toml` report | This reference | Kept: inside the repository |
| `<git-common-dir>/agrein/` (presence only) | Leftover `agrein` store report | [agrein switch guide](https://github.com/xu-hao/agrein/blob/main/docs/switch-guide.md) | Kept: reported as a deletable leftover |
| `<git-common-dir>/howhard/` and its `payloads.sqlite3` (presence only), and the pre-4.0 `requests/*.json` and `decisions/*.json` (counted, never changed) | `repo check` local state | [agroute reference](https://github.com/xu-hao/agroute/blob/main/docs/reference.md) (`.git/howhard/`); [howhard reference](https://github.com/xu-hao/howhard/blob/main/docs/reference.md) (`payloads.sqlite3`, pre-4.0 JSON) | Kept |
| `<git-common-dir>/howhard/store.json` | Was reported as `store_json` | Not documented by howhard | Removed (#76) |
| `<git-common-dir>/agroute/` (presence), and `agr prices pending --json` | `repo check` local state | [agroute reference](https://github.com/xu-hao/agroute/blob/main/docs/reference.md) | Kept |
| `~/.codex/config.toml` (`$CODEX_HOME/config.toml` when `CODEX_HOME` is set) | Was Codex's plugin state | [Codex plugins](https://developers.openai.com/plugins/build/plugins.md): the plugin browser saves on/off choices there | Removed (#76): `codex plugin list --json` is the one source of Codex plugin state |
| `~/.codex/.tmp/marketplaces/<name>/plugin.json` | Was a Codex version fallback | Not on the [Codex plugins](https://developers.openai.com/plugins/build/plugins.md) page | Removed (#76): `codex plugin list --json` reports each plugin's version |
| `$CODEX_HOME/plugins/cache/<marketplace>/<name>/<version>/` (`CODEX_HOME` defaults to `~/.codex`, or `%USERPROFILE%\.codex` on Windows) | Finds `AGENTS.snippet.md` and `gardenia.plugin.toml` for a plugin installed in Codex | [Codex plugins](https://developers.openai.com/plugins/build/plugins.md) (cache layout); [Codex environment variables](https://learn.chatgpt.com/docs/config-file/environment-variables.md) (`CODEX_HOME`) | Kept |
| `codex plugin list --json --disable remote_plugin` (plain `codex plugin list --json` when that exits non-zero) | Codex's plugin state | [Codex developer commands](https://learn.chatgpt.com/docs/developer-commands.md?surface=cli) (`codex plugin`, and the global `--disable` option); [config basics](https://developers.openai.com/codex/config-basic.md) (`remote_plugin`) | Kept: the only Codex state read |
| `claude plugin list --json`, `agy plugin list --json`, and the `readFromFolder`, `installPath`, or `path` they report | Plugin state, and the installed plugin directory for snippets | [Claude Code plugin CLI reference](https://code.claude.com/docs/en/plugins/cli-reference); [Antigravity plugins](https://antigravity.google/docs/plugins/) | Kept |
| `agc --json host config`, `<broker> identity --json`, and `agc --json list --limit 1` | AGCoord broker state | [agcoord host configuration](https://github.com/xu-hao/agcoord/blob/main/docs/native_host.md); [agcoord broker](https://github.com/xu-hao/agcoord/blob/main/docs/native_broker.md) | Kept |
| `uv tool list`, `pipx list --json`, and the matching uninstall commands | Leftover `agrein` CLI detection and removal | [uv CLI reference](https://docs.astral.sh/uv/reference/cli/#uv-tool-list) (no output format documented); [pipx JSON output](https://pipx.pypa.io/stable/reference/json-output.html) | Kept (see the limitations below) |
| Local plugin source directories named in the host configuration | Snippet and manifest for a local plugin | This reference (plugin source) | Kept |
| Directory listings under a root named on the command line (repository discovery) | Finds managed checkouts under that root, to the depth given | This reference | Kept: an explicit argument |
| Command-line tools found on `PATH`: `git`, `gh`, `uv`, `pipx`, `cargo`, `bash`, `agr`, `agc`, `tmux` (Linux), `zellij --version` (Windows), and the `--version` of each agent CLI | Commands that gardenia documents in this reference | Each tool's own documentation | Kept |

### Client interface limitations

- **Codex off `PATH`.** Codex is not inspected while `codex` is not on `PATH`, as Claude Code and Antigravity are not. Its copies are not counted, so `gardenia host setup` can remove the `agrein` CLI while an old Codex plugin still runs `agrein hook`. Put `codex` on `PATH` before setup.
- **Codex's plugin list.** [Codex's developer commands](https://learn.chatgpt.com/docs/developer-commands.md?surface=cli) document `codex plugin list --json` with its `installed` and `available` arrays and their entry fields. Gardenia relies on `installed` (with `pluginId`, `marketplaceName`, `version`, and `enabled`; it does not need `name`) and `available` (with `marketplaceName`). Codex reports no scope, so each Codex copy is treated as user-scoped. Gardenia runs `codex plugin list --json --disable remote_plugin`: the global `--disable <FEATURE>` option on the same page switches off the `remote_plugin` feature, which [config basics](https://developers.openai.com/codex/config-basic.md) describes as "Enable the remote plugin catalog" (default `true`). With it off, Codex does not list plugins from OpenAI's remote catalog, so gardenia does not see plugins that exist only there, and the `agrein` CLI guard cannot count them. If Codex exits non-zero for the flagged command, gardenia runs `codex plugin list --json` once and uses that result; a timeout is not retried. A search of the full remote catalog in December 2026 found 25,208 entries, and none is `agrein` or another plugin that `gardenia` manages; `agrein` 0.8.0 and earlier were published only through their own Git marketplace, so this limit hides no plugin that `gardenia` manages.
- **Codex enable remediation.** `host check` names `codex plugin add <pkg>@<pkg>`, which enables and updates the plugin from its registered marketplace (codex-cli 0.177.4 and 0.179.0). Setup leaves disabled copies alone because this command cannot preserve that state. After a failed channel switch, run setup again once the plugin is enabled.
- **Copies of other projects.** Claude Code's [CLI reference](https://code.claude.com/docs/en/plugins/cli-reference) says that `claude plugin list --json` prints one object per installation, with the `projectPath` of a project or local one, and Claude Code 2.1.353 does so from every directory. Gardenia always reads the list from `/` (or the drive root on Windows). If your version lists only the copies that apply where it runs, run `claude plugin list --json` in the project that has the copy instead.
- **Claude Code marketplaces.** The [CLI reference](https://code.claude.com/docs/en/plugins/cli-reference) documents the `path` that `claude plugin marketplace list --json` reports for a local directory, and says that removing a marketplace uninstalls its plugins and deletes their options and data. Gardenia removes it without `--scope`, which removes it from every scope. The [loading page](https://code.claude.com/docs/en/plugins/loading) describes plugins that are read in place. `readFromFolder` names their directory from Claude Code 2.1.289 on. With an older version, gardenia reads the copy at `installPath`.
- **Codex marketplaces.** The [plugins page](https://developers.openai.com/plugins/build/plugins.md) documents a local directory as a marketplace, with `.agents/plugins/marketplace.json` or `.claude-plugin/marketplace.json`. `codex plugin marketplace upgrade` is for Git marketplaces, and codex-cli 0.177.4 fails for a directory, so gardenia runs only `codex plugin add` for a new release. The same version lists no plugin at all while the directory of a registered marketplace is missing. It also does not list a plugin whose marketplace someone has removed. `host check` then reports the plugin as not installed, and setup installs it again, which also enables a plugin that was disabled.
- **Copied checkouts.** Codex and Antigravity copy a checkout with its `.git` (codex-cli 0.177.4 and agy 1.6.1), which their documentation does not say. Gardenia finds `.git/gardenia-release` there, which tells releases with the same version apart, such as those of two repositories. `agy plugin list --json` does not report where a plugin comes from, so for Antigravity that file also tells which channel the copy came from. Where a client copies no `.git`, as for a plugin in a subdirectory of its repository, only versions are compared, with the limits that [the release channel](#the-release-channel) names.
- **Antigravity installs.** The [plugins page](https://antigravity.google/docs/plugins/) does not say what an install over an existing copy does: agy 1.6.1 replaces the copy, keeps it disabled if it was, and leaves it in place when the install fails.
- **What a release installs.** Claude Code 2.1.353 and codex-cli 0.177.4 follow a marketplace entry out of a local directory, both to another repository and through a symbolic link. Setup therefore skips a release with such an entry. The forms that an entry can have are those of the [Claude Code marketplace reference](https://code.claude.com/docs/en/plugins/marketplace-reference) (a path that starts with `./`, `.`, or a name under `metadata.pluginRoot`) and the [Codex plugins page](https://developers.openai.com/plugins/build/plugins.md) (such a path, or an object with `"source": "local"` and a `path`). A checkout has no Git submodules.
- **Trial installs.** A trial is an install, also when the release then comes as an update. Claude Code 2.1.353 checks less for an update: it takes a release with a broken `plugin.json`, and then cannot load the plugin. Setup skips such a release when the trial can judge it. In these cases there is no full trial, so a refusal can occur after a removal:
  - A wrapper or managed setting redirects a client directory, or a client does not list the marker. Setup falls back to the ordinary release checks. Before recognizing the marker it runs only the client's list command; a client may create its own files while listing. This list can also run for a client left out by `--clients`, because it shares the checkout.
  - An administrator refuses the empty control marketplace. That refusal does not describe the release, so setup falls back to the ordinary checks.
  - Any marketplace entry or plugin manifest in a Claude Code release names a dependency. Setup tries only the marketplace file, because only the user's client can judge those dependencies and its own settings. A later install may fail after removal.
  - Antigravity has no trial. It keeps the installed copy when it refuses another one.

  A hard process exit can leave temporary directories beside the checkout under `gardenia/releases/` (names start with a dot); remove them after ensuring no setup is running.
- **Dry runs.** `host setup --dry-run` plans the `agrein` CLI removal without the re-list that follows the refreshes, so a real run can keep the CLI.
- **uv and pipx output.** Gardenia reads pipx's [JSON output](https://pipx.pypa.io/stable/reference/json-output.html) for `pipx list --json`: an object with `pipx_spec_version` and a `venvs` map keyed by environment name, whose `metadata` is that environment's on-disk metadata, and it reads the names. It counts an environment as the `agrein` CLI's copy only when the environment name and `metadata.main_package.package` both normalize to `agrein`. The page documents `--json` on `list` as a legacy alias of `pipx list --output json`, which prints the same snapshot. The [pipx changelog](https://pipx.pypa.io/stable/changelog.html) adds `pipx list --json` in 0.16.2.0 and describes the versioned snapshot in 1.16.0. Gardenia previously read `pipx list --short`, which the same changelog adds only in 1.1.0, so every pipx that it could read also has `--json`. On a pipx whose `list --json` prints no `venvs` map, no pipx copy is reported. uv's [CLI reference](https://docs.astral.sh/uv/reference/cli/#uv-tool-list) documents `uv tool list` as "List installed tools", with its usage and options, and documents no output format, so gardenia's reading of its text output (the first word of each line that does not start with `-`) rests on no documented format. Output that is not UTF-8 is read as a failed list.
- **Codex plugin cache.** The [plugins page](https://developers.openai.com/plugins/build/plugins.md) documents the cache as `~/.codex/plugins/cache/$MARKETPLACE_NAME/$PLUGIN_NAME/$VERSION/`, and the [environment variables](https://learn.chatgpt.com/docs/config-file/environment-variables.md) page makes `CODEX_HOME` the root of Codex state, so gardenia reads the cache under `CODEX_HOME` when it is set. The plugins page shows only the default home, so the layout under another `CODEX_HOME` is an inference. A check against the Codex CLI in a throwaway home (a local marketplace, and a plugin with no version in its manifest) found that the folder name equals the version that `codex plugin list --json` prints. Gardenia reads only the plugin's `AGENTS.snippet.md` and `gardenia.plugin.toml` from the cache. Removing that read would drop block resolution for plugins installed only on Codex, which is user-visible.
- **howhard state root.** Gardenia assumes `<git-common-dir>/howhard/`, the location agroute's documentation gives. The state root that `howhard paths --json` reports is the authoritative one, and gardenia does not run it.

### JSON changes (#85)

- `host check --json` gains `host.plugins`, one object for each built-in and configured plugin: `source`; `channel` (`"default-branch"`, `"release"`, or `"local"` for a `source` that is a local path); `wanted_tag`, the release this host should run; and `reason`, why that is unknown. `wanted_tag` and `reason` are `null` for another channel, and for a plugin that no inspected client takes.
- `host.config` gains `plugin_channel`, the host-wide value.
- `host.clients.<client>.plugins.<plugin>` gains `from_release`: `true` when the client gets the plugin from gardenia's checkout of its release, `false` when it comes from anywhere else, and `null` when that is not known or not read, as on a host without the release channel.
- `host.clients.claude.plugins.<plugin>.install_path` is the plugin's directory in gardenia's checkout when Claude Code reads the plugin from there, instead of Claude Code's own copy.
- New `host` findings: a `warning` with component `plugin:<plugin>` for a release that is unknown, and a `warning` with component `<client>:<plugin>` for a copy that is not at its release or comes from the other channel. An unreadable marketplace list is an `error` with component `<client>`, as an unreadable plugin list is.
- A plugin on the release channel has no CLI-vs-plugin drift finding, and the remediation for a missing one is `gardenia host setup`.
- `host setup --json`: fetching a release is a `write_file` action with component `release:<plugin>`. A failed action for a plugin gains `recovery`, the list of commands that are left for that plugin; no other action has that key.
- The unknown-key error for the host configuration reads `Allowed keys: plugin_channel, plugins, tools.`

### JSON changes (#76)

- `host check --json` gains `host.clients.<client>.version`: the client's `--version` answer, or `null` when the client is not on `PATH` or the answer cannot be read.
- `host.clients.codex.plugins.<plugin>`: `installed`, `version`, and `marketplace_present` come from `codex plugin list --json --disable remote_plugin`, `install_path` comes from the cache below, and `version_source` is removed. `installed` now means that Codex lists the plugin, not that `config.toml` configures it; `marketplace_present` means that Codex lists a marketplace of that name; `install_path` is `$CODEX_HOME/plugins/cache/<marketplace>/<plugin>/<version>/` (`~/.codex` when `CODEX_HOME` is unset or empty) when that directory exists.
- `host.clients.codex.error` reports a failed `codex plugin list --json --disable remote_plugin`, and each other client reports its own list the same way. The text is one of `Could not list Codex plugins via 'codex plugin list --json --disable remote_plugin': <detail>` (a non-zero exit, with the command's error output, or its exit code, as `<detail>`), `Invalid JSON returned by 'codex plugin list --json --disable remote_plugin'`, `Could not decode the output of 'codex plugin list --json --disable remote_plugin'`, `Unexpected JSON structure from 'codex plugin list --json --disable remote_plugin'` (no `installed` and `available` lists, or an `available` entry that is not an object), or `Could not read Codex plugins via 'codex plugin list --json --disable remote_plugin': <problem>`, where the problem names an installed entry that is not an object, or whose identifier key (`pluginId` for Codex, `id` for Claude Code, `name` for Antigravity) does not hold a value of its documented form, such as `installed entry 2 has no usable 'pluginId' (expected name@marketplace with no whitespace)`. An unreadable list keeps the leftover `agrein` CLI. It used to report an unparseable `config.toml`. The command named in the text is the last one that ran: the plain `codex plugin list --json` when the first command exited non-zero.
- `host.leftover_clis.agrein.plugins` has no `codex` entry while `codex` is not on `PATH`. The Codex entries that gardenia does report come from `codex plugin list --json --disable remote_plugin`: `id` (`agrein@<marketplace>`), `version`, `enabled`, `scope` (`"user"`), and `project_path` (`null`).
- `repo check --json` loses `repo.local_state.howhard_store.store_json`.
- `host setup --json`: setup leaves installed plugins disabled, including after refreshes and channel switches; it skips disabled Codex refreshes. There is no enable-only command. A Claude Code switch restores the state with `claude plugin disable <plugin>@<plugin> --scope user`, and an Antigravity reinstall with `agy plugin disable <plugin>`. When the copy that `gardenia` reads is not `<plugin>@<plugin>` in the user scope, the plan has no install, update, or enable for that plugin and one `skip` action that names the copy's own id, scope, and version. A CLI kept after a refresh that exited `0` is a `skip` action with a new description, and a client whose plugin list cannot be read gets the `skip` actions described above.
- `host check --json` and `host setup --json`: `host.clients.claude.plugins.<plugin>` gains `id`, the id of the copy that `gardenia` reads, and it is present when the plugin is installed. `installed`, `enabled`, `version`, `scope`, and `install_path` describe that copy, so a copy under another id or in another scope is reported as installed with its own values; `<plugin>@<plugin>` is the id when that copy is the managed one.
- `host check --json`: `host.clients.<client>.error_command` is the plugin list command that could not be read, or `null` when the list was read or did not run. `host check` reports the same command in the remediation of its error finding, and exits 1 for it. `host setup` plans no plugin command for that client: it plans only a `skip` action (`status: "skipped"`) for each managed plugin, whose description says the state is unknown and names the command. It exits 0, because a skip is not a failure.
- Changed text: the unreadable-plugin remediation (`gardenia host check --clients <client>` to see why the plugin could not be read), the unrecognized-version clause, the `Keeping <client> at <path>: after this run's refreshes` clause, and the Claude Code notes: the up-to-date note names `<plugin>@<plugin>`, and the copy that `gardenia` reads, when it is not `<plugin>@<plugin>` in the user scope, has a skip that names its own id, scope, and version, as `Claude Code copy '<id>' (version <version>, enabled or disabled, <scope>) is left as it is: setup manages only '<plugin>@<plugin>' in the user scope.`.
- `repo check --json` findings: no `params:<plugin>` "unverified" information for a plugin whose client's plugin list cannot be decoded. The plugin is checked against its local snippet.


## `gardenia repo check`

Read-only repository diagnostic separating tracked policy from local per-clone `.git/`
state. Exits `2` if the target directory is not inside a Git repository.

```sh
gardenia repo check [--repo PATH] [--strict] [--json]
```

Each expected [sibling block](#managed-agentsmd-blocks) is checked from repository files
alone, with component `agents-md:<name>`:

- A malformed block is an `error`. A block is malformed when its markers are unpaired,
  repeated, or out of order, when it is empty, when it contains another block marker, or
  when it sits inside the `gardenia` block.
- A missing block for a custom name in `tools` is an `error`, because only a host with the plugin
  can stamp it.
- A missing block for an active built-in plugin is a `warning`, because `repo init` can
  always stamp it offline.
- A leftover block for a built-in plugin that the profile no longer activates is a
  `warning`.

Block content is not compared. To validate [`[params]`](#typed-plugin-parameters), `repo
check` reads plugin manifests the same way `repo init` does: it reads the host
`config.toml` and plugin directories, and runs `codex plugin list --json --disable remote_plugin`,
`claude plugin list --json`, and `agy plugin list --json` when those clients are on `PATH`.
Host problems never fail it.

Under a [stealth profile](host-vs-repo.md#external-or-shared-repositories-stealth-profiles),
`config.source` is `stealth`, `agents_md.in_sync` is `null`, and tracked blocks and the
`CLAUDE.md` symlink are not required. `AGENTS.md` markers for `gardenia` or a declared tool
raise a warning.

Reports:

- `repo.tracked`: `stealth`, `sibling_blocks` (`present` and `malformed` per expected block), `root`, `is_linked_worktree`, `config` (`gardenia.toml`, `[tool.gardenia]`,
  or `defaults`), `agents_md` (presence, managed block markers, drift vs. rendered block,
  referenced layers), `claude_md` (`symlink_to_agents`, `import_file`, `git_symlink_placeholder`,
  `symlink_other`, `regular_file`, `missing`), and optional `howhard.toml` / `agroute.toml` / `agcoord.toml` TOML validity
  (`howhard_toml`, `agroute_toml`, `agcoord_toml`). Only TOML syntax is checked; `gardenia`
  never inspects tool-owned keys. Both a `CLAUDE.md -> AGENTS.md` symlink (`symlink_to_agents`)
  and a single-line `@AGENTS.md` regular file (`import_file`) pass cleanly. A regular file
  containing bare `AGENTS.md` (`git_symlink_placeholder`, materialized by Git when
  `core.symlinks = false`) raises a `warning` when `claude_symlink = true` outside stealth mode
  (recommending Windows Developer Mode with `git config core.symlinks true` and re-checkout, or
  `gardenia repo init --force-claude-symlink`); when `claude_symlink = false` or under a stealth
  profile, `status: "git_symlink_placeholder"` is still reported without emitting a warning.
- `repo.local_state`: `git_dir`, `git_common_dir`, `howhard_store` (directory presence,
  `payloads.sqlite3`, and non-destructive counts of legacy loose `requests/*.json` /
  `decisions/*.json`, see [files gardenia reads](#files-gardenia-reads)), and `agroute_store`
  (directory presence and non-mutating `agr prices pending --json` check when `agr` is on `PATH`).

### Leftover agrein files

`agrein` is [plugin-only](#plugin-only-agrein-and-leftover-clis) from 0.9.0, with no
configuration and no state, so `repo check` neither validates `agrein.toml` nor inspects
`<git-common-dir>/agrein/` any more, and `repo.tracked` and `repo.local_state` have no
`agrein_toml` or `agrein_store` keys. Files from 0.8.0 and earlier are reported as leftovers
that can be deleted, each as a `warning` with the command that deletes it:

| Component | Present when | Remediation |
| --- | --- | --- |
| `agrein-toml` | `agrein.toml` is a file in the repository root | `git -C <root> rm agrein.toml`, or `rm` (`Remove-Item -LiteralPath` on Windows) of the path when it is not tracked |
| `agrein-store` | `<git-common-dir>/agrein/` is a directory (shared by every linked worktree of the clone) | `rm -rf <git-common-dir>/agrein` (`Remove-Item -Recurse -Force -LiteralPath` on Windows), once no agrein coordinator is running |

`gardenia` never deletes either one. `--strict` fails on the warnings, as it does on any warning.

## `gardenia repo init` & `gardenia repo render`

```sh
gardenia repo init [OPTIONS]
gardenia repo render [OPTIONS]
```

Shared profile options:

| Flag | Default | Description |
| --- | --- | --- |
| `--repo PATH` | current Git top-level | Target Git repository (`repo render` also works outside a Git repo using defaults when `--repo` is omitted). |
| `--gate CMD` | profile `gate`, or `bash scripts/check` (detected native gate for unconfigured repos on Windows) | Full validation command for checks and landing. |
| `--claude-symlink` / `--no-claude-symlink` | enabled | Manage `CLAUDE.md -> AGENTS.md` (falls back to a tracked single-line `@AGENTS.md` import file when symlink creation is denied on Windows). |
| `--tools NAMES` | profile `tools`, or `agrein,agroute,agcoord` (`agrein,agroute` for unconfigured repos on Windows) | Replace the complete plugin list. Comma-separated or repeatable; preserves order and deduplicates flag entries. |
| `--tool NAME` | no additions | Add a plugin to the current or `--tools` list. Repeatable; existing names are not duplicated. |
| `--no-tools` | off | Select an empty list. Cannot be combined with `--tool` or `--tools`. |
| `--param PLUGIN.KEY=VALUE` | profile `[params]` | Set one [plugin parameter](#typed-plugin-parameters). Repeatable; merges over the profile per key. Add `--save-config` or `--stealth` to persist it. |

With no selection flags, the existing profile's `tools` is preserved exactly. Use
`--save-config` or `--stealth` with `repo init` to persist flag changes; serialization
always writes `tools`, including an empty list. `repo render` uses the same selection
rules without writing files. The former `--routing` and `--agcoord` flags are removed.

Additional `gardenia repo init` options:

| Flag | Description |
| --- | --- |
| `--force-claude-symlink` | Replace a non-matching regular file or symlink (or an existing `@AGENTS.md` import file) at `CLAUDE.md`. On Windows, falls back to `@AGENTS.md` if symlink creation is denied and preserves the existing file if replacement fails unexpectedly. |
| `--stealth` | Store the profile at `<git-common-dir>/gardenia/gardenia.toml` and modify no tracked file. Allowed in linked worktrees; refused with exit `2` over a tracked profile or with `--save-config` / `--force-claude-symlink`. An existing stealth profile keeps `repo init` in this mode without the flag. |
| `--save-config` | Write the resolved profile cleanly to `gardenia.toml`. |
| `--allow-worktree` | Allow running `repo init` inside a linked Git worktree (otherwise refused with exit `2`). |
| `--register` / `--no-register` | Control updating the host repository registry (`repos.toml`). Defaults to registering primary checkouts and automatically skipping linked worktrees; explicit `--register` on a linked worktree is refused with exit `2`. |
| `--dry-run` | Plan edits without writing files. |
| `--json` | Emit structured JSON output. |

`repo init` stamps or refreshes every expected [sibling block](#managed-agentsmd-blocks)
from the resolved [`AGENTS.snippet.md`](#agentssnippetmd-resolution), reading the host's
installed plugin roots to do so. An existing block is replaced in place; a new block is
inserted right after the preceding managed block (the `gardenia` block, then each sibling
in `tools` order), so everything outside the managed blocks keeps its position. It removes
the block of a built-in plugin the profile no longer activates, but never removes a block
for a custom name dropped from `tools`. If a snippet cannot be resolved or is invalid, the command
still succeeds, leaves that block untouched, adds a `warnings` entry, and lists the name in
`unresolved_tools`. Malformed markers for any of these blocks, or an invalid host
`config.toml`, fail with exit `2` before anything is written. The JSON result lists the
expected `sibling_blocks`.

`repo render` prints only the `gardenia` block, whose content depends only on the profile
and flags. It reads plugin manifests from the host (as `repo check` does) to validate
`[params]`, and host problems never fail it. Its JSON output adds the expected
`sibling_blocks` names and `warnings`; human output prints warnings to stderr.

## `gardenia repos`

Multi-repository workstation registry, fleet verification, and isolated-worktree policy
and dependency upgrade sweeps.

The host repository registry path resolves as:

1. `$GARDENIA_REPOS_CONFIG` (when set and non-empty), else
2. `${XDG_CONFIG_HOME}/gardenia/repos.toml` (when `XDG_CONFIG_HOME` is set), else
3. `%APPDATA%\gardenia\repos.toml` on Windows (falling back to `%USERPROFILE%\AppData\Roaming\gardenia\repos.toml`), or `${HOME}/.config/gardenia/repos.toml` on POSIX.

### Registry subcommands

```sh
gardenia repos list [--root PATH] [--max-depth INT] [--strict] [--json]
gardenia repos add [PATH ...] [--json]
gardenia repos remove PATH [PATH ...] [--json]
gardenia repos scan --root PATH [--max-depth INT] [--dry-run] [--json]
gardenia repos prune [--dry-run] [--json]
```

- `repos list`: Inspects every registered repository (plus non-mutating discovery under
  `--root` when provided) and reports `path`, `name`, `registered`, `exists`,
  `is_git_repo`, `is_linked_worktree`, `branch`, `clean`, `managed`, and
  `agents_md_in_sync` in `gardenia-repos-list-v1` JSON. Exits `0` (or `1` under
  `--strict` if any listed repository is missing, not a primary Git repo, unmanaged, or
  has `agents_md_in_sync: false`).
- `repos add`: Resolves each path (defaulting to the current working directory) to its
  primary Git root, refusing non-Git directories and linked worktrees with exit `2`, and
  atomically updates `repos.toml`.
- `repos remove`: Canonicalizes each path and removes matching entries from `repos.toml`
  idempotently.
- `repos scan`: Walks `--root` up to `--max-depth` (default `2`, must be `>= 0`),
  skipping hidden directories, `node_modules`, `__pycache__`, and linked worktrees, and
  registers primary Git checkouts managed by `gardenia` (`gardenia.toml`,
  `[tool.gardenia]` in `pyproject.toml`, `<!-- gardenia:begin -->` in `AGENTS.md`, or a
  stealth profile). A repository with a valid stealth profile has
  `agents_md_in_sync: null`.
- `repos prune`: Removes entries from `repos.toml` that no longer exist on disk or are
  no longer primary Git checkouts.

### `gardenia repos check`

Runs read-only `gardenia repo check` across all target repositories (explicit repeatable
`--repo PATH`, or `repos.toml` combined with optional `--root` discovery; exits `2` when
no target repositories are found). Missing or broken registered paths are captured as
repo-level error entries rather than aborting the fleet check.

```sh
gardenia repos check [--root PATH] [--repo PATH ...] [--max-depth INT] [--strict] [--json]
```

For custom entries in `tools`, `repos check` also verifies that each tool
is configured on this host, that its CLI meets `min_version`, and that its plugin is
installed and enabled for the detected clients (`"scope": "host"`). Outside stealth mode, it
warns with component `agents-md:<name>` when a declared tool's or active built-in plugin's
block differs from the snippet `repo init` would stamp on this host (the installed copy, or
the built-in fallback), and errors when an installed snippet file is unusable. An invalid
host `config.toml` becomes a `host-config` error on repositories that select custom tools;
built-in block comparison is then skipped.

Emits `gardenia-repos-check-v1` JSON and exits `0` when all repositories pass or `1`
when any repository fails.

### `gardenia repos upgrade`

Sweeps target repositories inside disposable isolated Git worktrees without ever
mutating any primary checkout.

```sh
gardenia repos upgrade \
  [--root PATH] \
  [--repo PATH ...] \
  [--max-depth INT] \
  [--package PKG ...] \
  [--sync-policy | --no-sync-policy] \
  [--upgrade-locks | --no-upgrade-locks] \
  [--land] \
  [--file-issues] \
  [--gate-timeout SECONDS] \
  [--worktree-root DIR] \
  [--log-dir DIR] \
  [--dry-run] \
  [--json]
```

| Flag | Default | Description |
| --- | --- | --- |
| `--root PATH` | unset | Optional workspace root to include in discovery when `--repo` is not passed. |
| `--repo PATH` | unset | Explicit target repository path (repeatable; overrides `repos.toml`). |
| `--package PKG` | unset | Specific package to upgrade (repeatable; validated against whitespace and shell metacharacters). |
| `--sync-policy` / `--no-sync-policy` | enabled | Refresh `AGENTS.md` / `CLAUDE.md` via `init_repo(..., allow_worktree=True, register=False)` inside the temporary worktree. |
| `--upgrade-locks` / `--no-upgrade-locks` | enabled | Refresh `uv.lock` (`uv lock --upgrade` / `--upgrade-package`) and `Cargo.lock` (`cargo update` / `-p`), and upgrade test-virtualenv dependencies. `--no-upgrade-locks` disables those upgrades only; it does not disable virtualenv provisioning when the gate runs, and with `--sync-policy` it enables the policy-sync and documentation gate bypasses described below. |
| `--land` | disabled | Push the verified candidate commit on `gardenia-upgrade-<timestamp>` to `origin`, open a tracking issue and PR (`Closes #<N>`), and land via [`agc land`](#how-repos-upgrade-invokes-agc) (or `gh pr merge --merge --delete-branch` when the change is a pure policy sync under `--sync-policy`, qualifies under the documentation-only exemption, or does not use `agc`). |
| `--file-issues` | disabled | When a repository gate fails, open a GitHub issue via `gh` (or reuse an existing open issue with the same upgrade-failure title). |
| `--gate-timeout SECONDS` | `7200.0` | Timeout in seconds for each repository validation gate and `agc land` invocation (must be finite and `> 0`). |
| `--worktree-root DIR` | `/var/tmp` (POSIX) or `%TEMP%` / `%TMP%` (Windows) | Base directory for temporary isolated worktrees (cleaned up unconditionally in `finally`). |
| `--log-dir DIR` | `$GARDENIA_LOG_DIR`, `${XDG_STATE_HOME}/gardenia/logs`, `%LOCALAPPDATA%\gardenia\logs` (Windows), or `~/.local/state/gardenia/logs` (POSIX) | Directory where failed gate logs are persisted. |
| `--dry-run` | disabled | Inspect target repositories read-only and report planned steps without creating worktrees or running gates. Changed files are unknown at plan time, so the plan always lists the gate even if the real run may bypass it. |
| `--json` | disabled | Emit `gardenia-repos-upgrade-v1` JSON. |

Sibling blocks and `--package`:

- `--sync-policy` refreshes every expected sibling block (active built-in plugins and
  declared tools) along with the `gardenia` block, including when `--package <name>` is
  passed. Dry runs list `sync_sibling_block:<name>` steps.
- An unresolved snippet leaves the committed block in place and records
  `skip_sibling_block:<tool>:unresolved`. If `--package` names that tool exactly, the
  repository ends in `error` instead.
- A `--package` value naming a declared or user-configured tool is passed to `uv`, `pip`, or
  `cargo` only when the repository declares or locks a dependency of that name. Otherwise it
  is recorded as `skip_dependency_upgrade:<name>:host-tool`. When every `--package` value is
  skipped this way, no lock or dependency upgrade runs; the sweep does not widen to
  upgrading everything, and with `--sync-policy` it uses the same gate bypass rules as
  `--no-upgrade-locks`.
- `--package` does not upgrade host tools; use `gardenia host setup --upgrade`.
- Repositories with a stealth profile receive no policy file changes.

Virtual environment provisioning for `pyproject.toml` repositories without `uv.lock`:

- Provisioning happens whenever the gate runs, with or without `--upgrade-locks`. Under `--no-upgrade-locks`, no install command receives `--upgrade` and the separate `--upgrade <PKG ...>` step for `--package` is skipped.
- Temporary virtual environments are created with `uv venv --seed <venv>` so `python -m pip` is available inside repository gate commands.
- When `[project]` is present in `pyproject.toml`, `gardenia` collects every present key among `("test", "docs", "dev")` in `[project.optional-dependencies]` and installs `-e ".[<extras>]"` (or `-e .` when none are defined), together with any requirements from `[dependency-groups]` (`dev`, `test`, `docs`, resolving `{"include-group": ...}` recursively) and `-r docs/requirements.txt` if present and `"docs"` was not already in `[project.optional-dependencies]`.
- When `[project]` is absent from `pyproject.toml` (PEP 735 tool/plugin repositories), editable installation (`-e .`) is skipped; instead, requirements from present `("dev", "test", "docs")` entries in `[dependency-groups]` (plus `-r docs/requirements.txt` if present) are installed with `uv pip install --python <venv_python>`, adding `--upgrade` only under `--upgrade-locks`.
- When `uv` is not on `PATH`, the equivalent `python -m venv` and `pip install` commands are used.
- On Windows, `gardenia` uses `<venv>\Scripts\python.exe` and prepends `<venv>\Scripts` to `PATH` with `;` (instead of `bin/python` and `:`).

Direct gate execution keeps a single `gate` key in `gardenia.toml`:

- On POSIX, `profile.gate` runs via `bash -c <gate>`.
- On Windows, if `profile.gate` explicitly invokes `bash` (including `bash`, `bash.exe`, `/bin/bash`, or `/usr/bin/env bash`), `gardenia` looks up `bash` on `PATH` and runs `[bash_exe, "-c", profile.gate]`. If `bash` is not available on `PATH`, the upgrade fails with an actionable error recommending a native `gate` in `gardenia.toml` (such as `pytest`) or making `bash` available on `PATH` (it never invokes `/bin/bash` on Windows).
- Otherwise, `profile.gate` executes natively via `COMSPEC` / `cmd.exe /d /s /c "<gate>"` with `VIRTUAL_ENV` and `<venv>\Scripts` prepended to `PATH`, preserving embedded quotes without `list2cmdline` escaping.

#### How `repos upgrade` invokes `agc`

When the profile routes the gate through `agc`, the arguments depend on whether the
isolated worktree contains `agcoord.toml` at its root:

| `agcoord.toml` | Commands |
| --- | --- |
| present | `agc run --label <label>` and `agc land <pr> --label <label>`. `gardenia` passes no resource claims, overflow flag, or command; `agc` takes them from the file. The profile `gate` is not passed. |
| absent | The same commands followed by `--no-overflow --resource cpu=4 --resource memory=4294967296 -- bash -lc <gate>`. |

**Compatibility:** the first form needs an `agc` release that reads `agcoord.toml` and
supplies the gate command for both `agc run` and `agc land`. `agc` 0.10.6 does not: it
refuses a submission without a command. The sweep then fails closed (`gate_failed`, with
the `agc` message in the log) and publishes nothing. `gardenia host check` does not detect
this, so do not add `agcoord.toml` to a swept repository until your `agc` supports it.

Direct runs (when `agcoord` is absent from `tools`) always use the profile `gate`.
When selected, `agcoord` requires `agc`; a missing binary or failed coordinator command
fails the upgrade without falling back to a direct gate.

#### Gate bypass when no dependency upgrades run

When `--sync-policy` is enabled (the default) and no lockfile or dependency upgrades run —
either because `--no-upgrade-locks` was passed, or because every `--package` value was
skipped via `skip_dependency_upgrade:<name>:host-tool` — virtualenv provisioning,
`profile.gate`, and `agc run` are skipped (`used_agcoord` is `false`) in three cases,
evaluated in order. Selecting `agcoord` does not require `agc` on `PATH` for a skipped gate.

| Condition after policy sync | Result | `upgrade_actions` entry |
| --- | --- | --- |
| No files changed | `up_to_date` | `skip_gate:up_to_date` |
| Every changed file is a `gardenia`-managed policy file (`AGENTS.md` and/or `CLAUDE.md`), regardless of `[params.gardenia] docs_exemption` | `changes_verified`, or with `--land`, `landed` via `gh_pr_merge_policy_sync` | `skip_gate:policy_sync` |
| `[params.gardenia] docs_exemption` is `true` and every changed file is documentation-exempt | `changes_verified`, or with `--land`, `landed` via `gh_pr_merge_docs_exemption` | `skip_gate:docs_exemption` |

Even when the gate ran (for example under default `--upgrade-locks` when lockfiles did not
change and `--sync-policy` updated only `AGENTS.md` and/or `CLAUDE.md`), `--land` merges pure
policy-sync pull requests directly via `gh pr merge --merge --delete-branch`
(`land_method`: `"gh_pr_merge_policy_sync"`) without invoking `agc land`, regardless of
`docs_exemption`.

In every other case the gate runs: explicit gate-only sweeps
(`--no-sync-policy --no-upgrade-locks`), default lock and dependency upgrade sweeps
(`--upgrade-locks` without host-tool-only `--package` filtering), `--package <real-dependency>`,
lockfile changes (`uv.lock`, `Cargo.lock`) alongside `AGENTS.md`, and non-policy changes that
do not qualify under `docs_exemption` (including regular documentation changes when
`docs_exemption = false`, or `CHANGELOG.md` changes when `changelog = false`).

#### Clean candidate checkout

- `changed_files` is recorded from `git status --porcelain` inside the isolated worktree after policy sync and lockfile upgrades, **before** virtualenv provisioning and the validation gate.
- When the gate runs and `changed_files` is not empty, only those files are committed (`git add -- ...`) to a local `gardenia-upgrade-<timestamp>` branch **before** the gate starts. This happens with or without `--land`, so the repository's commit hooks run in both cases. If no Git `user.name` or `user.email` is configured, `gardenia` supplies `gardenia` / `gardenia@localhost` for that commit.
- Immediately before the gate, anything virtualenv provisioning left in the source tree is discarded (modified tracked files, plus untracked files that are not ignored), so gates that require a clean checkout pass.
- After the gate succeeds, its modifications to tracked files, staged entries, and untracked files that are not ignored are discarded before any `--land` push or PR. `--land` pushes the candidate branch; when the gate was bypassed, the commit is created at this point.
- The temporary worktree and the local candidate branch are removed in `finally`. Without `--land`, nothing is pushed.

Per-repository statuses in `gardenia-repos-upgrade-v1`:

- `planned` (`--dry-run` only), `up_to_date`, `changes_verified`, `landed` → healthy (exit `0` when all repos succeed).
- `gate_failed`, `error` → failure (exit `1`; failure log persisted under `--log-dir` / `XDG_STATE_HOME`).

## `gardenia check`

Unified diagnostic running `host check` plus `repo check` when inside a Git repository
or when `--repo PATH` is provided.

```sh
gardenia check [--repo PATH] [--clients codex,claude,agy] [--with-agcoord] [--strict] [--json]
```

`gardenia check` applies the same per-tool host verification and sibling block comparison
as `repos check`, reporting each finding once.

## Tracked configuration schema (`gardenia.toml` / `[tool.gardenia]`)

`gardenia` reads `gardenia.toml` at the repository root first, falling back to
`[tool.gardenia]` in `pyproject.toml`. When neither exists, the untracked stealth profile at
`<git-common-dir>/gardenia/gardenia.toml` applies, using the same keys. Unknown keys or
invalid types are rejected.

```toml
gate = "bash scripts/check"
claude_symlink = true
tools = ["agrein", "agroute", "agcoord"]  # complete selection; add "hotgate" here to opt in

[params.gardenia]        # optional; see "Typed plugin parameters"
changelog = true
docs_exemption = true

# [params.hotgate]       # values for the parameters the "hotgate" plugin declares
# command = "make check"
```

`gate`, `claude_symlink`, `tools`, and `params` are the only keys.
Put gate resource claims in `agcoord.toml` and other per-plugin settings in
`[params.<plugin>]`. Tables must come after the top-level keys, as TOML requires.

### Migrating the former selection keys

Delete top-level `routing` and `agcoord`; they now produce a migration error (exit `2`
on `repo init` / `repo render`). List every desired plugin in `tools` instead. For the
previous default stack, use `["agrein", "agroute", "agcoord"]`. For standalone `howhard`
routing with a direct gate, use `["agrein", "howhard"]`. To disable all plugin blocks,
use `[]`. Omission selects the default stack, so always write an explicit empty list
when opting out. `agcoord` in the list now requires `agc`, with no `auto` escape hatch.

After editing the profile, run `gardenia repo init` to refresh `AGENTS.md`. Removed
built-ins are cleaned up automatically; removed custom tool blocks need manual cleanup.

## Host repository registry schema (`repos.toml`)

```toml
format = "gardenia-repos-v1"
repos = [
  "/abs/path/to/repo-a",
  "/abs/path/to/repo-b",
]
```

Paths are canonicalized, deduplicated, sorted lexicographically, and written atomically
via a sibling temporary file plus `os.replace`. Malformed TOML, unknown keys, wrong
`format`, or invalid `repos` entries fail with exit code `2`.

## `gardenia-check-v1` JSON schema

```json
{
  "format": "gardenia-check-v1",
  "version": "0.9.0",
  "ok": true,
  "strict": false,
  "host": {
    "platform": "linux",
    "home": "/home/user",
    "detected_clients": ["codex", "claude", "agy"],
    "clis": {
      "howhard": {"package": "howhard", "install_target": "howhard", "binary": "howhard", "requires_tools": [], "min_version": "7.3.3", "installed": true, "path": "/home/user/.local/bin/howhard", "version": "7.3.3", "status": "ok", "reason": null},
      "portula": {"package": "portula", "install_target": "portula", "binary": "portula", "requires_tools": ["agroute", "howhard"], "min_version": "0.4.0", "installed": true, "path": "/home/user/.local/bin/portula", "version": "0.4.0", "status": "ok", "reason": null}
    },
    "leftover_clis": {},
    "broker": {
      "status": "ok",
      "reason": null,
      "reachable": true,
      "version": "0.14.0",
      "mode": "cgroup-v2",
      "enforced": true
    },
    "multiplexer": {
      "binary": "tmux",
      "min_version": null,
      "installed": true,
      "path": "/usr/bin/tmux",
      "version": null,
      "status": "ok",
      "reason": null
    },
    "plugins": {
      "agrein": {"source": "xu-hao/agrein", "channel": "default-branch", "wanted_tag": null, "reason": null},
      "howhard": {"source": "xu-hao/howhard", "channel": "release", "wanted_tag": "v7.3.3", "reason": null}
    },
    "clients": {},
    "host_snippets": [
      {"client": "claude", "plugin": "house-rules", "path": "/home/user/.claude/CLAUDE.md", "status": "ok"}
    ],
    "agroute_config": {"path": "/home/user/.config/agroute/config.toml", "exists": true, "valid": true, "agents": {}}
  },
  "repo": {
    "tracked": {
      "root": "/path/to/repo",
      "is_linked_worktree": false,
      "config": {"source": "gardenia.toml", "valid": true, "values": {}},
      "agents_md": {"exists": true, "has_managed_block": true, "in_sync": true, "layers_referenced": {"agrein": true, "agroute": true, "howhard": true, "agcoord": true}},
      "claude_md": {"status": "symlink_to_agents", "target": "AGENTS.md"},
      "howhard_toml": {"exists": false, "valid": null},
      "agroute_toml": {"exists": false, "valid": null},
      "agcoord_toml": {"exists": false, "valid": null}
    },
    "local_state": {
      "git_dir": "/path/to/repo/.git",
      "git_common_dir": "/path/to/repo/.git",
      "howhard_store": {"exists": false, "payloads_sqlite": false, "has_legacy_loose_json": false},
      "agroute_store": {"exists": false, "prices_pending_checked": true, "pending_price_count": 0, "pending_models": []}
    }
  },
  "findings": [
    {
      "scope": "host",
      "severity": "warning",
      "component": "agy:agcoord",
      "message": "Version drift in client 'agy' for 'agcoord': plugin is 0.9.1 while host CLI is 0.10.1.",
      "remediation": "agy plugin uninstall agcoord && agy plugin install https://github.com/xu-hao/agcoord"
    }
  ]
}
```

`host.multiplexer` reports the platform terminal multiplexer check required by `portula`:
`binary` (`"tmux"` on Linux, `"zellij"` on Windows, `null` when skipped), `min_version`
(`null` on Linux, `"0.44.0"` on Windows), `installed`, `path`, `version` (probed from
`zellij --version` on Windows), `status` (`"ok"`, `"missing"`, `"outdated"`, `"error"`, or
`"skipped"`), and `reason` (`null`, `"not-on-path"`, `"below-min-version"`,
`"version-probe-failed"`, or `"platform-unsupported"`).

`host.host_snippets` lists each [host snippet](#host-snippets) block that is wanted or left over: `status` is `ok`,
`missing`, `drifted`, `stale`, `malformed`, `unavailable`, or `not-installed` (`path` can then be `null`).

`host.leftover_clis` is keyed by package name and is `{}` when no retired CLI is installed. An
entry carries `package`, `binary`, `path`, `version` (`null` when it does not answer
`--version`), `installers`, the subset of `["uv", "pipx"]` that lists the package, and
`plugins`, which maps every client found on `PATH` to the state of its installed copies of the
package's plugin: `status` (`absent` when none is installed, `plugin-only` when every copy is
0.9.0 or later, `legacy` when any copy is older or unversioned and so still runs the CLI, or
`unknown` with an `error` when the client's plugins could not be read), `managed` (whether the
host config lets setup manage the plugin on that client), `on_path` (whether the client's binary is
on `PATH`), and `entries`, one object for each installed copy in every scope the client reports: `id`
(as the client lists it: `agrein@<marketplace>` on Codex and Claude Code, `agrein` on Antigravity),
`scope` (`user` for Codex and Antigravity; Claude Code reports `user`, `project`, `local`, or
`managed`, any other scope as it lists it, and `null` when it lists none), `version` (`null` when
unreadable), `enabled`, `project_path` (the project of a `project` or `local` copy, `null` otherwise),
and the copy's own `status` (`plugin-only` or `legacy`). For the `agrein` CLI left by 0.8.0 it is paired
with a `warning` finding in the `host` scope whose component is `agrein`.
`repo.tracked.agrein_toml` and `repo.local_state.agrein_store` are no longer reported: leftover
agrein files appear only as `repo`-scope `warning` findings with the components `agrein-toml` and
`agrein-store`.
