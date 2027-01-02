"""Pure scope-coverage verifier: tasks.md items vs the agent's task ledger.

Inputs are plain values (ledger bytes, ``git diff`` text); all git and file
I/O stays with the caller. Standard library plus ``proposal_tasks``,
``redaction`` and ``context_snapshot`` only. Ledger free text is never stored.
"""

from __future__ import annotations

import json
import re
import unicodedata
from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from typing import Any

from orchestrator.context_snapshot import hash_bytes
from orchestrator.proposal_tasks import RESERVED_IDS, TaskItem, TaskList
from orchestrator.redaction import contains_credential

MAX_LEDGER_BYTES = 256 * 1024
MAX_LEDGER_ENTRIES = 256
MAX_EVIDENCE = 32
MAX_REMAINING = 32
LEDGER_VERSION = 1
_LEDGER_STATUSES = frozenset({"done", "not_done", "not_applicable"})
_ENTRY_KEYS = frozenset({"id", "status", "files", "tests", "reason", "report"})
_TEST_NAME_RE = re.compile(r"[A-Za-z_][A-Za-z0-9_./:-]{3,199}")
_MARKER_ID_RE = re.compile(r"[A-Za-z0-9._-]{1,64}")


@dataclass(frozen=True)
class LedgerEntry:
    id: str
    status: str
    files: tuple[str, ...]
    tests: tuple[str, ...]
    has_reason: bool
    has_report: bool


@dataclass(frozen=True)
class Ledger:
    entries: Mapping[str, LedgerEntry] | None
    defect: str | None
    digest: str | None


class _Malformed(Exception):
    pass


def _no_dupes(pairs: list[tuple[str, Any]]) -> dict[str, Any]:
    out: dict[str, Any] = {}
    for k, v in pairs:
        if k in out:
            raise _Malformed("duplicate key")
        out[k] = v
    return out


def _str_list(value: Any) -> tuple[str, ...]:
    if not isinstance(value, list) or len(value) > MAX_EVIDENCE:
        raise _Malformed("bad list")
    if not all(isinstance(v, str) for v in value):
        raise _Malformed("bad list item")
    return tuple(value)


def _text_present(value: Any) -> bool:
    if not isinstance(value, str):
        raise _Malformed("bad text")
    return bool(value.strip())


def _parse_entries(doc: Any) -> dict[str, LedgerEntry]:
    if not isinstance(doc, dict) or set(doc) != {"ledger_version", "items"}:
        raise _Malformed("bad top level")
    version = doc["ledger_version"]
    if type(version) is not int or version != LEDGER_VERSION:
        raise _Malformed("bad version")
    items = doc["items"]
    if not isinstance(items, list) or len(items) > MAX_LEDGER_ENTRIES:
        raise _Malformed("bad items")
    entries: dict[str, LedgerEntry] = {}
    for raw in items:
        if not isinstance(raw, dict) or not set(raw) <= _ENTRY_KEYS:
            raise _Malformed("bad entry")
        item_id = raw.get("id")
        status = raw.get("status")
        if not isinstance(item_id, str) or not item_id:
            raise _Malformed("bad id")
        if not isinstance(status, str) or status not in _LEDGER_STATUSES:
            raise _Malformed("bad status")
        if item_id in entries:
            raise _Malformed("duplicate id")
        entries[item_id] = LedgerEntry(
            id=item_id,
            status=status,
            files=_str_list(raw.get("files", [])),
            tests=_str_list(raw.get("tests", [])),
            has_reason=_text_present(raw.get("reason", "")),
            has_report=_text_present(raw.get("report", "")),
        )
    return entries


def parse_ledger(raw: bytes | None) -> Ledger:
    """Parse the ledger. Never raises; any violation is ``ledger_malformed``."""
    if raw is None:
        return Ledger(None, "ledger_missing", None)
    digest = hash_bytes(raw)
    try:
        if len(raw) > MAX_LEDGER_BYTES:
            raise _Malformed("too large")
        doc = json.loads(raw.decode("utf-8"), object_pairs_hook=_no_dupes)
        return Ledger(_parse_entries(doc), None, digest)
    except Exception:  # noqa: BLE001 - includes RecursionError and decode errors
        return Ledger(None, "ledger_malformed", digest)


@dataclass(frozen=True)
class DiffObservation:
    changed_files: frozenset[str]
    added_lines: tuple[str, ...]
    truncated: bool


