# Contributor workflow

Track every code, test, documentation, or packaging change with a descriptive GitHub
issue (`#N — one sentence describing the work`). Develop and validate only in an
issue-specific Git worktree branched from `origin/main`, keeping the primary checkout
read-only during development.

```sh
git fetch origin
git worktree add -b issue-N-description /var/tmp/agrein-gardenia-N-wt origin/main
cd /var/tmp/agrein-gardenia-N-wt
uv venv --python 3.12 /var/tmp/agrein-gardenia-N-venv
uv pip install --python /var/tmp/agrein-gardenia-N-venv/bin/python -e '.[test,docs]'
```

Run the full validation gate through `agcoord` on Linux. Use `agc repo-config` to
verify the repository's `agcoord.toml` defaults. Default claims are 4 CPUs and 4 GiB of
memory. `.agcoord/overflow.json` and `.agcoord/Dockerfile` declare the Python 3.12
toolchain image (with `git` and the `test`, `docs`, and build dependencies from
`pyproject.toml` and `docs/requirements.txt`) so portable `agc run` checks can overflow
without a host virtual environment, while `[gate]` keeps `no_overflow = true` so landings
stay local. A check can request tmpfs with `--resource tmpfs=<bytes>`, using the
configured memory claim and default inode allowance. Pass the command explicitly to
`agc run`:

```sh
agc run --label "Gardenia validation" -- bash scripts/check
```

`scripts/check` runs:

1. `python -m pytest -q` (hermetic behavioral tests using temporary `HOME`, `PATH`, fake
   CLI shims, and temporary Git repositories — never touching real `~/.codex` or `CODEX_HOME`,
   `~/.claude`, `~/.gemini`, `~/.config`, or `~/.local`).
2. `python -m build` (sdist and wheel).
3. `python scripts/verify-wheel.py` (checking both archives against the version in the
   checkout's `src/gardenia/__init__.py`, refusing any file in them that others cannot
   read, inspecting metadata, entry point, clean wheel contents, and executing
   `gardenia --version` and `gardenia repo render` from an isolated temporary virtual
   environment).
4. `python -m sphinx -W --keep-going -b html docs docs/_build/html` (strict warning-free
   Read the Docs build).

Update affected canonical documents, `gardenia.toml` / `AGENTS.md` (via
`gardenia repo init --allow-worktree` inside a ticket worktree if policy changes), and
`CHANGELOG.md` for user-facing changes.

Gate and publish pull requests atomically through one `agc land` command.
The repository config supplies the `bash scripts/check` gate:

```sh
agc land <pr> --label "Land Gardenia changes"
```

Documentation-only changes follow the narrower exemption in `AGENTS.md`. End changed
work with the four-part [session handoff](session_handoff_format.md).

## Client and owner interfaces

Gardenia reads and runs only documented interfaces: a client's documented command line, and an owner's documented files. Before a change adds a read of a file outside the repository and gardenia's own configuration, confirm the file in its owner's documentation and record it in the audit in [files gardenia reads](reference.md#files-gardenia-reads). An undocumented read is removed, not kept. Client behavior belongs in that client's adapter ([agent client adapters](architecture.md#agent-client-adapters)); nothing else spells a client name as a string literal, except the `SUPPORTED_CLIENTS` definition in `models.py`.
