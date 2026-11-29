"""ExecutionClaim contract and client (ADR-010 phase 2, #352).

Same governing rule as the ownership contract's own test file: CLAIM_UNKNOWN
must never license execution, and a claim answer must never be re-classified
by a second implementation once contract.claim_answer_from has spoken.
"""
from __future__ import annotations

import io
import json
import urllib.error
from typing import Any

import pytest

from orchestrator.lifecycle import claim as claim_module
from orchestrator.lifecycle.claim import ClaimClient, blocks_mutation
from orchestrator.lifecycle.contract import (
    CLAIM_FENCED,
    CLAIM_HELD_BY_ME,
    CLAIM_HELD_BY_OTHER,
    CLAIM_UNCLAIMED,
    CLAIM_UNKNOWN,
    UNKNOWN,
    ClaimAnswer,
    EntityRef,
    Executor,
    answer_from,
    claim_answer_from,
    idempotency_key_for,
)

ENTITY = EntityRef.for_pull_request("mctlhq/mctl-web", 42, "sha-a")
PHASE = "review-remediation"
ME = Executor(type="shepherd", id="attempt-1")
OTHER = Executor(type="pr-steward", id="attempt-2")


def _claim(executor: Executor, *, state: str = "active", claim_id: str = "c1") -> dict[str, Any]:
    return {
        "claim_id": claim_id,
        "entity": {"kind": ENTITY.kind, "id": ENTITY.id, "version": "sha-a"},
        "phase": PHASE,
        "owner_epoch": 3,
        "entity_version": "sha-a",
        "executor": {"type": executor.type, "id": executor.id},
        "attempt": executor.id,
        "state": state,
    }


# --- contract.claim_answer_from -----------------------------------------


def test_a_2xx_naming_me_is_held_by_me() -> None:
    answer = claim_answer_from(200, _claim(ME), ME)
    assert answer.verdict == CLAIM_HELD_BY_ME
    assert answer.may_execute is True


def test_a_2xx_naming_someone_else_is_held_by_other_and_names_the_winner() -> None:
    """T1: the loser's answer names the winning executor."""
    answer = claim_answer_from(200, _claim(OTHER), ME)
    assert answer.verdict == CLAIM_HELD_BY_OTHER
    assert answer.may_execute is False
    assert answer.claim is not None
    assert answer.claim.executor == OTHER


def test_free_claim_states_are_unclaimed_not_unknown() -> None:
    for state in ("released", "expired", "fenced"):
        answer = claim_answer_from(200, _claim(ME, state=state), ME)
        assert answer.verdict == CLAIM_UNCLAIMED, state
        assert answer.may_execute is False


def test_unrecognised_state_is_unknown_not_guessed() -> None:
    answer = claim_answer_from(200, _claim(ME, state="quarantined"), ME)
    assert answer.verdict == CLAIM_UNKNOWN
    assert "quarantined" in answer.reason


def test_a_409_with_fenced_code_is_fenced() -> None:
    """T2/T3: fencing is a distinct verdict from held-by-other."""
    payload = {"error": "owner epoch moved", "code": "fenced", **{"claim": _claim(OTHER, state="fenced")}}
    answer = claim_answer_from(409, payload, ME)
    assert answer.verdict == CLAIM_FENCED
    assert answer.may_execute is False


def test_a_409_without_a_recognised_code_is_held_by_other_not_fenced() -> None:
    """The open question in requirements.md: an unrecognised 409 code is the
    fail-closed direction — it neither licenses execution nor charges an
    attempt, and is NOT a fence (which ends the attempt outright)."""
    answer = claim_answer_from(409, {"error": "conflict"}, ME)
    assert answer.verdict == CLAIM_HELD_BY_OTHER
    assert answer.may_execute is False


def test_a_409_whose_record_names_me_is_my_own_claim_not_a_rival() -> None:
    """A restarted pod re-derives the SAME attempt id (`_resolve_attempt_id` is
    deterministic for exactly that reason, ADR-010 §8), so a conflict against
    its own orphaned claim names itself. Read as HELD_BY_OTHER it would stand
    down behind itself for the whole lease."""
    payload = {"error": "held", "code": "claim-held", "claim": _claim(ME)}
    answer = claim_answer_from(409, payload, ME)
    assert answer.verdict == CLAIM_HELD_BY_ME
    assert answer.may_execute is True
    assert answer.claim is not None
    assert answer.claim.executor == ME


def test_a_409_whose_record_names_another_executor_stays_held_by_other() -> None:
    payload = {"error": "held", "code": "claim-held", "claim": _claim(OTHER)}
    answer = claim_answer_from(409, payload, ME)
    assert answer.verdict == CLAIM_HELD_BY_OTHER
    assert answer.may_execute is False
    assert answer.claim is not None
    assert answer.claim.executor == OTHER