def parse_name_status_z(raw: bytes) -> frozenset[str]:
    """Paths added, modified or type-changed per ``--name-status -z``."""
    if not raw:
        return frozenset()
    if not raw.endswith(b"\0"):
        raise ValueError("truncated name-status output")
    tokens = raw[:-1].split(b"\0")
    if len(tokens) % 2:
        raise ValueError("truncated name-status output")
    paths: set[str] = set()
    for status, path in zip(tokens[0::2], tokens[1::2], strict=True):
        if status not in (b"A", b"M", b"D", b"T"):
            raise ValueError("unknown name-status entry")
        if not path:
            raise ValueError("empty path")
        text = path.decode("utf-8")
        if status != b"D":
            paths.add(text)
    return frozenset(paths)


def parse_added_lines(diff_text: str, *, max_bytes: int = 2 * 1024 * 1024) -> tuple[tuple[str, ...], bool]:
    """Added lines from hunk bodies of ``git diff -U0``; ``+++`` headers excluded."""
    encoded = diff_text.encode("utf-8")
    truncated = len(encoded) > max_bytes
    if truncated:
        head = encoded[:max_bytes]
        cut = head.rfind(b"\n")
        diff_text = head[: cut + 1].decode("utf-8", errors="ignore") if cut >= 0 else ""
    added: list[str] = []
    in_hunk = False
    for line in diff_text.split("\n"):
        if line.startswith("diff --git "):
            in_hunk = False
        elif line.startswith("@@"):
            in_hunk = True
        elif in_hunk and line.startswith("+"):
            added.append(line[1:])
    return tuple(added), truncated


@dataclass(frozen=True)
class ItemCoverage:
    id: str
    status: str
    reason: str
    files: tuple[str, ...] = ()
    tests: tuple[str, ...] = ()


@dataclass(frozen=True)
class Coverage:
    state: str
    reason: str | None
    items: tuple[ItemCoverage, ...]
    remaining: tuple[tuple[str, str], ...]
    remaining_ids: tuple[str, ...]
    ledger_digest: str | None

    def __post_init__(self) -> None:
        if self.state == "complete":
            if self.remaining:
                raise ValueError("complete coverage cannot have remaining work")
        elif not self.remaining:
            raise ValueError("incomplete coverage needs a non-empty remaining list")


def _safe_path(path: str) -> bool:
    if not path or path.startswith("/") or ".." in path or "\\" in path:
        return False
    return not any(unicodedata.category(c) == "Cc" for c in path)


def _evidence_valid(entry: LedgerEntry) -> bool:
    for f in entry.files:
        if not _safe_path(f) or contains_credential(f):
            return False
    for t in entry.tests:
        if _TEST_NAME_RE.fullmatch(t) is None or contains_credential(t):
            return False
    return True


def _test_on_added(name: str, added_blob: str) -> bool:
    if name not in added_blob:
        return False
    pattern = r"(?<![A-Za-z0-9_])" + re.escape(name) + r"(?![A-Za-z0-9_])"
    return re.search(pattern, added_blob) is not None


def _dedupe(values: Sequence[str]) -> tuple[str, ...]:
    return tuple(dict.fromkeys(values))


def _classify(
    item: TaskItem, entry: LedgerEntry | None, diff: DiffObservation, added_blob: str
) -> tuple[ItemCoverage, bool]:
    """Rules 2-10 and 12 for one item. Returns the result and "reached rule 11"."""

    def res(status: str, reason: str) -> tuple[ItemCoverage, bool]:
        return ItemCoverage(item.id, status, reason), False

    if entry is None:
        return res("not_done", "absent_from_ledger")
    if entry.status == "not_done":
        return res("not_done", "declared")
    na = entry.status == "not_applicable"
    if na:
        if not entry.has_reason:
            return res("not_done", "unjustified")
        if not item.conditional:
            return res("unverified", "not_applicable_unconfirmed")
    elif not (entry.files or entry.tests or entry.has_report):
        return res("not_done", "no_evidence")
    if not _evidence_valid(entry):
        return res("not_done", "evidence_rejected")
    if any(f not in diff.changed_files for f in entry.files) or any(
        not _test_on_added(t, added_blob) for t in entry.tests
    ):
        return res("not_done", "evidence_not_in_diff")
    if na:
        return res("not_applicable", "conditional_confirmed")
    if not entry.files and not entry.tests and not item.conditional:
        return res("unverified", "report_only")
    if item.is_test and not entry.tests and not item.conditional:
        return res("unverified", "test_not_named")
    done = ItemCoverage(item.id, "done", "verified", _dedupe(entry.files), _dedupe(entry.tests))
    return done, item.is_test


