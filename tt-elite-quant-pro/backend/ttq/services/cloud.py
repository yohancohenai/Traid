"""One complete bot cycle for scheduled cloud runs (GitHub Actions): no worker process, no laptop.

Each run: fetch results (first run downloads the full history), retrain if due, predict upcoming matches, settle,
then send conditional picks for every match starting within the look-ahead window. Picks are remembered in the
database (app_settings["picks_sent"]), which the workflow saves between runs, so no match is sent twice.
"""
import logging
import time

from sqlalchemy import func, select

from ttq.models import Tournament
from ttq.services import jobs, modeling, monitoring
from ttq.services.app_settings import get_setting, set_setting

log = logging.getLogger(__name__)


def cloud_cycle(window_minutes: int = 35, min_minutes: int = 10, hold_minutes: float = 0, max_interval: float = 0.26, min_prob: float = 0.60, sleep=time.sleep,
                clock=time.monotonic) -> dict:
    """window_minutes is the lead time: a pick is released when its match is at most this far away, so picks arrive
    one at a time, each about `window_minutes` before its start. With hold_minutes > 0 the run stays alive and checks
    every minute, releasing each pick as its match reaches the lead time."""
    started = clock()
    out: dict = {}

    def first_run(db):
        n = db.scalar(select(func.count(Tournament.id)).where(Tournament.source_key == "ttseries"))
        return {"backfill": jobs.backfill_ttseries(1)} if not n else {"backfill": "not needed"}
    out["history"] = jobs.run_job("cloud_history", first_run)

    def window(db):
        cfg = get_setting(db, "alerts")
        want = {"picks_min_minutes": min_minutes, "picks_max_minutes": window_minutes, "picks_max_interval": max_interval}
        if "picks_min_prob" not in cfg:      # afterwards the daily self-check owns the threshold
            want["picks_min_prob"] = min_prob
        if any(cfg.get(k) != v for k, v in want.items()):
            set_setting(db, "alerts", want)
        return {"window": [min_minutes, window_minutes], "max_interval": max_interval,
                "min_prob": cfg.get("picks_min_prob", min_prob)}
    out["window"] = jobs.run_job("cloud_window", window)

    def picks(db):
        from ttq.services.targets import picks_job
        return picks_job(db)
    def replies(db):
        from ttq.services.price_log import poll_replies
        return poll_replies(db)
    out["replies"] = jobs.run_job("price_replies", replies)

    # Send picks from the previous run's predictions straight away, before the slower steps below.
    out["picks_early"] = jobs.run_job("picks", picks)

    out["results"] = jobs.run_job("ingest_results", jobs.ingest_results_job)

    def retrain_live(db):
        due, why = monitoring.retrain_due(db, False)
        if not due:
            return {"due": False, "why": why}
        return {"due": True, "why": why, "train": modeling.train_and_register(db, False, promote="auto")}
    out["retrain"] = jobs.run_job("retrain", retrain_live)

    out["predict"] = jobs.run_job("predict_scan", jobs.predict_scan_job)
    out["settle"] = jobs.run_job("settle", jobs.settle_job)

    out["picks"] = jobs.run_job("picks", picks)

    def learn(db):
        from ttq.services.learning import daily_self_check, prune_if_due
        return {**daily_self_check(db), "housekeeping": prune_if_due(db)}
    out["self_check"] = jobs.run_job("self_check", learn)

    def weekly(db):
        from ttq.services.summary import weekly_summary_job
        return weekly_summary_job(db)
    out["weekly_summary"] = jobs.run_job("weekly_summary", weekly)

    released = 0
    while clock() - started + 60 < hold_minutes * 60:
        sleep(60)
        jobs.run_job("price_replies", replies)
        r = jobs.run_job("picks", picks)
        released += (r or {}).get("sent", 0) if isinstance(r, dict) else 0
    out["released_while_waiting"] = released

    def market(db):
        from ttq.providers.oddspapi import sweep_status
        return sweep_status(db)
    out["market"] = jobs.run_job("market_status", market)

    def db_size(db):
        from sqlalchemy import text
        rows = db.execute(text("SELECT relname, pg_total_relation_size(relid) FROM pg_catalog.pg_statio_user_tables "
                               "ORDER BY 2 DESC LIMIT 6")).all()
        out = {r[0]: f"{r[1] / 1e6:.0f} MB" for r in rows}
        cnt = db.execute(text("SELECT is_backtest, count(*) FROM predictions GROUP BY 1")).all()
        out["prediction_rows"] = {("backtest" if b else "live"): n for b, n in cnt}
        return out
    out["db_size"] = jobs.run_job("db_size", db_size)
    out["health"] = jobs.run_job("health", health_check)

    def recent(db):
        from ttq.services.summary import recent_results
        return recent_results(db)
    out["recent_picks"] = jobs.run_job("recent_picks", recent)

    def audit(db):
        from ttq.services.summary import edge_audit
        return edge_audit(db)
    out["edge_audit"] = jobs.run_job("edge_audit", audit)
    return out


def health_check(db, now=None) -> dict:
    """Failed jobs in the last 24 h, plus a Telegram warning (at most every 6 h) if something keeps failing or
    results stop arriving, so a silent breakdown never goes unnoticed."""
    from datetime import timedelta
    from ttq.core.timeutil import utcnow
    from ttq.models import AppSetting, JobRun, Match
    now = now or utcnow()
    rows = db.execute(select(JobRun.job, func.count()).where(JobRun.ok.is_(False),
                      JobRun.started_at >= now - timedelta(hours=24)).group_by(JobRun.job)).all()
    failed = {j: n for j, n in rows}
    last_hour = dict(db.execute(select(JobRun.job, func.count()).where(JobRun.ok.is_(False),
                     JobRun.started_at >= now - timedelta(hours=1)).group_by(JobRun.job)).all())
    newest = db.scalar(select(func.max(Match.scheduled_at)).where(Match.is_demo.is_(False), Match.status == "FINISHED"))
    stale = newest is None or now - newest > timedelta(hours=3)
    problems = [f"{j} failed {n}x in the last hour" for j, n in last_hour.items() if n >= 3]
    if stale:
        problems.append("no new official results for 3+ hours")
    out = {"failed_24h": failed, "problems": problems}
    if problems:
        row = db.get(AppSetting, "health_alert_last")
        last = row.value.get("at") if row else None
        from datetime import datetime
        if not last or now - datetime.fromisoformat(last) > timedelta(hours=6):
            from ttq.services.alerts import raise_alert
            raise_alert(db, "health", "TT bot health warning", "\n".join(problems) + "\nI'll look into it.",
                        f"health:{now:%Y%m%d%H}", "WARNING", False, rate_limited=False)
            if row:
                row.value = {"at": now.isoformat()}
            else:
                db.add(AppSetting(key="health_alert_last", value={"at": now.isoformat()}))
            out["alerted"] = True
    return out
