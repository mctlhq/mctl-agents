"""T1: the strict tasks.md parser."""

from __future__ import annotations

import ast
import dataclasses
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


# ---- exhaustive character sweeps -----------------------------------------
#
# Each sweep substitutes every character of ALPHABET into one position of a line
# and states by hand which characters give which outcome. A character class that
# is narrowed or widened by one member changes at least one expectation.

# no line-break characters: str.splitlines() would split on them
ALPHABET = [chr(n) for n in range(32, 127)] + ["\t", "\u00a0", "\u3000", "\u00e9", "\uff11", "\u0661"]
SPACES = {" ", "\t", "\u00a0", "\u3000"}
LETTERS = set("abcdefghijklmnopqrstuvwxyzABCDEFGHIJKLMNOPQRSTUVWXYZ")
LOWER = set("abcdefghijklmnopqrstuvwxyz")
ASCII_DIGITS = set("0123456789")
ANY_DIGITS = ASCII_DIGITS | {"\uff11", "\u0661"}
BULLETS = set("-*+")


def _outcome(line: str) -> str:
    """"item", "defect" (unparsed) or "ignored" for one line after a valid one."""
    t = parse_task_items("- [ ] 900. a\n" + line + "\n")
    extra = [i.id for i in t.items][1:]
    if t.defect is None:
        return "item" if extra else "ignored"
    assert t.defect == pt.TaskDefect("unparsed_task_line", (2,)), (line, t.defect)
    assert not extra, (line, extra)
    return "defect"


def _sweep(template: str, expect: dict[str, set[str]], default: str) -> None:
    wrong = []
    for c in ALPHABET:
        want = next((name for name, chars in expect.items() if c in chars), default)
        got = _outcome(template.replace("@", c))
        if got != want:
            wrong.append((c, got, want))
    assert not wrong, (template, wrong)


