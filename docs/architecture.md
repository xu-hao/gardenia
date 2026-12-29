# Full-stack architecture

For a plain-English introduction to the five failure modes of autonomous coding agents,
what each tool solves and owns, and how a ticket moves across the stack, start with the
[ecosystem overview](index.md). This page specifies the exact **Coordinator vs. Leaf
Worker** execution contract, CLI handoff files, resource claims, and post-run feedback
protocol enforced by a `gardenia`-managed `AGENTS.md`.

## Coordinator vs. Leaf Worker lifecycle

The runtime protocol separates **coordinating** an epic or ticket queue from
**implementing** a single authorized leaf ticket. Multi-ticket work decomposes into
separate child tickets in the coordinator (`epic-queue`), which routes and dispatches one
worker per ready ticket; an assigned leaf worker executes its ticket end-to-end inside a
dedicated `/var/tmp` Git worktree without re-delegating that same ticket through `agroute`
or `howhard`, and never calls `agc` recursively from inside an already admitted `agc` job.

```text
+------------------------------------------------------------------------------------------+
| COORDINATOR (interactive session in primary checkout or epic control plane)              |
|                                                                                          |
|  1. Triage, dependency DAG & upfront owner rulings                                       |
|     -> agrein: project-coordinator + ticket-delivery + epic-queue + owner-escalation  |
|                                                                                          |
|  2. Filter eligible routes within live subscription quotas & credit reserves             |
|     -> agr usage                                                                         |
|     -> agr candidates --host <codex|claude|agy> --output /tmp/TASK-c.json                |
|        (if price_request != null: look up official prices -> agr prices                  |
|         resolve --file /tmp/TASK-p.json -> re-emit candidates once)                      |
|                                                                                          |
|  3. Choose optimal (agent, model, effort) from history & semantic memory                 |
|     -> howhard context --host <codex|claude|agy> --auto-decide                           |
|        (or context/retrieve/decide evaluating baseline_request statelessly only when     |
|        non-null, or pick --host <codex|claude|agy>) -> /tmp/TASK-d.json                  |
|     -> agr plan --host <host> --decision /tmp/TASK-d.json --json                         |
|                                                                                          |
|  4. Honor needs_review, then dispatch leaf worker:                                       |
|     - target_agent == host_agent -> native subagent tool                                 |
|     - target_agent != host_agent -> returned non-interactive CLI command                 |
+--------------------------------------------+---------------------------------------------+
                                             |
                                             v
+------------------------------------------------------------------------------------------+
| LEAF WORKER (assigned one ticket; implements directly without re-delegating that ticket) |
|                                                                                          |
|  1. Follow agrein: ticket-delivery (+ bug-investigation for defects)                     |
|  2. Create isolated worktree & venv under /var/tmp/<repo>-<N>-*                          |
|     (primary checkout stays strictly read-only)                                          |
|  3. Implement change + focused hermetic tests + docs + CHANGELOG.md                      |
|  4. Run coordinated validation (local cgroup-v2 or remote overflow; --no-overflow        |
|     pins repository gates to local execution when configured):                           |
|     -> agc run --label "<short plain-English summary>" --no-overflow --resource cpu=4    |
|        --resource memory=4294967296                                                      |
|        [--resource tmpfs=<bytes> --resource tmpfs_inodes=262144]                         |
|        -- bash scripts/check                                                             |
|  5. Open PR ("Closes #N") and gate + merge atomically:                                   |
|     -> agc land <pr> --label "land #<pr> <short summary>" --no-overflow                  |
|        --resource cpu=4 --resource memory=4294967296 [...] -- bash scripts/check         |
|     (or verify diff & merge via forge when documentation-only exempt)                    |
|  6. Verify origin/main, issue closure, empty git cherry, clean /var/tmp                  |
|  7. Return session handoff to coordinator                                                |
+--------------------------------------------+---------------------------------------------+
                                             |
                                             v
+------------------------------------------------------------------------------------------+
| COORDINATOR POST-RUN ACCOUNTING                                                          |
|                                                                                          |
|  1. Record actual outcome & measured usage following plan.feedback block:                |
|     -> howhard observe <decision_id> <clean|loud|silent|interrupted> ...                 |
|     -> howhard usage collect / attach ... (matched_receipt or raw_native)                |
|     (later escaped bugs -> howhard attribute-failure skill)                              |
|  2. Distill durable lessons into repository semantic memory:                             |
|     -> howhard memory learn-context / learn (or add / edit / remove)                     |
+------------------------------------------------------------------------------------------+
```

