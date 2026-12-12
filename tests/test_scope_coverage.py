"""T2: the pure scope-coverage verifier."""

from __future__ import annotations

import ast
import dataclasses
import json
import sys
from pathlib import Path

import pytest

from orchestrator import scope_coverage as sc
from orchestrator.context_snapshot import hash_bytes
from orchestrator.proposal_tasks import DEFECT_CODES, TaskDefect, TaskList, parse_task_items
from orchestrator.scope_coverage import (
    Coverage,
    DiffObservation,
    closing_references,
    evaluate,
    parse_added_lines,
    parse_ledger,
    parse_name_status_z,
)


def _tasks(text: str) -> TaskList:
    t = parse_task_items(text)
    assert t.ok, t.defect
    return t


def _ledger(*entries: dict[str, object]) -> sc.Ledger:
    raw = json.dumps({"ledger_version": 1, "items": list(entries)}).encode()
    led = parse_ledger(raw)
    assert led.entries is not None
    return led


def _diff(files: tuple[str, ...] = ("a.py",), added: tuple[str, ...] = ("def test_one(): pass",),
          truncated: bool = False) -> DiffObservation:
    return DiffObservation(frozenset(files), added, truncated)


IMPL = _tasks("- [ ] 1. impl\n")
TEST = _tasks("- [ ] T1. test\n")
COND = _tasks("- [ ] 1. impl [conditional]\n")


def _one(tasks: TaskList, entry: dict[str, object] | None, diff: DiffObservation | None = None,
         **kw: object) -> Coverage:
    ledger = _ledger(entry) if entry else _ledger()
    return evaluate(tasks, ledger, diff or _diff(), **kw)  # type: ignore[arg-type]


def _reason(cov: Coverage) -> str:
    return cov.items[0].reason


def _verdict(cov: Coverage) -> tuple[str, str, str]:
    """(item status, item reason, coverage state) of a one-item coverage."""
    (item,) = cov.items
    return item.status, item.reason, cov.state


def _assert_listed(cov: Coverage) -> None:
    """Every item that is not satisfied is listed, in order, with its verdict."""
    bad = [i for i in cov.items if i.status not in ("done", "not_applicable")]
    assert bad
    assert cov.remaining == tuple((i.id, f"{i.status}: {i.reason}") for i in bad)
    assert cov.remaining_ids == tuple(i.id for i in bad)


# ---- rule table ----------------------------------------------------------


def test_row1_verdicts() -> None:
    for cov, code in (
        (evaluate(IMPL, _ledger(), _diff(), ledger_tracked=True), "ledger_tracked"),
        (evaluate(IMPL, parse_ledger(None), _diff()), "ledger_missing"),
        (evaluate(IMPL, parse_ledger(b"nope"), _diff()), "ledger_malformed"),
    ):
        assert _verdict(cov) == ("not_done", code, "partial")
        _assert_listed(cov)


def _assert_row(cov: Coverage, status: str, reason: str, state: str) -> None:
    assert _verdict(cov) == (status, reason, state)
    assert cov.reason is None
    _assert_listed(cov)


def test_row2_absent() -> None:
    _assert_row(_one(IMPL, None), "not_done", "absent_from_ledger", "partial")


@pytest.mark.parametrize("tasks", [IMPL, COND])
@pytest.mark.parametrize(
    "extra", [{}, {"report": "r"}, {"reason": "r"}, {"files": ["a.py"]}]
)
def test_row3_declared(tasks: TaskList, extra: dict[str, object]) -> None:
    # evidence or a [conditional] marker never overrides a declared not_done
    cov = _one(tasks, {"id": "1", "status": "not_done", **extra})
    _assert_row(cov, "not_done", "declared", "partial")


@pytest.mark.parametrize("tasks", [IMPL, COND])
def test_row4_unjustified_and_empty_reason(tasks: TaskList) -> None:
    for extra in ({}, {"reason": "  "}, {"report": "r", "files": ["a.py"]}):
        cov = _one(tasks, {"id": "1", "status": "not_applicable", **extra})
        _assert_row(cov, "not_done", "unjustified", "partial")


def test_row5_not_applicable_unconfirmed() -> None:
    e = {"id": "1", "status": "not_applicable", "reason": "r"}
    _assert_row(_one(IMPL, e), "unverified", "not_applicable_unconfirmed", "unverified")


@pytest.mark.parametrize("tasks", [IMPL, COND])
@pytest.mark.parametrize("extra", [{}, {"report": " "}, {"reason": "only a reason"}])
def test_row6_no_evidence(tasks: TaskList, extra: dict[str, object]) -> None:
    cov = _one(tasks, {"id": "1", "status": "done", **extra})
    _assert_row(cov, "not_done", "no_evidence", "partial")


def test_row7_evidence_rejected() -> None:
    for path in ("", "/etc/x", "a/../b", "a\\b", "a\x01", "a\x7f", "a\x85"):
        e = {"id": "1", "status": "done", "files": [path]}
        # the path is in the diff, so only the shape rule can reject it
        cov = _one(IMPL, e, _diff(files=(path,)))
        _assert_row(cov, "not_done", "evidence_rejected", "partial")
    e = {"id": "T1", "status": "done", "tests": ["1bad"]}
    _assert_row(_one(TEST, e), "not_done", "evidence_rejected", "partial")
    cred = "ghp_" + "a" * 36
    e = {"id": "1", "status": "done", "files": [cred]}
    cov = _one(IMPL, e, _diff(files=(cred,)))
    _assert_row(cov, "not_done", "evidence_rejected", "partial")


@pytest.mark.parametrize(
    "bad",
    [
        {"files": ["a.py", "/abs"]},
        {"files": ["a.py", "ghp_" + "f" * 36]},
        {"tests": ["test_one", "1bad"]},
        {"tests": ["test_one", "ghp_" + "f" * 36]},
        {"files": ["a.py"], "tests": ["1bad"]},
        {"files": ["/abs"], "tests": ["test_one"]},
    ],
)
@pytest.mark.parametrize(
    ("tasks", "status"),
    [(TEST, "done"), (COND, "done"), (COND, "not_applicable")],
)
def test_row7_every_evidence_value_is_screened(
    tasks: TaskList, status: str, bad: dict[str, list[str]]
) -> None:
    entry = {"id": tasks.items[0].id, "status": status, "reason": "r", **bad}
    # every value is present in the diff, so only the shape rule can reject it
    diff = _diff(
        files=tuple(bad.get("files", ())),
        added=tuple(bad.get("tests", ())),
    )
    cov = _one(tasks, entry, diff)
    _assert_row(cov, "not_done", "evidence_rejected", "partial")
    assert cov.items[0].files == () and cov.items[0].tests == ()
    assert "ghp_" not in repr(cov)


@pytest.mark.parametrize(
    "name", ["abc", "test one", "test_one()", "test_one\n", "t" * 201]
)
def test_row7_test_name_shape(name: str) -> None:
    e = {"id": "T1", "status": "done", "tests": [name]}
    # the name is in the diff, so only the shape rule can reject it
    cov = _one(TEST, e, _diff(added=(name,)))
    _assert_row(cov, "not_done", "evidence_rejected", "partial")


@pytest.mark.parametrize("name", ["abcd", "t" * 200])
def test_row7_test_name_length_limits_are_inclusive(name: str) -> None:
    e = {"id": "T1", "status": "done", "tests": [name]}
    assert _one(TEST, e, _diff(added=(name,))).state == "complete"


def test_row8_test_name_never_spans_added_lines() -> None:
    e = {"id": "T1", "status": "done", "tests": ["test_one"]}
    cov = _one(TEST, e, _diff(added=("test_", "one")))
    _assert_row(cov, "not_done", "evidence_not_in_diff", "partial")
    cov = _one(TEST, e, _diff(added=("test_", "one"), truncated=True))
    assert cov.state == "unknown" and cov.reason == "diff_truncated"
    for truncated in (False, True):
        diff = _diff(added=("x", "test_one", "y"), truncated=truncated)
        assert _one(TEST, e, diff).state == "complete"


def test_row8_not_in_diff() -> None:
    e = {"id": "1", "status": "done", "files": ["other.py"]}
    _assert_row(_one(IMPL, e), "not_done", "evidence_not_in_diff", "partial")
    e = {"id": "T1", "status": "done", "tests": ["test_missing"]}
    _assert_row(_one(TEST, e), "not_done", "evidence_not_in_diff", "partial")