@pytest.mark.parametrize(
    ("template", "expect", "default"),
    [
        # the list marker of an item
        ("@ [ ] 2. x", {"item": BULLETS}, "ignored"),
        # between marker and box, and between box and id
        ("-@[ ] 2. x", {"item": {" "}, "defect": (SPACES - {" "}) | BULLETS | {"["}}, "ignored"),
        ("- [ ]@2. x", {"item": {" "}, "ignored": {"("}}, "defect"),
        # the box itself
        ("- [@] 2. x", {"item": set(" xX")}, "defect"),
        ("- [@] **2.** x", {"item": set(" xX")}, "defect"),
        # list markers of a bold item
        ("@ [ ] **2.** x", {"item": BULLETS}, "ignored"),
        ("-@[ ] **2.** x", {"item": {" "}, "defect": (SPACES - {" "}) | BULLETS | {"["}}, "ignored"),
        ("- [ ]@**2.** x", {"item": {" "}, "ignored": {"("}}, "defect"),
        # id prefix letters, dash and suffix
        ("- [ ] @2. x", {"item": LETTERS | ASCII_DIGITS | {"-"}}, "defect"),
        ("- [ ] AB@2. x", {"item": LETTERS | ASCII_DIGITS | {"-"}}, "defect"),
        ("- [ ] T-@. x", {"item": ASCII_DIGITS}, "defect"),
        ("- [ ] 1.@. x", {"item": ASCII_DIGITS | SPACES}, "defect"),
        ("- [ ] 2@. x", {"item": ASCII_DIGITS | LOWER}, "defect"),
        ("- [ ] 2@3. x", {"item": ASCII_DIGITS | {"."}}, "defect"),
        # punctuation after the id
        ("- [ ] 2@ x", {"item": set(".:")}, "defect"),
        ("- [ ] 2.@x", {"item": SPACES}, "defect"),
        ("- [ ] 2. @", {"item": set(ALPHABET)}, "defect"),
        ("- [ ] 2:@x", {"item": SPACES}, "defect"),
        ("- [ ] 2 @x)", {"item": {"("}}, "defect"),
        ("- [ ] 2@(x)", {"item": {" "}}, "defect"),
        # bold wrapper
        ("- [ ] @*2.** x", {"item": {"*"}}, "defect"),
        ("- [ ] **2@** x", {"item": set(".:")}, "defect"),
        ("- [ ] **2.@* x", {"item": {"*"}}, "defect"),
        ("- [ ] **2**@ x", {"item": set(".:")}, "defect"),
        ("- [ ] **2**.@x", {"item": SPACES}, "defect"),
        ("- [ ] **2**:@x", {"item": SPACES}, "defect"),
        ("- [ ] **2** @x)", {"item": {"("}}, "defect"),
        ("- [ ] **2**@(x)", {"item": {" "}}, "defect"),
        ("- [ ] **2.**@x", {"item": set(ALPHABET)}, "defect"),
        # checkbox-like detection: leading text, markers and numbered markers
        ("@- [ ] 2. x", {"defect": SPACES | BULLETS | {">"}}, "ignored"),
        ("  @ [ ] 2. x", {"defect": BULLETS}, "ignored"),
        ("@ - [ ] 2.", {"defect": BULLETS | {">"} | SPACES}, "ignored"),
        ("-@- [ ] 2.", {"defect": SPACES | BULLETS | {">"}}, "ignored"),
        ("1@ [ ] 2.", {"defect": set(".)")}, "ignored"),
        ("1@ - [ ] 2.", {"defect": set(".)")}, "ignored"),
        ("@. [ ] 2.", {"defect": ANY_DIGITS}, "ignored"),
        ("@) - [ ] 2.", {"defect": ANY_DIGITS}, "ignored"),
        ("1@1. [ ] 2.", {"defect": ANY_DIGITS | set(".)")}, "ignored"),
        ("  -@[ ] 2.", {"defect": SPACES | BULLETS | {"["}}, "ignored"),
        # checkbox-like detection: box content and what follows the box
        ("  - [@] 2.", {"defect": set(ALPHABET)}, "ignored"),
        ("  - [ab@] 2.", {"defect": set(ALPHABET)}, "ignored"),
        ("  - [ ]@2.", {"defect": set(ALPHABET) - {"("}}, "ignored"),
        ("  - [x]@2.", {"defect": set(ALPHABET) - {"("}}, "ignored"),
        ("  - [X]@2.", {"defect": set(ALPHABET) - {"("}}, "ignored"),
        ("  - []@2.", {"defect": set(ALPHABET) - {"("}}, "ignored"),
        ("  - [y]@2.", {"defect": set(ALPHABET) - set("([:")}, "ignored"),
        # before ":" only a blank box or x / X still counts ("]" closes an empty box)
        ("  - [@]: u", {"defect": SPACES | set("xX]")}, "ignored"),
        ("  - [   ]@2.", {"defect": set(ALPHABET) - {"("}}, "ignored"),
    ],
)
def test_character_sweep(template: str, expect: dict[str, set[str]], default: str) -> None:
    _sweep(template, expect, default)


