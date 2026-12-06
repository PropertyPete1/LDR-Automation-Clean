#!/usr/bin/env python3
"""Run the currently approved live Follow Up Boss automation.

Approved live scope as of 2026-06-03:
- Phase 1 daily internal agent reminder digests.
- Phase 2 customer pond nurture emails every configured cadence period.
- Phase 2 20+ day stale-agent reassignment to Lead Pond.
- Phase 2 daily summary email to Peter.

Explicitly out of scope:
- SMS/texting.
- New-lead 30/60-minute warning or reassignment workflow.
"""
from __future__ import annotations

import argparse
import os
from pathlib import Path


def load_dotenv(path: str = '.env') -> None:
    env_path = Path(path)
    if not env_path.exists():
        return
    for raw_line in env_path.read_text(errors='ignore').splitlines():
        line = raw_line.strip()
        if not line or line.startswith('#') or '=' not in line:
            continue
        key, value = line.split('=', 1)
        key = key.strip()
        value = value.strip().strip('"').strip("'")
        if value.startswith('${') and value.endswith('}'):
            value = os.environ.get(value[2:-1], value)
        os.environ[key] = value


def main() -> int:
    parser = argparse.ArgumentParser(description='Run approved daily FUB automation: Phase 1 + approved Phase 2.')
    parser.add_argument('--dry-run', action='store_true', help='Force dry-run mode regardless of .env')
    args = parser.parse_args()

    load_dotenv()
    if args.dry_run:
        os.environ['DRY_RUN'] = 'true'
    os.environ['FUB_DISABLE_SCHEDULER'] = 'true'

    # The telemetry write is in a finally so a run that dies partway still
    # reports what it managed to do. LIFESTYLE judges freshness from
    # last_run_iso, and a crashed run leaving yesterday's numbers on THE FLOOR
    # looks exactly like a healthy quiet day.
    try:
        return run_automation()
    finally:
        write_run_telemetry()


def write_run_telemetry() -> None:
    """Publish status/daily_stats.json + status/activity_log.json.

    Read-only over the audit DB and non-fatal by design: a reporting failure
    must never change this script's exit code, because that exit code gates a
    real email run.
    """
    try:
        # Absolute `src.` form, matching run_automation()'s import. The bare
        # `fub_automation.` form does NOT resolve from this script — src/ is
        # not on sys.path here — and it fails inside an `except` that only
        # prints, so the mistake is invisible. See tests/test_import_paths.py.
        from src.fub_automation.telemetry import STATUS_DIRNAME, write_status

        db_path = os.environ.get('DATABASE_PATH', 'data/fub_automation.sqlite3')
        if not Path(db_path).exists():
            print(f'  [telemetry] No audit DB at {db_path} — nothing to report')
            return

        # status/ lives at the repo root; this script sits one level down.
        #
        # TELEMETRY_STATUS_DIR overrides that, and CI sets it to a runner temp
        # path on purpose. status/ is a TRACKED path on main, so writing it here
        # would leave a modified tracked file in the checkout — which is what
        # stopped `git checkout state` in the state-sync push step on
        # 2026-08-11 and cost a day of persisted audit rows. That push no longer
        # switches branches at all (#9), so a dirty tree can no longer break
        # persistence; the override stays because the publish step owns what
        # lands in status/ and should not be racing this write. Local and cron
        # runs keep the default, where dirtying a checkout costs nothing.
        status_dir = Path(
            os.environ.get('TELEMETRY_STATUS_DIR')
            or Path(__file__).resolve().parent.parent / STATUS_DIRNAME
        )
        written = write_status(db_path, str(status_dir))
        stats = written['daily_stats']
        print(
            '  [telemetry] {date}: {emails_sent} emails ({seller_drips_sent} seller drips), '
            '{replies_needed} awaiting reply, {leads_scored} leads scored'.format(**stats)
        )
    except Exception as exc:  # noqa: BLE001
        print(f'Warning: telemetry write failed: {exc}')


