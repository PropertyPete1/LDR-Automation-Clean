"""AI account outages stop the pond loop instead of erroring lead by lead.

2026-12-04: the Anthropic credit balance ran out after 145 sends. The rest of
that run (407 leads) and all of 2026-12-05 (805 leads, 0 sent) each made a
failed API call, got logged as a per-lead 'error', and the ramp read those
as a 61.4% bounce/failure rate. These tests pin the fix.
"""
from __future__ import annotations

import datetime as dt
import json

import httpx
import pytest
from anthropic import AuthenticationError, BadRequestError

from fub_automation import ramp

UTC = dt.timezone.utc
CREDIT_MSG = (
    "Error code: 400 - {'type': 'error', 'error': {'type': 'invalid_request_error', "
    "'message': 'Your credit balance is too low to access the Anthropic API. "
    "Please go to Plans & Billing to upgrade or purchase credits.'}}"
)


def _resp(code):
    return httpx.Response(code, request=httpx.Request("POST", "https://api.anthropic.com/v1/messages"))


def _credit_error():
    return BadRequestError(CREDIT_MSG, response=_resp(400), body=None)


def test_credit_and_key_errors_are_account_problems(m):
    assert m._llm_account_problem(_credit_error())
    assert m._llm_account_problem(AuthenticationError("bad key", response=_resp(401), body=None))


def test_an_ordinary_bad_request_is_not_an_account_problem(m):
    other = BadRequestError("max_tokens too large", response=_resp(400), body=None)
    assert m._llm_account_problem(other) is None
    assert m._llm_account_problem(ValueError("bad json")) is None


def test_llm_call_raises_unavailable_on_credit_error(m, settings, rules, monkeypatch):
    gen = m.ContentGenerator(settings, rules)

    def boom(**_):
        raise _credit_error()

    monkeypatch.setattr(gen.client.messages, "create", boom)
    with pytest.raises(m.LLMUnavailableError):
        gen._llm_call([{"role": "user", "content": "hi"}])


def test_skip_check_fails_closed_on_outage(m, settings, rules, monkeypatch):
    """'Don't skip' with the gate absent would let a send through unread."""
    gen = m.ContentGenerator(settings, rules)

    def boom(*_a, **_k):
        raise m.LLMUnavailableError("credit out")

    monkeypatch.setattr(gen, "_llm_call", boom)
    with pytest.raises(m.LLMUnavailableError):
        gen.should_skip_lead_llm({"id": 1, "firstName": "A"}, [{"body": "called, no answer"}])


def test_pond_loop_stops_on_first_outage_and_logs_once(m, engine, monkeypatch):
    people = [{"id": 9000 + i, "name": f"Lead {i}"} for i in range(6)]
    monkeypatch.setattr(engine.fub, "get_people", lambda **_: people)
    monkeypatch.setattr(engine.rules, "customer_reengagement_emails_enabled", True)
    monkeypatch.setattr(engine.rules, "pond_nurture_only", False)

    calls = []

    def candidate(person):
        calls.append(person["id"])
        if len(calls) <= 2:
            return "sent"
        raise m.LLMUnavailableError("Anthropic API credit balance is too low")

    monkeypatch.setattr(engine, "process_reengagement_candidate", candidate)
    engine.scan_stale_leads()

    assert calls == [9000, 9001, 9002], "nothing after the first outage is tried"
    rows = engine.db.recent_audit_rows(["pond_nurture"], dt.datetime(2000, 1, 1, tzinfo=UTC))
    statuses = [r["status"] for r in rows]
    assert statuses.count("llm_unavailable") == 1
    assert "error" not in statuses
    down = next(r for r in rows if r["status"] == "llm_unavailable")
    assert json.loads(down["details"])["sent_before_stop"] == 2


def test_ramp_does_not_count_credit_errors_as_mail_failures(tmp_db):
    now = dt.datetime.now(UTC)
    for _ in range(3):
        tmp_db.log("pond_nurture", "error", 1, {"error": CREDIT_MSG})
    tmp_db.log("pond_nurture", "error", 2, {"error": "SMTP 550 mailbox unavailable"})
    tmp_db.log("pond_nurture", "llm_unavailable", None, {"error": "credit out"})
    with tmp_db.connect() as con:
        n = ramp.count_bounce_ish(con, now - dt.timedelta(hours=1), now + dt.timedelta(hours=1))
    assert n == 1, "only the real send failure counts"


def test_daily_update_says_the_ai_writer_is_down(engine, monkeypatch):
    engine.db.log("pond_nurture", "llm_unavailable", None, {"error": "credit out", "sent_before_stop": 0})
    captured = {}

    def _capture(to_email, subject, body, **kwargs):
        captured["body"] = body
        captured["html"] = kwargs.get("html_body", "")

    monkeypatch.setattr(engine.email, "send", _capture)
    engine.send_phase2_daily_summary()
    assert "POND EMAILS STOPPED" in captured["body"]
    assert "POND EMAILS STOPPED" in captured["html"]