@pytest.mark.parametrize(
    "line",
    [
        # nested and quoted shapes, with and without spaces between markers
        "* - [ ] 2.",
        "+ - [ ] 2.",
        "> - [ ] 2.",
        "- > - [ ] 2.",
        ">- [ ] 2.",
        ">  -  [ ] 2.",
        ">\t-\t[ ] 2.",
        "--[ ] 2.",
        "12. - [ ] 2.",
        "1) - [ ] 2.",
        "- 12. [ ] 2.",
        "- 1) [ ] 2.",
        "12.[ ] 2.",
        "12) [ ] 2.",
        "- - - [ ] 2.",
        "  + [ ] 2. x",
        "+ [ ] 2.x",
        "- [ ] 2",
        "- []",
        "- [      ] 2.",
        "- [ x ] 2.",
        "- [abc] 2.",
        "- [x]",
        "  - [ ] **2.** x",
        "> - [ ] **2.** x",
        "- - [ ] **2.** x",
        "x- [ ] 2.\r  - [ ] 3.",
        "- [ ] **2** x",
        "- [ ] **2**",
        "- [ ] **2",
        "- [ ] *2.* x",
        "- [ ] **2.* x",
        "- [ ] __2.__ x",
        "- [ ] ABCD2. x",
        "- [ ] A--2. x",
        "- [ ] 2..3. x",
        "- [ ] .2. x",
        "- [ ] 2ab. x",
        "- [ ] 2A. x",
        "- [ ] T. x",
        "- [ ]  2. x",
        "-  [ ] 2. x",
        "- [ ] 2(x)",
        "- [ ] 2  x",
        "- [ ] **2**(x)",
        "- [ ] more. x",
        "- [ ] scope-unobserved. x",
        "- [ ] " + "1" * 65 + ".",
        "- [ ] **" + "1" * 65 + ".**",
        "- [ ] " + "A-" + "1" * 63 + ".",
        # a valid item with one structural character missing or doubled
        "- [] 1. a",
        "- [ ]] 1. a",
        "- [[ ] 1. a",
        "- [xx] 1. a",
        "- [ ] . a",
        "- [] **1.** a",
        "- [x]] **1.** a",
        "- [[x] **1.** a",
        "- [xx] **1.** a",
        "- [x]**1.** a",
        "- [x]  **1.** a",
        "  - [\u00a0   ] 2.",
        "- [x] **\u017f1.** a",
        "*[x] **1.** a",
        "*  [x] **1.** a",
        "** [x] **1.** a",
        "- [x] *1.** a",
        "- [x] ***1.** a",
        "- [x] **1.* a",
        "- [x] **1* (a)",
        "- [x] **1*** (a)",
        "- [x] **.** a",
        "- [x] **1..** a",
        "- [x] **1**:: a",
        "- [x] **0AB-1.** a",
        "- [x] **AB-1-2.** a",
        "- [x] **1. 3.** a",
        "- [x] **1.\t3.** a",
        "- [ ] T1  (a)",
        "- [ ] **T1**  (a)",
    ],
)
def test_every_other_checkbox_shape_is_unparsed(line: str) -> None:
    t = parse_task_items("- [ ] 900. a\n" + line + "\n")
    assert [i.id for i in t.items] == ["900"] and not t.ok
    assert t.defect is not None and t.defect.code == "unparsed_task_line"
    assert t.defect.lines[-1] == len(("- [ ] 900. a\n" + line).splitlines())


@pytest.mark.parametrize(
    "line",
    [
        "- [  1. a",
        "-  ] 1. a",
        "- [x **1.** a",
        "* x] **1.** a",
        "[ ] 2. x",
        " [ ] 2. x",
        " [x] **2.** x",
        "text - [ ] 2.",
        "see [ ] here",
        "# - [ ] 2.",
        "| - [ ] 2. |",
        "- text [ ] 2.",
        "- [abcd] 2.",
        "- [     abcd] 2.",
        "- [x](http://u)",
        "- [X](http://u)",
        "- [ ](http://u)",
        "- [](http://u)",
        "- [ab](http://u)",
        "- [ab][ref]",
        "- [1]: http://u",
        "  - [x](u)",
        "- (x) 2.",
        "- x 2.",
        "- [ 2.",
        "- ] 2.",
        "1.. - [ ] 2.",
        "12)) [ab] 2.",
        "- 1) [[   ] 2.",
        "12) [[[ab] 2.",
        "  - [](]u)",
        "- [[x]: u",
        "- [xx]: u",
        "1 [ ] 2.",
        ". [ ] 2.",
        "- plain bullet",
        "1. plain number",
        "> quoted",
    ],
)
def test_other_lines_are_ignored(line: str) -> None:
    assert _outcome(line) == "ignored"


