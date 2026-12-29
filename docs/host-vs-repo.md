# Host vs. repository boundary

Mixing workstation setup with repository configuration is the single most common source
of drift, broken CI, and accidentally committed machine paths in multi-agent setups.
`gardenia` enforces a strict three-zone model across its CLI, JSON schemas, and internal
modules:

1. **Per-Host (Workstation / OS User)** — managed exclusively by `gardenia host ...`.
2. **Per-Repository Tracked Policy (Committed in Git)** — managed by `gardenia repo init`
   / `gardenia repo render` and verified by `gardenia repo check`.
3. **Per-Repository Local Clone State (Untracked under `.git/`)** — inspected read-only
   by `gardenia repo check`, shared across linked Git worktrees through
   `git rev-parse --git-common-dir`, and never committed to Git.

## Side-by-side boundary matrix

| Artifact or Setting | Zone | Location | Managed / Checked By | Shared Across |
| --- | --- | --- | --- | --- |
| `howhard`, `agr`, `agc` (Linux), `portula` (Linux & Windows), `gardenia` binaries | **Per-Host** | `~/.local/bin` (or Windows `uv` / `pipx` bin dir) | `gardenia host setup` / `host check` | All repos on workstation |
| Platform terminal multiplexer required by `portula` (`tmux` on Linux; native `zellij >= 0.44.0` on Windows; skipped on macOS) | **Per-Host** | On `PATH` | Verified read-only by `gardenia host check` (`host.multiplexer`, never installed by `gardenia`) | All repos on workstation |
| Leftover `agrein` binary (0.8.0 and earlier; `agrein` is plugin-only now) | **Per-Host** | `~/.local/bin` (via `uv tool` / `pipx`) | Reported by `gardenia host check`; removed by `gardenia host setup` once no installed agrein plugin still runs it | All repos on workstation |
| `agcoord` host broker & cgroup-v2 bindings | **Per-Host** | `~/.local/state/agcoord`, `~/.local/libexec/agcoord`, or `/usr/libexec/agcoord` | `gardenia host setup --broker ...` / `host check` | All repos & worktrees for OS user |
| User-scoped Codex plugins & cache | **Per-Host** | Codex's own plugin state (`codex plugin list --json --disable remote_plugin`); `$CODEX_HOME/plugins/cache/<marketplace>/<pkg>/<version>/` (`~/.codex`, or `%USERPROFILE%\.codex` on Windows, by default) for `AGENTS.snippet.md` | `gardenia host setup --clients codex` / `host check` | All Codex sessions |
| User-scoped Claude Code plugins | **Per-Host** | `~/.claude/plugins/` (`%USERPROFILE%\.claude\plugins\` on Windows; `--scope user`) | `gardenia host setup --clients claude` / `host check` | All Claude Code sessions |
| User-scoped Antigravity plugins | **Per-Host** | `~/.gemini/config/plugins/` (`%USERPROFILE%\.gemini\config\plugins\` on Windows) | `gardenia host setup --clients agy` / `host check` | All Antigravity sessions |
| Subscription plans, quota cutoffs & credit reserves | **Per-Host** | `${XDG_CONFIG_HOME:-~/.config}/agroute/config.toml` (Windows: `%APPDATA%\agroute\config.toml`, falling back to `%USERPROFILE%\AppData\Roaming\agroute\config.toml`; `AGROUTE_USER_CONFIG` and `XDG_CONFIG_HOME` override) | `gardenia host setup --reserve-*` / `host check` | All repos for OS user |
| User-configured tools & plugins | **Per-Host** | `${XDG_CONFIG_HOME:-~/.config}/gardenia/config.toml` (Windows: `%APPDATA%\gardenia\config.toml`, falling back to `%USERPROFILE%\AppData\Roaming\gardenia\config.toml`; `GARDENIA_HOST_CONFIG` and `XDG_CONFIG_HOME` override) | Read by `gardenia host`, `gardenia check`, `repo init` / `render` / `check`, and `gardenia repos check` / `upgrade` | All repos for OS user |
| [Host snippet blocks](reference.md#host-snippets) of plugins with `host_snippet = true` | **Per-Host** | `$CODEX_HOME/AGENTS.md` (`%USERPROFILE%\.codex\AGENTS.md` on Windows), `$CLAUDE_CONFIG_DIR/CLAUDE.md` (`%USERPROFILE%\.claude\CLAUDE.md` on Windows), and `rules/AGENTS.md` in the installed Antigravity plugin | `gardenia host setup` / `host check` | All repos for OS user |
| Checkouts of plugin releases for [the release channel](reference.md#the-release-channel) | **Per-Host** | `${XDG_DATA_HOME:-~/.local/share}/gardenia/releases/<plugin>/` (Windows: `%LOCALAPPDATA%\gardenia\releases\<plugin>\`, falling back to `%USERPROFILE%\AppData\Local\gardenia\releases\<plugin>\`; absolute `XDG_DATA_HOME` overrides) | Written by `gardenia host setup`; read by `host check`, and by the clients that install from them | All Codex, Claude Code, and Antigravity sessions |
| Installed plugin `AGENTS.snippet.md` and optional `gardenia.plugin.toml` files | **Per-Host** | Each client's installed plugin root, or a local-directory plugin source (built-in plugins fall back to copies inside `gardenia`) | Read by `repo init`, `repos upgrade`, `gardenia check`, and `repos check`; read by `repo check` / `repo render` to validate `[params]`, where host problems are never fatal | All repos using the plugin or tool |
| Managed repository registry | **Per-Host** | `${XDG_CONFIG_HOME:-~/.config}/gardenia/repos.toml` (`%APPDATA%\gardenia\repos.toml` on Windows; or `GARDENIA_REPOS_CONFIG`) | `gardenia repos` (`list`, `add`, `remove`, `scan`, `prune`) and primary `repo init` | All fleet sweeps for OS user |
| Upgrade sweep failure logs | **Per-Host** | `${XDG_STATE_HOME:-~/.local/state}/gardenia/logs/` (`%LOCALAPPDATA%\gardenia\logs\` on Windows; or `GARDENIA_LOG_DIR`) | `gardenia repos upgrade` | Local diagnostics only |
| Contributor guardrails (managed block + project rules) | **Per-Repo Tracked** | `<repo>/AGENTS.md` | `gardenia repo init` / `repo render` / `repo check` | All contributors via Git |
| Claude Code root instruction symlink (or `@AGENTS.md` Windows fallback) | **Per-Repo Tracked** | `<repo>/CLAUDE.md -> AGENTS.md` (or single-line `@AGENTS.md`) | `gardenia repo init` / `repo check` | All contributors via Git |
| Gardenia repository profile | **Per-Repo Tracked** | `<repo>/gardenia.toml` (or `[tool.gardenia]` in `pyproject.toml`) | `gardenia repo init --save-config` / `repo check` | All contributors via Git |
| Per-plugin sibling blocks (`<!-- <name>:begin -->`) for active built-ins and declared `tools` | **Per-Repo Tracked** | `<repo>/AGENTS.md` | Stamped by `repo init` / `repos upgrade`; presence and integrity checked by `repo check` | All contributors via Git |
| Stealth repository profile (`repo init --stealth`) | **Per-Repo Local `.git/`** | `<git-common-dir>/gardenia/gardenia.toml` | `gardenia repo init` / `repo check` | Primary checkout + all linked worktrees of one clone |
| Leftover project `agrein` settings (0.8.0 and earlier) | **Per-Repo Tracked** | `<repo>/agrein.toml` | Reported by `gardenia repo check` as a deletable leftover, never deleted | All contributors via Git |
| Optional project `howhard` policy/inventories | **Per-Repo Tracked** | `<repo>/howhard.toml` | Validated by `gardenia repo check` | All contributors via Git |
| Optional project `agroute` overrides | **Per-Repo Tracked** | `<repo>/agroute.toml` | Validated by `gardenia repo check` | All contributors via Git |
| Optional gate command & resource claims | **Per-Repo Tracked** | `<repo>/agcoord.toml` | Owned by `agc`; `gardenia repo check` validates TOML syntax only, and `repos upgrade` [leaves the gate to `agc`](reference.md#how-repos-upgrade-invokes-agc) when it exists | All contributors via Git |
| Per-plugin repository arguments | **Per-Repo Tracked** | `[params.<plugin>]` in the gardenia repository profile | Validated by `gardenia repo init` / `render` / `check` against each plugin's schema | All contributors via Git |
| Leftover `agrein` topology & baton store (0.8.0 and earlier) | **Per-Repo Local `.git/`** | `<git-common-dir>/agrein/` | Reported by `gardenia repo check` as a deletable leftover, never deleted | Primary checkout + all linked worktrees of one clone |
| `howhard` learned store, payloads, & semantic memory | **Per-Repo Local `.git/`** | `<git-common-dir>/howhard/` (`payloads.sqlite3`, `memory.sqlite3`) | Inspected read-only by `gardenia repo check` | Primary checkout + all linked worktrees of one clone |
| `agroute` route history, usage, & resolved prices | **Per-Repo Local `.git/`** | `<git-common-dir>/agroute/` (`routes.sqlite3`, `prices.json`, `usage.json`) | Inspected read-only by `gardenia repo check` (`agr prices pending --json`) | Primary checkout + all linked worktrees of one clone |

## Custom and private tools

The built-in stack (`agrein`, `agroute`, `howhard`, `agcoord`, `portula`) can be extended with your own
CLI packages and agent plugins, including private ones. Which tools exist and where they
install from is **host** configuration. Which tools a repository follows is **repository**
configuration. Each tool stays standalone: it needs no `gardenia` dependency or callback,
only an optional static file. The full schema is in the
[CLI and schema reference](reference.md#host-tool-and-plugin-configuration-configtoml).
For a complete repository blueprint, see [Creating a tool](creating-a-tool.md).

The example below uses a private merge-gate toolkit named `hotgate`.

### 1. Register the tool on each host

`${XDG_CONFIG_HOME:-~/.config}/gardenia/config.toml`:

```toml
[[tools]]
name = "hotgate"
install_target = "git+ssh://git@github.com/<owner>/hotgate.git"
binary = "hotgate"
min_version = "0.1.0"
linux_only = false

[[plugins]]
name = "hotgate"
source = "git@github.com:<owner>/hotgate.git"
clients = ["codex", "claude", "agy"]
cli = "hotgate"
```

- `gardenia host setup` installs or upgrades `hotgate` with `uv` or `pipx` from the private
  SSH repository, and registers its plugin with each listed client. Git authentication is
  whatever your SSH or Git credential setup already provides; do not put tokens in URLs.
- `gardenia host check` verifies `hotgate --version >= 0.1.0`, verifies plugin installation
  and enablement per client, and reports CLI-vs-plugin version drift under
  `"scope": "host"`.
- The plugin comes from the repository's default branch. To run its newest release instead, add
  `channel = "release"` to its entry, or `plugin_channel = "release"` at the top of the file for
  every plugin; see [the release channel](reference.md#the-release-channel).

### 2. Ship `AGENTS.snippet.md` from the plugin

A plugin that wants repository instructions ships a plain, static `AGENTS.snippet.md` at its
root, for example:

```markdown
- Run `hotgate verify` before asking to land a change.
```

The file holds the block body only. It may optionally be wrapped in its own
`<!-- hotgate:begin -->` / `<!-- hotgate:end -->` pair, but must contain no other
`<!-- <name>:begin -->` or `<!-- <name>:end -->` marker, and must not be empty.

Claude Code and Codex install a plugin as `<name>@<name>`, so the marketplace name in the
plugin repository must equal the plugin `name`.

Antigravity installs local directories and GitHub shorthand or bare GitHub HTTPS URLs directly.
For other Git sources, including SSH and URLs ending in `.git`, `gardenia host setup` makes
a temporary shallow clone and installs from it. During a refresh, cloning succeeds before
the existing plugin is uninstalled; the temporary checkout is removed afterward.

To let each repository pass arguments, the plugin can also declare typed parameters in
`gardenia.plugin.toml` next to the snippet, and use them as `{{<key>}}` placeholders:

```toml
# gardenia.plugin.toml
[params.profile]
type = "str"
default = "standard"
choices = ["standard", "strict"]
```

```markdown
- Run `hotgate verify --profile {{profile}}` before asking to land a change.
```

`gardenia` only checks types and substitutes values; what `profile` means stays inside
`hotgate`. See [Typed plugin parameters](reference.md#typed-plugin-parameters).

### Host-wide standing rules

A plugin whose rules should apply in every repository on one workstation, without any repository
naming it, sets `host_snippet = true` in its `[[plugins]]` entry. `gardenia host setup` then keeps its
snippet block in each client's user-level instructions instead. No tracked `AGENTS.md` or
`gardenia.toml` changes, so private rules stay on the host. See
[host snippets](reference.md#host-snippets).

### 3. Opt a repository in

`gardenia.toml` (or `[tool.gardenia]`):

```toml
gate = "bash scripts/check"
tools = ["agrein", "agroute", "agcoord", "hotgate"]

[params.hotgate]
profile = "strict"
```

`gardenia repo init` and `gardenia repos upgrade` then write or refresh this sibling block,
leaving all other content in `AGENTS.md` alone:

```markdown
<!-- hotgate:begin -->
- Run `hotgate verify --profile strict` before asking to land a change.
<!-- hotgate:end -->
```

`tools` is the complete, ordered plugin selection, including built-ins. When omitted,
it defaults to `["agrein", "agroute", "agcoord"]` (or `["agrein", "agroute"]` when
initializing, rendering, or checking an unconfigured repository on Windows); an explicit
`tools = []` selects none.
Choose either `agroute` or `howhard`, since `agroute` already wraps `howhard`.
Selecting `agcoord` requires `agc` for gates and landing; omit it to run `gate` directly.

Each selected plugin contributes its `AGENTS.snippet.md`. Built-ins fall back to copies
shipped inside `gardenia` when no installed plugin provides one. Removing a built-in name
from `tools` makes `repo init` remove its block and `repo check` flag a stale block.
Removing a custom tool leaves its block for manual cleanup. See
[Managed `AGENTS.md` blocks](reference.md#managed-agentsmd-blocks).

### What each check reads

| Command | `gardenia` managed block | Sibling blocks | `[params]` | Host installation |
| --- | --- | --- | --- | --- |
| `gardenia repo check` | Exact match against the profile | Present, well formed, non-overlapping | Validated against the schemas this host can read | Read only for those schemas, never verified |
| `gardenia check`, `gardenia repos check` | Same | Same, plus content compared with the snippet `repo init` would stamp on this host | Same | Verified for custom tools; `gardenia check` also checks the built-in host stack |

`repo render` and `repo check` read the host `config.toml` and plugin directories only to
find parameter schemas. A missing plugin or broken host configuration never fails them, and
params that cannot be validated are reported as information, so CI and machines without a
private plugin still pass `repo check`.

### External or shared repositories: stealth profiles

When a repository must not receive `gardenia.toml` or any managed marker, keep the profile
local to your clone:

```sh
gardenia repo init --stealth --tool hotgate --gate "make test"
gardenia repo check
gardenia check
```

- Only `<git-common-dir>/gardenia/gardenia.toml` is written. `AGENTS.md`, `CLAUDE.md`, and
  the working tree are never modified, so nothing can reach `origin`.
- Once the file exists, later `repo init` runs and `repos upgrade` policy sweeps stay in
  stealth mode. `repo init` may run in a linked worktree because it changes no tracked file.
- `repo check` does not require `AGENTS.md`, `CLAUDE.md`, or markers, and warns if
  `AGENTS.md` contains `gardenia` or declared-tool markers. `gardenia check` and
  `repos check` still verify that the host has each declared tool installed.
- A tracked `gardenia.toml` or `[tool.gardenia]` always takes precedence: `--stealth` is
  refused when one exists, and a leftover stealth file is reported as ignored.
- To switch to a tracked profile, delete the stealth file and run `repo init --save-config`.

Stealth mode governs policy files only. `repos upgrade --land` still opens an issue and a
pull request if dependency lock upgrades change tracked files; pass `--no-upgrade-locks` or
omit `--land` for repositories where that is unwanted.

## Why these boundaries are enforced in code

### 1. Protecting enforced `cgroup-v2` brokers

On Ubuntu 24.04-class hosts with a privileged `cgroup-v2` AGCoord broker, blindly running
`agc host install --user` would replace or conflict with kernel-enforced resource limits.
`gardenia host check` probes `agc --json list --limit 1` (`resource_bindings`) read-only
with a `30s` timeout so large historical run logs do not bloat IPC responses; if the probe
still times out under heavy load, it reports `reason: "timeout"` with a non-destructive
`agc --json list --limit 1` remediation rather than suggesting a user-mode broker install.
`gardenia host setup`:

- Preserves any active `cgroup-v2` enforced broker untouched under `--broker auto`.
- Refuses to mutate the AGCoord broker (`--broker auto`, `user`, or `enforced`) with exit
  code `2` when the `agc --json list --limit 1` probe times out, because `cgroup-v2` vs.
  `admission-only` mode cannot be determined safely (retry when host load subsides, pass
  `--broker skip`, or pass `--force-broker`).
- Refuses `--broker user` with exit code `2` when an enforced broker is detected (unless
  `--force-broker` is explicitly supplied).
- Uses `agc host upgrade --download` (or `agc host install --download`) only when the
  operator explicitly asks for `--broker enforced`.
- Keeps the `agc` client on the minor release line of a broker it leaves in place, since
  the client refuses a broker on another line; see
  [AGCoord client and broker release line](reference.md#agcoord-client-and-broker-release-line).

### 2. Codex inspection through its CLI

`gardenia host check` and `gardenia host setup` read Codex's plugin state with `codex plugin list --json --disable remote_plugin`, as they read Claude Code's and Antigravity's through their own `plugin list --json`. They never read `~/.codex/config.toml`. The plugin cache, whose layout Codex documents, is read only to find a plugin's `AGENTS.snippet.md` and `gardenia.plugin.toml`; [files gardenia reads](reference.md#files-gardenia-reads) lists it. Codex is inspected only while `codex` is on `PATH`. The [client interface limitations](reference.md#client-interface-limitations) list what this relies on.

### 3. Linked worktrees vs. primary checkouts

Under the `agrein` workflow, ticket work happens in temporary linked Git worktrees
(for example `/var/tmp/<repo>-<N>-wt` on POSIX or `%TEMP%\<repo>-<N>-wt` on Windows)
while the primary checkout stays clean.

- `gardenia repo init` refuses linked worktrees by default (exit code `2`) so routine
  onboarding runs in the primary checkout rather than an ephemeral ticket branch; pass
  `--allow-worktree` when intentionally updating `AGENTS.md` inside an issue worktree.
  Even with `--allow-worktree`, `repo init` automatically skips updating
  `repos.toml` (and refuses explicit `--register` with exit code `2`) so ephemeral
  issue worktrees never pollute the host repository registry.
- `gardenia repo check` resolves both `--git-dir` and `--git-common-dir` so it accurately
  locates the shared `.git/howhard` and `.git/agroute` stores, and any leftover `.git/agrein`
  directory, from any linked worktree.
- `gardenia repos upgrade` never mutates any registered repository's primary checkout:
  each repository is evaluated inside a temporary isolated worktree created under
  `--worktree-root` (default `/var/tmp` on POSIX, `%TEMP%` / `%TMP%` on Windows) and
  removed in `finally`, with failure logs persisted under host state
  (`${XDG_STATE_HOME:-~/.local/state}/gardenia/logs/` on POSIX, `%LOCALAPPDATA%\gardenia\logs\`
  on Windows).

### 4. Non-destructive `howhard` legacy payload checks

If a repository's `<git-common-dir>/howhard/` still contains pre-4.0 loose
`requests/*.json` or `decisions/*.json` files, `gardenia repo check` emits a
`scope="repo"` warning pointing to `howhard`'s `migrate-payloads.py` script without ever
deleting or rewriting those files.

### 5. Scope-tagged diagnostics

When you run `gardenia check --json`, every finding explicitly declares
`"scope": "host"` or `"scope": "repo"`. Automation and humans can tell immediately
whether a failure needs a workstation fix (`gardenia host setup`) or a tracked
repository update (`gardenia repo init`).
