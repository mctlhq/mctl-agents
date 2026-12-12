"""Ownership answers one shepherd tick could not read.

Its own module so that there is one set of counters per process. The shepherd
runs as ``python -m orchestrator.run_shepherd``: its code is then the
``__main__`` module, while ``pr_adoption`` imports
``orchestrator.run_shepherd``, a second module object. Counters kept in either
of those would be split in two.

Three counts, kept apart so the end-of-tick message names what happened:

- ``proposals``: discovered proposals whose DevLoop owner could not be read;
- ``adoption``: PR-adoption candidates refused because an owner could not be
  read;
- ``deferred``: adoption candidates not probed because the per-tick probe cap
  was spent. Not an unread answer: nothing was asked, the candidate is not
  adopted (fail-closed) and is retried on the next tick. Reported, never
  counted as unread.
"""
from __future__ import annotations

_proposals = 0
_adoption = 0
_deferred = 0


def reset() -> None:
    global _proposals, _adoption, _deferred
    _proposals = _adoption = _deferred = 0


def set_proposals_unread(count: int) -> None:
    global _proposals
    _proposals = count


def note_adoption_unread() -> None:
    global _adoption
    _adoption += 1


def note_deferred() -> None:
    global _deferred
    _deferred += 1


def proposals_unread() -> int:
    return _proposals


def adoption_unread() -> int:
    return _adoption


def deferred() -> int:
    return _deferred


def unread() -> int:
    """Answers that could not be read; deferred candidates are not included."""
    return _proposals + _adoption
