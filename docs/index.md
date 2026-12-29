# gardenia

```{image} assets/gardenia.svg
:alt: gardenia fractal mark
:width: 160px
:align: center
```

**A digital artifact factory in a box.**

Scaling coding agents beyond a single chat window takes four things working together:

- **Standardized workflow ([`agrein`](https://github.com/xu-hao/agrein)):** Turns individual agents from ad-hoc sessions into a repeatable production line — project and epic coordination, issue-isolated worktrees, bug-first reproduction, dependency DAGs for epics, and clean PR handoffs. It is a plugin only (skills and an `AGENTS.md` block), with no command of its own.
- **Coordinator continuity ([`portula`](https://github.com/xu-hao/portula)):** Keeps one coordinator going across Codex, Claude Code, and Antigravity in an isolated terminal multiplexer session (`tmux` on Linux, native `zellij >= 0.44.0` on Windows), with a handoff when the active host runs low on credit. On Linux and Windows, it requires the `agroute` and `howhard` CLIs and both plugins on each participating client.
- **Agent-agnostic routing & token optimization ([`agroute`](https://github.com/xu-hao/agroute) + [`howhard`](https://github.com/xu-hao/howhard)):** Interoperates across coding agents (`Claude Code`, `Codex`, `Antigravity`, and beyond), balances live usage limits, and learns the lightest model and effort level each task actually needs.
- **Resource management & distributed compute ([`agcoord`](https://github.com/xu-hao/agcoord)):** Enforces local CPU and memory limits on Linux, overflows heavy or queued jobs onto remote/cloud runners, and lands concurrent PRs safely through a merge queue.

One command — **`gardenia init`** — sets up your machine and repository so your coding agents run all of it automatically, without leaking machine-local paths into Git (`agroute` wraps `howhard`, so the default profile lists three plugins on Linux — or two on Windows and macOS, where `agcoord` is omitted unless `--with-agcoord` is passed; `portula` is installed on Linux and Windows hosts and adds no repository block).

## Quickstart

```sh
uv tool install gardenia
cd /path/to/your/repo && gardenia init
```

Open your coding agent (`claude`, `codex`, `agy`, etc.) in that repository (or, on Linux with `tmux` or Windows with `zellij`, start a coordinator session with `portula coord`) and give it a task — your agents handle the rest. To watch live activity, run `portula tui` or `portula org` (portfolio → project → epic → leaf), `agr tui` (routing & quotas), or `agc tui` (jobs, compute & merge queue on Linux).

## Commands

| Command | When to use it |
| --- | --- |
| `gardenia init` | Set up your workstation and the current repository. |
| `gardenia check` | Verify setup and see what needs attention. |
| `gardenia host` | Set up or inspect the workstation separately. |
| `gardenia repo` | Initialize, render, or check one repository's policy. |
| `gardenia repos` | Register repositories, check a fleet, or run isolated-worktree upgrades. |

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
companions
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