def _unknown_reason(
    tasks: TaskList | None,
    ledger: Ledger,
    diff: DiffObservation | None,
    ledger_tracked: bool,
    unknown_reason: str | None,
) -> str | None:
    if unknown_reason is not None:
        return unknown_reason
    if tasks is None:
        return "tasks_unreadable"
    if tasks.defect is not None:
        return tasks.defect.code
    if not tasks.items:
        return "no_items"
    if diff is None:
        return "diff_unobserved"
    if diff.truncated and ledger.entries is not None and not ledger_tracked:
        blob = "\n".join(diff.added_lines)
        for item in tasks.items:
            entry = ledger.entries.get(item.id)
            if entry is None or entry.status == "not_done":
                continue
            if not _evidence_valid(entry):
                continue
            if any(not _test_on_added(t, blob) for t in entry.tests):
                return "diff_truncated"
    return None


def _marker_entries(marker: Sequence[tuple[str, str]], listed: set[str]) -> list[tuple[str, str]]:
    out: list[tuple[str, str]] = []
    for item_id, _summary in marker:
        if (
            not _MARKER_ID_RE.fullmatch(item_id)
            or item_id in RESERVED_IDS
            or contains_credential(item_id)
            or item_id in listed
        ):
            continue
        listed.add(item_id)
        out.append((item_id, "declared_remaining"))
    return out


def evaluate(
    tasks: TaskList | None,
    ledger: Ledger,
    diff: DiffObservation | None,
    *,
    ledger_tracked: bool = False,
    unknown_reason: str | None = None,
    marker_remaining: Sequence[tuple[str, str]] = (),
) -> Coverage:
    """Evaluate coverage; the result is ``complete`` only when fully verified."""
    task_items: tuple[TaskItem, ...] = tasks.items if tasks is not None else ()
    unknown = _unknown_reason(tasks, ledger, diff, ledger_tracked, unknown_reason)
    items: list[ItemCoverage] = []
    if unknown is not None:
        items = [ItemCoverage(i.id, "not_done", unknown) for i in task_items]
    elif ledger_tracked or ledger.entries is None:
        code = "ledger_tracked" if ledger_tracked else (ledger.defect or "ledger_malformed")
        items = [ItemCoverage(i.id, "not_done", code) for i in task_items]
    else:
        if diff is None:  # unreachable: diff_unobserved is coverage-level unknown
            raise ValueError("diff is required")
        blob = "\n".join(diff.added_lines)
        pending: list[tuple[int, ItemCoverage]] = []
        for item in task_items:
            result, reached = _classify(item, ledger.entries.get(item.id), diff, blob)
            items.append(result)
            if reached:
                pending.append((len(items) - 1, result))
        owners: dict[str, set[str]] = {}
        for _idx, r in pending:
            for t in r.tests:
                owners.setdefault(t, set()).add(r.id)
        for idx, r in pending:
            if any(len(owners[t]) > 1 for t in r.tests):
                items[idx] = ItemCoverage(r.id, "unverified", "test_name_reused")

    bad = [i for i in items if i.status not in ("done", "not_applicable")]
    listed = {i.id for i in bad}
    marker = [m for m in marker_remaining]
    new_marker = _marker_entries(marker, listed)
    if unknown is not None:
        state = "unknown"
    elif marker or any(i.status not in ("done", "not_applicable", "unverified") for i in items):
        state = "partial"
    elif bad:
        state = "unverified"
    else:
        state = "complete"

    remaining: list[tuple[str, str]] = []
    remaining_ids = tuple(i.id for i in bad) + tuple(m[0] for m in new_marker)
    if state != "complete":
        remaining = [(i.id, f"{i.status}: {i.reason}") for i in bad] + new_marker
        if not task_items or not remaining:
            reason = "declared_remaining" if unknown is None else unknown
            remaining.insert(0, ("scope-unobserved", reason))
        if len(remaining) > MAX_REMAINING:
            extra = len(remaining) - (MAX_REMAINING - 1)
            remaining = [*remaining[: MAX_REMAINING - 1], ("more", f"{extra} more items")]
    return Coverage(
        state=state,
        reason=unknown,
        items=tuple(items),
        remaining=tuple(remaining),
        remaining_ids=remaining_ids,
        ledger_digest=ledger.digest,
    )


_CLOSING_RE = re.compile(
    r"(?i)\b(?:close[sd]?|fix(?:e[sd])?|resolve[sd]?)\b(?:\s*:\s*|\s+)"
    r"(?:(?:[\w.-]+/[\w.-]+)?#\d+|GH-\d+|https?://github\.com/[\w.-]+/[\w.-]+/issues/\d+)"
)


def closing_references(text: str) -> tuple[str, ...]:
    """Every closing-keyword reference (matched spans) found in ``text``."""
    return tuple(m.group(0) for m in _CLOSING_RE.finditer(text))