@pytest.mark.parametrize("state", ["released", "expired", "fenced"])
def test_a_free_state_on_a_409_is_never_read_as_unclaimed(state: str) -> None:
    """A free state on a CONFLICT is a contradiction. Resolving it toward
    "nobody holds it" is the one direction that licenses a second executor, so
    a foreign record stays HELD_BY_OTHER whatever state it carries."""
    payload = {"error": "held", "code": "claim-held", "claim": _claim(OTHER, state=state)}
    answer = claim_answer_from(409, payload, ME)
    assert answer.verdict == CLAIM_HELD_BY_OTHER
    assert answer.may_execute is False


@pytest.mark.parametrize("state", ["released", "expired"])
def test_a_free_state_naming_me_on_a_409_does_not_license_execution(state: str) -> None:
    """The same contradiction with our own name on it: `claim_verdict_for`
    answers UNCLAIMED for a free state, which is not HELD_BY_ME, so the
    promotion above must not fire and the answer falls through to the
    fail-closed arm."""
    payload = {"error": "held", "code": "claim-held", "claim": _claim(ME, state=state)}
    answer = claim_answer_from(409, payload, ME)
    assert answer.verdict == CLAIM_HELD_BY_OTHER
    assert answer.may_execute is False


def test_a_fence_naming_me_is_still_a_fence() -> None:
    """Fencing outranks ownership: the epoch moved, so even our own record is
    not a licence to keep going."""
    payload = {"error": "owner epoch moved", "code": "fenced", "claim": _claim(ME, state="fenced")}
    answer = claim_answer_from(409, payload, ME)
    assert answer.verdict == CLAIM_FENCED
    assert answer.may_execute is False


@pytest.mark.parametrize(
    "status,payload",
    [
        (500, {"error": "internal"}),
        (503, {"error": "store down"}),
        (412, {"error": "stale"}),
        (404, {"error": "no such route"}),
        (200, {"unexpected": "envelope"}),
        (200, {}),
    ],
)
def test_unknown_never_licenses_execution(status: int, payload: dict[str, Any]) -> None:
    """T9. Every failure the transport can produce must answer CLAIM_UNKNOWN
    and never CLAIM_HELD_BY_ME."""
    answer = claim_answer_from(status, payload, ME)
    assert answer.verdict == CLAIM_UNKNOWN, (status, payload)
    assert answer.may_execute is False


def test_claim_and_ownership_classifiers_agree_on_shared_status_codes() -> None:
    """T14. Both classifiers live in contract.py so they cannot drift — pin
    the codes that mean the same thing on both sides regardless of body."""
    for status in (500, 503, 412):
        own = answer_from(status, {"error": "x"}, None)
        cla = claim_answer_from(status, {"error": "x"}, None)
        assert own.verdict == UNKNOWN
        assert cla.verdict == CLAIM_UNKNOWN
    # A 404 on every claim route (there is no claim "read") agrees with a
    # 404 on an ownership WRITE — never treated as "no such record".
    own_write = answer_from(404, {"error": "not found"}, None, is_read=False, path="/acquire")
    cla_write = claim_answer_from(404, {"error": "not found"}, None, path="/acquire")
    assert own_write.verdict == UNKNOWN
    assert cla_write.verdict == CLAIM_UNKNOWN


# --- idempotency_key_for --------------------------------------------------


def test_idempotency_key_is_deterministic() -> None:
    """T6. Identical input always produces identical output — a Temporal
    replay, an activity retry and a pod restart must all land on the same
    key with no clock and no random source."""
    args = ("pull-request", "mctlhq/mctl-web#42", "review-remediation", 3, "attempt-1", "sha-a", "push")
    assert idempotency_key_for(*args) == idempotency_key_for(*args)


def test_idempotency_key_changes_with_any_field() -> None:
    base = idempotency_key_for("pull-request", "id", "phase", 1, "attempt", "v1", "push")
    assert base != idempotency_key_for("pull-request", "id", "phase", 2, "attempt", "v1", "push")
    assert base != idempotency_key_for("pull-request", "id", "phase", 1, "attempt", "v2", "push")
    assert base != idempotency_key_for("pull-request", "id", "phase", 1, "other", "v1", "push")


# --- claim_verdict_for state closure --------------------------------------


def test_a_claim_state_in_neither_closed_set_is_unknown() -> None:
    from orchestrator.lifecycle.contract import ExecutionClaim, claim_verdict_for

    claim = ExecutionClaim(state="paused", executor=ME)
    assert claim_verdict_for(claim, ME) == CLAIM_UNKNOWN


# --- ClaimClient -----------------------------------------------------------