@pytest.mark.parametrize(
    "bad",
    [
        {"files": ["a.py", "fake.py"]},
        {"files": ["fake.py", "a.py"]},
        {"tests": ["test_one", "test_fake"]},
        {"tests": ["test_fake", "test_one"]},
        {"files": ["a.py"], "tests": ["test_fake"]},
        {"files": ["fake.py"], "tests": ["test_one"]},
    ],
)
@pytest.mark.parametrize(
    ("tasks", "status"),
    [(IMPL, "done"), (TEST, "done"), (COND, "done"), (COND, "not_applicable")],
)
def test_row8_every_evidence_value_must_be_in_the_diff(
    tasks: TaskList, status: str, bad: dict[str, list[str]]
) -> None:
    entry = {"id": tasks.items[0].id, "status": status, "reason": "r", **bad}
    cov = _one(tasks, entry)
    _assert_row(cov, "not_done", "evidence_not_in_diff", "partial")


def test_row8_test_name_is_literal_text() -> None:
    e = {"id": "T1", "status": "done", "tests": ["test.one"]}
    cov = _one(TEST, e, _diff(added=("def test_one(): pass",)))
    _assert_row(cov, "not_done", "evidence_not_in_diff", "partial")
    cov = _one(TEST, e, _diff(added=("run test.one",)))
    assert _verdict(cov) == ("done", "verified", "complete")


def test_row9_report_only() -> None:
    e = {"id": "1", "status": "done", "report": "did it"}
    _assert_row(_one(IMPL, e), "unverified", "report_only", "unverified")
    cov = _one(COND, e)
    assert _verdict(cov) == ("done", "verified", "complete")
    assert cov.remaining == () and cov.remaining_ids == ()


def test_row10_test_not_named() -> None:
    e = {"id": "T1", "status": "done", "files": ["a.py"]}
    cov = _one(TEST, e)
    _assert_row(cov, "unverified", "test_not_named", "unverified")
    assert cov.items[0].files == ()


def test_row11_test_name_reused() -> None:
    tasks = _tasks("- [ ] T1. a\n- [ ] T2. b\n")
    led = _ledger(
        {"id": "T1", "status": "done", "tests": ["test_one"]},
        {"id": "T2", "status": "done", "tests": ["test_one", "test_one"]},
    )
    cov = evaluate(tasks, led, _diff())
    assert [(i.status, i.reason) for i in cov.items] == [("unverified", "test_name_reused")] * 2
    assert all(i.files == () and i.tests == () for i in cov.items)
    assert cov.state == "unverified"
    _assert_listed(cov)
    same = _ledger({"id": "T1", "status": "done", "tests": ["test_one", "test_one"]})
    assert evaluate(TEST, same, _diff()).state == "complete"


@pytest.mark.parametrize(
    ("first", "second"),
    [
        (["test_one", "test_two"], ["test_two"]),
        (["test_two"], ["test_one", "test_two"]),
    ],
)
def test_row11_every_test_name_is_compared(first: list[str], second: list[str]) -> None:
    tasks = _tasks("- [ ] T1. a\n- [ ] T2. b\n")
    led = _ledger(
        {"id": "T1", "status": "done", "tests": first},
        {"id": "T2", "status": "done", "tests": second},
    )
    cov = evaluate(tasks, led, _diff(added=("test_one test_two",)))
    assert [(i.status, i.reason) for i in cov.items] == [("unverified", "test_name_reused")] * 2
    assert cov.state == "unverified"
    _assert_listed(cov)


def test_row11_replaces_only_the_reusing_items() -> None:
    # a non-reusing item ahead of them keeps its own place and verdict
    tasks = _tasks("- [ ] 1. impl\n- [ ] T1. a\n- [ ] T2. b\n")
    led = _ledger(
        {"id": "1", "status": "not_done"},
        {"id": "T1", "status": "done", "tests": ["test_one"]},
        {"id": "T2", "status": "done", "tests": ["test_one"]},
    )
    cov = evaluate(tasks, led, _diff())
    assert [(i.id, i.status, i.reason) for i in cov.items] == [
        ("1", "not_done", "declared"),
        ("T1", "unverified", "test_name_reused"),
        ("T2", "unverified", "test_name_reused"),
    ]
    assert cov.state == "partial" and cov.remaining_ids == ("1", "T1", "T2")
    _assert_listed(cov)


def test_row12_done_and_conditional_confirmed() -> None:
    e = {"id": "1", "status": "done", "files": ["a.py", "a.py"], "report": "x"}
    cov = _one(IMPL, e)
    assert _verdict(cov) == ("done", "verified", "complete")
    assert cov.remaining == () and cov.remaining_ids == ()
    assert cov.items[0].files == ("a.py",)
    e2 = {"id": "1", "status": "not_applicable", "reason": "r", "files": ["a.py"]}
    cov = _one(COND, e2)
    assert _verdict(cov) == ("not_applicable", "conditional_confirmed", "complete")
    assert cov.remaining == () and cov.remaining_ids == ()
    assert cov.items[0].files == ()


@pytest.mark.parametrize("status", ["", "not_doneX", "pending"])
def test_unrecognised_item_status_is_never_complete(
    monkeypatch: pytest.MonkeyPatch, status: str
) -> None:
    def classify(*_args: object) -> tuple[sc.ItemCoverage, bool]:
        return sc.ItemCoverage("1", status, "x"), False

    monkeypatch.setattr(sc, "_classify", classify)
    cov = _one(IMPL, None)
    assert cov.state == "partial" and cov.remaining_ids == ("1",)


def test_precedence_credential_before_not_in_diff() -> None:
    cred = "ghp_" + "b" * 36
    e = {"id": "1", "status": "done", "files": [cred]}
    assert _reason(_one(IMPL, e, _diff(files=()))) == "evidence_rejected"


def test_row7_credential_test_name_rejected_even_when_added() -> None:
    cred = "ghp_" + "e" * 36
    e = {"id": "T1", "status": "done", "tests": [cred]}
    cov = _one(TEST, e, _diff(added=(f"def {cred}(): pass",)))
    assert _reason(cov) == "evidence_rejected" and cov.state == "partial"
    assert cov.items[0].tests == () and cred not in repr(cov)


def test_row11_ignores_implementation_items() -> None:
    tasks = _tasks("- [ ] 1. impl\n- [ ] T1. test\n")
    led = _ledger(
        {"id": "1", "status": "done", "tests": ["test_one"]},
        {"id": "T1", "status": "done", "tests": ["test_one"]},
    )
    cov = evaluate(tasks, led, _diff())
    assert [i.reason for i in cov.items] == ["verified"] * 2 and cov.state == "complete"


# ---- coverage-level ------------------------------------------------------


def _complete_entry() -> dict[str, object]:
    return {"id": "1", "status": "done", "files": ["a.py"]}


def test_coverage_precedence() -> None:
    tasks = _tasks("- [ ] 1. a\n- [ ] 2. b\n- [ ] 3. c\n")
    done = {"id": "1", "status": "done", "files": ["a.py"]}
    unver = {"id": "2", "status": "done", "report": "r"}
    nd = {"id": "3", "status": "not_done"}
    cov = evaluate(tasks, _ledger(done, unver, nd), _diff())
    assert cov.state == "partial"
    assert cov.remaining == (("2", "unverified: report_only"), ("3", "not_done: declared"))
    assert cov.remaining_ids == ("2", "3")
    cov = evaluate(tasks, _ledger(done, unver, nd), None)
    assert cov.state == "unknown"
    assert cov.remaining == tuple((i, "not_done: diff_unobserved") for i in "123")
    assert cov.remaining_ids == ("1", "2", "3")
    all_ok = {**nd, "status": "done", "files": ["a.py"]}
    cov = evaluate(tasks, _ledger(done, unver, all_ok), _diff())
    assert cov.state == "unverified"
    assert cov.remaining == (("2", "unverified: report_only"),)
    assert cov.remaining_ids == ("2",)


def test_coverage_invariants() -> None:
    with pytest.raises(ValueError):
        Coverage("partial", None, (), (), (), None)
    with pytest.raises(ValueError):
        Coverage("complete", None, (), (("1", "x"),), (), None)


