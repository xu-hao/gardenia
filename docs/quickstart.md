# Quickstart

## Set up your first repository

Start in the primary Git checkout with Python 3.11+, uv, and at least one of Claude Code, Codex, or Antigravity installed.

```sh
uv tool install gardenia
cd /path/to/your/repo && gardenia init
```

Open `claude`, `codex`, or `agy` there (or, on Linux with `tmux`, run `portula coord` for cross-host coordination) and ask for a feature or bug fix. Gardenia has installed the host CLIs (`howhard`, `agr`, and on Linux `agc` and `portula`) and plugins for your detected clients, added workflow instructions to `AGENTS.md`, and saved a repository profile for future checks. `agrein` is a plugin with no CLI, so if an old `agrein` CLI is still installed, setup refreshes any old plugin and then removes the CLI, unless a client you left out of `--clients`, or a project's own copy of the plugin, still runs it, in which case setup says which one.

Run `gardenia check` to verify both scopes. To preview setup before applying it, use `gardenia init --dry-run`. Outside Git, init sets up just the workstation. For each additional repo, run `gardenia init --skip-host` in its primary checkout.

On Linux, `portula` requires both `agroute` (`agr`) and `howhard` on PATH and their plugins enabled on each client that runs the `portula` plugin. Inspect the portfolio → project → epic → leaf hierarchy with `portula tui` or `portula org`. Watch routing and subscription usage with `agr tui`. On a workstation with AGCoord enabled (the default on Linux), `agc tui` shows the job and merge queues.

## Control each scope separately

| Scope | Example | Effect |
| --- | --- | --- |
| Workstation | `gardenia host setup --dry-run` | Preview CLI, plugin, and broker setup. Omit `--dry-run` to apply. |
| Workstation | `gardenia host check` | Inspect installed tools and clients. |
| Repository | `gardenia repo init --gate "make check" --save-config` | Apply an explicit gate and save the profile. |
| Repository | `gardenia repo check` | Check the repo’s instructions and local state. |
| Fleet | `gardenia repos scan --root ~/git` | Discover and register managed checkouts. |
| Fleet | `gardenia repos check --strict` | Audit the registered repos, treating warnings as failures. |
| Fleet | `gardenia repos upgrade --dry-run` | Preview policy and dependency upgrades. |

For custom plugins, profile parameters, and the full command contracts, see the [CLI and schema reference](reference.md).
