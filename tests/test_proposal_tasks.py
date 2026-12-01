"""T1: the strict tasks.md parser."""

from __future__ import annotations

import ast
import sys
from pathlib import Path

import pytest

from orchestrator import proposal_tasks as pt
from orchestrator.proposal_tasks import DEFECT_CODES, parse_task_items

FIX = Path(__file__).parent / "fixtures" / "proposal_tasks"


def _ids(text: str) -> list[str]:
    return [i.id for i in parse_task_items(text).items]


def _code(text: str) -> str | None:
    d = parse_task_items(text).defect
    return d.code if d else None


def test_telegram_fixture() -> None:
    t = parse_task_items((FIX / "telegram-1572-tasks.md").read_text())
    assert t.ok and t.defect is None
    assert [i.id for i in t.items] == [
        "1", "2", "3", "4", "5", "6", "T1", "T2", "T3", "T4", "T5", "T6",
    ]  # fmt: skip


def test_academy_fixture() -> None:
    t = parse_task_items((FIX / "academy-656-tasks.md").read_text())
    assert t.defect is None
    ids = [i.id for i in t.items]
    assert len(ids) == 30
    assert "T6" in ids and "R7d" in ids and "R22" in ids


def test_fences_ignored() -> None:
    text = "- [ ] 1. a\n```\n- [ ] 2. b\n```\n~~~\n- [ ] 3. c\n~~~\n"
    assert _ids(text) == ["1"] and _code(text) is None


def test_shorter_closing_fence_does_not_close() -> None:
    assert _code("- [ ] 1. a\n````\n- [ ] 2. b\n```\n") == "unterminated_fence"


def test_unterminated_fence() -> None:
    assert _code("- [ ] 1. a\n```\nx\n") == "unterminated_fence"


def test_indented_fence_dedent_and_late_closer() -> None:
    assert _code("- [ ] 1. a\n  ```\nx\n```\n") == "unterminated_fence"
    assert _code("- [ ] 1. a\n  ```\n  x\n  ```\n") is None
    assert _code("- [ ] 1. a\n```\nx\n    ```\n") == "unterminated_fence"


@pytest.mark.parametrize("fence", ["```", "~~~"])
def test_dedent_is_a_defect_even_when_later_fences_balance(fence: str) -> None:
    # the two later column-0 fences open and close, so only the dedent is wrong
    text = f"- [ ] 1. a\n  {fence}\n- [ ] 2. b\n{fence}\n- [ ] 3. c\n{fence}\n"
    assert _ids(text) == ["1", "2"] and _code(text) == "unterminated_fence"


@pytest.mark.parametrize("tail", ["code\n", "- [ ] 2. b\n"])
def test_dedented_line_ends_the_fence_and_is_still_parsed(tail: str) -> None:
    text = "- [ ] 1. a\n  ```\n" + tail
    assert _ids(text) == (["1", "2"] if "2." in tail else ["1"])
    assert _code(text) == "unterminated_fence"


def test_dedented_closer_alone_is_a_defect() -> None:
    # the closer is the only dedented line: the dedent check must run first
    text = "- [ ] 1. a\n  ```\n  x\n```\n- [ ] 2. b\n"
    assert _ids(text) == ["1", "2"] and _code(text) == "unterminated_fence"


def test_blank_line_does_not_end_an_indented_fence() -> None:
    text = "- [ ] 1. a\n  ```\n\n   \n \n- x\n  ```\n"
    assert _code(text) == "unterminated_fence"
    text = "- [ ] 1. a\n  ```\n\n \n  - [ ] 2. b\n  ```\n"
    assert _ids(text) == ["1"] and _code(text) is None


@pytest.mark.parametrize("info", ["`x`", "```", "a ~ b", "~x"])
def test_tilde_fence_info_string_may_hold_backticks_and_tildes(info: str) -> None:
    text = f"- [ ] 1. a\n~~~ {info}\n- [ ] 2. b\n~~~\n"
    assert _ids(text) == ["1"] and _code(text) is None