def test_remaining_cap() -> None:
    n = 40
    tasks = _tasks("".join(f"- [ ] {i}. x\n" for i in range(1, n + 1)))
    cov = evaluate(tasks, _ledger(), _diff())
    assert len(cov.remaining) == 32 and cov.remaining[-1] == ("more", "9 more items")
    assert len(cov.remaining_ids) == n
    assert "more" not in cov.remaining_ids


@pytest.mark.parametrize("n", [32, 33])
def test_remaining_cap_boundary(n: int) -> None:
    tasks = _tasks("".join(f"- [ ] {i}. x\n" for i in range(1, n + 1)))
    cov = evaluate(tasks, _ledger(), _diff())
    assert len(cov.remaining) == 32 and len(cov.remaining_ids) == n
    if n == 32:
        assert cov.remaining[-1] == ("32", "not_done: absent_from_ledger")
    else:
        assert cov.remaining[-2][0] == "31" and cov.remaining[-1] == ("more", "2 more items")


@pytest.mark.parametrize(
    "case",
    [
        "tasks_none",
        "empty",
        "diff_none",
        "unknown_reason",
        "tracked",
        "malformed",
        "missing",
        *sorted(DEFECT_CODES),
    ],
)
def test_never_complete(case: str) -> None:
    led = _ledger(_complete_entry())
    tasks: TaskList | None = IMPL
    diff: DiffObservation | None = _diff()
    kw: dict[str, object] = {}
    if case == "tasks_none":
        tasks = None
    elif case == "empty":
        tasks = TaskList((), None)
    elif case == "diff_none":
        diff = None
    elif case == "unknown_reason":
        kw["unknown_reason"] = ""
    elif case == "tracked":
        kw["ledger_tracked"] = True
    elif case == "malformed":
        led = parse_ledger(b"[")
    elif case == "missing":
        led = parse_ledger(None)
    else:
        assert case in DEFECT_CODES
        tasks = TaskList(IMPL.items, TaskDefect(case))
    cov = evaluate(tasks, led, diff, **kw)  # type: ignore[arg-type]
    ledger_level = case in ("tracked", "malformed", "missing")
    assert cov.state == ("partial" if ledger_level else "unknown") and cov.remaining
    if tasks is None or not tasks.items:
        assert cov.items == () and cov.remaining_ids == ()
        assert cov.remaining[0][0] == "scope-unobserved"
    else:
        assert [(i.id, i.status) for i in cov.items] == [("1", "not_done")]
        _assert_listed(cov)


def test_unknown_reason_priority() -> None:
    bad = TaskList(IMPL.items, TaskDefect("unparsed_task_line", (1,)))
    led = _ledger(_complete_entry())
    assert evaluate(bad, led, None, unknown_reason="x").reason == "x"
    assert evaluate(None, led, None).reason == "tasks_unreadable"
    assert evaluate(bad, led, None).reason == "unparsed_task_line"
    assert evaluate(TaskList((), None), led, None).reason == "no_items"
    assert evaluate(IMPL, led, None).reason == "diff_unobserved"
    cov = evaluate(bad, led, None)
    assert [(i.id, i.status, i.reason) for i in cov.items] == [
        ("1", "not_done", "unparsed_task_line")
    ]
    assert cov.state == "unknown"
    _assert_listed(cov)


@pytest.mark.parametrize("tasks", [None, TaskList((), None)])
def test_scope_unobserved_leads_marker_entries_without_items(tasks: TaskList | None) -> None:
    cov = evaluate(tasks, _ledger(), _diff(), marker_remaining=[("X1", "s")])
    assert cov.reason is not None
    assert cov.remaining == (("scope-unobserved", cov.reason), ("X1", "declared_remaining"))
    assert cov.remaining_ids == ("X1",)


def test_empty_unknown_reason_is_kept() -> None:
    cov = evaluate(None, _ledger(), _diff(), unknown_reason="")
    assert cov.state == "unknown" and cov.reason == ""
    assert cov.remaining == (("scope-unobserved", ""),)


@pytest.mark.parametrize(
    "entry",
    [
        {"id": "T1", "status": "not_done", "tests": ["test_missing"]},
        {"id": "T1", "status": "done", "tests": ["1bad"]},
        {"id": "T1", "status": "done", "tests": ["test_missing"], "files": ["/abs"]},
    ],
)
def test_diff_truncated_skips_not_done_and_rejected_entries(entry: dict[str, object]) -> None:
    cov = _one(TEST, entry, _diff(truncated=True))
    assert cov.reason is None and cov.state == "partial"


def test_diff_truncated() -> None:
    e = {"id": "T1", "status": "done", "tests": ["test_missing"]}
    cov = _one(TEST, e, _diff(truncated=True))
    assert cov.state == "unknown" and cov.reason == "diff_truncated"
    # unknown ids never cause it
    ghost = {"id": "T9", "status": "done", "tests": ["test_missing"]}
    cov = _one(TEST, ghost, _diff(truncated=True))
    assert cov.reason is None and cov.state == "partial"
    # tracked ledger: rule 1, not truncation
    cov = _one(TEST, e, _diff(truncated=True), ledger_tracked=True)
    assert cov.reason is None


def _assert_truncated(cov: Coverage, ids: tuple[str, ...]) -> None:
    assert cov.state == "unknown" and cov.reason == "diff_truncated"
    assert [(i.id, i.status, i.reason) for i in cov.items] == [
        (i, "not_done", "diff_truncated") for i in ids
    ]
    assert cov.remaining_ids == ids
    _assert_listed(cov)


@pytest.mark.parametrize(
    "first",
    [
        None,
        {"id": "1", "status": "not_done"},
        {"id": "1", "status": "done", "files": ["/abs"]},
        {"id": "1", "status": "done", "files": ["a.py"]},
    ],
    ids=["absent", "not_done", "rejected", "satisfied"],
)
@pytest.mark.parametrize(
    "tests", [["test_one", "test_missing"], ["test_missing", "test_one"]], ids=["last", "first"]
)
def test_diff_truncated_scans_every_item_and_test(
    first: dict[str, object] | None, tests: list[str]
) -> None:
    tasks = _tasks("- [ ] 1. impl\n- [ ] T2. test\n")
    second: dict[str, object] = {"id": "T2", "status": "done", "tests": tests}
    led = _ledger(*([first] if first else []), second)
    _assert_truncated(evaluate(tasks, led, _diff(truncated=True)), ("1", "T2"))


def test_diff_truncated_when_only_an_earlier_item_is_missing() -> None:
    tasks = _tasks("- [ ] T1. test\n- [ ] 2. impl\n")
    led = _ledger(
        {"id": "T1", "status": "done", "tests": ["test_missing"]},
        {"id": "2", "status": "done", "files": ["a.py"]},
    )
    _assert_truncated(evaluate(tasks, led, _diff(truncated=True)), ("T1", "2"))


def test_diff_truncated_covers_conditional_not_applicable() -> None:
    e = {"id": "1", "status": "not_applicable", "reason": "r", "tests": ["test_missing"]}
    _assert_truncated(_one(COND, e, _diff(truncated=True)), ("1",))


def test_unknown_ledger_ids_ignored() -> None:
    led = _ledger(_complete_entry(), {"id": "99", "status": "not_done"})
    assert evaluate(IMPL, led, _diff()).state == "complete"


# ---- marker --------------------------------------------------------------


def test_marker_merge_and_cap() -> None:
    led = _ledger(_complete_entry())
    cov = evaluate(IMPL, led, _diff(), marker_remaining=[("1", "s"), ("1", "s"), ("X2", "s")])
    assert cov.state == "partial"
    assert cov.remaining == (("1", "declared_remaining"), ("X2", "declared_remaining"))
    assert cov.remaining_ids == ("1", "X2")


def test_marker_all_rejected_still_partial() -> None:
    led = _ledger(_complete_entry())
    cred = "ghp_" + "c" * 36
    cov = evaluate(IMPL, led, _diff(), marker_remaining=[("more", "s"), ("bad id", "s"), (cred, "s")])
    assert cov.state == "partial"
    assert cov.remaining == (("scope-unobserved", "declared_remaining"),)
    assert cov.remaining_ids == ()
    assert cred not in repr(cov)


def test_marker_dedupes_against_remaining_items() -> None:
    cov = evaluate(IMPL, _ledger(), _diff(), marker_remaining=[("1", "s")])
    assert [r[0] for r in cov.remaining] == ["1"]