## Protocol invariants across boundaries

1. **Offline price resolution (`agroute` → calling agent → `agroute`)** — `agr` never
   fetches model pricing over the network. When `agr candidates` discovers an unpriced
   model, it returns a `price_request` payload; the coordinator resolves official
   first-party pricing (or classifies an internal harness identifier as `"alias"` or
   `"unlisted"`), persists it locally via `agr prices resolve`, and re-emits candidates
   once so `howhard` compares fully priced inventories whenever prices exist.
2. **Stateless baseline independence (`howhard`)** — Routes are selected via
   `context --host <codex|claude|agy> --auto-decide`, `context` / `retrieve` / `decide`,
   or `pick --host <codex|claude|agy>`. Whenever `baseline_request` is non-null during
   `context` / `retrieve` / `decide`, the baseline capability forecast runs in a fresh,
   independent stateless context so prior debate or sunk-cost bias in the coordinator
   thread does not skew difficulty estimates. `agroute` (`<git-common-dir>/agroute/`) and
   `howhard` (`<git-common-dir>/howhard/`) store repository-local state under
   `--git-common-dir`, so observations and memories are shared automatically across linked
   worktrees of the same clone without being tracked in Git.
3. **Receipt matching vs. raw native feedback (`agr plan` → `howhard observe`)** — `agr
   plan` emits a `feedback` block specifying whether the executed worker matches the
   selected decision receipt (`matched_receipt`, scored directly against `decision_id`) or
   ran on a known different native cell (`raw_native`), preventing misattributed training
   signal when host controls substitute or override a model.
4. **Integer resource claims, local vs. overflow execution, and single landing barrier (`agcoord`)** —
   `agc` resource claims use exact integer bytes for `memory` and `tmpfs` (with `tmpfs`
   paired with `tmpfs_inodes`). These claims are `agcoord` settings; `gardenia` neither
   defines nor renders them. Jobs run
   locally first under delegated `cgroup-v2` slices on managed Linux hosts and can spill
   onto configured remote overflow pools (`agc overflow-ssh`, `agc overflow-gcp-batch`,
   `agc overflow-gcp-run`) when `.agcoord/overflow.json` is present, while `--no-overflow`
   pins repository gates to local execution when configured.
   `agc land <pr>` is the sole repository merge barrier for code, test, config, or
   packaging changes; a documentation-only pull request whose changed file list stays
   strictly within the repository's `AGENTS.md` exemption skips `agc` and merges directly
   through the forge after diff verification.

## Where `gardenia` sits

`gardenia` never sits inside the coordinator-to-worker runtime path above. It provisions,
synchronizes, and audits the environment around that loop:

- **Workstation (`gardenia host`)** — `gardenia host setup` and `gardenia host check`
  ensure `howhard` (`>= 7.3.3`), `agr` (`>= 0.18.1`), `agc` (`>= 0.10.0` on Linux),
  `portula` (`>= 0.4.0` on Linux and Windows, where `host check` also verifies `tmux` on
  Linux and native `zellij >= 0.44.0` on Windows), the
  Linux `agc` broker (preserving active `cgroup-v2` enforcement), user-scoped client
  plugins (`codex`, `claude`, `agy`), and `agroute` reserve configuration
  (`~/.config/agroute/config.toml` on POSIX, `%APPDATA%\agroute\config.toml` on Windows) are
  installed and version-aligned. `agrein` is a plugin only, so no CLI is expected for it, and
  a leftover `agrein` CLI is removed once no client's installed agrein plugin still runs it.
