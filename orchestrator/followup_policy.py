"""Whether an automatic review follow-up may run.

A follow-up is a model run that pushes further commits to an existing PR
branch (review findings or a failing required check). It is switched off on
this release line: no environment variable, CLI flag or configuration turns
it back on. Re-enabling it is a code change and a new release.

Imports nothing, so the shepherd and the implementer can both use it.
"""

from __future__ import annotations

#: Stable marker of the log line each refusal prints; alerts match on it.
LOG_MARKER = "review-followup-disabled"

DISABLED_MESSAGE = (
    "automatic review follow-up is disabled in this release; "
    "address the review by hand on the PR branch"
)


def followup_enabled() -> bool:
    """Always False. Callers read it through the module at call time."""
    return False