# ---- diff helpers --------------------------------------------------------


def test_whole_identifier() -> None:
    e = {"id": "T1", "status": "done", "tests": ["test_a"]}
    for line in ("def test_ab(): pass", "def mytest_a(): pass", "def _test_a(): pass",
                 "def 9test_a(): pass", "def test_a9(): pass", "def test_a_(): pass"):
        cov = _one(TEST, e, _diff(added=(line,)))
        assert _reason(cov) == "evidence_not_in_diff", line
    cov = _one(TEST, e, _diff(added=("def test_a(): pass",)))
    assert cov.state == "complete"


def test_added_lines_headers_and_deleted() -> None:
    diff = "diff --git a/x b/x\n--- a/x\n+++ b/x\n@@ -0,0 +1,2 @@\n+one\n-gone\n+two\n"
    lines, truncated = parse_added_lines(diff)
    assert lines == ("one", "two") and not truncated
    assert parse_added_lines("+++ b/x\n")[0] == ()
    assert parse_name_status_z(b"A\0a\0D\0b\0M\0c\0T\0d\0") == {"a", "c", "d"}


def test_added_lines_second_file_header_is_not_added() -> None:
    diff = (
        "diff --git a/x b/x\n--- a/x\n+++ b/x\n@@ -0,0 +1 @@\n+one\n"
        "diff --git a/test_one b/test_one\n--- a/test_one\n+++ b/test_one\n@@ -0,0 +1 @@\n+two\n"
    )
    assert parse_added_lines(diff)[0] == ("one", "two")


def test_added_lines_truncation_boundary() -> None:
    text = "@@ -0,0 +1 @@\n+abc\n"
    n = len(text.encode())
    assert parse_added_lines(text, max_bytes=n)[1] is False
    lines, truncated = parse_added_lines(text, max_bytes=n - 1)
    assert truncated and lines == ()
    lines, truncated = parse_added_lines(text + "+tail\n", max_bytes=n)
    assert truncated and lines == ("abc",)


@pytest.mark.parametrize(
    "raw",
    [b"X\0a\0", b"A\0\0", b"A\0a", b"A\0", b"A\0a\0M", b"A\0abc", b"A\0a\0M\0bc"],
)
def test_name_status_errors(raw: bytes) -> None:
    with pytest.raises(ValueError):
        parse_name_status_z(raw)


# ---- ledger parsing ------------------------------------------------------


def _raw(**over: object) -> bytes:
    doc: dict[str, object] = {"ledger_version": 1, "items": [{"id": "1", "status": "done"}]}
    doc.update(over)
    return json.dumps(doc).encode()


@pytest.mark.parametrize(
    "raw",
    [
        _raw(items=[{"id": str(i), "status": "done"} for i in range(257)]),
        _raw(items=[{"id": "1", "status": "done", "files": ["f"] * 33}]),
        _raw(items=[{"id": "1", "status": "done", "tests": ["t"] * 33}]),
        _raw(items=[{"id": "1", "status": "done", "bogus": 1}]),
        _raw(items=[{"id": "1", "status": "done"}, {"id": "1", "status": "done"}]),
        b'{"ledger_version": 1, "ledger_version": 1, "items": []}',
        _raw(items=[{"status": "done"}]),
        _raw(items=[{"id": "1"}]),
        _raw(items=[{"id": 1, "status": "done"}]),
        _raw(items=[{"id": "1", "status": "bad"}]),
        _raw(items=[{"id": "1", "status": "done", "files": "a"}]),
        _raw(items=[{"id": "1", "status": "done", "reason": 3}]),
        _raw(ledger_version=True),
        _raw(ledger_version=0),
        _raw(ledger_version=2),
        _raw(ledger_version="1"),
        _raw(items=[{"id": "", "status": "done"}]),
        b'{"ledger_version": 1.0, "items": []}',
        _raw(extra=1),
        b"[" * 100000,
        b"\xff\xfe",
        b"not json",
    ],
)
def test_malformed_ledgers(raw: bytes) -> None:
    led = parse_ledger(raw)
    assert led.entries is None and led.defect == "ledger_malformed"
    assert led.digest is not None
    cov = evaluate(IMPL, led, _diff())
    assert cov.state != "complete" and cov.remaining


def test_ledger_byte_cap() -> None:
    # both inputs are the same valid JSON, so only the size separates them
    at_cap = _raw().ljust(256 * 1024)
    assert parse_ledger(at_cap).defect is None
    led = parse_ledger(at_cap + b" ")
    assert led.entries is None and led.defect == "ledger_malformed" and led.digest is not None
    assert evaluate(IMPL, led, _diff()).state != "complete"


def test_ledger_ok_and_missing() -> None:
    led = parse_ledger(_raw())
    assert led.defect is None and led.entries is not None and led.digest
    missing = parse_ledger(None)
    assert missing.defect == "ledger_missing" and missing.digest is None


# ---- no leakage, known limits -------------------------------------------


def test_credentials_not_in_repr() -> None:
    cred = "ghp_" + "d" * 36
    tasks = _tasks("- [ ] 1. a\n- [ ] T1. b\n")
    led = _ledger(
        {"id": "1", "status": "done", "files": [cred], "report": cred},
        {"id": "T1", "status": "done", "tests": [cred]},
    )
    cov = evaluate(tasks, led, _diff(), marker_remaining=[(cred, cred)])
    assert cred not in repr(cov)
    assert all(i.files == () and i.tests == () for i in cov.items)


def test_known_limits() -> None:
    tasks = _tasks("- [ ] 1. a\n- [ ] 2. b\n- [ ] R3. c\n")
    led = _ledger(
        {"id": "1", "status": "done", "files": ["a.py"]},
        {"id": "2", "status": "done", "files": ["a.py"]},
        {"id": "R3", "status": "done", "files": ["a.py"]},
    )
    assert evaluate(tasks, led, _diff()).state == "complete"


# ---- closing references --------------------------------------------------


@pytest.mark.parametrize(
    "text",
    [
        "Closes #1",
        "fixes owner/repo#12",
        "Resolves GH-7",
        "closed https://github.com/o/r/issues/9",
        "Fixes:#5",
        "CLOSE: #3",
        "fixed #2",
        "resolved #2",
        "fix #4",
    ],
)
def test_closing_positive(text: str) -> None:
    assert len(closing_references(text)) == 1


def test_closing_finds_every_reference() -> None:
    text = "Closes #1160, fixes #1153\nRefs #7. Resolves: owner/repo#12"
    assert closing_references(text) == ("Closes #1160", "fixes #1153", "Resolves: owner/repo#12")


@pytest.mark.parametrize(
    "text",
    ["Refs #1", "prefix#1", "prefix #1", "unfix #1", "disclosed #1", "fixture #1", "closes soon", ""],
)
def test_closing_negative(text: str) -> None:
    assert closing_references(text) == ()


def test_import_boundary() -> None:
    tree = ast.parse(Path(sc.__file__).read_text())
    mods: set[str] = set()
    for n in ast.walk(tree):
        if isinstance(n, ast.Import):
            mods |= {a.name for a in n.names}
        elif isinstance(n, ast.ImportFrom):
            assert n.level == 0 and n.module, "relative import"
            mods.add(n.module)
    allowed = {"orchestrator.proposal_tasks", "orchestrator.redaction", "orchestrator.context_snapshot"}
    for m in mods:
        assert m in allowed or m.split(".")[0] in sys.stdlib_module_names, m
    assert not any("run_implementer" in m for m in mods)


# ---- unobserved input outranks everything --------------------------------


_BAD_LEDGERS: dict[str, tuple[bytes | None, bool]] = {
    "parsed": (b'{"ledger_version": 1, "items": []}', False),
    "missing": (None, False),
    "malformed": (b"[", False),
    "tracked": (b'{"ledger_version": 1, "items": []}', True),
    "tracked_missing": (None, True),
    "tracked_malformed": (b"[", True),
}


