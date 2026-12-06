"""Daily automation's speed-to-lead backup sweep runs only when the 5-minute
job is not live (owner-reported duplicate, 2026-12-05: Pegge got the David KC
"new lead" email at 2:08 from the 5-minute job and again at 2:22 from the daily
run, which was working from a state DB pulled 25 minutes earlier)."""
from __future__ import annotations

import datetime as dt
import io
import json
import sys
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))
import run_approved_daily_automation as daily  # noqa: E402


def _fake_urlopen(updated_at):
    class _Resp(io.BytesIO):
        def __enter__(self):
            return self

        def __exit__(self, *a):
            return False

    def opener(request, timeout=20):
        body = {"workflow_runs": [{"updated_at": updated_at}] if updated_at else []}
        return _Resp(json.dumps(body).encode())
    return opener


@pytest.fixture()
def env(monkeypatch):
    monkeypatch.setenv("GITHUB_TOKEN", "t")
    monkeypatch.setenv("GITHUB_REPOSITORY", "owner/repo")


def _iso(minutes_ago):
    return (dt.datetime.now(dt.timezone.utc) - dt.timedelta(minutes=minutes_ago)).isoformat().replace("+00:00", "Z")


def test_live_when_the_5_minute_job_succeeded_recently(env, monkeypatch):
    monkeypatch.setattr("urllib.request.urlopen", _fake_urlopen(_iso(4)))
    assert daily.speed_to_lead_job_is_live() is True


def test_not_live_when_its_last_success_is_old(env, monkeypatch):
    monkeypatch.setattr("urllib.request.urlopen", _fake_urlopen(_iso(45)))
    assert daily.speed_to_lead_job_is_live() is False


def test_any_doubt_runs_the_backup(env, monkeypatch):
    def boom(*a, **k):
        raise OSError("api down")
    monkeypatch.setattr("urllib.request.urlopen", boom)
    assert daily.speed_to_lead_job_is_live() is False
    monkeypatch.setattr("urllib.request.urlopen", _fake_urlopen(None))
    assert daily.speed_to_lead_job_is_live() is False


def test_no_token_runs_the_backup(monkeypatch):
    monkeypatch.delenv("GITHUB_TOKEN", raising=False)
    monkeypatch.delenv("GH_TOKEN", raising=False)
    assert daily.speed_to_lead_job_is_live() is False


def test_the_sweep_is_gated_and_the_workflow_can_read_actions():
    src = (ROOT / "run_approved_daily_automation.py").read_text()
    gate = src.index("if speed_to_lead_job_is_live():")
    assert gate < src.index("engine.poll_new_leads()")
    wf = (ROOT.parent / ".github/workflows/daily-automation.yml").read_text()
    assert "actions: read" in wf and "GITHUB_TOKEN: ${{ secrets.GITHUB_TOKEN }}" in wf
