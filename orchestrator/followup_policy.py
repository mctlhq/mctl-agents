"""Whether an automatic review follow-up may run.

A follow-up is a model run that pushes further commits to an existing PR
branch (review findings or a failing required check). On this release line
it is switched off for every service except the ones named in
`FOLLOWUP_SERVICES`, and it never runs on an adopted PR. No environment
variable, CLI flag or configuration changes that: adding a service is a
code change and a new release.

Imports nothing, so the shepherd and the implementer can both use it.
"""

from __future__ import annotations

#: Stable marker of the log line each refusal prints; alerts match on it.
LOG_MARKER = "review-followup-disabled"

DISABLED_MESSAGE = (
    "automatic review follow-up is disabled in this release; "
    "address the review by hand on the PR branch"
)

#: Services whose proposal PRs get automatic follow-ups. Owner decision of
#: 2026-12-07: portfolio only.
FOLLOWUP_SERVICES = frozenset({"portfolio"})


def followup_enabled(service: str | None = None, *, adopted: bool = False) -> bool:
    """True only for a proposal PR of a service in `FOLLOWUP_SERVICES`.
    Callers read it through the module at call time."""
    return service in FOLLOWUP_SERVICES and not adopted
