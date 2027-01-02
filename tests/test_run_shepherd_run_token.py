"""The shepherd sweep's scoped mctl-api credential (mctlhq/mctl-gitops#1980).

The liveness read takes its bearer from `run_token.mctl_api_bearer`. In enforce
mode it never uses the static token, and a sweep that cannot get a run token
stops rather than treat every proposal as free to drive. A proposal whose
owner could not be read is skipped under enforce.
"""

from __future__ import annotations

import io
import json
import os
import threading
import urllib.error
from pathlib import Path
from types import SimpleNamespace

import pytest

from orchestrator import ownership_tick, pr_adoption, run_shepherd, run_token
from orchestrator.credential_files import read_credential
from orchestrator.lifecycle.shadow import LEGACY_OWNED, LEGACY_UNKNOWN

STATIC = "mctl_static_token"
RUN = "art_run_secret"


@pytest.fixture(autouse=True)
def _clean(monkeypatch):
    run_token._reset_for_tests()
    monkeypatch.setenv("MCTL_TOKEN", STATIC)
    monkeypatch.delenv(run_token.MODE_ENV, raising=False)
    yield
    run_token._reset_for_tests()


def _capture_bearer(monkeypatch) -> list[str]:
    seen: list[str] = []

    class _Opener:
        def open(self, request, timeout=None):
            seen.append(request.get_header("Authorization"))
            body = {"status": "Running", "shepherd_in_loop": True, "shepherd_in_loop_known": True}
            return io.BytesIO(json.dumps(body).encode())

    monkeypatch.setattr(run_shepherd, "_no_redirect_opener", lambda: _Opener())
    return seen


def _enforce_with_run_token(monkeypatch) -> None:
    monkeypatch.setenv(run_token.MODE_ENV, run_token.MODE_ENFORCE)
    run_token._state.mode = run_token.MODE_ENFORCE
    run_token._state.token = run_token.RunToken(RUN, "art_1", "shepherd", "", "")


def test_liveness_read_uses_the_static_token_when_off(monkeypatch):
    seen = _capture_bearer(monkeypatch)
    assert run_shepherd._dev_loop_owns_answer("svc", "issue-1-x") == LEGACY_OWNED
    assert seen == [f"Bearer {STATIC}"]


def test_liveness_read_uses_the_run_token_under_enforce(monkeypatch):
    seen = _capture_bearer(monkeypatch)
    _enforce_with_run_token(monkeypatch)
    assert run_shepherd._dev_loop_owns_answer("svc", "issue-1-x") == LEGACY_OWNED
    assert seen == [f"Bearer {RUN}"]


def test_enforce_without_a_run_token_is_unknown_and_never_static(monkeypatch):
    seen = _capture_bearer(monkeypatch)
    monkeypatch.setenv(run_token.MODE_ENV, run_token.MODE_ENFORCE)
    assert run_shepherd._dev_loop_owns_answer("svc", "issue-1-x") == LEGACY_UNKNOWN
    assert seen == []


def test_refused_exchange_under_enforce_stops_the_sweep(monkeypatch, capsys):
    def refuse(**_):
        raise run_token.RunTokenError("run token exchange refused: HTTP 403")

    monkeypatch.setattr(run_token, "setup", refuse)
    with pytest.raises(SystemExit) as exc:
        run_shepherd._setup_run_token()
    assert exc.value.code == 2
    assert "exchange refused" in capsys.readouterr().err


def test_setup_names_the_shepherd_scope(monkeypatch):
    calls = []
    monkeypatch.setattr(run_token, "setup", lambda **kw: calls.append(kw))
    run_shepherd._setup_run_token()
    assert calls == [{"shadow_scope": "shepherd"}]


@pytest.mark.parametrize(
    ("argv", "expected"),
    [([], ["setup", "filter"]), (["--slug", "issue-1-x"], []), (["--reconcile"], [])],
)
def test_only_a_sweep_sets_up_and_before_its_liveness_read(monkeypatch, tmp_path, argv, expected):
    order = []
    monkeypatch.setattr("sys.argv", ["run_shepherd", "--dry-run", "--state-dir", str(tmp_path), *argv])
    monkeypatch.setattr(run_shepherd, "_discover_refs", lambda *a, **k: [])
    monkeypatch.setattr(run_token, "setup", lambda **_: order.append("setup"))
    monkeypatch.setattr(run_shepherd, "_filter_dev_loop_owned", lambda refs: order.append("filter") or refs)
    run_shepherd.main()
    assert order == expected