@pytest.mark.parametrize(
    ("line", "item_id", "summary"),
    [
        ("- [ ] 1. do it", "1", "1. do it"),
        ("* [x] 12: y  \t", "12", "12: y"),
        ("+ [X] 1.2.3a. z", "1.2.3a", "1.2.3a. z"),
        ("- [ ] 10.20: z", "10.20", "10.20: z"),
        ("- [ ] 12.", "12", "12."),
        ("- [ ] 12:", "12", "12:"),
        ("- [ ] 2.\tx", "2", "2.\tx"),
        # a space ends the id, so a later number is summary text
        ("- [ ] 1. 3. a", "1", "1. 3. a"),
        ("- [ ] 1.\t3: a", "1", "1.\t3: a"),
        ("- [x] **1.*** a", "1", "**1.*** a"),
        ("- [ ] T1 (existing).", "T1", "T1 (existing)."),
        ("- [ ] ABC123. x", "ABC123", "ABC123. x"),
        ("- [ ] ab-12b. x", "ab-12b", "ab-12b. x"),
        ("- [ ] -3. x", "-3", "-3. x"),
        ("- [X] **R7d.** y", "R7d", "**R7d.** y"),
        ("* [x] **12**: y", "12", "**12**: y"),
        ("+ [ ] **1.2:** y", "1.2", "**1.2:** y"),
        ("- [ ] **T12** (x)", "T12", "**T12** (x)"),
        ("- [ ] **T12**.", "T12", "**T12**."),
        ("- [ ] **T12.**", "T12", "**T12.**"),
        ("- [ ]  \t1.", "", ""),
        ("- [ ] " + "1" * 64 + ".", "1" * 64, "1" * 64 + "."),
        ("- [ ] **" + "1" * 64 + ".** x", "1" * 64, "**" + "1" * 64 + ".** x"),
    ],
)
def test_item_fields(line: str, item_id: str, summary: str) -> None:
    t = parse_task_items("intro\n\n" + line + "\n")
    if not item_id:
        assert t == pt.TaskList((), pt.TaskDefect("unparsed_task_line", (3,)))
        return
    expected = pt.TaskItem(item_id, summary, 3, False, item_id.startswith("T"))
    assert t == pt.TaskList((expected,), None) and t.ok


@pytest.mark.parametrize("marker", ["- ", "* ", "+ "])
@pytest.mark.parametrize("box", ["[ ]", "[x]", "[X]"])
@pytest.mark.parametrize("ident", ["1.", "1:", "1 (a)", "**1.**", "**1:**", "**1**.", "**1**:", "**1** (a)"])
def test_every_marker_box_and_id_form_is_accepted(marker: str, box: str, ident: str) -> None:
    line = f"{marker}{box} {ident} text"
    t = parse_task_items(line)
    assert t.items == (pt.TaskItem("1", f"{ident} text", 1, False, False),) and t.ok


@pytest.mark.parametrize("fence", ["```", "~~~", "````", "~~~~~"])
@pytest.mark.parametrize("indent", [0, 1, 2, 3])
def test_fence_opens_and_closes_at_any_indent_up_to_three(fence: str, indent: int) -> None:
    pad = " " * indent
    for closer_pad, closer in ((pad, fence), ("   ", fence), (pad, fence + fence[0] * 2)):
        text = f"- [ ] 1. a\n{pad}{fence} sh\n{pad}- [ ] 2. b\n{closer_pad}{closer}  \n- [ ] 3. c\n"
        t = parse_task_items(text)
        assert [(i.id, i.line) for i in t.items] == [("1", 1), ("3", 5)] and t.ok, text


@pytest.mark.parametrize("char", ["`", "~"])
@pytest.mark.parametrize("count", [3, 4, 5])
def test_closer_needs_at_least_the_opener_length(char: str, count: int) -> None:
    opener = char * count
    short = char * (count - 1)
    t = parse_task_items(f"- [ ] 1. a\n{opener}\n{short}\n- [ ] 2. b\n{opener}\n- [ ] 3. c\n")
    assert [i.id for i in t.items] == ["1", "3"] and t.ok


@pytest.mark.parametrize("fence", ["```", "~~~"])
@pytest.mark.parametrize("pad", ["", " ", "   "])
@pytest.mark.parametrize("closer_pad", ["", "  ", "   "])
def test_indent_or_trailing_blanks_do_not_lengthen_a_closer(
    fence: str, pad: str, closer_pad: str
) -> None:
    long = fence + fence[0] * 3
    if len(closer_pad) < len(pad):
        return
    short = f"{closer_pad}{long[:-1]}     \t"
    t = parse_task_items(f"- [ ] 1. a\n{pad}{long}\n{short}\n{pad}- [ ] 2. b\n{pad}{long}\n- [ ] 3. c\n")
    assert [i.id for i in t.items] == ["1", "3"] and t.ok