def run_automation() -> int:
    from src.fub_automation.main import AuditDB, FollowUpBossClient, RuleEngine, Rules, Settings

    settings = Settings.from_env()
    rules = Rules.load(settings.rules_path)

    if not rules.agent_reminder_emails_enabled:
        print('Safety check failed: Phase 1 agent reminders are disabled. No action taken.')
        return 2
    if not rules.customer_reengagement_emails_enabled:
        print('Safety check failed: Phase 2 customer pond nurture emails are disabled. No action taken.')
        return 2
    if not rules.stale_agent_no_note_reassignment_enabled:
        print('Safety check failed: Phase 2 stale-agent reassignment is disabled. No action taken.')
        return 2
    if rules.sms_outreach_enabled:
        print('Safety check failed: SMS outreach is enabled. No action taken.')
        return 2
    # Allowed new-lead warning and reassignment workflow live as approved by owner on June 4, 2026.
    # if rules.new_lead_warning_enabled or rules.new_lead_reassignment_enabled:
    #     print('Safety check failed: new-lead warning/reassignment flags are enabled. No action taken.')
    #     return 2
    # rules.customer_nurture_log_note_enabled is no longer a safety failure since Peter requested notes on EVERYTHING by default.
    if not settings.fub_api_key:
        print('Safety check failed: FUB_API_KEY is missing. No action taken.')
        return 2
    if not settings.dry_run and not all([settings.smtp_host, settings.smtp_user, settings.smtp_password, settings.email_from]):
        print('Safety check failed: SMTP settings are incomplete for live sending. No action taken.')
        return 2

    db = AuditDB(settings.database_path)

    # ── Guard: exit immediately if a completed daily_run already exists for today ──────────
    if not settings.dry_run:
        import datetime as _dt
        from zoneinfo import ZoneInfo
        _ct = ZoneInfo('America/Chicago')
        _local_today_start = _dt.datetime.now(_ct).replace(hour=0, minute=0, second=0, microsecond=0)
        _utc_today_start = _local_today_start.astimezone(_dt.timezone.utc)
        _today_rows = db.recent_audit_rows(['pond_nurture'], _utc_today_start)
        _sent_today = sum(1 for r in _today_rows if r.get('status') == 'sent')
        if _sent_today > 0:
            print(
                f'GUARD: Daily pond nurture already completed today ({_sent_today} emails sent). '
                f'Exiting to prevent duplicate sends.'
            )
            # CRITICAL: Still ping healthcheck and post observation on legitimate dedup exit.
            # Without this, a successful "already ran" exit looks like a crash to monitoring.
            _post_dashboard_observation(db, settings)
            _ping_healthcheck_daily()
            return 0

    fub = FollowUpBossClient(settings)
    engine = RuleEngine(settings, rules, fub, db)
    print(
        'Running approved daily automation. '
        f'dry_run={settings.dry_run}; '
        f'email_cap={rules.phase2_max_customer_emails_per_run}; '
        f'reassignment_cap={rules.phase2_max_reassignments_per_run}'
    )
    # ── DISABLED: Daily deals/captions/videos email content removed (replaced by Power Queue) ──
    # The video generation, PDF deal sheets, and social media captions are no longer sent
    # to agents in the clock-in email. Power Queue handles all lead engagement now.
    # (The video/CDN generation block that lived here was removed 2026-08-26 — it was
    # disabled behind `if False` since 2026-06-25 and targeted the retired /home/ubuntu VM.)

    # Wall clock for the runtime guardrail. The ramp must be able to see that a
    # run is creeping toward the workflow's timeout-minutes, and nothing inside
    # the job can read GitHub's own run duration.
    import time as _time

    _run_started = _time.monotonic()

    # Weekly ramp evaluation, before any sending, so today's cap reflects the
    # decision made from last week's guardrails.
    try:
        # Absolute `src.` form, matching run_automation() above. The bare
        # `fub_automation.` form does not resolve from this script and every
        # daily run since the ramp shipped died right here — see line 65.
        from src.fub_automation.ramp import maybe_advance as _maybe_advance

        with db.connect() as _con:
            _ramp = _maybe_advance(_con)
        if _ramp["advanced"]:
            print(f"[ramp] Advanced to step {_ramp['step_index'] + 1} — cap now {_ramp['cap']}/day")
        elif _ramp["holding"]:
            print(f"[ramp] HELD at cap {_ramp['cap']}/day — {_ramp['hold_reason']}")
        else:
            print(f"[ramp] Cap {_ramp['cap']}/day ({_ramp['interval_note']})")
    except Exception as _ramp_exc:  # noqa: BLE001
        print(f"Warning: ramp evaluation failed, cap falls back to rules.yaml: {_ramp_exc}")

    # Replies FIRST, before any scan below can send (2026-11-08). An emailed
    # UNSUBSCRIBE becomes the trash + tags + opt-out ledger row that every
    # sender's is_excluded() checks only when one of these scans reads it.
    # Reply Detection's own */10 schedule is not a guarantee: on 2026-11-08
    # GitHub created its runs 4.5 to 7 hours apart (08:05, 15:08, 19:40 UTC),
    # and this run used to read replies only after every sending scan, so a
    # typed unsubscribe could sit unread through a day's sends. Only the pond
    # path re-checks inbound mail at send time (_check_incoming_opt_out);
    # seller, closed, long-term and agent emails rely on these two scans.
    # Moved, not duplicated: each still runs exactly once per daily run.
    engine.scan_reply_detection()  # Reply detection: tag + alert for leads that replied to bot emails
    # Replies to OLD threads. The scan above only watches leads emailed in the
    # last 7 days; this walks every lead FUB says was updated in the last 2
    # days — any inbound bumps `updated` — so a reply to a month-old thread
    # (Joe Muñoz, 2026-08-22) is caught within a day instead of never.
    engine.scan_wide_reply_sweep()
    engine.scan_all_leads_for_disqualification()  # Reply Intent Handler: auto-trash relocated/bought-elsewhere leads (ALL leads)
    engine.scan_pond_responses_for_intent()
    engine.scan_stale_agent_no_note_reassignment()
    engine.scan_stale_leads()
    engine.scan_seller_nurture()  # Seller nurture track: 5-email sequence for "Seller Lead" tagged pond leads
    engine.scan_recruiting_track()  # Recruiting track: one email every 3 weeks to recruiting-source agents (never leads)
    engine.scan_agent_followup()
    engine.scan_untouched_assignments()  # Assignment safety net: 24h+ untouched agent assignments (task + note + summary section)
    # Backup sweep. Primary discovery is the 5-minute speed-to-lead job
    # (run_speed_to_lead_check.py); this catches anything an intraday run missed
    # — cancelled job, Actions outage, FUB 5xx.
    #
    # 2026-12-05: the overlap was NOT free. This run works from the state DB it
    # pulled when it started, often 20+ minutes earlier, so a hand-off the
    # 5-minute job had already handled looked new here and the agent got the
    # "new lead" email twice (Pegge, David KC, 2:08 and 2:22 PM). The backup now
    # runs only when the 5-minute job is NOT live; when it is, it owns every
    # speed-to-lead email.
    if speed_to_lead_job_is_live():
        print("Speed-to-lead backup sweep skipped: the 5-minute job is live.")
    else:
        engine.poll_new_leads()
        engine.scan_assignment_changes()  # timers for REASSIGNED leads (backup for the 5-min job)
        engine.process_new_lead_timers()
    engine.scan_new_closed_leads()  # Phase 3b: same-day congrats email when a deal closes
    engine.scan_closed_drip()  # Phase 3: quarterly check-in emails for Closed/Past Client/Sphere leads
    engine.scan_deleted_leads()  # Ghost sweep: drop needs-reply/watch/timer rows whose FUB record is gone
    engine.send_phase2_daily_summary()
    
    # Auto-refresh the dashboard data. refresh_dashboard.sh now lives in this
    # repo (it used to exist only on the retired Cloud Computer), so this runs
    # in GitHub Actions too — the exists() check is a leftover guard, not a
    # host discriminator.
    refresh_script = Path(os.environ.get('AUTO_DIR', str(Path(__file__).resolve().parent))) / 'refresh_dashboard.sh'
    if refresh_script.exists() and not settings.dry_run:
        try:
            print("Auto-refreshing FUB Pond Nurture Dashboard data...")
            import subprocess
            subprocess.run([str(refresh_script)], check=True)
        except Exception as d_exc:
            print(f"Warning: Failed to auto-refresh dashboard: {d_exc}")
    else:
        print("Skipping dashboard refresh (dry-run or script not found)")
        
    print('Approved daily automation run completed.')

    # ── Record wall-clock runtime for the ramp's runtime guardrail ─────────────
    # Written even in dry-run: the guardrail cares how long the work takes, not
    # whether mail was delivered.
    try:
        from src.fub_automation.ramp import record_run_duration as _record_duration

        _elapsed_min = (_time.monotonic() - _run_started) / 60.0
        with db.connect() as _con:
            _record_duration(_con, _elapsed_min)
        print(f'  [ramp] Run duration recorded: {_elapsed_min:.1f} min')
    except Exception as _dur_exc:  # noqa: BLE001
        print(f'Warning: could not record run duration: {_dur_exc}')

    # ── Post observation to FUB Nurture Dashboard ───────────────────────────────
    _post_dashboard_observation(db, settings)

    # ── Dead-Man's Switch: Ping healthchecks.io on success ─────────────────
    if not settings.dry_run:
        _ping_healthcheck_daily()
    else:
        print('  [healthcheck] Skipped in DRY_RUN mode')

    return 0