def _followup_child_env(monkeypatch) -> dict[str, str]:
    """The env apply_followup really hands to the run_implementer subprocess."""
    seen: list[dict[str, str]] = []

    async def bundle(_findings):
        return {"p1": False, "p2": True, "summaries": ["fix"]}

    def run(_cmd, **kwargs):
        seen.append(kwargs["env"])
        return SimpleNamespace(returncode=0)

    monkeypatch.setattr(run_shepherd, "_format_bundle_via_sdk", bundle)
    monkeypatch.setattr(run_shepherd.subprocess, "run", run)
    # This release line runs automatic follow-ups for portfolio only
    # (orchestrator/followup_policy.py).
    run_shepherd.apply_followup("portfolio", "issue-1-x", [], skip_subprocess=False)
    return seen[0]


def test_implementer_child_env_is_unchanged_when_off(monkeypatch):
    assert _followup_child_env(monkeypatch) == dict(os.environ)


def test_implementer_child_keeps_the_static_token_in_observe(monkeypatch):
    monkeypatch.setenv(run_token.MODE_ENV, run_token.MODE_OBSERVE)
    env = _followup_child_env(monkeypatch)
    assert run_token.MODE_ENV not in env
    assert read_credential("MCTL_TOKEN", env) == STATIC


@pytest.mark.parametrize("mode", [run_token.MODE_ENFORCE, "enforced"])
def test_implementer_child_of_an_enforced_run_gets_no_static_token(monkeypatch, tmp_path, mode):
    """The child has no mode, so it would use any MCTL_TOKEN it can see."""
    token_file = tmp_path / "mctl-token"
    token_file.write_text(STATIC)
    monkeypatch.setenv(run_token.MODE_ENV, mode)
    monkeypatch.setenv("MCTL_TOKEN_FILE", str(token_file))
    monkeypatch.setenv("SOME_OTHER", "kept")
    env = _followup_child_env(monkeypatch)
    assert run_token.MODE_ENV not in env
    assert env["SOME_OTHER"] == "kept"
    assert STATIC not in env.values()
    assert read_credential("MCTL_TOKEN", env) == ""


def test_adoption_does_not_warn_of_a_missing_token_when_it_has_a_run_token(monkeypatch):
    """Enforce with MCTL_TOKEN gone from the pod: the run token is the credential."""
    _enforce_with_run_token(monkeypatch)
    monkeypatch.delenv("MCTL_TOKEN")
    monkeypatch.setattr(run_shepherd, "_dev_loop_owns_answer", lambda *_: run_shepherd.LEGACY_FREE)
    budget = pr_adoption._DevLoopProbeBudget()
    assert pr_adoption._devloop_free("svc", "pr-1", [7], probe_budget=budget) is True
    assert budget.warned_no_token is False


def _refs_by_answer():
    return [
        run_shepherd.ProposalRef(
            service="mctl-web", slug=slug, proposal_dir=Path("/nonexistent"), status="implemented"
        )
        for slug in ("issue-10-owned", "issue-11-free", "issue-12-refused")
    ]


def _answer(service, slug):
    return {
        "issue-10-owned": run_shepherd.LEGACY_OWNED,
        "issue-11-free": run_shepherd.LEGACY_FREE,
    }.get(slug, run_shepherd.LEGACY_UNKNOWN)


@pytest.mark.parametrize("mode", ["enforce", " Enforce ", "enforced-typo"])
def test_enforce_skips_a_proposal_whose_owner_could_not_be_read(monkeypatch, capsys, mode):
    """A token can be issued and then refused by the liveness read. Sweeping on
    that refusal would drive a PR a live DevLoop owns (#213)."""
    monkeypatch.setenv(run_token.MODE_ENV, mode)
    monkeypatch.setattr(run_shepherd, "_dev_loop_owns_answer", _answer)
    kept = run_shepherd._filter_dev_loop_owned(_refs_by_answer())
    assert [r.slug for r in kept] == ["issue-11-free"]
    assert "issue-12-refused: could not read whether a DevLoop drives it" in capsys.readouterr().err


@pytest.mark.parametrize("mode", [None, "", "off", "observe"])
def test_without_enforce_an_unread_owner_is_still_swept(monkeypatch, mode):
    if mode is None:
        monkeypatch.delenv(run_token.MODE_ENV, raising=False)
    else:
        monkeypatch.setenv(run_token.MODE_ENV, mode)
    monkeypatch.setattr(run_shepherd, "_dev_loop_owns_answer", _answer)
    kept = run_shepherd._filter_dev_loop_owned(_refs_by_answer())
    assert [r.slug for r in kept] == ["issue-11-free", "issue-12-refused"]