@pytest.mark.parametrize("fence", ["```", "~~~"])
def test_every_info_string_character_still_opens_a_fence(fence: str) -> None:
    for c in ALPHABET:
        # a backtick opener cannot carry another backtick in its info string
        opens = not (fence == "```" and c == "`")
        text = f"- [ ] 1. a\n{fence} {c}\n- [ ] 2. b\n{fence}\n- [ ] 3. c\n"
        assert (_ids(text) == ["1", "3"]) == opens, repr(c)
        # directly after the fence characters, with nothing in between
        text = f"- [ ] 1. a\n{fence}{c}y\n- [ ] 2. b\n{fence}~\n"
        if fence == "```" and c != "`":
            assert (_ids(text) == ["1"]) == opens, repr(c)


@pytest.mark.parametrize("fence", ["```", "~~~"])
@pytest.mark.parametrize("indent", [1, 2, 3])
def test_any_shallower_non_blank_line_ends_an_indented_fence(fence: str, indent: int) -> None:
    pad = " " * indent
    less = " " * (indent - 1)
    for shallow in (less + "x", "\tx", "\t\t\tx", less + "\t- y", less + "x" + " " * 8):
        # the closer is well formed, so only the shallow line can be the defect
        text = f"- [ ] 1. a\n{pad}{fence}\n{shallow}\n{pad}{fence}\n"
        assert _code(text) == "unterminated_fence", repr(text)
    for deep in (pad + "x", pad + "  x", pad + "\tx", "\t", ""):
        text = f"- [ ] 1. a\n{pad}{fence}\n{deep}\n{pad}{fence}\n- [ ] 2. b\n"
        assert _ids(text) == ["1", "2"] and _code(text) is None, repr(text)


@pytest.mark.parametrize("fence", ["```", "~~~"])
def test_only_spaces_count_as_fence_indent(fence: str) -> None:
    for c in ALPHABET:
        if c == " ":
            continue
        # a line starting with anything but a space is at column 0
        text = f"- [ ] 1. a\n  {fence}\n{c * 3}x\n  {fence}\n"
        assert (_code(text) == "unterminated_fence") == bool((c * 3 + "x").strip()), repr(c)


@pytest.mark.parametrize("fence", ["```", "~~~"])
def test_closer_trailing_characters(fence: str) -> None:
    for c in ALPHABET:
        text = f"- [ ] 1. a\n{fence}\n{fence}{c}\n- [ ] 2. b\n"
        # a fence character lengthens the closer; blanks are allowed after it
        closes = c in (" ", "\t", fence[0])
        assert _ids(text) == (["1", "2"] if closes else ["1"]), repr(c)


@pytest.mark.parametrize(
    ("line", "out"),
    [
        ("", ""),
        ("plain", "plain"),
        ("`x`", " "),
        ("a`x`b", "a b"),
        ("a``x ` y``b", "a b"),
        ("a`x`b`y`c", "a b c"),
        ("a`x``b", "a`x``b"),
        ("a``x`b", "a``x`b"),
        ("a`x``y`b", "a b"),
        ("a ` b", "a ` b"),
        ("a\\`x`b", "a\\`x`b"),
        ("a\\``x`b", "a\\` b"),
        ("a\\\\`x`b", "a\\\\ b"),
        ("a\\\\\\`x`b", "a\\\\\\`x`b"),
        # the backslash count stops at the start of the line and never wraps round
        ("\\`a`\\", "\\`a`\\"),
        ("\\`x` `y`", "\\`x y`"),
        ("`a\\`b", " b"),
        ("`a`\\", " \\"),
        ("`` a ` b `` c `", "  c `"),
        ("` a `` b ` c ``", "  c ``"),
        # runs inside a closed span never open or close anything afterwards
        ("``a`b`c``d`e", " d`e"),
        ("``a`b``c`d", " c`d"),
    ],
)
def test_code_spans_are_replaced_by_one_space(line: str, out: str) -> None:
    assert pt._outside_code_spans(line) == out