class _FakeResponse(io.BytesIO):
    def __init__(self, data: bytes, status: int = 200) -> None:
        super().__init__(data)
        self._status = status

    def getcode(self) -> int:
        return self._status

    def __enter__(self) -> _FakeResponse:
        return self

    def __exit__(self, *exc: object) -> None:
        self.close()


def _client(monkeypatch: pytest.MonkeyPatch, handler: Any) -> ClaimClient:
    monkeypatch.setenv("MCTL_TOKEN", "test-token")
    monkeypatch.setenv("MCTL_API_BASE_URL", "https://api.example.test")
    monkeypatch.setenv("LIFECYCLE_ROLLOUT_MODE", "enforce")
    c = ClaimClient()

    class _Opener:
        def open(self, req: Any, timeout: int | None = None) -> Any:
            return handler(req)

    c._opener = _Opener()
    return c


def test_off_mode_makes_no_http_call(monkeypatch: pytest.MonkeyPatch) -> None:
    """T10. At `off` no claim HTTP call is made at all."""
    monkeypatch.setenv("LIFECYCLE_ROLLOUT_MODE", "off")
    monkeypatch.setenv("MCTL_TOKEN", "test-token")

    def _boom(req: Any) -> Any:
        raise AssertionError("no HTTP call should be made at rollout=off")

    c = ClaimClient()

    class _Opener:
        def open(self, req: Any, timeout: int | None = None) -> Any:
            return _boom(req)

    c._opener = _Opener()
    answer = c.acquire(ENTITY, PHASE, 0, "sha-a", ME, "attempt-1", lease_seconds=60)
    assert answer.verdict == CLAIM_UNKNOWN
    assert answer.may_execute is False


def _acquire_line(monkeypatch: pytest.MonkeyPatch, mode: str, opener: Any) -> str:
    monkeypatch.setenv("LIFECYCLE_ROLLOUT_MODE", mode)
    monkeypatch.setenv("MCTL_TOKEN", "test-token")
    out = io.StringIO()
    monkeypatch.setattr("sys.stdout", out)
    c = ClaimClient()
    c._opener = opener
    c.acquire(ENTITY, PHASE, 0, "sha-a", ME, "attempt-1", lease_seconds=60)
    lines = [ln for ln in out.getvalue().splitlines() if ln.startswith(claim_module.LOG_PREFIX)]
    assert len(lines) == 1, lines
    return lines[0]