@pytest.mark.parametrize("ledger", sorted(_BAD_LEDGERS))
@pytest.mark.parametrize(
    ("cause", "reason"),
    [
        ("caller", "x"),
        ("caller_empty", ""),
        ("tasks_none", "tasks_unreadable"),
        ("defect", "unterminated_fence"),
        ("empty", "no_items"),
        ("diff_none", "diff_unobserved"),
    ],
)
@pytest.mark.parametrize("marker", [(), (("X1", "s"),), (("bad id", "s"),)])
def test_unknown_outranks_ledger_defects_and_markers(
    ledger: str, cause: str, reason: str, marker: tuple[tuple[str, str], ...]
) -> None:
    raw, tracked = _BAD_LEDGERS[ledger]
    tasks: TaskList | None = IMPL
    diff: DiffObservation | None = _diff()
    caller: str | None = None
    if cause.startswith("caller"):
        caller = reason
    elif cause == "tasks_none":
        tasks = None
    elif cause == "defect":
        tasks = TaskList(IMPL.items, TaskDefect(reason))
    elif cause == "empty":
        tasks = TaskList((), None)
    else:
        diff = None
    cov = evaluate(tasks, parse_ledger(raw), diff, ledger_tracked=tracked,
                   unknown_reason=caller, marker_remaining=marker)
    ids = [i.id for i in tasks.items] if tasks else []
    assert cov.state == "unknown" and cov.reason == reason
    assert cov.items == tuple(sc.ItemCoverage(i, "not_done", reason) for i in ids)
    listed = [(i, f"not_done: {reason}") for i in ids]
    extra = [("X1", "declared_remaining")] if marker == (("X1", "s"),) else []
    head = [] if ids else [("scope-unobserved", reason)]
    assert cov.remaining == tuple(head + listed + extra)
    assert cov.remaining_ids == tuple(ids + [e[0] for e in extra])


@pytest.mark.parametrize("truncated", [False, True])
@pytest.mark.parametrize(
    ("ledger", "reason"),
    [
        ("missing", "ledger_missing"),
        ("malformed", "ledger_malformed"),
        ("tracked", "ledger_tracked"),
        ("tracked_missing", "ledger_tracked"),
        ("tracked_malformed", "ledger_tracked"),
    ],
)
@pytest.mark.parametrize("marker", [(), (("X1", "s"),)])
def test_a_ledger_defect_is_partial_with_one_reason_per_item(
    ledger: str, reason: str, truncated: bool, marker: tuple[tuple[str, str], ...]
) -> None:
    raw, tracked = _BAD_LEDGERS[ledger]
    tasks = _tasks("- [ ] 1. a\n- [ ] T2. b\n")
    led = parse_ledger(raw)
    cov = evaluate(tasks, led, _diff(truncated=truncated), ledger_tracked=tracked,
                   marker_remaining=marker)
    assert cov.state == "partial" and cov.reason is None
    assert cov.items == tuple(sc.ItemCoverage(i, "not_done", reason) for i in ("1", "T2"))
    assert cov.remaining_ids == ("1", "T2", *(m[0] for m in marker))
    assert cov.ledger_digest == led.digest


def test_a_ledger_without_entries_or_defect_is_malformed() -> None:
    cov = evaluate(IMPL, sc.Ledger(None, None, None), _diff())
    assert cov.items == (sc.ItemCoverage("1", "not_done", "ledger_malformed"),)
    assert cov.state == "partial"


def test_unknown_reason_priority_over_truncation() -> None:
    led = _ledger({"id": "1", "status": "done", "tests": ["test_missing"]})
    diff = _diff(truncated=True)
    bad = TaskList(IMPL.items, TaskDefect("no_items"))
    assert evaluate(IMPL, led, diff, unknown_reason="x").reason == "x"
    assert evaluate(bad, led, diff).reason == "no_items"
    assert evaluate(IMPL, led, diff).reason == "diff_truncated"


@pytest.mark.parametrize(
    "entry",
    [
        None,
        {"id": "1", "status": "done", "files": ["a.py"], "tests": ["test_one"]},
        {"id": "1", "status": "done", "files": ["fake.py"]},
        {"id": "1", "status": "done", "files": ["fake.py"], "tests": ["test_one"]},
        {"id": "1", "status": "done", "report": "r"},
    ],
)
def test_truncation_is_unknown_only_for_a_claimed_test_that_is_missing(
    entry: dict[str, object] | None
) -> None:
    cov = _one(IMPL, entry, _diff(truncated=True))
    full = _one(IMPL, entry, _diff())
    assert cov == full and cov.reason is None


# ---- exact results -------------------------------------------------------


def test_exact_result_of_a_mixed_run() -> None:
    tasks = _tasks(
        "- [ ] 1. a\n- [ ] 2. b [conditional]\n- [ ] T3. c\n- [ ] 4. d\n- [ ] 5. e\n"
    )
    raw = json.dumps(
        {
            "ledger_version": 1,
            "items": [
                {"id": "1", "status": "done", "files": ["dir/sub/b.py", "a.py", "dir/sub/b.py"],
                 "tests": ["test_two", "test_one", "test_two"], "report": "free text"},
                {"id": "2", "status": "not_applicable", "reason": "free text", "files": ["a.py"],
                 "tests": ["test_one"]},
                {"id": "T3", "status": "done", "tests": ["test_three"]},
                {"id": "4", "status": "done", "report": "free text"},
            ],
        }
    ).encode()
    led = parse_ledger(raw)
    diff = _diff(files=("a.py", "dir/sub/b.py"), added=("test_one test_two", "test_three"))
    cov = evaluate(tasks, led, diff)
    assert cov == Coverage(
        state="partial",
        reason=None,
        items=(
            sc.ItemCoverage("1", "done", "verified", ("dir/sub/b.py", "a.py"),
                            ("test_two", "test_one")),
            sc.ItemCoverage("2", "not_applicable", "conditional_confirmed", (), ()),
            sc.ItemCoverage("T3", "done", "verified", (), ("test_three",)),
            sc.ItemCoverage("4", "unverified", "report_only", (), ()),
            sc.ItemCoverage("5", "not_done", "absent_from_ledger", (), ()),
        ),
        remaining=(("4", "unverified: report_only"), ("5", "not_done: absent_from_ledger")),
        remaining_ids=("4", "5"),
        ledger_digest=hash_bytes(raw),
    )
    assert "free text" not in repr(cov) and "free text" not in repr(led)


def test_conditional_item_without_a_test_name_is_done() -> None:
    cond_test = _tasks("- [ ] T1. a [conditional]\n")
    for extra in ({"files": ["a.py"]}, {"report": "r"}):
        cov = _one(cond_test, {"id": "T1", "status": "done", **extra})
        assert _verdict(cov) == ("done", "verified", "complete")
    cov = _one(TEST, {"id": "T1", "status": "done", "report": "r"})
    assert _verdict(cov) == ("unverified", "report_only", "unverified")


@pytest.mark.parametrize("extra", [{}, {"files": ["a.py"]}, {"tests": ["test_one"]}])
def test_conditional_not_applicable_needs_only_a_reason(extra: dict[str, object]) -> None:
    cov = _one(COND, {"id": "1", "status": "not_applicable", "reason": "r", **extra})
    assert cov.items == (sc.ItemCoverage("1", "not_applicable", "conditional_confirmed"),)
    assert cov.state == "complete"


@pytest.mark.parametrize("extra", [{"files": ["/abs"]}, {"files": ["fake.py"]}])
def test_unconditional_not_applicable_is_decided_before_evidence(extra: dict[str, object]) -> None:
    cov = _one(IMPL, {"id": "1", "status": "not_applicable", "reason": "r", **extra})
    assert _reason(cov) == "not_applicable_unconfirmed"


def test_test_name_reuse_ignores_items_that_are_not_done_tests() -> None:
    tasks = _tasks("- [ ] T1. a\n- [ ] T2. b [conditional]\n- [ ] T3. c\n- [ ] 4. d\n")
    led = _ledger(
        {"id": "T1", "status": "done", "tests": ["test_one"]},
        {"id": "T2", "status": "not_applicable", "reason": "r", "tests": ["test_one"]},
        {"id": "T3", "status": "not_done", "tests": ["test_one"]},
        {"id": "4", "status": "done", "tests": ["test_one"]},
    )
    cov = evaluate(tasks, led, _diff())
    assert [i.reason for i in cov.items] == [
        "verified", "conditional_confirmed", "declared", "verified",
    ]  # fmt: skip


