# Changelog

All notable changes to `gardenia` are documented in this file.

## Unreleased

- Promote `windows-latest` GitHub Actions CI (Python 3.11 and 3.12) to run the full `pytest` suite alongside wheel/sdist build verification and strict warning-free Sphinx HTML builds; harden Windows subprocess timeout tree termination, read-only Git packfile cleanup during release checkouts and scratch removal, case-insensitive `GIT_*` hook variable scrubbing and `GARDENIA_REPOS_CONFIG` / `GARDENIA_WORKTREE_ROOT` / `GARDENIA_LOG_DIR` lookup, hermetic `PATH` / `PATHEXT` executable lookup across `repo` and `repos`, and `gardenia repo render` default profile parity inside unconfigured repositories on Windows; and reconcile cross-platform documentation (#124).
- `gardenia repo init` now falls back to writing a tracked single-line `@AGENTS.md\n` import file for `CLAUDE.md` when symlink creation is denied on Windows (e.g., `WinError 1314`), skips an existing `@AGENTS.md` file idempotently without `--force-claude-symlink`, and preserves the original `CLAUDE.md` file if a forced replacement fails unexpectedly (#120).
- `gardenia repo check` now accepts either a `CLAUDE.md -> AGENTS.md` symlink (`status: "symlink_to_agents"`) or a single-line `@AGENTS.md` import file (`status: "import_file"`), diagnoses a bare `AGENTS.md` Git `120000` symlink placeholder (`status: "git_symlink_placeholder"`, materialized when `core.symlinks = false`) with a warning recommending Windows Developer Mode / `git config core.symlinks true` or `--force-claude-symlink` when `claude_symlink = true` outside stealth mode (while still reporting `status: "git_symlink_placeholder"` without a warning when `claude_symlink = false` or under a stealth profile), and emits Windows-native `Remove-Item` deletion commands for leftover `agrein` files on Windows (#120).
- Add Windows subprocess launcher resolution (`PATH` and `PATHEXT` lookup plus safe `.cmd`/`.bat` quoting for spaces, quotes, and `cmd.exe` metacharacters), Windows local path classification (drive-letter, UNC, and backslash paths), shared Windows root and PowerShell quoting helpers, Windows client root resolution (`CODEX_HOME`, `CLAUDE_CONFIG_DIR`), PowerShell remediation formatting for `claude`, `codex`, and staged `agy` installs, and Windows-safe CLI action/recovery formatting (#121).
- Wire Windows host root resolution (`%APPDATA%`, `%LOCALAPPDATA%`, `%USERPROFILE%` over `HOME`, `TEMP`/`TMP`/`TMPDIR` staging, `XDG_*` and explicit env overrides), explicit `PATH`/`PATHEXT` executable lookup, and PowerShell remediation/recovery formatting into `gardenia host check` and `gardenia host setup`, threading `platform` through client home normalization and Codex plugin cache inspection (#122).
- Expand `portula` (`>= 0.4.0`) applicability from Linux-only to Linux and Windows while keeping `agcoord` strictly Linux-only (unless `--with-agcoord`) and keeping macOS skipping `portula` CLI and plugins; generalize companion platform validation so Windows-applicable tools reject Linux-only companions while preserving `linux_only` overrides in host `config.toml`; and add symmetric `error`-severity terminal multiplexer verification (`host.multiplexer`, component `multiplexer`) in `gardenia host check` (`tmux` on Linux, native `zellij >= 0.44.0` on Windows with no fallback multiplexer, and `skipped` / `platform-unsupported` on macOS or when `portula` does not apply) (#122).
- Support native Windows fleet roots (`%APPDATA%\gardenia\repos.toml`, `%LOCALAPPDATA%\gardenia\logs`, `%TEMP%` / `%TMP%` worktree root without probing `/var/tmp`), `Scripts\python.exe` virtualenv provisioning, native single `profile.gate` execution via `COMSPEC` / `cmd.exe /d /s /c` (preserving embedded quotes and failing with actionable remediation when a `bash` gate runs without `bash` on `PATH`), Windows-aware `detect_default_gate`, and default `tools = ["agrein", "agroute"]` for new repositories without a saved profile on Windows while keeping existing profiles and `render_managed_block` byte-identical (#123).

## 0.9.0 — 2026-12-28

- Run `gardenia host setup` before upgrading Portula to 0.5.0. Setup can keep
  Portula 0.4.0 because it meets the minimum. To get 0.5.0, upgrade Portula
  explicitly with the installer that manages it.

- Gardenia now checks that `portula` has the `agroute` and `howhard` CLIs and plugins. Host configuration rejects gaps in client or platform coverage. Host checks name the dependency in companion findings and expose `requires_tools` and `requires_plugins` in JSON.
- Minimum CLI versions rise to `howhard` 7.3.3, `agroute` 0.18.1 and `portula` 0.4.0. The offline `agrein` block now follows 0.12.0 intake guidance for tickets, epics and projects.

## 0.8.0 — 2026-12-27

- A `[[plugins]]` entry in the host `config.toml` can set `host_snippet = true`, with optional `[plugins.params]`, to have `gardenia host setup` keep the plugin's `AGENTS.snippet.md` block in each listed client's user-level instructions (Codex `AGENTS.md`, Claude Code `CLAUDE.md`, and `rules/AGENTS.md` in the installed Antigravity plugin), and `gardenia host check` report missing, drifted, malformed, or stale blocks under `"scope": "host"`. Setup changes only the block, removes it when the option is turned off, and never writes a repository's own instruction file (#110).
- JSON changes: `host check --json` gains `host.host_snippets`, and `host setup --json` can carry actions with component `host-snippet:<client>:<plugin>` (#110).
- **Breaking template change:** trim the `<!-- gardenia:begin --> ... <!-- gardenia:end -->` block rendered by `gardenia repo render` and `gardenia repo init` to repository-profile and host-hygiene guardrails only: canonical docs and optional `CHANGELOG.md` entries (`[params.gardenia] changelog`), hermetic test isolation, the documentation-only exemption (`[params.gardenia] docs_exemption`), the direct merge-gate fallback (emitted only when `agcoord` is absent from `tools`), and public-repository privacy. Workflow and release-readiness rules already owned by `agrein` and `agcoord` (issue tracking, `/var/tmp` worktrees, complete check logs, behavioral and failing-test-first TDD phrasing, `agc run` / `agc land <pr>`, live-operation approvals, and the `later`-label release rule) are removed from the `gardenia` block; `docs/releasing.md` now uses three-state GitHub milestones (`no milestone`, semver `X.Y.Z`, and `Backlog`). Run `gardenia repo init` (or `gardenia repos upgrade`) to refresh existing repositories; until then `gardenia repo check` reports older blocks as drifted (#108).
- `gardenia repos upgrade` runs direct gates (when `agcoord` is not used) with `bash -c` instead of `bash -lc`, so login profiles such as Debian's `/etc/profile` do not reset `PATH` and drop the provisioned virtualenv's `bin/` directory before the gate runs (#106).
- The repository declares an AGCoord overflow image (`.agcoord/overflow.json` and `.agcoord/Dockerfile`: Python 3.12 with `git` and the test, build, and docs dependencies), so a portable `agc run` check can run in an overflow pool without a host virtual environment. Landings stay local (#106).

## 0.7.2 — 2026-12-21

- The sdist and wheel are built with `flit_core`, which gives every file in them mode 0644, or 0755 for an executable script, whatever the umask and file modes of the build. With setuptools, a build with umask 077 made files that only their owner could read. The sdist no longer contains `MANIFEST.in`, `setup.cfg`, or `src/gardenia.egg-info/`, and the wheel has no `top_level.txt` (#100).

## 0.7.1 — 2026-12-21

- Release trials can catch malformed Claude Code dependencies before replacing a working plugin, and final-directory refusals name the release actually fetched (#95).
- On the release channel, setup tries Claude Code and Codex releases in temporary client directories before replacing a working checkout. When an isolated trial shows a refusal, setup keeps the working release. Some configurations cannot be judged by a trial; setup then uses the existing release checks (#93).

## 0.7.0 — 2026-12-20

- **Changed:** `gardenia host setup` leaves installed plugins disabled on every client, including refreshes and channel switches, with and without `--upgrade`. Claude Code updates preserve the state; Antigravity reinstalls restore it with `agy plugin disable`; disabled Codex refreshes are skipped because `codex plugin add` enables the plugin. An otherwise unchanged disabled plugin gets one skip. Missing plugins are still installed and enabled. `host check` names the client's own enable command, including after a failed switch. When a failed step's remaining commands include disabling the plugin, setup tells you to run those commands and warns that another setup run would leave it enabled (#88).
- `host setup` and `host check` always read user plugin state outside projects, and setup runs plugin commands there on every channel, so project overrides neither change the plan or report nor get edited (#87).
- Release validation refuses Claude Code marketplace entries with an empty or absolute `metadata.pluginRoot`. The reference names both marketplace files and explains which client checks setup leaves out and how failed steps report remaining commands (#89).
- `gardenia host setup` can install agent plugins from their newest release tag instead of from the default branch. Set `plugin_channel = "release"` in the host `config.toml` for every plugin, or `channel = "release"` (or `"default-branch"`) in one `[[plugins]]` entry. Any other value is a configuration error with exit code `2`, and so is `channel = "release"` on a plugin whose `source` is a local path. Without the setting, plugins still come from the default branch, through the same commands as before (#85).
- On the release channel, only `vMAJOR.MINOR.PATCH` tags count, and a plugin with a linked CLI does not go past the version of that CLI on the host. When the tags cannot be read after three attempts, or no tag fits, setup skips the plugin with the reason and leaves the installed copy as it is; it never falls back to the default branch (#85).
- Every client installs a release from gardenia's own checkout of the tag, `${XDG_DATA_HOME:-~/.local/share}/gardenia/releases/<plugin>/`, which is complete before any plugin step runs. Setup keeps the old checkout, and skips the plugin with the reason, when one of the host's clients cannot install the release, for example because its marketplace file is missing or names another repository. The first switch of an installed Claude Code or Codex plugin, in either direction, removes its marketplace and adds it again. In Claude Code that deletes the plugin's saved options and data, and the plan and `--dry-run` say so. A switch keeps a disabled Claude Code or Antigravity plugin disabled. It is skipped for a disabled Codex plugin, and when it would also remove a copy that setup does not manage (#85).
- `gardenia host check` shows each plugin's channel and, on the release channel, the wanted tag. It warns about a copy whose version is not that tag's or that comes from the other channel, and about a release that is unknown (#85).
- When a step for a plugin fails, `gardenia host setup` lists the commands that are left for it. Printed commands quote arguments for a shell, such as a path with a space (#85).
- JSON changes: `host check --json` gains `host.plugins`, `host.config.plugin_channel`, and `host.clients.<client>.plugins.<plugin>.from_release`, and the `install_path` of a Claude Code plugin from a release is in gardenia's checkout, where Claude Code reads it. `host setup --json` has a `write_file` action with component `release:<plugin>` for each release that it fetches, and a failed action for a plugin has `recovery`, the commands that are left (#85).

## 0.6.0 — 2026-12-19

- **Breaking:** `gardenia` reads each agent client only through its documented command line, with one adapter per client (`src/gardenia/clients.py`). Codex plugin state now comes from `codex plugin list --json --disable remote_plugin`, not from `~/.codex/config.toml` or the plugin cache. A Codex that is not on `PATH` is not inspected, as Claude Code and Antigravity are not: its copies no longer keep the `agrein` CLI, and a plugin whose snippet is found only in Codex's cache is not resolved while `codex` is off `PATH` (#76). JSON changes: `host check --json` gains `host.clients.<client>.version`; `host.clients.codex.plugins.<plugin>` takes `installed`, `version`, and `marketplace_present` from the Codex listing, takes `install_path` from the Codex cache under `CODEX_HOME` (`~/.codex` when it is unset or empty), and loses `version_source`; `host.clients.codex.error` reports a failed Codex listing instead of an unparseable `config.toml`; `host.leftover_clis.agrein.plugins` has no `codex` entry while `codex` is off `PATH`; `host.clients.<client>` gains `error_command`, and `host.clients.claude.plugins.<plugin>` gains `id`; `repo check --json` loses `repo.local_state.howhard_store.store_json`, which read the undocumented howhard `store.json`; and `host setup --json` `claude plugin enable` commands gain `--scope user` and name only `<name>@<name>`, with new `skip` actions when the Claude Code copy that gardenia reads is not `<name>@<name>` in the user scope, and for a CLI kept after a refresh that exited `0`. The full list is in the client interfaces section of the reference. The leftover `agrein` CLI is found through `pipx list --json` instead of `pipx list --short`; `--json` is in pipx 0.16.2.0 and later, and `--short` only in 1.1.0, so every pipx that the previous version could read has `--json`.
- `gardenia host setup` re-reads every client after this run's refreshes, before it removes the `agrein` CLI, and keeps the CLI when a legacy copy is still listed even though its refresh exited `0`. A `--dry-run` cannot see that re-list, so it still plans the removal (#76).
- `gardenia host setup` manages one Claude Code copy of a plugin, `<name>@<name>` in the user scope. It enables that copy with `claude plugin enable <name>@<name> --scope user` when it is disabled, updates it under `--upgrade`, and installs it when no copy of the plugin is listed. When the copy that gardenia reads from `claude plugin list --json` (the id `<name>@<name>` first, then the user scope, then an enabled copy) is not that user copy, setup plans no install, update, or enable for the plugin, and records one `skip` action that names the copy's id, scope, and version. Where the user copy is listed beside another copy, setup plans it as usual and adds nothing for the other copy (#76).
- An installed plugin version that cannot be parsed is reported as a version `gardenia` does not recognize, and it still counts as older. An undecodable plugin list from a client no longer makes that plugin's `[params]` unverified: the plugin is checked against its local snippet (#76).
- `gardenia` finds a Codex copy of a plugin by its `pluginId` (`<plugin>@<plugin>` or `<plugin>@<marketplace>`), so an entry without a `name` still counts. A client's plugin list is unreadable when an installed entry is not an object, or when the key that names its plugin does not hold an identifier of the documented form: `pluginId` for Codex and `id` for Claude Code take `<name>@<marketplace>` with no whitespace, and `name` for Antigravity takes a bare name with no whitespace or `@`. A Codex `available` entry that is not an object also makes the list unreadable. The plugin's state is then unknown, and `gardenia host setup` keeps the `agrein` CLI instead of counting the plugin as absent. The removal guard counts a copy whose plugin name differs only in case, so `Agrein@agrein` keeps the CLI, but no refresh is planned for it. The Claude Code up-to-date note names `<name>@<name>`. The Codex plugin cache is read only for a marketplace and a version that are each one path name. `gardenia host check` reports a Claude Code plugin from the copy it reads, with that copy's own id, scope, version, and install path, so a copy that is only project-scoped or from another marketplace is shown as installed (#76).
- `gardenia host setup` counts a pipx environment as the `agrein` CLI's copy only when both its name and its recorded `main_package.package` normalize to `agrein`. Missing or malformed metadata counts as no copy, so nothing is uninstalled on its strength (#76).
- Output from `uv tool list` or `pipx list --json` that is not UTF-8 is read as a failed list, and a relative `CODEX_HOME` is resolved against the current directory, so the Codex `install_path` it reports is absolute (#76).
- `gardenia` lists Codex plugins with `codex plugin list --json --disable remote_plugin`, which turns off OpenAI's remote plugin catalog for that command, so plugins that exist only in that catalog are not seen. If Codex exits non-zero for that command, `codex plugin list --json` runs once instead, and a timeout is not retried. Each client's plugin list has a 30-second timeout; every other probe keeps 5 seconds. A plugin that `gardenia` does not see is not counted for the `agrein` CLI guard (#76).
- When a client's plugin list cannot be read (a timeout, a non-zero exit, or malformed output), `gardenia host setup` plans no plugin command for that client. Each managed plugin gets a `skip` action that says its state is unknown and names the command that shows why, and `gardenia host check --json` gives that command as `host.clients.<client>.error_command`. `gardenia host check` exits 1 for the error, and `gardenia host setup` exits 0, because a skip is not a failure. The `agrein` CLI is kept, and a readable list with no plugins still gets its installs (#78).
- The `gardenia` block that `gardenia repo init` stamps into `AGENTS.md` gains a release rule as its last line: ``- Start a release only when every open issue except the release's own carries the `later` label.`` The `later` issue label marks work the owner deferred, which does not block a release. `gardenia` does not create the label, because `repo init` makes no call to the forge; create it once per repository with `gh label create later --description "Deferred by the owner; does not block a release"`. Run `gardenia repo init` (or `gardenia repos upgrade`) to refresh the block; until then `gardenia repo check` reports the older block as drifted. The release checklist of `gardenia` itself starts with the same rule (#79).
- **Breaking:** `agrein` is plugin-only from 0.9.0, with no CLI, so `gardenia` stops managing an `agrein` CLI. The built-in `agrein` tool is gone: `host.clis` has no `agrein` entry, and the `agrein` plugin, no longer linked to a CLI, is installed and refreshed like any other plugin without comparing its version to one (`gardenia host setup --upgrade` refreshes a stale copy). A host config `[[tools]]` entry named `agrein` that only overrides `min_version`, or a `[[plugins]]` entry with `cli = "agrein"`, now fails with exit `2`; delete it, or give the tool an `install_target` to manage that CLI yourself (#74).
- `gardenia host setup` removes a leftover `agrein` CLI that `uv` or `pipx` lists, so `agrein coord` cannot start a second coordinator beside `portula`. The removal (`uv tool uninstall agrein`, `pipx uninstall agrein`, or both) is the last step of the plan, and is planned only when every installed copy of the agrein plugin, on every client that can be read, in every scope (`user`, `project`, and `local`) and from every marketplace, enabled or disabled, gets refreshed earlier in the same run or already runs a plugin-only version (0.9.0 or later), because an installed 0.8.0 plugin still runs `agrein hook` on every session start. Setup checks every client found on `PATH`, not only the `--clients` selection. It reads Codex through `codex plugin list --json --disable remote_plugin` and counts every installed `agrein@<marketplace>` entry as a copy, at the version Codex reports, or at an unknown version, which counts as older, when it reports none. A client that is not on `PATH`, Codex included, cannot be listed and is not considered, and `claude plugin list --json` reports the project and local copies of the project it runs in. Setup refreshes only `agrein@agrein`, and on Claude Code only its user scope. When a copy would be left running an older plugin, because its client is outside `--clients`, because a host config `[[plugins]]` entry for `agrein` leaves its client out, because its plugin version or list cannot be read, or because setup never refreshes it (a Claude Code copy in the `project`, `local`, or `managed` scope, in any other scope, or with no scope, which is never taken for the user scope, or a copy from another marketplace on Claude Code or Codex), setup keeps the CLI and plans a `skip` action that names the client, the scope, the version, the `agrein@<marketplace>` id, and the project path, with the `gardenia host setup --upgrade --clients <client>` run, host config change, `claude plugin update agrein@agrein --scope project` (or `uninstall`) command run in that project, or `codex plugin marketplace upgrade <marketplace>` and `codex plugin add agrein@<marketplace>` (or `codex plugin remove`) commands that let a later run remove it. A failed refresh still stops the run before the removal. `--dry-run` shows the plan. A CLI that neither installer lists is left in place with its path, and a host config tool named `agrein` is never removed (#74).
- `gardenia host check` reports a leftover `agrein` CLI on `PATH` as a `host` `warning` that names the clients, and the scope and project of a project-scoped copy, whose installed agrein plugin still runs it, with the command that deals with them (a `gardenia host setup` run, or the `claude plugin` command to run in that project) as its remediation. The report is also in the new always-present `host.leftover_clis` object (`package`, `binary`, `path`, `version`, `installers`, and `plugins`, the state of the agrein plugin on every client that could be read, including those outside `--clients`, with `status`, `managed`, `on_path`, and an `entries` list of every installed copy, including a Codex copy from another marketplace, and its `id`, `scope` (`null` when Claude Code lists none), `version`, `enabled`, and `project_path`) and in the human report (#74).
- `gardenia host setup` no longer plans `claude plugin enable` for a disabled Claude Code plugin that exists only in the `project`, `local`, or `managed` scope, or in a scope `claude plugin list --json` does not list. Setup touches only the user scope, and the unscoped command would enable that copy in the project's settings or fail the run. It plans a `skip` action that names the copy and leaves it as it is instead (#74, #76).
- **Breaking:** `gardenia repo check` no longer treats `agrein.toml` or `<git-common-dir>/agrein/` as live. `repo.tracked.agrein_toml` and `repo.local_state.agrein_store` are removed from the JSON report, `agrein.toml` syntax is no longer validated, and the human report drops its agrein store line. Either path that exists is reported as a deletable leftover `warning` (component `agrein-toml` or `agrein-store`, with the deleting command as its remediation) that `--strict` fails on, and `gardenia` never deletes it (#74).
- Add `portula` to the default stack. `gardenia host setup` installs the `portula` CLI (`>= 0.2.0`, Linux only) with `uv` or `pipx` and its plugin on every target client (`portula@portula` from the `portula` marketplace on Codex and Claude Code, the GitHub repository on Antigravity), upgrades a CLI below its minimum, and refreshes a plugin that drifted from its CLI. `gardenia host check` verifies the CLI and plugin versions. Where the `portula` CLI is skipped as `platform-unsupported` (non-Linux), its plugin is skipped on every client too, because its hooks run `portula`: setup plans a `skip` action that says so, and `host check` reports the plugin as skipped (`status: "skipped"`) instead of missing. `portula` needs `tmux`, which `gardenia` neither installs nor checks, and ships no `AGENTS.snippet.md`, so it adds no `AGENTS.md` block and is not in the default `tools` selection (#73, #81).
- Release order: ship the `gardenia` release that removes the `agrein` CLI only after agrein's plugin on its default branch no longer registers hooks that call `agrein`, because `gardenia` installs plugins from there. Then run `gardenia host setup` on each host (preview it with `--dry-run`). The packaging and release guide describes the order (#73, #74).

- `gardenia host setup` no longer moves the `agc` client to a different minor release line from an AGCoord broker it leaves in place, which made every `agc` command fail. Unless the same run installs or upgrades the broker (`--broker enforced`, `--broker user`, or a user-mode refresh under `--broker auto`), the client is installed or upgraded only within the running broker's minor line (for example `uv tool install --upgrade 'agcoord>=0.14.0,<0.15.0'`), and a client already on another line is returned to the broker's line. When the broker version cannot be read, the client is held to its own current line instead of being upgraded freely. Setup refuses with exit `2`, naming both versions and `gardenia host setup --upgrade --broker enforced`, when the client cannot be kept on that line. `gardenia host check` reports the broker version (`host.broker.version`) and a client/broker minor mismatch as an `agcoord-broker` error with `reason: "version-mismatch"` (#71).

## 0.5.0 — 2026-12-16

- Manage `agrein` (`>= 0.7.0`) as a built-in host CLI alongside its plugin: `gardenia host setup` installs and upgrades the `agrein` CLI and refreshes drifted client plugins, while `gardenia host check` verifies `agrein --version >= 0.7.0` and reports CLI-vs-plugin version drift (#65).
- Refresh installed client plugins in the same `gardenia host setup` run that installs or upgrades their linked CLI, without `--upgrade`, and enable a disabled Claude Code plugin after refreshing it, so a second run is no longer needed (#65).
- Check optional tracked `agrein.toml` TOML syntax (`repo.tracked.agrein_toml`) and report optional per-clone `<git-common-dir>/agrein` store presence additively (`repo.local_state.agrein_store` and human-readable `gardenia repo check` output) without requiring initialization when absent (#65).
- Refresh the built-in offline `_AGREIN` fallback snippet in `src/gardenia/snippets.py` to match `agrein`'s canonical `AGENTS.snippet.md` (`workstream-coordinator`, `handoff`, and top-level delegation vs. leaf/epic worker roles) (#65).

## 0.4.1 — 2026-12-10

- Stage Git plugin sources unsupported by `agy` in a temporary shallow clone, acquiring refreshes before uninstalling the existing plugin (#59).

## 0.4.0 — 2026-12-08

- Exempt pure managed-block policy refreshes (`AGENTS.md` and/or `CLAUDE.md` under `--sync-policy`) from repository gates, virtualenv provisioning, and `agc` during `gardenia repos upgrade` whenever no dependency or lockfile upgrades run (`--no-upgrade-locks` or host-tool-only `--package` values), recording `skip_gate:policy_sync` and landing via `gh pr merge --merge --delete-branch` (`gh_pr_merge_policy_sync`) regardless of `[params.gardenia] docs_exemption`; pure policy-sync pull requests also land via `gh_pr_merge_policy_sync` after gated sweeps when lockfiles did not change (#54).

## 0.3.1 — 2026-12-01

- Run `gardenia init` inside a Git repository to configure the workstation and repository in one command. New repositories get a detected gate and a saved profile. Preview both phases with `--dry-run` (#48).
- Running `gardenia` without arguments now prints a short command guide and exits successfully (#48).
- The README and quickstart now lead with first-time setup and explain what each tool does for your coding agents (#48).

## 0.3.0 — 2026-12-01

- **Breaking profile change:** unified all plugin selection under `tools = [...]`.
  Removed top-level `routing` / `agcoord` and their CLI flags; old profiles receive a
  migration error. Omission defaults to `["agrein", "agroute", "agcoord"]`, while explicit
  lists (including `[]`) are preserved and always serialized. `--tools` replaces the list,
  `--tool` adds entries, and `--no-tools` clears it. Selecting both `agroute` and `howhard`
  is rejected. Selected `agcoord` always requires `agc`, with no automatic direct-gate
  fallback; deselected built-in blocks are cleaned up by `repo init` (#44).
- Added `docs/creating-a-tool.md`, a practical standalone three-host plugin guide covering
  manifests, CLI versions, repository snippets, typed parameters, isolated validation,
  and host/repository registration (#44).

- Added Gardenia's `agcoord.toml` with local-only check and landing defaults. The
  stamped `agcoord` guidance and built-in fallback now tell agents to use repository
  defaults reported by `agc repo-config` (`#42`).
- **Breaking profile change:** removed the `cpu`, `memory_gb`, `tmpfs_gb`, `no_overflow`,
  and `docs_exemption` profile keys and the `--cpu`, `--memory-gb`, `--tmpfs-gb`,
  `--no-overflow` / `--allow-overflow`, and `--docs-exemption` / `--no-docs-exemption`
  flags (including the `--docs-only-exemption` aliases). A profile that still sets a removed
  key is rejected with exit code `2`. To migrate, delete the resource keys (gate and resource
  settings belong to `agcoord`), delete `docs_exemption = true`, and move
  `docs_exemption = false` into a `[params.gardenia]` table (`#40`).
- **Breaking template change:** the `gardenia` block no longer embeds `agc --resource`
  claims. `agcoord = "auto"` and `agcoord = "required"` now render a one-line gate rule;
  the `required` rule does not name the profile's `gate` command. Run `gardenia repo init`
  or `gardenia repos upgrade` to refresh existing repositories (`#40`).
- Added generic typed plugin parameters. A plugin may ship `gardenia.plugin.toml` with
  `[params.<key>]` schemas (`bool`, `int`, `float`, `str`, `list[str]`, with `required`,
  `default`, and `choices`); repositories set `[params.<plugin>]` tables or pass the
  repeatable `--param <plugin>.<key>=<value>` flag to `repo init` / `repo render`. Invalid
  params exit `2` there and are `repo` errors in `repo check`. `{{<key>}}` placeholders in
  that plugin's `AGENTS.snippet.md` are substituted. `gardenia` itself declares
  `[params.gardenia] changelog` and `docs_exemption` (both default `true`) (`#40`).
- `repo check` and `repo render` now read plugin manifests from the host to validate
  params, which includes running `claude plugin list --json` and `agy plugin list --json`
  when those clients are on `PATH`. A missing plugin or broken host configuration still
  never fails them (`#40`).
- `gardenia repo check` validates the TOML syntax of `<repo>/agcoord.toml` when present,
  without inspecting its keys (`#40`).
- `gardenia repos upgrade` runs `agc run` / `agc land` with only `--label` when the
  repository has `agcoord.toml`, leaving the gate and resources to `agc`. This needs an
  `agc` release that reads that file and supplies the command for both; `agc` 0.10.6
  refuses such a submission, so the sweep fails without publishing. Repositories without
  the file get `--no-overflow --resource cpu=4 --resource memory=4294967296` and the profile
  gate (`#40`).
- **Breaking template change:** the `<!-- gardenia:begin --> ... <!-- gardenia:end -->`
  block is now compact. For the default profile it drops from 59 to 15 lines and keeps
  only repository policy and profile parameters: issue-first tracking, `/var/tmp`
  worktrees with a read-only primary checkout, complete check logs, behavioral testing,
  the documentation-only exemption, the gate rule,
  hermetic tests, no references to private projects or other repositories' issues, and
  per-operation approval for PyPI and live changes. Step-by-step `agr`, `howhard`, and
  `agc` CLI details now come only from each tool's installed skill. Run
  `gardenia repo init` or `gardenia repos upgrade` to refresh existing repositories
  (`#35`).
- `gardenia repo init` and `gardenia repos upgrade` now stamp a sibling block for each
  active built-in plugin: `agrein` always, `agroute` or `howhard` according to `routing`,
  and `agcoord` unless `agcoord = "none"`. Each block comes from the installed plugin's
  `AGENTS.snippet.md`, or from a verbatim copy shipped inside `gardenia` when no installed
  plugin provides one, so offline hosts stamp a deterministic block. Built-in and new tool
  blocks are inserted right after the `gardenia` block instead of at the end of the file,
  and `repo init` removes the block of a built-in plugin the profile no longer activates
  (`#35`).
- `gardenia repo check` judges blocks from repository files alone. It warns when an active
  built-in block is missing or a deactivated one remains, while `gardenia check` and
  `gardenia repos check` also flag built-in blocks that drift from the snippet this host
  would stamp. `gardenia repo render --json` and `gardenia repo init --json` list the
  expected `sibling_blocks` (`#35`).
- Added user-configured CLI tools and agent plugins, including private ones, through a host
  file at `${XDG_CONFIG_HOME:-~/.config}/gardenia/config.toml` (or
  `$GARDENIA_HOST_CONFIG`). `[[tools]]` and `[[plugins]]` entries merge over the built-in
  `agrein`, `agroute`, `howhard`, and `agcoord` stack, and `gardenia host setup` /
  `gardenia host check` manage and audit them across `codex`, `claude`, and `agy`
  (`#36`).
- Added a `tools` list to the repository profile (and a repeatable `--tool` flag).
  `gardenia repo init` and `gardenia repos upgrade` stamp one
  `<!-- <tool>:begin --> ... <!-- <tool>:end -->` block per tool from the installed
  plugin's `AGENTS.snippet.md`. `gardenia repo check` verifies marker presence and
  integrity from repository files alone, while `gardenia check` and
  `gardenia repos check` also verify host installation and block content (`#36`).
- Added `gardenia repo init --stealth`, an untracked profile under
  `<git-common-dir>/gardenia/` for external or shared repositories that must not receive
  committed `gardenia` files or markers (`#36`).
- `gardenia repos upgrade --package <name>` no longer passes a declared or
  user-configured tool name to `uv`, `pip`, or `cargo` unless the repository depends on
  that package, so a private tool name cannot resolve to an unrelated public package
  (`#36`).

Example: a private merge-gate toolkit named `hotgate`. In the host `config.toml`:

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

Then opt a repository in through `gardenia.toml` and run `gardenia repo init`:

```toml
gate = "bash scripts/check"
tools = ["hotgate"]
```

## 0.2.5 — 2026-11-28

- Fixed `gardenia repos upgrade --no-upgrade-locks` skipping test-virtualenv provisioning
  for `pyproject.toml` repositories without `uv.lock`, which ran the gate without the
  project or its test dependencies. The virtualenv is now provisioned whenever the gate
  runs; only dependency upgrades are disabled (`#33`).
- `gardenia repos upgrade --no-upgrade-locks` with policy sync now skips the gate and
  `agc run` when nothing changed (`up_to_date`), or when `docs_exemption` is enabled and
  every changed file qualifies (`#33`).
- `gardenia repos upgrade` now commits the changed files to a temporary local candidate
  branch before running the gate, so gates that require a clean checkout pass. Source-tree
  changes left by virtualenv setup are discarded before the gate, and changes left by a
  passing gate are discarded before `--land` publishes (`#33`).

## 0.2.4 — 2026-11-27

- Raised the minimum required host CLI versions in `gardenia host check`: `howhard` from
  `5.0.0` to `6.0.0`, and `agroute` (`agr`) from `0.6.0` to `0.7.0` (`#31`).
- Updated the rendered `AGENTS.md` routing block (`gardenia repo init` /
  `gardenia repo render` for both `routing = "agroute"` and `routing = "howhard"`) and
  canonical documentation for `howhard 6.0.0`, passing `--host <codex|claude|agy>` on
  `howhard context --auto-decide` and `howhard pick` (`#31`).

## 0.2.3 — 2026-11-24

- Raised the minimum required `howhard` host CLI version in `gardenia host check` from
  `4.0.0` to `5.0.0` (`#29`).
- Updated the rendered `AGENTS.md` routing block (`gardenia repo init` /
  `gardenia repo render` for both `routing = "agroute"` and `routing = "howhard"`) and
  canonical documentation for `howhard 5.0.0` (`context --auto-decide`, evaluating
  `baseline_request` in an independent stateless context only when non-null during
  `context`/`retrieve`/`decide`, or `pick`) (`#29`).

## 0.2.2 — 2026-11-23

- Pass explicit human-readable `--label` flags in rendered `AGENTS.md` `agc run` /
  `agc land` blocks (with queue-display guidance for `agc list` and `agc tui`) and in
  `gardenia repos upgrade` invocations (`#23`).
- Streamlined `README.md` and the Read the Docs overview (`docs/index.md`,
  `docs/architecture.md`, `docs/quickstart.md`) around the *digital artifact factory in a
  box* framing, separating human-facing setup, fleet commands, and live terminal UIs
  (`gardenia`, `agr tui`, `agc tui`) from agent-operated workflow, routing, sizing, and
  merge-queue tools (`agrein`, `agroute`, `howhard`, `agcoord`) (`#19`, `#21`, `#25`).

## 0.2.1 — 2026-11-22

- Hardened `gardenia repos upgrade` virtual environment provisioning, pre-gate diff
  isolation, and gate timeouts (`#15`):
  - Provision temporary virtual environments with `uv venv --seed` so `python -m pip`
    is available inside repository validation gates.
  - Updated `pyproject.toml` provisioning to install all present `("test", "docs", "dev")`
    entries in `[project.optional-dependencies]` (`-e ".[...]"`), resolve PEP 735
    `[dependency-groups]` (`dev`, `test`, `docs`, including recursive
    `include-group` entries), and install `-r docs/requirements.txt` when `"docs"` is
    not already in `[project.optional-dependencies]`; for tool-only repositories without
    `[project]` in `pyproject.toml`, skip `-e .` and install `[dependency-groups]` plus
    `docs/requirements.txt` with `--upgrade`.
  - Capture `changed_files` before running `profile.gate`, remove untracked gate
    artifacts before creating `--land` branches/commits, and stage only `changed_files`
    (`git add -- ...`) instead of `git add -A`.
  - Raised default `GATE_TIMEOUT_SECONDS` from `1800.0` to `7200.0` and added
    `--gate-timeout SECONDS`.
  - Appended `--resource tmpfs_inodes=262144` whenever `tmpfs_gb` is set in both
    rendered `AGENTS.md` `agc` commands (`gardenia repo init|render`) and
    `gardenia repos upgrade` (`agc run` / `agc land`).
- Replaced `docs/assets/gardenia.svg` with five fractal-sized outlined hexagons along an
  open arc and updated provenance in `docs/assets/README.md` (`#16`).

## 0.2.0 — 2026-11-22

- Added `gardenia repos` multi-repository host registry, fleet check, and
  isolated-worktree policy/dependency upgrade sweep (`#9`):
  - Host repository registry at `${GARDENIA_REPOS_CONFIG:-${XDG_CONFIG_HOME:-~/.config}/gardenia/repos.toml}`
    (`format = "gardenia-repos-v1"`) with canonical atomic writes and subcommands
    `gardenia repos list`, `add`, `remove`, `scan`, and `prune`.
  - Integrated automatic primary-checkout registration into `gardenia repo init`
    (`--register` / `--no-register`), skipping linked Git worktrees automatically (and
    refusing explicit `--register` on linked worktrees with exit code `2`).
  - Added `gardenia repos check` (`gardenia-repos-check-v1`) to verify all registered,
    discovered, or explicit `--repo` checkouts in one read-only pass.
  - Added `gardenia repos upgrade` (`gardenia-repos-upgrade-v1`) to sync policy, refresh
    `uv.lock` / `Cargo.lock` or provision fresh virtual environments for unpinned
    `pyproject.toml` repositories, run each repository's configured gate (via `agc run`
    when applicable) inside disposable isolated worktrees without ever mutating primary
    checkouts, persist failure logs under `XDG_STATE_HOME` / `--log-dir`, optionally
    file deduplicated GitHub issues (`--file-issues`), and optionally open and land
    verified updates (`--land`, honoring `docs_exemption`).
- Replaced `docs/assets/gardenia.svg` with the borderless four-blossom Fibonacci
  Golden-Rectangle *Gardenia jasminoides* mark (`89 : 55 : 34 : 21` for `agrein`,
  `agcoord`, `howhard`, and `agroute`) and updated provenance in
  `docs/assets/README.md` (`#7`, `#10`).

## 0.1.1 — 2026-11-22

- Bounded the AGCoord broker probe in `gardenia host check` with `agc --json list --limit 1`
  and raised `BROKER_PROBE_TIMEOUT_SECONDS` from `10.0s` to `30.0s` so large historical run
  counts and concurrent cgroup activity do not trigger false probe timeouts (`#3`).
- Distinguished broker probe timeouts (`reason: "timeout"`) from missing/stopped brokers:
  `gardenia host check` now emits a non-destructive `agc --json list --limit 1` remediation
  instead of suggesting `agc host install --user`, and `gardenia host setup` refuses to
  mutate the AGCoord broker (exit code `2`) when the probe times out unless `--broker skip`
  or `--force-broker` is passed (`#3`).

## 0.1.0 — 2026-11-22

- Initial `gardenia` `0.1.0` zero-dependency CLI (`Python 3.11+`, console script `gardenia`)
  implementing strict **per-host** vs. **per-repository** separation:
  - `gardenia host check` — read-only inspection of `howhard`, `agr`, Linux `agc` CLI
    versions and broker enforcement mode (`cgroup-v2` vs. `admission-only`), detected
    coding-agent clients (`codex`, `claude`, `agy`), user-scoped plugin versions and
    CLI-vs-plugin drift (inspecting Codex via `~/.codex/config.toml` and cached
    `plugin.json` without invoking interactive `codex plugin list`), and
    `~/.config/agroute/config.toml` reserve settings.
  - `gardenia host setup` — idempotent installation/upgrade of host CLIs (`uv tool` /
    `pipx`), enforced-broker-safe `agc host` setup (`--broker auto|user|enforced|skip`),
    native plugin installation/refresh across Codex, Claude Code, and Antigravity,
    optional non-destructive `~/.config/agroute/config.toml` reserve defaults, and
    `--dry-run` planning.
  - `gardenia repo check`, `gardenia repo init`, and `gardenia repo render` — explicit
    separation of tracked repository settings (`AGENTS.md` managed block,
    `CLAUDE.md -> AGENTS.md` symlink, `gardenia.toml` / `[tool.gardenia]`, optional
    `howhard.toml` and `agroute.toml`) from local per-clone `.git/` state
    (`.git/howhard` non-destructive pre-4.0 loose JSON warning and `.git/agroute`
    pending price inspection via `agr prices pending --json`), with linked-worktree
    protection and surrounding-prose preservation.
  - `gardenia check` — unified host + repository diagnostic returning the
    `gardenia-check-v1` JSON schema with explicit `scope: "host" | "repo"` findings.
- Added geometric monochrome `docs/assets/gardenia.svg` mark with provenance in
  `docs/assets/README.md`.
- Added Read the Docs Sphinx + MyST + Furo documentation (`docs/quickstart.md`,
  `docs/host-vs-repo.md`, `docs/architecture.md`, `docs/reference.md`,
  `docs/contributing.md`, `docs/releasing.md`, `docs/changelog.md`).
