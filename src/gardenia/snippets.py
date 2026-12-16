"""Built-in fallback copies of each built-in plugin's root ``AGENTS.snippet.md`` and manifest.

``gardenia repo init`` and ``gardenia repos upgrade`` prefer the snippet shipped by an installed
plugin. These verbatim copies are stamped only when no installed client cache (or local
plugin source) provides one, so an offline host still renders a deterministic block.
"""

from __future__ import annotations

from types import MappingProxyType
from typing import Mapping

_AGREIN = """\
Default top-level implementation intake, first and later requests, to
workstream-coordinator; honor explicit workflows. Use ticket-delivery before
changes, epic-queue within epics, bug-investigation for defects, owner-escalation
for rulings/live approvals, and handoff to wrap up. Delegate non-trivial
implementation, bug-fix, and independent-review tickets where subagents exist;
keep read-only questions, ticket upkeep, owner escalations, and explicit
single-session/no-subagent fallback inline. Briefs name role and owning ticket
or epic: leaf workers execute directly via ticket-delivery without delegation;
epic/interior coordinators use epic-queue and dispatch the next level, returning
child briefs to their parent if nested spawning is unavailable.
"""

_AGROUTE = """\
Before delegating an authorized task to a worker, invoke the installed `agroute` and `howhard` skills to inspect live
quota, select an eligible route, and honor `needs_review` and the native or cross-agent execution plan; report
unavailable routing or exhausted quota instead of bypassing them. Afterward, record the truthful outcome and measured
usage in `howhard` memory. Assigned leaf workers execute their task directly, without recursive delegation.
"""

_HOWHARD = """\
## howhard routing and attribution

- Before delegating an authorized task to a worker, use the installed `howhard` skill to
  select the worker's native model and reasoning effort from the host's supported
  controls. Respect explicit user model choices and required review.
- Evaluate any independent baseline forecast in a fresh, stateless context. It is part
  of routing, so never route it through `howhard` again.
- Start the worker with the selected controls. If routing is unavailable or the controls
  cannot be enforced, report the limitation instead of bypassing routing.
- After execution, record the truthful outcome and measured usage under a stable
  execution ID, leaving unmeasured usage unknown. Then update memory with
  `howhard memory learn`.
- During every bug-fix task or requested audit of completed work, invoke the installed
  `attribute-failure` skill to trace whether a defect escaped an earlier accepted agent
  task. Amend only supported attribution in `howhard`; leave uncertain attribution
  unscored.
"""

_AGCOORD = """\
When running checks or landing pull requests, follow the installed `agcoord` skill: pass a
short plain-English `--label` and integer byte resource claims with `agc run`, and keep
heavy checks portable for overflow unless they are host-bound. Where `agc repo-config` reports
repository defaults (`agcoord.toml` or `[tool.agcoord]`), let them supply claims and the
`full` or `land` gate command, and pass only what you need to change. Use one `agc land` request
for gate and publication. Never run `agc` recursively inside an admitted job or merge a
pull request directly.
"""

BUILTIN_SNIPPETS: Mapping[str, str] = MappingProxyType(
    {
        "agrein": _AGREIN,
        "agroute": _AGROUTE,
        "howhard": _HOWHARD,
        "agcoord": _AGCOORD,
    }
)

# Parameters of the managed ``gardenia`` block itself.
_GARDENIA_MANIFEST = """\
[params]
changelog = { type = "bool", default = true }
docs_exemption = { type = "bool", default = true }
"""

# Built-in fallback ``gardenia.plugin.toml`` copies. A built-in plugin without an entry here
# declares no parameters unless an installed copy ships its own manifest.
BUILTIN_PLUGIN_MANIFESTS: Mapping[str, str] = MappingProxyType({"gardenia": _GARDENIA_MANIFEST})
