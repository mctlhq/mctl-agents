"""Spike-issue classification (mctl-agents#763).

Manifest fixtures in tests/fixtures/spike_manifests/ are verbatim copies of
mctlhq/.github roadmap/spikes/*.yaml at commit
51694fdac70615ecccecd7f51ef46fe95d179759.
"""
from __future__ import annotations

import base64
import re
from pathlib import Path

import pytest
import yaml

from orchestrator import run_implementer, spike_issue
from orchestrator.run_implementer import ProposalRef, _issue_reference_line

FIX = Path(__file__).parent / "fixtures" / "spike_manifests"
NAMES = ["security-finding-lifecycle.yaml", "duet-sessions.yaml"]
CLOSING = re.compile(r"(?i)\b(close[sd]?|fix(e[sd])?|resolve[sd]?)\s+\S*#\d+")


def _file_payload(text: str) -> dict:
    return {"content": base64.b64encode(text.encode()).decode(), "encoding": "base64"}


def _gh(title="plain work", manifests=None, *, issue_exc=None, list_result=None, calls=None):
    files = {n: (FIX / n).read_text() for n in NAMES} if manifests is None else manifests

    def gh(args):
        path = args[0]
        if calls is not None:
            calls.append(path)
        if "/issues/" in path:
            if issue_exc:
                raise issue_exc
            return {"title": title}
        if path.endswith("roadmap/spikes"):
            if list_result is not None:
                if isinstance(list_result, Exception):
                    raise list_result
                return list_result
            return [{"name": n, "type": "file"} for n in files]
        name = path.rsplit("/", 1)[1]
        v = files[name]
        if isinstance(v, Exception):
            raise v
        return _file_payload(v)

    return gh


def test_fixtures_are_real_and_unmodified():
    doc = yaml.safe_load((FIX / NAMES[0]).read_text())
    assert doc["spec"]["github"]["issue"] == {"repository": "mctlhq/.github", "number": 209}


@pytest.mark.parametrize("title", ["spike(security): x", "spike: y", "  SPIKE(x): z"])
def test_spike_title_skips_manifest_lookup(title):
    calls: list[str] = []
    r = spike_issue.classify_issue("mctlhq/.github", 209, gh_api_json=_gh(title, calls=calls))
    assert r.outcome == "spike-title"
    assert not any("roadmap" in c for c in calls)


@pytest.mark.parametrize("title", ["spikes in latency", "fix: spike handling"])
def test_non_spike_titles_not_title_matched(title):
    r = spike_issue.classify_issue("mctlhq/mctl-agents", 763, gh_api_json=_gh(title))
    assert r.outcome == "not-spike"


@pytest.mark.parametrize("repo", ["mctlhq/.github", "MCTLHQ/.GITHUB"])
def test_manifest_binding_matches_case_insensitively(repo):
    r = spike_issue.classify_issue(repo, 209, gh_api_json=_gh())
    assert r.outcome == "spike-manifest"


def test_t11_real_manifests_do_not_bind_other_issue():
    r = spike_issue.classify_issue("mctlhq/mctl-agents", 763, gh_api_json=_gh())
    assert r.outcome == "not-spike"
    assert not r.is_spike_or_unknown


def test_issue_read_failure():
    r = spike_issue.classify_issue("a/b", 1, gh_api_json=_gh(issue_exc=RuntimeError("boom")))
    assert r.outcome == "observation-error" and "step=issue-read" in (r.detail or "")


@pytest.mark.parametrize("lst", [RuntimeError("404"), {"message": "Not Found"}])
def test_listing_failure(lst):
    r = spike_issue.classify_issue("a/b", 1, gh_api_json=_gh(list_result=lst))
    assert r.outcome == "observation-error" and "step=spike-list" in (r.detail or "")


@pytest.mark.parametrize(
    "bad",
    [
        "mctlhq/.github#209",
        209,
        {"repo": "mctlhq/.github", "number": 209},
        {"repository": "mctlhq/.github", "number": True},
        {"repository": "mctlhq/.github", "number": 0},
        None,
    ],
)
def test_non_canonical_binding_is_observation_error(bad):
    spec = {"github": {}} if bad is None else {"github": {"issue": bad}}
    text = yaml.safe_dump({"spec": spec})
    r = spike_issue.classify_issue("mctlhq/.github", 209, gh_api_json=_gh(manifests={"x.yaml": text}))
    assert r.outcome == "observation-error"
    assert "step=spike-manifest:x.yaml" in (r.detail or "")


def test_match_returns_before_a_later_unreadable_manifest():
    calls: list[str] = []
    manifests = {"duet-sessions.yaml": (FIX / "duet-sessions.yaml").read_text(),
                 "z.yaml": RuntimeError("500")}
    r = spike_issue.classify_issue(
        "mctlhq/mctl-agents", 757, gh_api_json=_gh(manifests=manifests, calls=calls))
    assert r.outcome == "spike-manifest"
    assert not any(c.endswith("/z.yaml") for c in calls)