@pytest.mark.parametrize(
    "body",
    [
        "conditional rollout",
        "the unconditional path",
        "(conditional)",
        "{conditional}",
        "[conditional rollout]",
        "[ conditional ]",
        "[conditional",
        "conditional]",
        "[Conditional]",
        "[CONDITIONAL]",
    ],
)
def test_only_the_bracketed_marker_makes_an_item_conditional(body: str) -> None:
    t = parse_task_items(f"- [ ] 1. handle {body} here\n")
    assert t.ok and not t.items[0].conditional


@pytest.mark.parametrize(("opener", "other"), [("```", "~~~"), ("~~~", "```")])
def test_closer_must_use_the_opener_character(opener: str, other: str) -> None:
    text = f"- [ ] 1. a\n{opener}\n{other}\n- [ ] 2. b\n{opener}\n- [ ] 3. c\n"
    assert _ids(text) == ["1", "3"] and _code(text) is None


@pytest.mark.parametrize("fence", ["```", "~~~"])
def test_closer_allows_only_trailing_whitespace(fence: str) -> None:
    text = f"- [ ] 1. a\n{fence}\n{fence} x\n- [ ] 2. b\n{fence} \t\n- [ ] 3. c\n"
    assert _ids(text) == ["1", "3"] and _code(text) is None


@pytest.mark.parametrize("opener", ["``", "~~", "    ```", "    ~~~"])
def test_two_characters_or_deep_indent_do_not_open_a_fence(opener: str) -> None:
    text = f"- [ ] 1. a\n{opener}\n- [ ] 2. b\n{opener}\n"
    assert _ids(text) == ["1", "2"] and _code(text) is None


@pytest.mark.parametrize("fence", ["```", "~~~"])
def test_two_characters_do_not_close_a_fence(fence: str) -> None:
    text = f"- [ ] 1. a\n{fence}\n{fence[:2]}\n- [ ] 2. b\n{fence}\n"
    assert _ids(text) == ["1"] and _code(text) is None


def test_inline_triple_backticks_do_not_open_fence() -> None:
    text = "- [ ] 1. a\n  ```go test``` here\n  ```go test``` there\n- [ ] 2. b\n"
    assert _ids(text) == ["1", "2"] and _code(text) is None


@pytest.mark.parametrize(
    "line",
    [
        "  - [ ] 2. x",
        "  * [ ] 2. x",
        "1) [ ] 2. x",
        "1. [ ] 2. x",
        "- [~] 2. x",
        "- [ ] 2.1 text",
        "- [ ] 1.5x",
        "- - [ ] 2.",
        "1. - [ ] 2.",
        "- [    ] 2.",
        "- [ ][conditional] 2.",
        "- [x][T2] 2.",
        "- [ ]: 2.",
        "- [  ] 2.",
        "- [>] 2.",
        "- [!] 2.",
        "- [x ] 2.",
        "-[ ] 2.",
        "> - [ ] 2.",
        "- [ ] " + "1" * 70 + ".",
    ],
)
def test_unparsed_lines(line: str) -> None:
    t = parse_task_items("- [ ] 1. a\n" + line + "\n")
    assert t.defect is not None and t.defect.code == "unparsed_task_line"
    assert t.defect.lines == (2,)


def test_links_ignored_and_bom() -> None:
    text = "\ufeff- [ ] 1. a\n- [x](http://u)\n- [1]: http://u\n"
    assert _ids(text) == ["1"] and _code(text) is None


def test_duplicate_none_and_many() -> None:
    assert _code("- [ ] 1. a\n- [ ] 1. b\n") == "duplicate_task_id"
    assert _code("nothing\n") == "no_items"
    many = "".join(f"- [ ] {n}. x\n" for n in range(257))
    assert _code(many) == "too_many_items"
    assert len(parse_task_items(many).items) == 256
    assert _code("".join(f"- [ ] {n}. x\n" for n in range(256))) is None


def test_defect_priority() -> None:
    both = "- [ ] 1. a\n- [ ] 1. b\n  - [ ] 2. c\n"
    assert _code(both) == "unparsed_task_line"
    assert _code(both + "```\n") == "unterminated_fence"
    assert _code("- [ ] 1. a\n- [ ] 1. b\n") == "duplicate_task_id"
    many = "".join(f"- [ ] {n}. x\n" for n in range(257))
    assert _code(many + "- [ ] 0. again\n") == "duplicate_task_id"
    assert _code("  - [ ] 2. c\n") == "unparsed_task_line"
    assert _code("```\n") == "unterminated_fence"


