# gardenia

<img src="docs/assets/gardenia.svg" alt="gardenia fractal mark" width="160" height="160">


[Read the documentation](https://gardenia.readthedocs.io/en/latest/)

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

See the [quickstart](docs/quickstart.md) for separate host, repo, and fleet commands.
For custom plugins and their parameters, see the [CLI reference](docs/reference.md) and [tool authoring guide](docs/creating-a-tool.md).