def test_conditional_marker_next_to_spans_and_lines() -> None:
    text = (
        "- [ ] 1. `a`[conditional]\n- [ ] 2. [conditional]`a`\n- [ ] 3. [`conditional`]\n"
        "- [ ] 4. x\n[conditional]\n- [ ] **5.** [conditional]\n"
    )
    t = parse_task_items(text)
    assert [(i.id, i.conditional) for i in t.items] == [
        ("1", True), ("2", True), ("3", False), ("4", False), ("5", True),
    ]  # fmt: skip


def test_every_unparsed_line_number_is_reported() -> None:
    text = "  - [ ] 1.\n- [ ] 2. a\n\n- [~] 3.\n```\n- [~] 4.\n```\n> - [ ] 5.\n"
    t = parse_task_items(text)
    assert t.defect == pt.TaskDefect("unparsed_task_line", (1, 4, 8))
    assert [(i.id, i.line) for i in t.items] == [("2", 2)]


@pytest.mark.parametrize(
    "sep", ["\n", "\r\n", "\r", "\x0b", "\x0c", "\x1c", "\x85", "\u2028", "\u2029"]
)
def test_lines_split_like_splitlines(sep: str) -> None:
    t = parse_task_items(f"- [ ] 1. a{sep}  - [ ] 2. b{sep}- [ ] 3. c")
    assert [(i.id, i.line, i.summary) for i in t.items] == [("1", 1, "1. a"), ("3", 3, "3. c")]
    assert t.defect == pt.TaskDefect("unparsed_task_line", (2,))


def test_only_a_leading_bom_is_stripped() -> None:
    assert _ids("\ufeff- [ ] 1. a\n") == ["1"]
    assert _ids("\ufeff\ufeff- [ ] 1. a\n- [ ] 2. b\n") == ["2"]
    assert _ids("x\ufeff- [ ] 1. a\n- [ ] 2. b\n") == ["2"]
    # a later BOM must not cost the file its first character
    assert _ids("- [ ] 2. b\n\ufeff- [ ] 1. a\n") == ["2"]
    assert _ids("- [ ] 2. b\n- [ ] 3. \ufeff\n") == ["2", "3"]


def test_duplicate_keeps_the_first_occurrence_and_later_items() -> None:
    t = parse_task_items("- [ ] 1. a\n- [ ] 1. b\n- [ ] 2. c\n")
    assert [(i.id, i.summary) for i in t.items] == [("1", "1. a"), ("2", "2. c")]
    assert t.defect == pt.TaskDefect("duplicate_task_id") and not t.ok


@pytest.mark.parametrize(
    ("text", "code", "ids"),
    [
        ("```\n", "unterminated_fence", []),
        ("- [ ] 1. a\n```\n", "unterminated_fence", ["1"]),
        ("nothing\n", "no_items", []),
        ("", "no_items", []),
        ("- [ ] 1. a\n- [ ] 1. a\n", "duplicate_task_id", ["1"]),
    ],
)
def test_defect_value(text: str, code: str, ids: list[str]) -> None:
    t = parse_task_items(text)
    assert t.defect == pt.TaskDefect(code, ()) and not t.ok and _ids(text) == ids


def test_too_many_keeps_the_first_256() -> None:
    t = parse_task_items("".join(f"- [ ] {n}. x\n" for n in range(300)))
    assert [i.id for i in t.items] == [str(n) for n in range(256)]
    assert t.defect == pt.TaskDefect("too_many_items", ()) and not t.ok


def test_results_are_immutable() -> None:
    t = parse_task_items("- [ ] 1. a\n")
    for obj, name in ((t, "defect"), (t.items[0], "id"), (pt.TaskDefect("no_items"), "code")):
        with pytest.raises(dataclasses.FrozenInstanceError):
            setattr(obj, name, "x")