def test_manifest_fetch_or_yaml_failure():
    for m in ({"x.yaml": RuntimeError("500")}, {"x.yaml": "a: [unterminated"}):
        r = spike_issue.classify_issue("a/b", 1, gh_api_json=_gh(manifests=m))
        assert r.outcome == "observation-error"


# --- run_implementer wiring -------------------------------------------------
_UNSET = object()


def _ref(tmp_path, source, policy=_UNSET):
    d = tmp_path / "p"
    d.mkdir()
    payload = {"status": "accepted"}
    if source is not None:
        payload["source"] = source
    if policy is not _UNSET:
        payload["pr_policy"] = policy
    (d / ".status.yaml").write_text(yaml.safe_dump(payload))
    return ProposalRef(service="mctl-agents", slug="p", proposal_dir=d, status="accepted")


SRC = {"type": "github_issue", "repo": "mctlhq/.github", "issue": 209}


def test_spike_title_gives_refs_and_no_closing_keyword(tmp_path, monkeypatch, capsys):
    monkeypatch.setattr(run_implementer, "_gh_api_json", _gh("spike(security): x"))
    _, body = run_implementer._pr_title_and_body(_ref(tmp_path, SRC))
    assert body.endswith("Refs mctlhq/.github#209")
    assert not CLOSING.search(body)
    assert "spike-classification: issue=mctlhq/.github#209 outcome=spike-title keyword=Refs" in capsys.readouterr().out


def test_not_spike_gives_closes(tmp_path, monkeypatch):
    monkeypatch.setattr(run_implementer, "_gh_api_json", _gh())
    src = {"type": "github_issue", "repo": "mctlhq/mctl-agents", "issue": 763}
    assert _issue_reference_line(_ref(tmp_path, src)) == "\n\nCloses mctlhq/mctl-agents#763"


def test_spike_manifest_gives_refs_and_no_closing_keyword(tmp_path, monkeypatch, capsys):
    monkeypatch.setattr(run_implementer, "_gh_api_json", _gh())
    src = {"type": "github_issue", "repo": "mctlhq/mctl-agents", "issue": 757}
    line = _issue_reference_line(_ref(tmp_path, src))
    assert line == "\n\nRefs mctlhq/mctl-agents#757"
    assert not CLOSING.search(line)
    assert "outcome=spike-manifest keyword=Refs" in capsys.readouterr().out


def test_observation_error_gives_refs_and_logs(tmp_path, monkeypatch, capsys):
    monkeypatch.setattr(run_implementer, "_gh_api_json", _gh(issue_exc=RuntimeError("x")))
    assert _issue_reference_line(_ref(tmp_path, SRC)) == "\n\nRefs mctlhq/.github#209"
    out = capsys.readouterr().out
    assert "outcome=observation-error" in out and "step=issue-read" in out


def test_no_source_emits_nothing(tmp_path):
    assert _issue_reference_line(_ref(tmp_path, None)) == ""


# --- pr_policy.issue_reference structured override (mctl-agents#1141) -------------
def test_pr_policy_issue_reference_refs_overrides_a_non_spike_issue(tmp_path, monkeypatch):
    """A tracking issue that is positively not a spike would normally get
    `Closes` (see test_not_spike_gives_closes) -- which auto-closes it on
    merge. `pr_policy.issue_reference: refs` must force `Refs` instead, and must
    not even consult spike classification to decide (a regression that
    still called classify_issue and happened to have its result come back
    as Refs would otherwise pass this test for the wrong reason)."""
    calls = []
    monkeypatch.setattr(run_implementer, "_gh_api_json", lambda args: calls.append(args) or {"title": "x"})
    src = {"type": "github_issue", "repo": "mctlhq/mctl-agents", "issue": 763}
    line = _issue_reference_line(_ref(tmp_path, src, policy={"issue_reference": "refs"}))
    assert line == "\n\nRefs mctlhq/mctl-agents#763"
    assert not CLOSING.search(line)
    assert calls == []


def test_pr_policy_additional_refs_are_each_emitted_as_refs(tmp_path, monkeypatch):
    monkeypatch.setattr(run_implementer, "_gh_api_json", _gh())
    src = {"type": "github_issue", "repo": "mctlhq/mctl-academy", "issue": 639}
    policy = {"issue_reference": "refs", "additional_refs": ["mctlhq/mctl-academy#637", "mctlhq/mctl-academy#634"]}
    line = _issue_reference_line(_ref(tmp_path, src, policy=policy))
    assert line == "\n\nRefs mctlhq/mctl-academy#639\nRefs mctlhq/mctl-academy#637\nRefs mctlhq/mctl-academy#634"
    assert not CLOSING.search(line)


