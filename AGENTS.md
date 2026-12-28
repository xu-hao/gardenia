# gardenia contributor instructions

Keep this file limited to repository-wide guardrails. Follow the canonical contracts and
procedures listed in [docs/index.md](docs/index.md), the
[contributor workflow](docs/contributing.md), the
[CLI and schema reference](docs/reference.md), and the
[release guide](docs/releasing.md). End changed work with the four-part
[session handoff](docs/session_handoff_format.md).

<!-- gardenia:begin -->
- Add canonical docs plus a `CHANGELOG.md` entry for user-facing changes. Tests stop and remove
  all they create and never touch `~/.codex`, `~/.claude`, `~/.gemini`, `~/.config`, or `~/.local`.
- Docs-only changes (every path `README.md`, `CHANGELOG.md`, `AGENTS.md`, Markdown in `docs/`, or
  a `docs/assets/` `.png`/`.svg` with provenance in `docs/assets/README.md`) skip tests and the
  gate; verify the PR file list and diff, then merge via the forge.
- Never put private project names, machine-local paths, or other repositories' issue links in
  tracked files, commits, or pull requests.
<!-- gardenia:end -->

<!-- agrein:begin -->
Size intake proportionally: ticket-delivery for a single ticket (with
bug-investigation for defects), epic-queue for one epic or nested sub-epics,
project-coordinator for multiple epics, triage, or releases; honor explicit
workflows. Use owner-escalation for rulings/live approvals, status-report for
status/ETA, and handoff to wrap up. Delegate non-trivial implementation,
bug-fix, and review work where subagents exist; keep read-only checks, ticket
upkeep, escalations, and single-session fallback inline. Briefs name role and
scope. Respect tracker assignees: claim yours first, update on handoff/park.
Leaf workers and reviewers work directly (no CLI agents); coordinators dispatch.
<!-- agrein:end -->

<!-- agroute:begin -->
Before delegating an authorized task to a worker, invoke the installed `agroute` and `howhard` skills to inspect live
quota, select an eligible route, and honor `needs_review` and the native or cross-agent execution plan; report
unavailable routing or exhausted quota instead of bypassing them. Afterward, record the truthful outcome and measured
usage in `howhard` memory. Assigned leaf workers execute their task directly, without recursive delegation.
<!-- agroute:end -->

<!-- agcoord:begin -->
When running checks or landing pull requests, follow the installed `agcoord` skill: pass a
short plain-English `--label` and integer byte resource claims with `agc run`, and keep
heavy checks portable for overflow unless they are host-bound. Where `agc repo-config` reports
repository defaults (`agcoord.toml` or `[tool.agcoord]`), let them supply claims and the
`full` or `land` gate command, and pass only what you need to change. Use one `agc land` request
for gate and publication. Never run `agc` recursively inside an admitted job or merge a
pull request directly.
<!-- agcoord:end -->
