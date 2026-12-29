# gardenia

<img src="docs/assets/gardenia.svg" alt="gardenia fractal mark" width="160" height="160">

[Read the documentation](https://gardenia.readthedocs.io/en/latest/)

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

See the [quickstart](docs/quickstart.md) for separate host, repository, and fleet commands.
For custom plugins and typed parameters, see the [CLI reference](docs/reference.md) and [tool authoring guide](docs/creating-a-tool.md).

Licensed under the [MIT License](LICENSE).