def test_pr_policy_issue_reference_refs_matches_case_insensitively(tmp_path, monkeypatch):
    calls = []
    monkeypatch.setattr(run_implementer, "_gh_api_json", lambda args: calls.append(args) or {"title": "x"})
    src = {"type": "github_issue", "repo": "mctlhq/mctl-agents", "issue": 763}
    line = _issue_reference_line(_ref(tmp_path, src, policy={"issue_reference": "Refs"}))
    assert line == "\n\nRefs mctlhq/mctl-agents#763"
    assert calls == []


def test_pr_policy_issue_reference_unrecognized_value_warns_and_defaults_to_refs(tmp_path, monkeypatch, capsys):
    """An unrecognised `issue_reference` (e.g. the typo "ref") must not
    silently fall through to spike classification, which could still
    decide `Closes` on exactly the issue this field exists to protect --
    the whole point of writing the field at all. It must warn and default
    to `Refs`, and must not consult spike classification either (same
    call-tracking guard as the "refs" override test)."""
    calls = []
    monkeypatch.setattr(run_implementer, "_gh_api_json", lambda args: calls.append(args) or {"title": "x"})
    src = {"type": "github_issue", "repo": "mctlhq/mctl-agents", "issue": 763}
    line = _issue_reference_line(_ref(tmp_path, src, policy={"issue_reference": "ref"}))
    assert line == "\n\nRefs mctlhq/mctl-agents#763"
    assert not CLOSING.search(line)
    assert calls == []
    assert "warn:" in capsys.readouterr().out


def test_pr_policy_additional_refs_rejects_an_entry_that_is_not_owner_repo_hash_number(tmp_path, monkeypatch, capsys):
    """Each `additional_refs` entry lands verbatim after "Refs " in the PR
    body. An entry carrying a closing keyword or an embedded newline must
    never reach the body -- it would either auto-close an unrelated issue
    or forge an extra body line. Only the strict owner/repo#N shape is
    accepted; anything else is dropped (and logged), not merely one of the
    good entries skipped alongside it."""
    monkeypatch.setattr(run_implementer, "_gh_api_json", _gh())
    src = {"type": "github_issue", "repo": "mctlhq/mctl-academy", "issue": 639}
    policy = {
        "issue_reference": "refs",
        "additional_refs": [
            "mctlhq/mctl-academy#637",
            "mctlhq/mctl-academy#634\n\nCloses mctlhq/mctl-academy#1",
            "Closes mctlhq/mctl-academy#999",
        ],
    }
    line = _issue_reference_line(_ref(tmp_path, src, policy=policy))
    assert line == "\n\nRefs mctlhq/mctl-academy#639\nRefs mctlhq/mctl-academy#637"
    assert not CLOSING.search(line)
    assert "warn: dropping invalid pr_policy.additional_refs entry" in capsys.readouterr().out


def test_pr_policy_without_issue_reference_falls_back_to_spike_classification(tmp_path, monkeypatch):
    """An empty or unrelated `pr_policy` block (e.g. only carrying other PR
    metadata in the future) must not change today's behaviour -- only
    `issue_reference: refs` does."""
    monkeypatch.setattr(run_implementer, "_gh_api_json", _gh())
    src = {"type": "github_issue", "repo": "mctlhq/mctl-agents", "issue": 763}
    assert _issue_reference_line(_ref(tmp_path, src, policy={})) == "\n\nCloses mctlhq/mctl-agents#763"


@pytest.mark.parametrize("value", [True, False, 1, 0, ["refs"], [], {"refs": True}, None, "", "  "])
def test_pr_policy_issue_reference_present_but_unreadable_defaults_to_refs(tmp_path, monkeypatch, capsys, value):
    """Review P2 on #1248: only STRINGS were checked, so a YAML `true`, a
    list or a number read as "absent" and went on to spike classification,
    which answers `Closes` for this issue. A key that is present with a
    value nobody can read is not an absent key -- null and the empty string
    included: somebody started to write the field."""
    calls = []
    monkeypatch.setattr(run_implementer, "_gh_api_json", lambda args: calls.append(args) or {"title": "x"})
    src = {"type": "github_issue", "repo": "mctlhq/mctl-agents", "issue": 763}
    line = _issue_reference_line(_ref(tmp_path, src, policy={"issue_reference": value}))
    assert line == "\n\nRefs mctlhq/mctl-agents#763"
    assert calls == []
    assert "warn: pr_policy.issue_reference=" in capsys.readouterr().out