def test_a_skipped_acquire_says_the_store_was_not_consulted(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """At `off` the acquire logs `rejected` (closed vocabulary) but must not be
    mistaken for a store refusal: it carries store=not-consulted
    (mctlhq/mctl-gitops#1327)."""

    class _Never:
        def open(self, req: Any, timeout: int | None = None) -> Any:
            raise AssertionError("no HTTP call at rollout=off")

    line = _acquire_line(monkeypatch, "off", _Never())
    assert " rejected " in line
    assert " store=not-consulted " in line
    assert line.endswith("op=acquire")


def test_an_unreachable_store_is_not_logged_as_not_consulted(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    class _Down:
        def open(self, req: Any, timeout: int | None = None) -> Any:
            raise urllib.error.URLError("connection refused")

    line = _acquire_line(monkeypatch, "observe", _Down())
    assert " store=unreachable " in line
    assert "not-consulted" not in line


def test_a_real_store_refusal_carries_its_http_status(monkeypatch: pytest.MonkeyPatch) -> None:
    """The line a skipped acquire must not look like: the store answered 409."""

    def _held(req: Any) -> Any:
        return _FakeResponse(
            json.dumps({"error": "held", "code": "claim-held", "claim": _claim(OTHER)}).encode(),
            status=409,
        )

    c = _client(monkeypatch, _held)
    out = io.StringIO()
    monkeypatch.setattr("sys.stdout", out)
    c.acquire(ENTITY, PHASE, 0, "sha-a", ME, "attempt-1", lease_seconds=60)
    (line,) = [ln for ln in out.getvalue().splitlines() if ln.startswith(claim_module.LOG_PREFIX)]
    assert " rejected " in line
    assert " store=409 " in line


def test_acquire_sends_lease_seconds_never_lease_until(monkeypatch: pytest.MonkeyPatch) -> None:
    sent: list[dict[str, Any]] = []

    def _handler(req: Any) -> Any:
        sent.append(json.loads(req.data.decode()))
        return _FakeResponse(json.dumps(_claim(ME)).encode())

    c = _client(monkeypatch, _handler)
    c.acquire(ENTITY, PHASE, 3, "sha-a", ME, "attempt-1", lease_seconds=7800)
    assert sent[0]["lease_seconds"] == 7800
    assert "lease_until" not in sent[0]


def test_acquire_refuses_an_empty_attempt(monkeypatch: pytest.MonkeyPatch) -> None:
    c = _client(monkeypatch, lambda req: _FakeResponse(b"{}"))
    with pytest.raises(ValueError, match="attempt"):
        c.acquire(ENTITY, PHASE, 0, "sha-a", ME, "", lease_seconds=60)


def test_two_acquires_produce_exactly_one_winner(monkeypatch: pytest.MonkeyPatch) -> None:
    """T1, against a stubbed store: the loser's answer names the winner and
    has may_execute False."""

    def _handler_for(winner: Executor) -> Any:
        def _handle(req: Any) -> Any:
            payload = json.loads(req.data.decode())
            asking = Executor(type=payload["executor_type"], id=payload["executor_id"])
            if asking == winner:
                return _FakeResponse(json.dumps(_claim(winner)).encode())
            return _FakeResponse(
                json.dumps({"error": "held", "code": "claim-held", **{"claim": _claim(winner)}}).encode(),
                status=409,
            )

        return _handle

    handler = _handler_for(ME)
    c1 = _client(monkeypatch, handler)
    c2 = _client(monkeypatch, handler)
    a1 = c1.acquire(ENTITY, PHASE, 0, "sha-a", ME, "attempt-1", lease_seconds=60)
    a2 = c2.acquire(ENTITY, PHASE, 0, "sha-a", OTHER, "attempt-2", lease_seconds=60)
    assert a1.verdict == CLAIM_HELD_BY_ME
    assert a2.verdict == CLAIM_HELD_BY_OTHER
    assert a2.claim is not None and a2.claim.executor == ME


def test_env_example_never_pins_a_computed_claim_lease() -> None:
    """An active line in `.env.example` propagates into every environment
    copied from it and pins a lease nobody chose. `_claim_lease_seconds` now
    refuses a value SHORTER than the computed one, so the worst case is no
    longer a claim expiring mid-run (agy P2 on `0af3b38`, claude P3 on
    `b362b5e`) — but a pinned longer value is still a number to keep in step
    by hand. The example file may document the variables; it must not set
    them."""
    from pathlib import Path

    example = Path(__file__).resolve().parents[1] / ".env.example"
    active = [
        line
        for line in example.read_text(encoding="utf-8").splitlines()
        if line.strip().startswith("LIFECYCLE_CLAIM_LEASE_SECONDS_")
    ]
    assert active == [], active


def test_a_retaken_409_is_logged_renewed_not_acquired(monkeypatch: pytest.MonkeyPatch) -> None:
    """The store REFUSED this acquire; the client read the record as ours. The
    event must say what the store did — `acquired` asserts a grant that never
    happened, and the retake is the line worth seeing, since reaching it means
    a pod died holding a claim (claude P3 on `6794aad`)."""
    lines: list[str] = []
    monkeypatch.setattr(claim_module, "_emit", lambda *a, **kw: lines.append(a[0]))
    c = _client(
        monkeypatch,
        lambda req: _FakeResponse(
            json.dumps({"error": "held", "code": "claim-held", "claim": _claim(ME)}).encode(),
            status=409,
        ),
    )
    answer = c.acquire(ENTITY, PHASE, 0, "sha-a", ME, "attempt-1", lease_seconds=60)
    assert answer.verdict == CLAIM_HELD_BY_ME
    assert answer.retaken is True
    assert lines == [claim_module.EVENT_RENEWED], lines


def test_a_granted_acquire_is_not_marked_retaken(monkeypatch: pytest.MonkeyPatch) -> None:
    lines: list[str] = []
    monkeypatch.setattr(claim_module, "_emit", lambda *a, **kw: lines.append(a[0]))
    c = _client(monkeypatch, lambda req: _FakeResponse(json.dumps(_claim(ME)).encode()))
    answer = c.acquire(ENTITY, PHASE, 0, "sha-a", ME, "attempt-1", lease_seconds=60)
    assert answer.retaken is False
    assert lines == [claim_module.EVENT_ACQUIRED], lines


def test_events_emitted_for_the_closed_vocabulary(monkeypatch: pytest.MonkeyPatch) -> None:
    """T13. Each decision emits a line carrying entity, phase, epoch, executor
    and attempt identifiers."""
    lines: list[str] = []
    monkeypatch.setattr(claim_module, "_emit", lambda *a, **kw: lines.append(a[0]))

    c = _client(monkeypatch, lambda req: _FakeResponse(json.dumps(_claim(ME)).encode()))
    c.acquire(ENTITY, PHASE, 0, "sha-a", ME, "attempt-1", lease_seconds=60)
    assert claim_module.EVENT_ACQUIRED in lines

    c2 = _client(
        monkeypatch,
        lambda req: _FakeResponse(
            json.dumps({"error": "held", "code": "claim-held", "claim": _claim(OTHER)}).encode(), status=409
        ),
    )
    c2.acquire(ENTITY, PHASE, 0, "sha-a", ME, "attempt-1", lease_seconds=60)
    assert claim_module.EVENT_REJECTED in lines

    c3 = _client(
        monkeypatch,
        lambda req: _FakeResponse(
            json.dumps({"error": "fenced", "code": "fenced", "claim": _claim(OTHER, state="fenced")}).encode(),
            status=409,
        ),
    )
    c3.check("c1", ENTITY, PHASE, 0, "sha-a", ME, "attempt-1")
    assert claim_module.EVENT_FENCED in lines

    c4 = _client(monkeypatch, lambda req: _FakeResponse(b"", status=204))
    c4.release("c1", ENTITY, PHASE, 0, ME, "attempt-1")
    assert claim_module.EVENT_RELEASED in lines


def test_emission_never_raises(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr("builtins.print", lambda *a, **kw: (_ for _ in ()).throw(OSError("broken pipe")))
    # Must not raise even though the underlying print explodes.
    claim_module._emit("acquired", ENTITY, PHASE, 0, "sha-a", ME, "attempt-1", "c1")


# --- blocks_mutation --------------------------------------------------------


def test_blocks_mutation_respects_rollout_stage(monkeypatch: pytest.MonkeyPatch) -> None:
    fenced = ClaimAnswer(verdict=CLAIM_FENCED)
    unknown = ClaimAnswer(verdict=CLAIM_UNKNOWN)
    held_by_me = ClaimAnswer(verdict=CLAIM_HELD_BY_ME)

    monkeypatch.setenv("LIFECYCLE_ROLLOUT_MODE", "observe")
    assert blocks_mutation(fenced) is False, "observe composes no safety"
    assert blocks_mutation(unknown) is False

    monkeypatch.setenv("LIFECYCLE_ROLLOUT_MODE", "enforce")
    assert blocks_mutation(fenced) is True
    assert blocks_mutation(held_by_me) is False

    monkeypatch.delenv("LIFECYCLE_OWNERSHIP_REQUIRED", raising=False)
    assert blocks_mutation(unknown) is True
    monkeypatch.setenv("LIFECYCLE_OWNERSHIP_REQUIRED", "false")
    assert blocks_mutation(unknown) is False, "break-glass exempts UNKNOWN only"
    assert blocks_mutation(fenced) is True, "the break-glass never exempts a genuine fence"


@pytest.mark.parametrize("payload", ["502 Bad Gateway", ["error"], None, 7])
def test_a_non_dict_error_body_still_answers_unknown(payload) -> None:
    """A gateway in front of mctl-api can answer a valid JSON scalar or list.

    `_claim_error_of` called `.get()` on whatever `json.loads` returned, so a
    proxy's `"502 Bad Gateway"` raised AttributeError from inside the very
    branch that exists to answer CLAIM_UNKNOWN — a fail-closed verdict turned
    into a crash (agy P3 on `31232dc`).
    """
    answer = claim_answer_from(502, payload, None)
    assert answer.verdict == CLAIM_UNKNOWN
    assert answer.may_execute is False


@pytest.mark.parametrize("payload", ["conflict", [], None])
def test_a_non_dict_409_body_still_fails_closed(payload) -> None:
    answer = claim_answer_from(409, payload, None)
    assert answer.verdict == CLAIM_HELD_BY_OTHER
    assert answer.may_execute is False


def test_a_release_that_never_reached_the_store_is_not_logged_as_released(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The one direction this log must never be wrong in: asserting a freed
    hold that may still be held. The transport-failure path answers
    CLAIM_UNKNOWN, and `release` used to map to `released` unconditionally
    (agy P3 on `c29195c`)."""
    lines: list[str] = []
    monkeypatch.setattr(claim_module, "_emit", lambda *a, **kw: lines.append(a[0]))

    def _boom(req: Any) -> Any:
        raise OSError("connection refused")

    c = _client(monkeypatch, _boom)
    answer = c.release("c1", ENTITY, PHASE, 0, ME, "attempt-1")
    assert answer.verdict == CLAIM_UNKNOWN
    assert claim_module.EVENT_RELEASED not in lines
    assert claim_module.EVENT_REJECTED in lines


@pytest.mark.parametrize(
    "body",
    [b"", b'{"status": "released"}', b'{"ok": true}'],
    ids=["204-empty", "status-body", "ack-body"],
)
def test_any_2xx_release_is_logged_as_released_whatever_the_body(
    monkeypatch: pytest.MonkeyPatch, body: bytes,
) -> None:
    """The mirror of the test above, and the other direction of the same lie.
    A 2xx release freed the claim regardless of what came back in the body:
    a body-less 204 answers CLAIM_UNKNOWN with `accepted` True, a plain
    `{"status": "released"}` answers it with `accepted` FALSE, and neither is
    a rejection. The HTTP status is the discriminator (claude P3 on
    `af661d7`)."""
    lines: list[str] = []
    monkeypatch.setattr(claim_module, "_emit", lambda *a, **kw: lines.append(a[0]))

    status = 204 if body == b"" else 200
    c = _client(monkeypatch, lambda req: _FakeResponse(body, status=status))
    c.release("c1", ENTITY, PHASE, 0, ME, "attempt-1")
    assert claim_module.EVENT_RELEASED in lines
    assert claim_module.EVENT_REJECTED not in lines


def test_a_refused_release_is_not_logged_as_released(monkeypatch: pytest.MonkeyPatch) -> None:
    """A store that answered, and answered no. Distinct from both the 2xx
    above and the transport failure below it."""
    lines: list[str] = []
    monkeypatch.setattr(claim_module, "_emit", lambda *a, **kw: lines.append(a[0]))

    c = _client(monkeypatch, lambda req: _FakeResponse(b'{"code": "claim-held"}', status=409))
    c.release("c1", ENTITY, PHASE, 0, ME, "attempt-1")
    assert claim_module.EVENT_RELEASED not in lines
    assert claim_module.EVENT_REJECTED in lines


def test_renew_sends_lease_seconds_and_parses_the_answer(monkeypatch: pytest.MonkeyPatch) -> None:
    """`renew`'s only production call is the retake in `_acquire_claim`, which
    never varies the body — the review lease is sized to outlive its run
    instead of being heartbeated — so its wire shape is held in place by this
    test (agy P3 on `c29195c`)."""
    sent: list[dict[str, Any]] = []
    paths: list[str] = []

    def _handler(req: Any) -> Any:
        paths.append(req.full_url)
        sent.append(json.loads(req.data.decode()))
        return _FakeResponse(json.dumps(_claim(ME)).encode())

    c = _client(monkeypatch, _handler)
    answer = c.renew("c1", ENTITY, PHASE, 0, "sha-a", ME, "attempt-1", lease_seconds=900)
    assert answer.verdict == CLAIM_HELD_BY_ME
    assert sent[0]["lease_seconds"] == 900
    assert sent[0]["executor_id"] == ME.id
    assert "lease_until" not in sent[0]
    assert paths[0].endswith("/renew")


def test_record_sends_the_idempotency_key_and_outcome(monkeypatch: pytest.MonkeyPatch) -> None:
    sent: list[dict[str, Any]] = []
    paths: list[str] = []

    def _handler(req: Any) -> Any:
        paths.append(req.full_url)
        sent.append(json.loads(req.data.decode()))
        return _FakeResponse(json.dumps(_claim(ME)).encode())

    c = _client(monkeypatch, _handler)
    answer = c.record(
        "c1", ENTITY, PHASE, 0, "sha-a", ME, "attempt-1",
        idempotency_key="key-1", action="push", outcome="ok",
    )
    assert answer.verdict == CLAIM_HELD_BY_ME
    assert sent[0]["idempotency_key"] == "key-1"
    assert sent[0]["action"] == "push"
    assert sent[0]["outcome"] == "ok"
    assert paths[0].endswith("/record")


# --- a 2xx renew with no record (claude P2 on `0af3b38`) --------------------


@pytest.mark.parametrize(
    "payload,body_empty",
    [({}, True), ({"status": "renewed"}, False), ({"ok": True}, False)],
)
def test_a_renew_the_store_performed_is_held_by_me_even_with_no_record(
    payload: dict[str, Any], body_empty: bool
) -> None:
    """`/renew` is addressed BY CLAIM ID by the actor already holding it, so a
    2xx answers the only question asked and the record resolves nothing the
    caller did not send. Reading it as UNKNOWN refuses the attempt whose lease
    the store just extended — and under the ownership break-glass it does so on
    every restart until the orphan lease expires."""
    answer = claim_answer_from(
        200 if payload else 204,
        payload,
        ME,
        path="/api/v1/lifecycle/claims/renew",
        body_empty=body_empty,
    )
    assert answer.verdict == CLAIM_HELD_BY_ME
    assert answer.claim is None
    assert answer.accepted is True


@pytest.mark.parametrize(
    "payload",
    [
        {},
        {"error": "claim expired"},
        {"code": "claim-held"},
        {"claim": {"claim_id": "c1"}},
        {"data": {"claim_id": "c1", "state": "active"}},
        {"claim_id": "c1"},
        # The half-record ADR-010 refuses by name: an acknowledgement carrying
        # the new lease and nothing else that identifies the claim. It belongs
        # here rather than with the denials — it says YES, and is refused for
        # describing a claim this image cannot verify. A store with this much
        # to say should answer with a FULL record (claude P3 on `467e23d` and
        # `75e1285`).
        {"status": "renewed", "lease_until": "2026-09-18T22:00:00Z"},
    ],
)
def test_a_2xx_renew_describing_a_claim_we_cannot_read_is_never_a_hold(
    payload: dict[str, Any],
) -> None:
    """The branch admits an acknowledgement, never a record this image failed
    to read. A body that did not parse (`{}` with `body_empty` False — an HTML
    error page served with a 200), a 200 error envelope, and a record shaped
    for an mctl-api this image is behind on all leave `claim_record_of`
    answering None, and reading THAT as a live hold is the same unpinned-shape
    assumption as the defect this route's tolerance fixes, pointed the other
    way (claude P2 on `b362b5e`)."""
    answer = claim_answer_from(
        200, payload, ME, path="/api/v1/lifecycle/claims/renew", body_empty=False
    )
    assert answer.verdict == CLAIM_UNKNOWN


@pytest.mark.parametrize(
    "payload",
    [
        {"ok": False},
        {"status": "expired"},
        {"status": "rejected"},
        {"renewed": False},
        {"reason": "lease already expired"},
        {"message": "renewed"},
        {"ok": True, "state": "expired"},
        {"ok": 1},
    ],
)
def test_a_2xx_renew_that_says_no_is_never_a_hold(payload: dict[str, Any]) -> None:
    """A body may deny the renew in the same breath as returning 200, and the
    denial is the answer. The first guard read only the KEYS, so the exact
    negation of an acknowledgement passed it — `reason` is not even
    hypothetical, it is a key this repo's own `_claim_payload` sends. Both
    sets are now allow-lists: an unknown key and an unaffirmative value each
    fall to CLAIM_UNKNOWN (claude P2 on `f4d0dec`)."""
    answer = claim_answer_from(
        200, payload, ME, path="/api/v1/lifecycle/claims/renew", body_empty=False
    )
    assert answer.verdict == CLAIM_UNKNOWN


@pytest.mark.parametrize(
    "payload", [{"ok": True}, {"status": "renewed"}, {"status": "RENEWED"}, {"success": "ok"}]
)
def test_a_2xx_renew_that_only_acknowledges_is_still_a_hold(
    payload: dict[str, Any],
) -> None:
    """The narrowing must not close the branch it exists to keep open."""
    answer = claim_answer_from(
        200, payload, ME, path="/api/v1/lifecycle/claims/renew", body_empty=False
    )
    assert answer.verdict == CLAIM_HELD_BY_ME


def test_only_renew_reads_a_recordless_2xx_as_a_hold() -> None:
    """On `acquire` the record is the only thing naming the winner, so a
    body-less 2xx there is a protocol anomaly, not a grant. The path list is
    closed on this side deliberately."""
    for route in ("acquire", "check", "record", "release"):
        answer = claim_answer_from(
            204, {}, ME, path=f"/api/v1/lifecycle/claims/{route}", body_empty=True
        )
        assert answer.verdict == CLAIM_UNKNOWN, route


# --- the op field on the event line (claude P3 on `0af3b38`) ---------------


def test_a_retake_and_its_renew_are_two_distinguishable_lines(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The retake maps a refused `acquire` onto `renewed` and then renews for
    real. Without the call that produced it, the two lines are byte-identical
    and the event the remap exists to surface cannot be counted."""
    out = io.StringIO()
    monkeypatch.setattr("sys.stdout", out)
    claim_module._emit(
        claim_module.EVENT_RENEWED, ENTITY, PHASE, 0, "sha-a", ME, "attempt-1", "c1",
        op="acquire",
    )
    claim_module._emit(
        claim_module.EVENT_RENEWED, ENTITY, PHASE, 0, "sha-a", ME, "attempt-1", "c1",
        op="renew",
    )
    first, second = out.getvalue().splitlines()
    assert first.endswith("op=acquire")
    assert second.endswith("op=renew")
    assert first != second


@pytest.mark.parametrize(
    ("env_var", "computed"),
    [
        ("LIFECYCLE_CLAIM_LEASE_SECONDS_REVIEW", 1800),
        # IMPLEMENT has no downward route at all — its default is a literal
        # 130 minutes matched to the yaml `attempt` lease, fed by no timeout —
        # so the clamp is the ONLY thing standing between a copied-in value
        # and a claim shorter than the attempt it guards (claude P3 on
        # `f4d0dec`).
        ("LIFECYCLE_CLAIM_LEASE_SECONDS_IMPLEMENT", 7800),
    ],
)
# `asked` is the override as a MULTIPLE of the computed lease, so one case
# list covers both variables; None means unset, a string means unparseable.
@pytest.mark.parametrize(
    ("asked", "factor"),
    [(None, 1.0), (0.5, 1.0), (0.999, 1.0), (1.0, 1.0), (2.0, 2.0), ("junk", 1.0)],
)
def test_a_claim_lease_override_can_only_lengthen(
    monkeypatch: pytest.MonkeyPatch,
    env_var: str,
    computed: int,
    asked: float | str | None,
    factor: float,
) -> None:
    """The hazard the commented-out `.env.example` lines documented, closed in
    code: a lease shorter than the run it guards expires under its own attempt
    and comes back from the push-site check as CLAIM_UNCLAIMED, standing a
    valid attempt down. An operator may hold a claim LONGER — that only costs
    a slower takeover after a crash — so a larger value is honoured and a
    smaller one is refused with a log line (claude P3 on `b362b5e`)."""
    from datetime import timedelta

    from orchestrator.run_implementer import _claim_lease_seconds

    if asked is None:
        monkeypatch.setenv(env_var, "")
    elif isinstance(asked, str):
        monkeypatch.setenv(env_var, asked)
    else:
        monkeypatch.setenv(env_var, str(int(computed * asked)))
    assert (
        _claim_lease_seconds(env_var, timedelta(seconds=computed))
        == int(computed * factor)
    )


@pytest.mark.parametrize(
    ("state", "expected"),
    [("fenced", claim_module.EVENT_FENCED), ("expired", claim_module.EVENT_EXPIRED)],
)
def test_a_2xx_release_reports_what_happened_to_the_claim(
    monkeypatch: pytest.MonkeyPatch, state: str, expected: str
) -> None:
    """What happened TO THE CLAIM outranks what the call asked for, and the
    release arm's own comment says so. It was only true for `expired`:
    `CLAIM_FENCED` is a 409 envelope code, so a 2xx body reporting
    `state: "fenced"` verdicts as CLAIM_UNCLAIMED — `fenced` is in
    FREE_CLAIM_STATES — and the release arm logged `released` for a claim the
    store had fenced, the one direction this log must never be wrong in
    (agy P3 on `75e1285`)."""
    lines: list[str] = []
    monkeypatch.setattr(claim_module, "_emit", lambda *a, **kw: lines.append(a[0]))
    c = _client(
        monkeypatch,
        lambda req: _FakeResponse(json.dumps(_claim(ME, state=state)).encode(), status=200),
    )
    c.release("c1", ENTITY, PHASE, 0, ME, "attempt-1", reason="done")
    assert lines == [expected], lines


def test_a_recordless_outcome_still_logs_the_claim_id_the_call_carried(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The shapes that reach `_emit_for` most often carry no record at all: a
    `204` release, a `{"status": "released"}` release, and the recordless
    `2xx` renew `b362b5e` deliberately made a first-class success. Deriving
    the logged id solely from the record logged `claim=` empty for all three,
    so an operator grepping `lifecycle-claim:` for one id found the
    `acquired` line and not the `released` line that closes it — although
    every one of these routes is ADDRESSED by claim id and was given one
    (claude P3 on `61be855`)."""
    seen: list[tuple[str, str]] = []
    monkeypatch.setattr(claim_module, "_emit", lambda *a, **kw: seen.append((a[0], a[7])))

    released_204 = _client(monkeypatch, lambda req: _FakeResponse(b"", status=204))
    released_204.release("c-204", ENTITY, PHASE, 0, ME, "attempt-1", reason="done")

    released_body = _client(
        monkeypatch, lambda req: _FakeResponse(b'{"status": "released"}', status=200)
    )
    released_body.release("c-body", ENTITY, PHASE, 0, ME, "attempt-1", reason="done")

    renewed = _client(monkeypatch, lambda req: _FakeResponse(b'{"renewed": true}', status=200))
    renewed.renew("c-renew", ENTITY, PHASE, 0, "sha-a", ME, "attempt-1", lease_seconds=60)

    assert seen == [
        (claim_module.EVENT_RELEASED, "c-204"),
        (claim_module.EVENT_RELEASED, "c-body"),
        (claim_module.EVENT_RENEWED, "c-renew"),
    ], seen


def test_the_record_outranks_the_asked_for_claim_id(monkeypatch: pytest.MonkeyPatch) -> None:
    """The fallback is a fallback. When the store answers with a full record,
    the id it reports is what the claim IS, and that is what gets logged even
    if the call addressed a different one — the same "say what the store did,
    not what the call asked for" rule the release arm was corrected to
    twice."""
    seen: list[tuple[str, str]] = []
    monkeypatch.setattr(claim_module, "_emit", lambda *a, **kw: seen.append((a[0], a[7])))
    c = _client(
        monkeypatch,
        lambda req: _FakeResponse(json.dumps(_claim(ME, claim_id="c-store")).encode(), status=200),
    )
    c.release("c-asked", ENTITY, PHASE, 0, ME, "attempt-1", reason="done")
    assert seen == [(claim_module.EVENT_RELEASED, "c-store")], seen