def _post_dashboard_observation(db, settings) -> None:
    """Post pond nurture run results to the FUB Nurture Dashboard's bot_observations.

    Uses the /api/external/write-observation endpoint, authenticated via FUB_API_KEY.
    Reads today's audit rows to compute sent/skipped/suppressed/error counts.
    Non-fatal: failures are logged but never crash the run.
    """
    import json as _json
    import datetime as _dt
    import requests as _req

    dashboard_url = os.environ.get('FUB_NURTURE_DASHBOARD_URL', 'https://fub-nurture-phfprjui.manus.space')
    fub_api_key = settings.fub_api_key
    if not fub_api_key:
        print('  [dashboard-obs] No FUB_API_KEY — skipping observation post')
        return

    endpoint = f"{dashboard_url.rstrip('/')}/api/external/write-observation"

    # Compute today's pond nurture stats from the audit DB
    try:
        from zoneinfo import ZoneInfo
        ct = ZoneInfo('America/Chicago')
        local_today_start = _dt.datetime.now(ct).replace(hour=0, minute=0, second=0, microsecond=0)
        utc_today_start = local_today_start.astimezone(_dt.timezone.utc)
        rows = db.recent_audit_rows(['pond_nurture'], utc_today_start)
        sent = sum(1 for r in rows if r.get('status') == 'sent')
        dry_run_sent = sum(1 for r in rows if r.get('status') == 'dry_run_sent')
        skipped = sum(1 for r in rows if r.get('status') == 'skipped')
        suppressed = sum(1 for r in rows if r.get('status') == 'suppressed')
        errors = sum(1 for r in rows if r.get('status') == 'error')
    except Exception as e:
        print(f'  [dashboard-obs] Failed to read audit DB: {e}')
        sent = dry_run_sent = skipped = suppressed = errors = 0

    dry_prefix = '[DRY RUN] ' if settings.dry_run else ''
    total_processed = sent + dry_run_sent
    severity = 'info' if errors == 0 else ('warning' if total_processed > 0 else 'error')
    if dry_run_sent > 0:
        message = f"{dry_prefix}Pond nurture complete: {dry_run_sent} dry-run emails (not actually sent), {skipped} skipped, {suppressed} suppressed, {errors} errors"
    else:
        message = f"{dry_prefix}Pond nurture complete: {sent} emails sent, {skipped} skipped, {suppressed} suppressed, {errors} errors"

    payload = {
        'source': 'pond_nurture',
        'severity': severity,
        'category': 'daily_run',
        'message': message[:255],
        'detail': _json.dumps({
            'sent': sent,
            'dry_run_sent': dry_run_sent,
            'skipped': skipped,
            'suppressed': suppressed,
            'errors': errors,
            'dry_run': settings.dry_run,
            'runner': 'github_actions',
            'cap': getattr(settings, 'phase2_max_customer_emails_per_run', None),
        }),
        'autoFixable': False,
        'runId': f"gh-pond-{_dt.datetime.now(_dt.timezone.utc).strftime('%Y%m%d-%H%M%S')}",
    }

    try:
        resp = _req.post(
            endpoint,
            json=payload,
            headers={'Authorization': f'Bearer {fub_api_key}', 'Content-Type': 'application/json'},
            timeout=15,
        )
        if resp.status_code == 200:
            print(f'  [dashboard-obs] Posted observation: {message}')
        else:
            print(f'  [dashboard-obs] POST failed ({resp.status_code}): {resp.text[:200]}')
    except Exception as e:
        print(f'  [dashboard-obs] POST error: {e}')


