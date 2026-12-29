from ttq.services import cloud, jobs


def test_cloud_cycle_runs_every_step_in_order(monkeypatch):
    calls = []
    monkeypatch.setattr(jobs, "run_job", lambda name, fn, *a, **k: calls.append(name) or {"ok": True})
    out = cloud.cloud_cycle(120)
    assert calls == ["cloud_history", "cloud_window", "price_replies", "picks", "ingest_results", "retrain", "predict_scan", "settle", "picks", "self_check", "weekly_summary", "market_status", "db_size", "health", "recent_picks", "edge_audit"]
    assert set(out) == {"history", "window", "replies", "picks_early", "results", "retrain", "predict", "settle", "picks", "self_check", "weekly_summary", "released_while_waiting", "market", "db_size", "health", "recent_picks", "edge_audit"}


def test_cloud_window_sets_two_hour_lookahead(db):
    from ttq.services.app_settings import get_setting
    captured = {}
    def fake_run(name, fn, *a, **k):
        if name == "cloud_window":
            captured["r"] = fn(db)
        return {}
    import pytest
    mp = pytest.MonkeyPatch(); mp.setattr(jobs, "run_job", fake_run)
    try:
        cloud.cloud_cycle(120)
    finally:
        mp.undo()
    cfg = get_setting(db, "alerts")
    assert (cfg["picks_min_minutes"], cfg["picks_max_minutes"]) == (10, 120)


def test_hold_releases_picks_every_minute(monkeypatch):
    calls = []
    monkeypatch.setattr(jobs, "run_job", lambda name, fn, *a, **k: calls.append(name) or {"sent": 1})
    t = [0.0]
    def sleep(s):
        t[0] += s
    out = cloud.cloud_cycle(35, hold_minutes=8, sleep=sleep, clock=lambda: t[0])
    extra = calls[11:-5]                    # after the normal cycle: replies + picks each minute
    assert set(extra) == {"price_replies", "picks"} and extra.count("picks") == 7
    assert out["released_while_waiting"] == 7 and t[0] <= 8 * 60


def test_health_flags_repeated_failures(db, monkeypatch):
    from ttq.core.timeutil import utcnow
    from ttq.models import JobRun
    for _ in range(3):
        db.add(JobRun(job="picks", ok=False, started_at=utcnow()))
    db.flush()
    sent = []
    monkeypatch.setattr("ttq.services.alerts._send_telegram", lambda t, b: sent.append(b) or True)
    r = cloud.health_check(db)
    assert "picks failed 3x in the last hour" in r["problems"] and r.get("alerted")
    assert not cloud.health_check(db).get("alerted")          # at most every 6 hours