def test_test_name_reuse_across_three_items_and_a_second_group() -> None:
    tasks = _tasks("".join(f"- [ ] T{n}. x\n" for n in range(1, 6)))
    names = ["test_one", "test_one", "test_one", "test_two", "test_three"]
    led = _ledger(*({"id": f"T{n}", "status": "done", "tests": [t]} for n, t in enumerate(names, 1)))
    cov = evaluate(tasks, led, _diff(added=("test_one test_two test_three",)))
    assert [i.status for i in cov.items] == ["unverified"] * 3 + ["done"] * 2
    assert cov.remaining_ids == ("T1", "T2", "T3")


@pytest.mark.parametrize(
    "claim", ["a", "a.p", ".py", "py", "sub/a.py", "A.py", "a.py ", "./a.py", "a.pyc", "dir"]
)
def test_a_file_must_equal_a_changed_path(claim: str) -> None:
    cov = _one(IMPL, {"id": "1", "status": "done", "files": [claim]},
               _diff(files=("a.py", "dir/b.py")))
    assert _verdict(cov) == ("not_done", "evidence_not_in_diff", "partial")


@pytest.mark.parametrize(
    "path", ["dir/sub/a.py", "a b.py", "-x", "~x", "a.b.c", ".github/x.yml", "\u00e9.py", "a\u200bb"]
)
def test_ordinary_paths_are_accepted(path: str) -> None:
    cov = _one(IMPL, {"id": "1", "status": "done", "files": [path]}, _diff(files=(path,)))
    assert cov.items == (sc.ItemCoverage("1", "done", "verified", (path,), ()),)


@pytest.mark.parametrize("path", ["..", "..a", "a..", "a..b", "\\", "\n", "a\tb", "a\x00", "a\x9f"])
def test_other_bad_paths_are_rejected(path: str) -> None:
    cov = _one(IMPL, {"id": "1", "status": "done", "files": [path]}, _diff(files=(path,)))
    assert _reason(cov) == "evidence_rejected"


# printable ASCII, then non-ASCII letters, digits and look-alikes
ALPHABET = [chr(n) for n in range(32, 127)] + ["\t", "\n", "\u00a0", "\u00e9", "\uff11", "\u0661", "\u017f", "\u212a"]
WORD = set("abcdefghijklmnopqrstuvwxyzABCDEFGHIJKLMNOPQRSTUVWXYZ0123456789_")


def test_test_name_characters() -> None:
    first = WORD - set("0123456789")
    rest = WORD | set("./:-")
    for c in ALPHABET:
        for name, ok in ((c + "bcd", c in first), ("abc" + c, c in rest), ("a" + c + "cd", c in rest)):
            added = _diff(added=tuple(name.split("\n")))
            cov = _one(TEST, {"id": "T1", "status": "done", "tests": [name]}, added)
            assert _reason(cov) == ("verified" if ok else "evidence_rejected"), repr(name)


def test_test_name_boundary_characters() -> None:
    e = {"id": "T1", "status": "done", "tests": ["test_x"]}
    for c in ALPHABET:
        want = "evidence_not_in_diff" if c in WORD else "verified"
        for line in (c + "test_x", "test_x" + c):
            assert _reason(_one(TEST, e, _diff(added=(line,)))) == want, repr(line)
    assert _reason(_one(TEST, e, _diff(added=("TEST_X",)))) == "evidence_not_in_diff"
    assert _reason(_one(TEST, e, _diff(added=("xtest_x test_x",)))) == "verified"


# ---- remaining list ------------------------------------------------------


def test_markers_follow_items_and_make_the_run_partial() -> None:
    tasks = _tasks("- [ ] 1. a\n- [ ] 2. b\n")
    led = _ledger(_complete_entry(), {"id": "2", "status": "done", "report": "r"})
    marker = [("Z9", "text"), ("A1", "text"), ("2", "text"), ("Z9", "text"), ("1", "text")]
    cov = evaluate(tasks, led, _diff(), marker_remaining=marker)
    assert cov.state == "partial" and cov.reason is None
    assert cov.remaining == (
        ("2", "unverified: report_only"),
        ("Z9", "declared_remaining"),
        ("A1", "declared_remaining"),
        ("1", "declared_remaining"),
    )
    assert cov.remaining_ids == ("2", "Z9", "A1", "1")


def test_marker_id_characters_and_length() -> None:
    allowed = WORD | set(".-")
    for c in ALPHABET:
        item_id = "a" + c + "b"
        cov = _one(IMPL, _complete_entry(), marker_remaining=[(item_id, "s")])
        assert cov.state == "partial"
        assert cov.remaining_ids == ((item_id,) if c in allowed else ()), repr(c)
    for item_id, ok in (("", False), ("a", True), ("a" * 64, True), ("a" * 65, False)):
        cov = _one(IMPL, _complete_entry(), marker_remaining=[(item_id, "s")])
        assert cov.state == "partial" and cov.remaining_ids == ((item_id,) if ok else ())


@pytest.mark.parametrize("bad", ["more", "scope-unobserved", "bad id", "ghp_" + "g" * 36])
def test_a_rejected_marker_does_not_hide_later_ones(bad: str) -> None:
    cov = _one(IMPL, _complete_entry(), marker_remaining=[(bad, "s"), ("X1", "s")])
    assert cov.remaining == (("X1", "declared_remaining"),) and cov.remaining_ids == ("X1",)
    only = _one(IMPL, _complete_entry(), marker_remaining=[(bad, "s")])
    assert only.remaining == (("scope-unobserved", "declared_remaining"),)
    assert only.state == "partial" and only.remaining_ids == ()


@pytest.mark.parametrize("markers", [30, 31, 32, 40, 62, 100])
def test_cap_counts_every_listed_entry(markers: int) -> None:
    tasks = _tasks("- [ ] 1. a\n")
    names = [f"X{n}" for n in range(markers)]
    cov = evaluate(tasks, _ledger(), _diff(), marker_remaining=[(n, "s") for n in names])
    full = [("1", "not_done: absent_from_ledger")] + [(n, "declared_remaining") for n in names]
    if len(full) <= 32:
        assert cov.remaining == tuple(full)
    else:
        assert cov.remaining == (*full[:31], ("more", f"{len(full) - 31} more items"))
    assert cov.remaining_ids == ("1", *names)


def test_cap_includes_the_scope_unobserved_entry() -> None:
    names = [f"X{n}" for n in range(32)]
    cov = evaluate(None, _ledger(), _diff(), marker_remaining=[(n, "s") for n in names])
    assert len(cov.remaining) == 32
    assert cov.remaining[0] == ("scope-unobserved", "tasks_unreadable")
    assert cov.remaining[-1] == ("more", "2 more items")
    assert cov.remaining_ids == tuple(names)


@pytest.mark.parametrize("state", ["partial", "unverified", "unknown", "other", ""])
def test_every_incomplete_state_needs_remaining(state: str) -> None:
    with pytest.raises(ValueError):
        Coverage(state, None, (), (), (), None)
    assert Coverage(state, None, (), (("1", "x"),), (), None).remaining


def test_results_are_immutable() -> None:
    led = _ledger(_complete_entry())
    assert led.entries is not None
    cov = evaluate(IMPL, led, _diff())
    for obj, name in ((cov, "state"), (cov.items[0], "status"), (led, "defect"),
                      (led.entries["1"], "status"), (_diff(), "truncated")):
        with pytest.raises(dataclasses.FrozenInstanceError):
            setattr(obj, name, "x")


# ---- exact ledger parsing ------------------------------------------------


def test_exact_parsed_ledger() -> None:
    raw = json.dumps(
        {
            "ledger_version": 1,
            "items": [
                {"id": "1", "status": "done", "files": ["b", "a", "b"], "tests": ["t"],
                 "reason": " r ", "report": "\t\n"},
                {"id": "2", "status": "not_done", "reason": "", "report": "x"},
                {"id": "3", "status": "not_applicable"},
            ],
        }
    ).encode()
    assert parse_ledger(raw) == sc.Ledger(
        {
            "1": sc.LedgerEntry("1", "done", ("b", "a", "b"), ("t",), True, False),
            "2": sc.LedgerEntry("2", "not_done", (), (), False, True),
            "3": sc.LedgerEntry("3", "not_applicable", (), (), False, False),
        },
        None,
        hash_bytes(raw),
    )
    assert parse_ledger(None) == sc.Ledger(None, "ledger_missing", None)
    for bad in (b"", b" ", b"nope"):
        assert parse_ledger(bad) == sc.Ledger(None, "ledger_malformed", hash_bytes(bad))


