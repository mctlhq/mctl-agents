"""Ownership answers one shepherd tick could not read.

Its own module so that there is one counter per process. The shepherd runs as
``python -m orchestrator.run_shepherd``: its code is then the ``__main__``
module, while ``pr_adoption`` imports ``orchestrator.run_shepherd``, a second
module object. A counter kept in either of those would be split in two.
"""
from __future__ import annotations

_unread = 0


def reset() -> None:
    global _unread
    _unread = 0


def set_unread(count: int) -> None:
    global _unread
    _unread = count


def note_unread() -> None:
    global _unread
    _unread += 1


def unread() -> int:
    return _unread