- **Repository (`gardenia repo`)** — `gardenia repo init` and `gardenia repo check`
  render and verify the delimited `<!-- gardenia:begin --> ... <!-- gardenia:end -->`
  contract inside `AGENTS.md` (encoding repository-profile and host-hygiene guardrails —
  canonical docs and optional `CHANGELOG.md`, hermetic test isolation, the
  documentation-only exemption, the direct gate fallback when `agcoord` is absent, and
  public-repository privacy — from `gardenia.toml` or `[tool.gardenia]`), stamp one
  sibling block per active plugin
  from its `AGENTS.snippet.md` (`agrein`, the routing plugin, and `agcoord` on Linux — or
  `agrein` and `agroute` by default for new Windows repositories without a saved profile),
  filling in any [typed plugin parameters](reference.md#typed-plugin-parameters), maintain
  `CLAUDE.md -> AGENTS.md` (falling back to a tracked single-line `@AGENTS.md` import file
  when symlink creation is denied on Windows), validate optional `{howhard,agroute,agcoord}.toml`
  syntax, inspect `<git-common-dir>/{howhard,agroute}/` read-only, and report a leftover
  `agrein.toml` or `<git-common-dir>/agrein/` as deletable without deleting it.
- **Workstation fleet (`gardenia repos` & `gardenia check`)** — `gardenia check` reports
  host and repository findings together with `"scope": "host"` or `"scope": "repo"`, while
  `gardenia repos` (`scan`, `list`, `check`, `upgrade`) audits all registered primary
  checkouts and validates policy or dependency upgrades inside disposable `/var/tmp`
  (POSIX) or `%TEMP%` (Windows) worktrees without touching any primary checkout. See [Host vs. repository
  boundary](host-vs-repo.md) and the [CLI and schema reference](reference.md) for every
  file path and flag.

## Agent client adapters

`gardenia` supports three agent clients, `codex`, `claude`, and `agy`. Each is one `ClientAdapter` in `src/gardenia/clients.py`, and `ADAPTERS` maps each name to its adapter. An adapter owns what gardenia needs from its client: whether the client's command is on `PATH`, its version, the state and copies of each plugin, the commands that install, refresh, enable, and uninstall a plugin, and the setup plan for each plugin.

- An adapter reads a client only through that client's command line, as listed in [client interfaces](reference.md#client-interfaces). It never reads the client's own files for state. There is one exception: for [the release channel](reference.md#the-release-channel), gardenia reads its own mark, `.git/gardenia-release`, in an installed copy. The mark says which release the copy holds. For Antigravity, which does not report where a plugin comes from, it also says from which channel the copy is.
- Code outside the adapters never spells a client name as a string literal, except the `SUPPORTED_CLIENTS` definition in `models.py`. It takes client names from `SUPPORTED_CLIENTS` and chooses an adapter by name from `ADAPTERS`. `tests/test_client_adapters.py` enforces this with a scan of the package source.
- A client whose command is not on `PATH` is not inspected, and its copies are not counted anywhere.

[The release channel](reference.md#the-release-channel) is split along the same line. `releases.py` reads a plugin's release tags, chooses one, and keeps gardenia's checkout of it, and knows no client. Each adapter says whether its client gets a plugin from that checkout (`read_origins`) and whether a checkout has the plugin of its release (`release_problem`), lets the client try to install it (`refusal`), and plans the steps that install from it like those from any other source. `host.py` fetches a release before the first step that needs it and skips the plugin when that fails or an applicable check rejects the release. The adapters recognize temporary client directories through a marker before running trial commands; an unavailable marker or refused control falls back to the ordinary checks. A plausible dependency in any entry or manifest limits Claude Code to a marketplace-only trial; otherwise its full trial can catch malformed dependencies.