def test_the_empty_tick_message_counts_only_the_unread(monkeypatch, capsys, tmp_path):
    """One owned and one unread proposal: the message must not call one "all"."""
    owned, _, refused = _refs_by_answer()
    monkeypatch.setenv(run_token.MODE_ENV, "enforce")
    monkeypatch.delenv("SHEPHERD_ADOPT_PRS", raising=False)
    monkeypatch.setattr("sys.argv", ["run_shepherd", "--dry-run", "--state-dir", str(tmp_path)])
    monkeypatch.setattr(run_shepherd, "_discover_refs", lambda *a, **k: [owned, refused])
    monkeypatch.setattr(run_token, "setup", lambda **kw: None)
    monkeypatch.setattr(run_shepherd, "_dev_loop_owns_answer", _answer)
    with pytest.raises(SystemExit) as exc:
        run_shepherd.main()
    assert exc.value.code == 2
    out = capsys.readouterr().out
    assert "nothing to sweep; 1 discovered proposal(s) were skipped" in out


@pytest.mark.parametrize("code", [401, 403, 500])
def test_enforce_stops_when_the_liveness_read_itself_is_refused(monkeypatch, code):
    """The same through the real probe: an HTTP refusal, not a scripted answer."""

    class _Refuses:
        def open(self, request, timeout):
            raise urllib.error.HTTPError(request.full_url, code, "refused", None, None)

    monkeypatch.setenv(run_token.MODE_ENV, "enforce")
    monkeypatch.setattr(run_shepherd.run_token, "mctl_api_bearer", lambda *a: "scoped")
    monkeypatch.setattr(run_shepherd, "_no_redirect_opener", lambda: _Refuses())
    assert run_shepherd._filter_dev_loop_owned(_refs_by_answer()) == []
    with pytest.raises(SystemExit) as exc:
        run_shepherd._exit_if_ownership_unread()
    assert exc.value.code == 2


def test_enforce_stops_when_the_rest_could_not_be_read(monkeypatch):
    """One confirmed owner does not turn the unread answers into an empty day."""
    monkeypatch.setenv(run_token.MODE_ENV, "enforce")
    answers = iter([run_shepherd.LEGACY_OWNED])
    monkeypatch.setattr(
        run_shepherd, "_dev_loop_owns_answer", lambda *a: next(answers, run_shepherd.LEGACY_UNKNOWN)
    )
    assert run_shepherd._filter_dev_loop_owned(_refs_by_answer()) == []
    with pytest.raises(SystemExit) as exc:
        run_shepherd._exit_if_ownership_unread()
    assert exc.value.code == 2


def test_enforce_sweeps_the_free_ones_and_still_fails_the_tick(monkeypatch):
    """A free proposal is processed, but the skipped ones keep the run red."""
    monkeypatch.setenv(run_token.MODE_ENV, "enforce")
    refs = _refs_by_answer()
    answers = iter([run_shepherd.LEGACY_FREE])
    monkeypatch.setattr(
        run_shepherd, "_dev_loop_owns_answer", lambda *a: next(answers, run_shepherd.LEGACY_UNKNOWN)
    )
    kept = run_shepherd._filter_dev_loop_owned(refs)
    assert len(kept) == 1
    assert ownership_tick.unread() == len(refs) - 1
    with pytest.raises(SystemExit) as exc:
        run_shepherd._exit_if_ownership_unread()
    assert exc.value.code == 2


def test_enforce_continues_when_every_proposal_is_known_to_be_owned(monkeypatch):
    """An empty result is fine when it was observed; only "unread" stops the tick."""
    monkeypatch.setenv(run_token.MODE_ENV, "enforce")
    monkeypatch.setattr(run_shepherd, "_dev_loop_owns_answer", lambda *a: run_shepherd.LEGACY_OWNED)
    assert run_shepherd._filter_dev_loop_owned(_refs_by_answer()) == []
    run_shepherd._exit_if_ownership_unread()


@pytest.mark.parametrize("mode", ["off", "observe"])
def test_a_refused_read_is_swept_but_fails_the_tick_without_enforce(monkeypatch, mode):
    monkeypatch.setenv(run_token.MODE_ENV, mode)
    monkeypatch.setattr(run_shepherd, "_dev_loop_owns_answer", lambda *a: run_shepherd.LEGACY_UNKNOWN)
    assert run_shepherd._filter_dev_loop_owned(_refs_by_answer()) == _refs_by_answer()
    # Swept, but the tick still ends red: the owner was never observed.
    with pytest.raises(SystemExit) as exc:
        run_shepherd._exit_if_ownership_unread()
    assert exc.value.code == 2


