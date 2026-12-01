"""T2: the pure scope-coverage verifier."""

from __future__ import annotations

import ast
import json
import sys
from pathlib import Path

import pytest

from orchestrator import scope_coverage as sc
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