def test_ledger_caps_are_inclusive() -> None:
    entries = [{"id": str(i), "status": "done", "files": ["f"] * 32, "tests": ["t"] * 32}
               for i in range(256)]
    led = parse_ledger(_raw(items=entries))
    assert led.defect is None and led.entries is not None and len(led.entries) == 256
    assert len(led.entries["255"].files) == 32 and len(led.entries["255"].tests) == 32
    assert parse_ledger(_raw(items=[])).entries == {}
    assert sc.MAX_LEDGER_BYTES == 262144


def test_ledger_cap_is_measured_in_bytes() -> None:
    doc = {"ledger_version": 1, "items": [{"id": "1", "status": "done", "report": "\u00e9" * 140_000}]}
    raw = json.dumps(doc, ensure_ascii=False).encode()
    assert len(raw.decode()) < 262144 < len(raw)
    assert parse_ledger(raw).defect == "ledger_malformed"


_OK = {"id": "1", "status": "done"}
_VALUES: list[object] = [None, True, 0, 1, 1.5, "", "a", [], ["a"], [1], [None], {}, {"a": "b"}]


@pytest.mark.parametrize("key", ["files", "tests"])
@pytest.mark.parametrize("value", [*_VALUES, ["a", 1], [1, "a"], [["a"]]])
def test_evidence_list_types(key: str, value: object) -> None:
    good = isinstance(value, list) and all(isinstance(v, str) for v in value)
    # on a listed item and on an id that tasks.md does not know
    for items in ([{**_OK, key: value}], [_OK, {**_OK, "id": "99", key: value}]):
        led = parse_ledger(_raw(items=items))
        assert (led.defect is None) == good
        assert (led.entries is None) == (not good)
        assert evaluate(IMPL, led, _diff()).state != "complete" or good


@pytest.mark.parametrize("key", ["reason", "report"])
@pytest.mark.parametrize("value", _VALUES)
def test_text_field_types(key: str, value: object) -> None:
    led = parse_ledger(_raw(items=[{**_OK, key: value}]))
    assert (led.defect is None) == isinstance(value, str)


@pytest.mark.parametrize("key", ["id", "status", "items", "ledger_version", "top"])
@pytest.mark.parametrize("value", _VALUES)
def test_structural_types(key: str, value: object) -> None:
    if key == "top":
        raw = json.dumps(value).encode()
    elif key in ("id", "status"):
        raw = _raw(items=[{**_OK, key: value}])
    else:
        raw = _raw(**{key: value})
    good = (
        (key == "id" and value == "a")
        or (key == "items" and value == [] and isinstance(value, list))
        or (key == "ledger_version" and type(value) is int and value == 1)
    )
    led = parse_ledger(raw)
    assert (led.defect is None) == good, raw


@pytest.mark.parametrize(
    "raw",
    [
        b'{"items": []}',
        b'{"ledger_version": 1}',
        b"{}",
        b'["ledger_version", "items"]',
        b'{"ledger_version": 1, "items": ["id"]}',
        b'{"ledger_version": 1, "items": [], "items": []}',
        b'{"ledger_version": 1, "items": [{"id": "1", "id": "1", "status": "done"}]}',
        b'{"ledger_version": 1, "items": [{"id": "1", "status": "not_done", "status": "done"}]}',
        b'{"ledger_version": 1, "items": [{"id": "1", "status": "done", "x": 1}]}',
        b'\xef\xbb\xbf{"ledger_version": 1, "items": []}',
        b'{"ledger_version": 1, "items": [{"id": "\xff", "status": "done"}]}',
        '{"ledger_version": 1, "items": []}'.encode("utf-16"),
    ],
)
def test_other_malformed_ledgers(raw: bytes) -> None:
    assert parse_ledger(raw) == sc.Ledger(None, "ledger_malformed", hash_bytes(raw))


@pytest.mark.parametrize("status", ["Done", "done ", "one", "not_don", "not_applicabl", "unverified"])
def test_status_must_be_exact(status: str) -> None:
    assert parse_ledger(_raw(items=[{"id": "1", "status": status}])).defect == "ledger_malformed"


def test_empty_reason_and_report_are_row_verdicts_not_a_malformed_ledger() -> None:
    na = {"id": "1", "status": "not_applicable", "reason": ""}
    assert _verdict(_one(COND, na)) == ("not_done", "unjustified", "partial")
    done = {"id": "1", "status": "done", "report": ""}
    assert _verdict(_one(IMPL, done)) == ("not_done", "no_evidence", "partial")


# ---- exact diff helpers --------------------------------------------------


def test_a_deleted_file_is_not_evidence() -> None:
    diff = DiffObservation(parse_name_status_z(b"D\0gone.py\0M\0a.py\0"), (), False)
    cov = _one(IMPL, {"id": "1", "status": "done", "files": ["gone.py"]}, diff)
    assert _verdict(cov) == ("not_done", "evidence_not_in_diff", "partial")


def test_name_status_values() -> None:
    assert parse_name_status_z(b"") == frozenset()
    assert parse_name_status_z(b"D\0gone\0") == frozenset()
    got = parse_name_status_z(b"A\0d/a b\0M\0\xc3\xa9\0T\0t\0D\0x\0")
    assert got == frozenset({"d/a b", "\u00e9", "t"}) and isinstance(got, frozenset)


@pytest.mark.parametrize(
    "raw",
    [
        b"\0", b"\0\0", b"A", b"a\0x\0", b"R100\0x\0", b"R\0x\0", b"C\0x\0", b"U\0x\0",
        b"AM\0x\0", b"AZ\0x\0", b" A\0x\0", b"D\0\0", b"M\0\0", b"A\0a\0\0", b"A\0a\0\0\0",
        b"A\0\xff\0", b"D\0\xff\0", b"A\0a\0R\0b\0",
    ],
)  # fmt: skip
def test_more_name_status_errors(raw: bytes) -> None:
    with pytest.raises(ValueError):
        parse_name_status_z(raw)


@pytest.mark.parametrize(
    ("diff", "added"),
    [
        ("", ()),
        ("+x\n", ()),
        ("@@\n+\n", ("",)),
        ("@@ -1 +1 @@\n+++x\n+ +y\n-+z\n +w\n\\ No newline\n+v", ("++x", " +y", "v")),
        ("@@ -1 +1 @@\n+a\r\n+b\u2028+c\x0c\n", ("a\r", "b\u2028+c\x0c")),
        ("@@ -1 +1 @@\n+a\n@@ -9 +9 @@\n+b\n", ("a", "b")),
        ("@@ -1 +1 @@\ndiff --git a/y b/y\n+++ b/y\n@@ -1 +1 @@\n+diff --git q\n+@@\n+c\n",
         ("diff --git q", "@@", "c")),
        (" @@ -1 +1 @@\n+a\n", ()),
        ("@@ -1 +1 @@\n diff --git a b\n+a\n", ("a",)),
        ("@ -1 +1 @\n+a\n", ()),
        ("@@ -1 +1 @@\ndiff --gitx\n+a\n", ("a",)),
    ],
)  # fmt: skip
def test_added_lines_exact(diff: str, added: tuple[str, ...]) -> None:
    assert parse_added_lines(diff) == (added, False)


def test_added_lines_default_cap_is_two_mebibytes() -> None:
    head = "@@ -0,0 +1 @@\n+a\n"
    cap = 2 * 1024 * 1024
    at = head + "+" + "b" * (cap - len(head) - 2) + "\n"
    assert len(at) == cap
    lines, truncated = parse_added_lines(at)
    assert not truncated and len(lines) == 2
    lines, truncated = parse_added_lines(at + "x")
    assert truncated and len(lines) == 2
    lines, truncated = parse_added_lines(at[:-1] + "bb\n")
    assert truncated and lines == ("a",)


