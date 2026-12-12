"""Strict, pure parser for a proposal's ``tasks.md`` checkbox items.

Standard library only. Every checkbox-like line outside a code fence is either
a valid item or part of a named defect; nothing is silently dropped.
"""

from __future__ import annotations

import re
from bisect import bisect_left
from dataclasses import dataclass

MAX_TASK_ITEMS = 256
MAX_ID_CHARS = 64
RESERVED_IDS = frozenset({"more", "scope-unobserved"})
DEFECT_CODES = frozenset(
    {
        "unterminated_fence",
        "unparsed_task_line",
        "duplicate_task_id",
        "no_items",
        "too_many_items",
    }
)


@dataclass(frozen=True)
class TaskItem:
    id: str
    summary: str
    line: int
    conditional: bool
    is_test: bool


@dataclass(frozen=True)
class TaskDefect:
    code: str
    lines: tuple[int, ...] = ()


@dataclass(frozen=True)
class TaskList:
    items: tuple[TaskItem, ...]
    defect: TaskDefect | None

    @property
    def ok(self) -> bool:
        return self.defect is None


_TICKS_OPEN = re.compile(r" {0,3}(`{3,})([^`]*)")
_TILDE_OPEN = re.compile(r" {0,3}(~{3,})(.*)")
_CLOSE = re.compile(r" {0,3}(`{3,}|~{3,})[ \t]*")
_CHECKBOX_LIKE = re.compile(
    r"\s*(?:(?:>|[-*+]|\d+[.)])\s*)*(?:[-*+]|\d+[.)])\s*"
    r"(?:\[\s*\](?!\()|\[[xX]\](?!\()|\[[^\]\n]{0,3}\](?![(\[:]))"
)
_ID = r"[A-Za-z]{0,3}-?[0-9]+(?:\.[0-9]+)*[a-z]?"
_ITEM_PLAIN = re.compile(r"[-*+] \[[ xX]\] (?P<id>" + _ID + r")(?:[.:](?=\s|$)| \()")
_ITEM_BOLD = re.compile(r"[-*+] \[[ xX]\] \*\*(?P<id>" + _ID + r")(?:[.:]\*\*|\*\*(?:[.:](?=\s|$)| \())")
_BACKTICK_RUN = re.compile(r"`+")
_PREFIX = re.compile(r"[-*+] \[[ xX]\] ")


def _indent(line: str) -> int:
    return len(line) - len(line.lstrip(" "))


def _open_fence(line: str) -> tuple[str, int, int] | None:
    m = _TICKS_OPEN.fullmatch(line) or _TILDE_OPEN.fullmatch(line)
    if m is None:
        return None
    return m.group(1)[0], len(m.group(1)), _indent(line)


def _escaped(line: str, pos: int) -> bool:
    start = pos
    while start and line[start - 1] == "\\":
        start -= 1
    return (pos - start) % 2 == 1


def _outside_code_spans(line: str) -> str:
    """``line`` with every backtick code span replaced by one space.

    As in CommonMark, a span closes at the next backtick run of the same length,
    a run with no such closer is literal text, and a backslash-escaped backtick
    cannot open a span (inside a span a backslash is literal). The space keeps
    the text on both sides of a span from joining into a new token.
    """
    runs = [m.span() for m in _BACKTICK_RUN.finditer(line)]
    by_length: dict[int, list[int]] = {}
    for index, (start, end) in enumerate(runs):
        by_length.setdefault(end - start, []).append(index)
    out: list[str] = []
    copied = 0
    i = 0
    while i < len(runs):
        start, end = runs[i]
        i += 1
        if _escaped(line, start):
            start += 1
        same = by_length.get(end - start, [])
        later = bisect_left(same, i)
        if later < len(same):
            closer = same[later]
            out += (line[copied:start], " ")
            copied = runs[closer][1]
            i = closer + 1
    out.append(line[copied:])
    return "".join(out)


def parse_task_items(text: str) -> TaskList:
    """Parse ``tasks.md`` text. Exactly one defect (by priority) is reported."""
    if text.startswith("\ufeff"):
        text = text[1:]
    items: list[TaskItem] = []
    seen: set[str] = set()
    unparsed: list[int] = []
    duplicate = False
    unterminated = False
    fence: tuple[str, int, int] | None = None

    for no, line in enumerate(text.splitlines(), start=1):
        if fence is not None:
            char, count, indent = fence
            if line.strip() and _indent(line) < indent:
                unterminated = True
                fence = None
                # fall through: the line is parsed as ordinary text
            else:
                m = _CLOSE.fullmatch(line)
                if m and m.group(1)[0] == char and len(m.group(1)) >= count:
                    fence = None
                continue
        else:
            opened = _open_fence(line)
            if opened is not None:
                fence = opened
                continue

        m = _ITEM_PLAIN.match(line) or _ITEM_BOLD.match(line)
        if m is not None and len(m.group("id")) <= MAX_ID_CHARS:
            item_id = m.group("id")
            if item_id in seen or item_id in RESERVED_IDS:
                duplicate = True
                continue
            seen.add(item_id)
            pm = _PREFIX.match(line)
            summary = line[pm.end() :].strip() if pm else line.strip()
            conditional = "[conditional]" in _outside_code_spans(line)
            items.append(TaskItem(item_id, summary, no, conditional, item_id.startswith("T")))
            continue
        if _CHECKBOX_LIKE.match(line):
            unparsed.append(no)

    if fence is not None:
        unterminated = True

    too_many = len(items) > MAX_TASK_ITEMS
    kept = tuple(items[:MAX_TASK_ITEMS])
    defect: TaskDefect | None = None
    if unterminated:
        defect = TaskDefect("unterminated_fence")
    elif unparsed:
        defect = TaskDefect("unparsed_task_line", tuple(unparsed))
    elif duplicate:
        defect = TaskDefect("duplicate_task_id")
    elif too_many:
        defect = TaskDefect("too_many_items")
    elif not kept:
        defect = TaskDefect("no_items")
    return TaskList(kept, defect)
