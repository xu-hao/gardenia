# gardenia

```{image} assets/gardenia.svg
:alt: gardenia fractal mark
:width: 160px
:align: center
```

When coding agents share a real repo, they can edit your main checkout, exhaust one subscription, or spend too much on a simple fix and too little on a hard one. Parallel tests can swamp your machine, and two PRs that pass separately can break `main` together. One command, `gardenia init`, sets up Claude Code, Codex, and Antigravity to work as a coordinated, self-routing team.

## 60-second quickstart

```sh
uv tool install gardenia
cd /path/to/your/repo && gardenia init
```

Open `claude`, `codex`, or `agy` in that repo and ask for a feature or bug fix. Your agents follow the repository workflow automatically.

## What problem does it solve?

Gardenia installs tools for your coding agents on your machine. It adds compact guardrails to each repo’s `AGENTS.md` while keeping workstation paths out of Git.

| When agents… | What happens automatically | Tool |
| --- | --- | --- |
| Edit your main checkout or skip bug reproduction | Work happens in an issue-specific worktree. A failing test captures the bug before the fix. | `agrein` |
| Burn through one subscription | Available quota determines which clients can take the next task. | `agroute` |
| Guess which model and effort a task needs | Past outcomes help match the task to a model and effort level. | `howhard` |
| Compete for CPU and RAM or land conflicting PRs | Tests queue within resource limits and PRs pass their gate against the current target before merging. | `agcoord` |

`agroute` wraps `howhard`, so the default Linux repository profile lists three plugins covering all four tools. To watch them work, open `agr tui` for routing and quota, or `agc tui` for jobs and merges where AGCoord is enabled.

## Commands

| Command | When to use it |
| --- | --- |
| `gardenia init` | Set up your workstation and the current repo. |
| `gardenia check` | Verify setup and see what needs attention. |
| `gardenia host` | Set up or inspect the workstation separately. |
| `gardenia repo` | Initialize, render, or check one repo’s policy. |
| `gardenia repos` | Register repositories, check a fleet, or plan upgrades. |

## Getting started

- [Quickstart](quickstart.md) — one-command setup and separate host, repository, and fleet controls.
- [Host vs. repository boundary](host-vs-repo.md) — complete side-by-side matrix of
  what belongs on the workstation, what is tracked in Git, and what stays local under
  `.git/`.

```{toctree}
:hidden:
:caption: Getting started

quickstart
host-vs-repo
creating-a-tool
```

- [Creating a tool](creating-a-tool.md) — standalone CLI, three-host plugin manifests,
  repository snippets, typed parameters, and isolated validation.

## Architecture & Reference

- [Full-stack architecture](architecture.md) — end-to-end Coordinator vs. Leaf Worker
  runtime lifecycle across `agrein`, `agroute`, `howhard`, and `agcoord`.
- [CLI and schema reference](reference.md) — exact subcommands, flags, exit codes,
  `gardenia.toml` / `[tool.gardenia]` schema, and the `gardenia-check-v1` JSON report.

```{toctree}
:hidden:
:caption: Architecture & Reference

architecture
reference
```

## Project

- [Contributor workflow](contributing.md) — issues, isolated worktrees, coordinated
  checks, and atomic landing.
- [Packaging and release](releasing.md) — versioning, wheel verification, and release
  guardrails.
- [Changelog](changelog.md) — release history.
- [Image provenance](assets/README.md) — mathematical construction and checksum of
  `gardenia.svg`.
- [Session handoff](session_handoff_format.md) — four-part reporting format for changed
  work.

```{toctree}
:hidden:
:caption: Project

contributing
releasing
changelog
assets/README
session_handoff_format
```