@pytest.mark.parametrize(
    "body",
    [
        "`[conditional]`",
        "``[conditional]``",
        "```[conditional]```",
        "````[conditional]````",
        "`` [conditional] ``",
        "``a ` [conditional]``",
        "`a `` [conditional]`",
        "``x`` and ``[conditional]``",
        "`[conditional]` in `parser`",
        "` `` ` then ``[conditional]``",
        r"\` `[conditional]`",
        r"`a\` then `[conditional]`",
        r"\\``[conditional]``",
        "[cond`x`itional]",
        "[cond``x``itional]",
    ],
)
def test_conditional_inside_code_span_does_not_count(body: str) -> None:
    t = parse_task_items(f"- [ ] 1. handle {body} marker\n")
    assert t.ok and not t.items[0].conditional


@pytest.mark.parametrize(
    "body",
    [
        "[conditional]",
        "`a` [conditional] `b`",
        "``a`` [conditional] ``b``",
        "``[conditional]`` really [conditional]",
        "a ` stray [conditional]",
        "`` unmatched [conditional] `",
        r"\`[conditional]\`",
        r"\``a` [conditional]",
        r"\`` `[conditional]`",
        r"`a\` [conditional] `b`",
    ],
)
def test_conditional_outside_code_span_counts(body: str) -> None:
    t = parse_task_items(f"- [ ] 1. handle {body} marker\n")
    assert t.ok and t.items[0].conditional


def test_conditional_scan_handles_a_very_long_line() -> None:
    # escaped openers with no closer: the worst case for a closer search
    body = "\\`` " * 50_000 + "[conditional]"
    t = parse_task_items(f"- [ ] 1. {body}\n")
    assert t.ok and t.items[0].conditional


@pytest.mark.parametrize("item_id", ["RT1", "AT-2", "t1"])
def test_is_test_needs_a_leading_capital_t(item_id: str) -> None:
    t = parse_task_items(f"- [ ] {item_id}. x\n")
    assert t.ok and not t.items[0].is_test


@pytest.mark.parametrize("item_id", ["\uff11", "T\u0661", "1.\u0662"])
def test_non_ascii_digits_are_not_an_id(item_id: str) -> None:
    assert _code(f"- [ ] 1. a\n- [ ] {item_id}. x\n") == "unparsed_task_line"


def test_conditional_and_is_test() -> None:
    text = "- [ ] 1. a [conditional]\n  more [conditional]\n- [ ] T2. `[conditional]` x\n- [x] 3. y\n"
    items = {i.id: i for i in parse_task_items(text).items}
    assert items["1"].conditional and not items["1"].is_test
    assert not items["T2"].conditional and items["T2"].is_test
    assert not items["3"].conditional


@pytest.mark.parametrize(
    ("line", "expected"),
    [
        ("- [ ] **T1.** x", "T1"),
        ("- [ ] **T1**. x", "T1"),
        ("- [ ] T-1. x", "T-1"),
        ("- [x] 1.2a: x", "1.2a"),
        ("- [ ] T6 (#637, existing).", "T6"),
        ("- [ ] R7d. x", "R7d"),
    ],
)
def test_accepted_forms(line: str, expected: str) -> None:
    assert _ids(line + "\n") == [expected]


def test_defect_codes_closed() -> None:
    assert {"unterminated_fence", "unparsed_task_line", "duplicate_task_id",
            "no_items", "too_many_items"} == DEFECT_CODES  # fmt: skip


def test_stdlib_only_imports() -> None:
    tree = ast.parse(Path(pt.__file__).read_text())
    mods: set[str] = set()
    for n in ast.walk(tree):
        if isinstance(n, ast.Import):
            mods |= {a.name.split(".")[0] for a in n.names}
        elif isinstance(n, ast.ImportFrom):
            assert n.level == 0 and n.module, "relative import"
            mods.add(n.module.split(".")[0])
    assert mods <= set(sys.stdlib_module_names)