def test_added_lines_cap_counts_bytes_and_keeps_complete_lines() -> None:
    text = "@@ -0,0 +1 @@\n+\u00e9\u00e9\n+zz\n"
    n = len(text.encode())
    assert n == len(text) + 2
    assert parse_added_lines(text, max_bytes=n) == (("\u00e9\u00e9", "zz"), False)
    assert parse_added_lines(text, max_bytes=n - 1) == (("\u00e9\u00e9",), True)
    assert parse_added_lines(text, max_bytes=len(text)) == (("\u00e9\u00e9",), True)
    first = len("@@ -0,0 +1 @@\n+\u00e9\u00e9\n".encode())
    assert parse_added_lines(text, max_bytes=first) == (("\u00e9\u00e9",), True)
    assert parse_added_lines(text, max_bytes=first - 1) == ((), True)
    # no complete line at all fits
    for cap in (0, 1, 5):
        assert parse_added_lines("+abcdefgh", max_bytes=cap) == ((), True)
        assert parse_added_lines("@@ x\n+abcdefgh", max_bytes=cap) == ((), True)
    # a newline as the very first byte is a complete line
    assert parse_added_lines("\n@@\n+a\n", max_bytes=1) == ((), True)


# ---- closing references, exactly -----------------------------------------


@pytest.mark.parametrize(
    "keyword",
    ["close", "closes", "closed", "fix", "fixes", "fixed", "resolve", "resolves", "resolved",
     "cLoSeS", "FIXED", "Resolve"],
)  # fmt: skip
@pytest.mark.parametrize(
    "target",
    [
        "#1",
        "#1160",
        "owner/repo#12",
        "mctlhq/mctl-agents#1153",
        "mctlhq/.github#316",
        "mctl-x/a_b.c-d#4",
        "o.w_n-er/r#4",
        "GH-7",
        "gh-1234",
        # the specified pattern uses \d, which covers every Unicode digit
        "#\u0661",
        "GH-\u0661",
        "https://github.com/o/r/issues/\u0661",
        "https://github.com/o/r/issues/9",
        "http://github.com/mctlhq/mctl-agents/issues/1153",
        "https://github.com/mctl-x/.github/issues/30",
        "https://github.com/a_b.c/d_e-f.g/issues/3",
    ],
)
def test_every_keyword_and_target(keyword: str, target: str) -> None:
    span = f"{keyword} {target}"
    assert closing_references(f"x {span} y") == (span,)


@pytest.mark.parametrize("sep", [" ", "  ", "\t", "\n", ":", ": ", " :", " : ", "  :  ", "\n:\n"])
def test_closing_separators(sep: str) -> None:
    span = f"fixes{sep}#12"
    assert closing_references(span) == (span,)


@pytest.mark.parametrize(
    "text",
    [
        "fix#1", "fix::#1", "fix - #1", "fix, #1", "fix. #1", "fix =#1", "fix the #1",
        "closs #1", "closer #1", "closesd #1", "fixs #1", "fixd #1", "fixess #1", "resolv #1",
        "resolver #1", "clos #1", "lose #1", "ix #1", "esolve #1", "_fix #1", "1fix #1",
        "fix #", "fix # 1", "fix #a", "fix GH-", "fix GH 1", "fix GH#", "fix G-1",
        "fix owner#1", "fix owner/#1", "fix /repo#1", "fix a/b/c#1", "fix o wner/repo#1",
        "fix ow!ner/repo#1", "fix owner/re!po#1",
        "fix https://github.com/o/r/pull/1", "fix https://github.com/o/r/issues/",
        "fix https://github.com/o/issues/1", "fix https://github.com//r/issues/1",
        "fix https://github.com/o//issues/1", "fix https://githubXcom/o/r/issues/1",
        "fix https://gitlab.com/o/r/issues/1", "fix ftp://github.com/o/r/issues/1",
        "fix httpss://github.com/o/r/issues/1", "fix github.com/o/r/issues/1",
        "fix https:/github.com/o/r/issues/1", "fix https://github.com/o/r/issues/a",
        "fix https://github.com/o!/r/issues/1", "fix https://github.com/o/r!/issues/1",
        # one character of a keyword, separator or target missing, doubled or replaced
        "cclose #1", "cose #1", "cllose #1", "clse #1", "cloose #1", "cloe #1", "closse #1",
        "closee #1", "closex #1", "close0 #1", "close_ #1", "ffix #1", "fx #1", "fiix #1",
        "fi #1", "fixx #1", "fixees #1", "fixe #1", "fixex #1", "fixeses #1", "rresolve #1",
        "rsolve #1", "reesolve #1", "reolve #1", "ressolve #1", "reslve #1", "resoolve #1",
        "resove #1", "resollve #1", "resole #1", "resolvve #1", "resolvee #1", "resolvex #1",
        "resolvess #1", "fixfix #1", "fix 1", "fix ##1",
        "fix H-1", "fix GGH-1", "fix GHH-1", "fix GH12", "fix GH--1", "fix GH-H-1",
        *(f"{word}{c} #1" for word in ("close", "fixe", "resolve") for c in "Az0_\u0661"),
        "fix \n/r#1", "fix o/\tr#1", "fix o/\nr#1", "fix a/bc/d#1",
        "fix (o/r#1", "fix [o/r#1", "fix ~o/r#1", "fix >o/r#1", "fix *o/r#1", "fix `o/r#1",
        "fix o//r#1", "fix o/ r#1", "fix o/:r#1", "fix o/(r#1", "fix o/[r#1", "fix o/~r#1",
        "fix o/>r#1", "fix o/*r#1", "fix o/`r#1", "fix :/r#1", "fix \t/r#1",
        *(
            "fix " + url
            for url in (
                "ttps://github.com/o/r/issues/1", "hhttps://github.com/o/r/issues/1",
                "htps://github.com/o/r/issues/1", "htttps://github.com/o/r/issues/1",
                "htts://github.com/o/r/issues/1", "httpps://github.com/o/r/issues/1",
                "https//github.com/o/r/issues/1", "https:://github.com/o/r/issues/1",
                "https:///github.com/o/r/issues/1", "https://ithub.com/o/r/issues/1",
                "https://ggithub.com/o/r/issues/1", "https://gthub.com/o/r/issues/1",
                "https://giithub.com/o/r/issues/1", "https://gihub.com/o/r/issues/1",
                "https://gitthub.com/o/r/issues/1", "https://gitub.com/o/r/issues/1",
                "https://githhub.com/o/r/issues/1", "https://githb.com/o/r/issues/1",
                "https://githuub.com/o/r/issues/1", "https://githu.com/o/r/issues/1",
                "https://githubb.com/o/r/issues/1", "https://githubcom/o/r/issues/1",
                "https://github..com/o/r/issues/1", "https://github.om/o/r/issues/1",
                "https://github.ccom/o/r/issues/1", "https://github.cm/o/r/issues/1",
                "https://github.coom/o/r/issues/1", "https://github.co/o/r/issues/1",
                "https://github.comm/o/r/issues/1", "https://github.como/r/issues/1",
                "https://github.com//o/r/issues/1", "https://github.com/or/issues/1",
                "https://github.com/o//r/issues/1", "https://github.com/m/o/r/issues/1",
                "https://github.com/o/rissues/1", "https://github.com/o/r//issues/1",
                "https://github.com/o/r/ssues/1", "https://github.com/o/r/iissues/1",
                "https://github.com/o/r/isues/1", "https://github.com/o/r/isssues/1",
                "https://github.com/o/r/isses/1", "https://github.com/o/r/issuues/1",
                "https://github.com/o/r/issus/1", "https://github.com/o/r/issuees/1",
                "https://github.com/o/r/issue/1", "https://github.com/o/r/issuess/1",
                "https://github.com/o/r/issues1", "https://github.com/o/r/issues//1",
            )
        ),
        *(
            f"fix https://github.com/{c}o/r/issues/1" for c in " \t\n:([~>*`"
        ),
        *(
            f"fix https://github.com/o/{c}r/issues/1" for c in " \t\n:([~>*`"
        ),
    ],
)  # fmt: skip
def test_more_closing_negatives(text: str) -> None:
    assert closing_references(text) == ()


def test_closing_span_ends_at_the_issue_number() -> None:
    assert closing_references("fix #1#1") == ("fix #1",)
    assert closing_references("fix #12abc") == ("fix #12",)


def test_closing_keeps_duplicates_and_order() -> None:
    text = "fix #2\nfix #1, fix #2; closes GH-3 resolves https://github.com/o/r/issues/4."
    assert closing_references(text) == (
        "fix #2", "fix #1", "fix #2", "closes GH-3", "resolves https://github.com/o/r/issues/4",
    )  # fmt: skip
