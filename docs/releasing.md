# Packaging and release

The distribution name, Python import package (`src/gardenia/`), and sole console script
name are all `gardenia`. `gardenia` has zero third-party runtime dependencies
(`dependencies = []`, Python 3.11+ standard library only).

The single version source of truth is `src/gardenia/__init__.py` (`__version__`).
`flit_core` reads it when it builds the sdist and wheel, `gardenia --version` prints it,
and `docs/conf.py` reads it from the same file for the Sphinx docs. `flit_core` gives
every file in both archives mode 0644, or 0755 when its owner can run it, whatever the
umask and file modes of the checkout that builds them.

## Release checklist

1. Verify release readiness for target version `V` (`X.Y.Z`) using the three-state GitHub
   milestone rule across all open issues (other than the release's own issue):
   - **No milestone** (untriaged): blocks release `V`. Finish the issue first or ask the
     owner to triage it.
   - **Semantic version milestone `X.Y.Z`**: blocks release `V` when `X.Y.Z <= V`, and does
     not block `V` when `X.Y.Z > V`.
   - **`Backlog` milestone**: owner-triaged unscheduled work; never blocks any release.

   Only the owner defers an issue to a later version milestone or `Backlog`. Inspect open
   issues and their milestones with `gh issue list --state open --json number,title,milestone`.
2. Bump `__version__` in `src/gardenia/__init__.py` using `MAJOR.MINOR.PATCH` and add a
   dated section in `CHANGELOG.md`. A source commit is a release candidate until
   published; a changelog entry alone does not mean a release is on PyPI.
3. Land the exact release commit through `agc land` with `bash scripts/check` as its
   gate. The gate runs the full hermetic test suite, builds wheel and sdist archives,
   verifies the wheel in a clean temporary virtual environment via
   `scripts/verify-wheel.py`, and builds Sphinx docs with `-W`. The script expects the
   version in `src/gardenia/__init__.py` of the checkout where it runs, whatever version of
   `gardenia` the running Python has installed, and refuses an archive with a file that
   others cannot read.
4. Create an annotated tag `vX.Y.Z` and GitHub release only when explicitly requested, and
   close milestone `V` (`X.Y.Z`) on release.
5. Build the files to upload with `python -m build` in a clean checkout of the tag, and
   check them there with `python scripts/verify-wheel.py`. Never upload a distribution to
   PyPI unless the owner explicitly authorizes that exact upload. Permission to implement,
   test, commit, push, merge, tag, or create a GitHub release does not authorize a PyPI
   upload.

## What a plugin's release tag does

A host on [the release channel](reference.md#the-release-channel) installs a plugin at the newest
`vMAJOR.MINOR.PATCH` tag of its repository. For a plugin repository, pushing that tag is what
releases the plugin to those hosts. Each one installs it on its next `gardenia host setup`, or, for a
plugin with a linked CLI, on the `gardenia host setup --upgrade` that upgrades the CLI to that
version. A host on the default branch needs no tag: `gardenia host setup --upgrade` installs what is
merged by then. Before pushing a plugin's tag, set the version in its manifests to the tag's. A tag
can come before the plugin's CLI is published, because a host does not install a plugin above its
CLI.

## Release order for plugin-only agrein

Unless a host opts in to [the release channel](reference.md#the-release-channel), `gardenia`
installs every plugin from the default branch of its repository, and an installed agrein 0.8.0
plugin registers hooks that run `agrein hook`. The release that makes `host setup` remove the
leftover `agrein` CLI therefore ships only after agrein's plugin no longer registers hooks that
call `agrein`, both on its default branch and at its newest release tag. In the other order, one
`host setup` run would refresh the plugin to a version that still calls the CLI and then
remove that CLI.

1. agrein releases its plugin-only version (no CLI, no PyPI release), with no hook that calls
   `agrein`.
2. `gardenia` releases the version that installs `portula` and removes the leftover CLI.
3. Each host runs `gardenia host setup`, after a `--dry-run` preview. The plan refreshes every
   older agrein plugin and removes the CLI last, and keeps the CLI while a client left out of
   `--clients` (or of a host config entry), or a copy that setup does not refresh (a
   project-scoped, local-scoped, or unscoped one that only its project can update, or one
   installed from another marketplace), still runs an older plugin.

CI workflows contain no PyPI upload credentials. The Read the Docs site builds from
`.readthedocs.yaml` with `fail_on_warning: true`.
