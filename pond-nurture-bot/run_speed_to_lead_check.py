#!/usr/bin/env python3
"""
Lightweight speed-to-lead intraday checker.

Runs every 5 minutes during business hours (10am–7pm CT) via GitHub Actions.
Discovers newly assigned leads, then processes new_lead_timers — no pond
nurture, no agent digests, no reassignment sweeps beyond the timers themselves.

Discovery lives here, not only in the daily run. poll_new_leads() used to be
called from run_approved_daily_automation.py alone, so a lead assigned at
10:05am was not even *seen* until the next morning's sweep: the 30/60-minute
timers it drives could not fire, because no timer existed. The daily call stays
as a backup sweep for anything an intraday run missed (job cancelled, outage).

This script is intentionally minimal so it completes in under 30 seconds.
Polling adds one paginated GET /people per run.
"""

from __future__ import annotations
import os
import sys
import datetime
import logging
from pathlib import Path
from zoneinfo import ZoneInfo

# ---------------------------------------------------------------------------
# Logging
# ---------------------------------------------------------------------------
_log_handlers = [logging.StreamHandler(sys.stdout)]
_log_file = Path(os.environ.get("AUTO_DIR", str(Path(__file__).resolve().parent))) / "speed_to_lead.log"
try:
    _log_handlers.append(logging.FileHandler(str(_log_file), mode="a"))
except OSError:
    pass  # GH Actions: skip file logging if dir doesn't exist
logging.basicConfig(
    level=logging.INFO,
    format="%(asctime)s [speed-to-lead] %(levelname)s %(message)s",
    handlers=_log_handlers,
)
LOGGER = logging.getLogger("speed_to_lead")


# ---------------------------------------------------------------------------
# .env loader (same as daily automation)
# ---------------------------------------------------------------------------
def load_dotenv(path: str = ".env") -> None:
    env_path = Path(path)
    if not env_path.exists():
        return
    for raw_line in env_path.read_text(errors="ignore").splitlines():
        line = raw_line.strip()
        if not line or line.startswith("#") or "=" not in line:
            continue
        key, value = line.split("=", 1)
        key = key.strip()
        value = value.strip().strip('"').strip("'")
        os.environ.setdefault(key, value)


# ---------------------------------------------------------------------------
# Main
# ---------------------------------------------------------------------------
def main() -> int:
    CT = ZoneInfo("America/Chicago")
    now_ct = datetime.datetime.now(CT)
    hour = now_ct.hour

    # Timers only run during business hours: 10am–7pm CT (10–19), matching
    # business_hours_start/end in config/rules.yaml. The website call-calendar
    # sync below runs on every run, 24/7, before this gate is applied.
    in_hours = 10 <= hour < 19

    load_dotenv()

    # Support DRY_RUN from env (GitHub Actions sets this)
    if os.environ.get("DRY_RUN", "").lower() not in {"1", "true", "yes"}:
        pass  # normal mode
    else:
        LOGGER.info("DRY_RUN mode — will log actions without writing to FUB")

    # Disable the APScheduler background scheduler (we run inline, not as a daemon)
    os.environ["FUB_DISABLE_SCHEDULER"] = "true"

    sys.path.insert(0, os.path.join(os.path.dirname(__file__), "src"))

    try:
        from src.fub_automation.main import AuditDB, FollowUpBossClient, RuleEngine, Rules, Settings
    except ModuleNotFoundError:
        from fub_automation.main import AuditDB, FollowUpBossClient, RuleEngine, Rules, Settings

    settings = Settings.from_env()
    if not settings.fub_api_key:
        LOGGER.error("FUB_API_KEY is missing — aborting.")
        return 1 if in_hours else 0

    db = AuditDB(settings.database_path)
    fub = FollowUpBossClient(settings)

    # Website call times follow the lead to whoever holds it now (Laila's
    # round-robin hand-offs included). 24/7 and independent of the timer
    # switches, so neither a late hand-off nor timers being off can strand a
    # call on the wrong calendar. Never blocks the timers.
    try:
        try:
            from src.fub_automation.call_calendar import sync_website_call_appointments
        except ModuleNotFoundError:
            from fub_automation.call_calendar import sync_website_call_appointments
        sync_website_call_appointments(fub, db)
    except Exception as exc:  # noqa: BLE001
        LOGGER.error("Call calendar sync failed: %s", exc)

    if not in_hours:
        LOGGER.info("Outside business hours (%s CT) — timers skipped.", now_ct.strftime("%H:%M"))
        return 0

    LOGGER.info("Speed-to-lead check starting at %s CT", now_ct.strftime("%H:%M:%S"))

    rules = Rules.load(settings.rules_path)

    # Safety: only proceed if speed-to-lead is enabled in rules.yaml
    if not rules.new_lead_warning_enabled and not rules.new_lead_reassignment_enabled:
        LOGGER.info("Speed-to-lead disabled in rules.yaml — skipping.")
        return 0

    engine = RuleEngine(settings, rules, fub, db)

    # Resolve the team lead up front so every run's log says whether her
    # hand-offs arm and who missed leads return to (an unresolved team lead
    # logs an ERROR and the rules fall back to the owner).
    try:
        engine.team_lead_user()
    except Exception as exc:  # noqa: BLE001 — never block the timers
        LOGGER.error("Team lead lookup failed: %s", exc)

    # Discovery first: a lead found on this pass gets its timer created and then
    # evaluated in the same run, instead of waiting for the next one.
    #
    # Polling is deliberately NOT inside the timer try-block. It is the newer,
    # network-heavier half of the job; a failure here must not stop the half
    # that actually warns and reassigns. The run still exits non-zero (below) so
    # the dead-man's switch sees it.
    poll_failed = False
    try:
        engine.poll_new_leads()
    except Exception as exc:
        poll_failed = True
        LOGGER.error("New-lead polling failed: %s", exc, exc_info=True)

    # Assignment diffs: timers for leads REASSIGNED to an agent, which
    # poll_new_leads (created-in-24h only) can never see. Isolated like the
    # poll — a failure here must not stop the timer processing below.
    try:
        engine.scan_assignment_changes()
    except Exception as exc:
        poll_failed = True
        LOGGER.error("Assignment-change scan failed: %s", exc, exc_info=True)

    try:
        engine.process_new_lead_timers()
        LOGGER.info("Speed-to-lead check complete at %s CT", datetime.datetime.now(CT).strftime("%H:%M:%S"))
    except Exception as exc:
        LOGGER.error("Speed-to-lead check failed: %s", exc, exc_info=True)
        # Mark the switch DOWN immediately rather than waiting for the grace
        # period — this job drives the 30/60-minute lead-response timers.
        _ping_healthcheck("speed_to_lead", fail=True)
        return 1

    if poll_failed:
        _ping_healthcheck("speed_to_lead", fail=True)
        return 1

    _ping_healthcheck("speed_to_lead")
    return 0


def _ping_healthcheck(check: str, *, fail: bool = False) -> None:
    """Dead-man's switch ping. No-op unless the check's env var is set."""
    try:
        from fub_automation.healthcheck import ping
        ping(check, fail=fail)
    except Exception as exc:  # noqa: BLE001 — monitoring must never break the run
        LOGGER.warning("healthcheck ping skipped: %s", exc)


if __name__ == "__main__":
    sys.exit(main())