@pytest.mark.parametrize("policy", ["refs", ["issue_reference", "refs"], [], True, False, 0, None, ""])
def test_pr_policy_present_but_not_a_mapping_defaults_to_refs(tmp_path, monkeypatch, capsys, policy):
    """The same hole one level up: a mistyped policy block must not end in
    `Closes` either."""
    calls = []
    monkeypatch.setattr(run_implementer, "_gh_api_json", lambda args: calls.append(args) or {"title": "x"})
    src = {"type": "github_issue", "repo": "mctlhq/mctl-agents", "issue": 763}
    line = _issue_reference_line(_ref(tmp_path, src, policy=policy))
    assert line == "\n\nRefs mctlhq/mctl-agents#763"
    assert calls == []
    assert "is not a mapping" in capsys.readouterr().out


def test_pr_policy_survives_a_recorded_pr_url(tmp_path, monkeypatch):
    """Review P2 on #1248: the policy used to sit under `pr`, the key the
    implementer records the PR's URL in, so the first PR erased it and a
    second attempt went back to `Closes`."""
    monkeypatch.setattr(run_implementer, "_gh_api_json", _gh())
    src = {"type": "github_issue", "repo": "mctlhq/mctl-agents", "issue": 763}
    ref = _ref(tmp_path, src, policy={"issue_reference": "refs", "additional_refs": ["mctlhq/mctl-agents#1"]})
    url = "https://github.com/mctlhq/mctl-agents/pull/12"
    run_implementer.update_status_yaml(ref, "implemented", pr=url)
    assert yaml.safe_load(ref.status_path.read_text())["pr"] == url
    assert _issue_reference_line(ref) == "\n\nRefs mctlhq/mctl-agents#763\nRefs mctlhq/mctl-agents#1"


def test_a_recorded_pr_url_alone_is_not_a_policy(tmp_path, monkeypatch, capsys):
    monkeypatch.setattr(run_implementer, "_gh_api_json", _gh())
    ref = _ref(tmp_path, {"type": "github_issue", "repo": "mctlhq/mctl-agents", "issue": 763})
    run_implementer.update_status_yaml(ref, "implemented", pr="https://github.com/mctlhq/mctl-agents/pull/12")
    assert _issue_reference_line(ref) == "\n\nCloses mctlhq/mctl-agents#763"
    assert "warn:" not in capsys.readouterr().out


@pytest.mark.parametrize("value", ["mctlhq/mctl-academy#634", {"a": 1}, 634, None])
def test_pr_policy_additional_refs_that_is_not_a_list_warns(tmp_path, monkeypatch, capsys, value):
    """A scalar `additional_refs` used to be dropped without a word."""
    monkeypatch.setattr(run_implementer, "_gh_api_json", _gh())
    src = {"type": "github_issue", "repo": "mctlhq/mctl-academy", "issue": 639}
    line = _issue_reference_line(_ref(tmp_path, src, policy={"issue_reference": "refs", "additional_refs": value}))
    assert line == "\n\nRefs mctlhq/mctl-academy#639"
    assert "warn: ignoring pr_policy.additional_refs" in capsys.readouterr().out


@pytest.mark.parametrize("policy", [_UNSET, {"issue_reference": "refs"}])
@pytest.mark.parametrize("bad", [
    {"issue": "763\n\nCloses mctlhq/mctl-agents#763"},
    {"issue": "763\n"},
    {"issue": "763, closes #1"},
    {"issue": True},
    {"issue": -5},
    {"issue": [763]},
    {"repo": "x/y#1\nCloses mctlhq/mctl-agents"},
    {"repo": "mctl-agents"},
    {"repo": ["mctlhq/mctl-agents"]},
])
def test_a_source_that_is_not_owner_repo_number_never_reaches_the_pr_body(tmp_path, monkeypatch, capsys, bad, policy):
    """Review P2 on #1248: `source` was interpolated verbatim, so an issue
    value with a newline put its own `Closes` line in the PR body, even under
    `issue_reference: refs`."""
    calls = []
    monkeypatch.setattr(run_implementer, "_gh_api_json", lambda args: calls.append(args) or {"title": "x"})
    src = {"type": "github_issue", "repo": "mctlhq/mctl-agents", "issue": 763, **bad}
    ref = _ref(tmp_path, src, policy=policy)
    assert _issue_reference_line(ref) == ""
    assert not CLOSING.search(run_implementer._pr_title_and_body(ref)[1])
    assert calls == []
    assert "warn: no issue reference, source is not owner/repo#N" in capsys.readouterr().out


def test_a_source_issue_written_as_a_string_still_works(tmp_path, monkeypatch):
    monkeypatch.setattr(run_implementer, "_gh_api_json", _gh())
    src = {"type": "github_issue", "repo": "mctlhq/mctl-agents", "issue": "763"}
    assert _issue_reference_line(_ref(tmp_path, src)) == "\n\nCloses mctlhq/mctl-agents#763"