def test_enforce_skips_what_the_time_budget_left_unread(monkeypatch, capsys):
    release = threading.Event()

    def slow(service, slug):
        if slug != "issue-11-free":
            release.wait(timeout=5)
        return run_shepherd.LEGACY_FREE

    monkeypatch.setenv(run_token.MODE_ENV, "enforce")
    monkeypatch.setattr(run_shepherd, "_dev_loop_owns_answer", slow)
    monkeypatch.setattr(run_shepherd, "DEV_LOOP_LIVENESS_BUDGET_S", 0.3)
    try:
        kept = run_shepherd._filter_dev_loop_owned(_refs_by_answer())
    finally:
        release.set()
    assert [r.slug for r in kept] == ["issue-11-free"]
    assert "unchecked — skipping them" in capsys.readouterr().out


def test_an_unread_adoption_probe_fails_the_tick(monkeypatch):
    """Adoption refuses an unread candidate; the refusal must not look clean."""
    from orchestrator import pr_adoption

    ownership_tick.reset()
    monkeypatch.setattr(run_shepherd, "_dev_loop_owns_answer", lambda *a: run_shepherd.LEGACY_UNKNOWN)
    assert pr_adoption._devloop_free("svc", "pr-1") is False
    with pytest.raises(SystemExit) as exc:
        run_shepherd._exit_if_ownership_unread()
    assert exc.value.code == 2


def test_a_free_adoption_probe_leaves_the_tick_clean(monkeypatch):
    from orchestrator import pr_adoption

    ownership_tick.reset()
    monkeypatch.setattr(run_shepherd, "_dev_loop_owns_answer", lambda *a: run_shepherd.LEGACY_FREE)
    assert pr_adoption._devloop_free("svc", "pr-1", (7,)) is True
    run_shepherd._exit_if_ownership_unread()


def test_the_counter_is_shared_when_the_shepherd_runs_as_main(monkeypatch):
    """`python -m orchestrator.run_shepherd` makes the shepherd `__main__`,
    a second module object next to the `orchestrator.run_shepherd` that
    pr_adoption imports. An unread adoption probe must still fail that tick."""
    import importlib.util

    spec = importlib.util.spec_from_file_location("shepherd_as_main", run_shepherd.__file__)
    assert spec is not None and spec.loader is not None
    as_main = importlib.util.module_from_spec(spec)
    import sys

    monkeypatch.setitem(sys.modules, "shepherd_as_main", as_main)  # dataclasses look it up
    spec.loader.exec_module(as_main)
    assert as_main is not run_shepherd

    ownership_tick.reset()
    monkeypatch.setattr(run_shepherd, "_dev_loop_owns_answer", lambda *a: run_shepherd.LEGACY_UNKNOWN)
    assert pr_adoption._devloop_free("svc", "pr-1") is False
    with pytest.raises(SystemExit) as exc:
        as_main._exit_if_ownership_unread()
    assert exc.value.code == 2


def test_the_adoption_probe_cap_does_not_fail_the_tick(monkeypatch):
    """The cap is a design limit with its own warning, not an unread answer."""
    ownership_tick.reset()
    monkeypatch.setattr(run_shepherd, "_dev_loop_owns_answer", lambda *a: run_shepherd.LEGACY_FREE)
    budget = pr_adoption._DevLoopProbeBudget(remaining=0)
    assert pr_adoption._devloop_free("svc", "pr-1", (7,), probe_budget=budget) is False
    assert ownership_tick.deferred() == 1
    run_shepherd._exit_if_ownership_unread()


def test_the_end_of_tick_message_names_what_was_unread(monkeypatch, capsys):
    """Proposals and adoption candidates are counted apart, and a deferred
    candidate is reported without failing the tick."""
    ownership_tick.reset()
    ownership_tick.set_proposals_unread(0)
    ownership_tick.note_adoption_unread()
    ownership_tick.note_deferred()
    with pytest.raises(SystemExit):
        run_shepherd._exit_if_ownership_unread()
    out = capsys.readouterr()
    assert "0 proposal(s) and 1 PR-adoption candidate(s)" in out.err
    assert "1 PR-adoption candidate(s) were not probed" in out.out