def speed_to_lead_job_is_live(max_age_minutes: int = 20) -> bool:
    """True when the 5-minute speed-to-lead workflow finished a successful run
    in the last `max_age_minutes`, checked right now through the GitHub API.
    Any doubt (no token, API error, nothing recent) returns False, so the
    backup sweep still runs during a real outage."""
    import datetime as _dt
    import json as _json
    import urllib.request as _req

    token = os.environ.get("GITHUB_TOKEN") or os.environ.get("GH_TOKEN")
    repo = os.environ.get("GITHUB_REPOSITORY")
    if not token or not repo:
        return False
    url = (f"https://api.github.com/repos/{repo}/actions/workflows/speed-to-lead.yml/runs"
           "?status=success&per_page=1")
    try:
        request = _req.Request(url, headers={"Authorization": f"Bearer {token}",
                                             "Accept": "application/vnd.github+json"})
        with _req.urlopen(request, timeout=20) as resp:
            runs = _json.load(resp).get("workflow_runs") or []
        if not runs:
            return False
        finished = _dt.datetime.fromisoformat(str(runs[0]["updated_at"]).replace("Z", "+00:00"))
        age = _dt.datetime.now(_dt.timezone.utc) - finished
        return age <= _dt.timedelta(minutes=max_age_minutes)
    except Exception as exc:  # noqa: BLE001
        print(f"Speed-to-lead liveness check failed ({exc}); running the backup sweep.")
        return False


def _ping_healthcheck_daily() -> None:
    """Ping healthchecks.io dead-man's switch for the daily automation run.

    Simple GET to the configured UUID-based ping URL. Failures are logged but
    never crash the run.
    """
    import json as _json
    import requests as _req
    hc_path = Path(os.environ.get('AUTO_DIR', str(Path(__file__).resolve().parent))) / 'config' / 'healthchecks.json'
    if not hc_path.exists():
        print('  [healthcheck] config not found — skipping ping')
        return
    try:
        hc_config = _json.loads(hc_path.read_text())
        check_cfg = hc_config.get('daily_automation', {})
        url = check_cfg.get('ping_url', '')
        if not url:
            print('  [healthcheck] No ping_url for daily_automation')
            return
        resp = _req.get(url, timeout=10)
        print(f'  [healthcheck] Pinged daily_automation: {resp.status_code} {resp.text.strip()}')
    except Exception as e:
        print(f'  [healthcheck] Ping failed: {e}')


if __name__ == '__main__':
    raise SystemExit(main())
