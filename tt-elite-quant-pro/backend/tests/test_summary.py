from datetime import datetime, timedelta, timezone

from ttq.core.timeutil import utcnow
from ttq.models import Alert
from ttq.services.summary import grade, log_picks, weekly_summary_job


def _finished(f, db, winner_is_p1, days_ago=3):
    a, b = f.player(), f.player()
    m = f.match(a, b, at=utcnow() - timedelta(days=days_ago))
    m.status = "FINISHED"
    m.winner_id = m.player1_id if winner_is_p1 else m.player2_id
    db.flush()
    return m


def test_grading_at_minimum_price(f, db):
    now = utcnow()
    w, l = _finished(f, db, True), _finished(f, db, True)
    log_picks(db, [{"match_id": w.id, "side": "p1", "p": 0.6, "min_american": 135},
                   {"match_id": l.id, "side": "p2", "p": 0.5, "min_american": 120}], now=now - timedelta(days=3))
    r = grade(db, now - timedelta(days=7), now)
    assert (r["wins"], r["losses"]) == (1, 1)
    assert r["units"] == round(1.35 - 1, 2)
    assert abs(r["expected_win_rate"] - 0.55) < 1e-9


def test_pending_and_void_not_graded(f, db):
    now = utcnow()
    a, b = f.player(), f.player()
    sched = f.match(a, b, at=now + timedelta(hours=1))
    void = _finished(f, db, True); void.status = "CANCELLED"; void.winner_id = None
    log_picks(db, [{"match_id": sched.id, "side": "p1", "p": 0.6, "min_american": 110},
                   {"match_id": void.id, "side": "p1", "p": 0.6, "min_american": 110}], now=now - timedelta(hours=1))
    r = grade(db, now - timedelta(days=1), now + timedelta(minutes=1))
    assert (r["pending"], r["voids"], r["wins"] + r["losses"]) == (1, 1, 0)


def test_sent_once_per_week_on_monday(f, db, monkeypatch):
    sent = []
    monkeypatch.setattr("ttq.services.alerts._send_telegram", lambda t, b: sent.append(b) or True)
    monkeypatch.setattr("ttq.services.alerts._send_email", lambda t, b: False)
    monday = datetime(2026, 11, 30, 15, 0, tzinfo=timezone.utc)    # 10 AM ET
    assert weekly_summary_job(db, now=monday - timedelta(days=1))["sent"] is False   # Sunday
    assert weekly_summary_job(db, now=monday)["sent"] is True
    assert weekly_summary_job(db, now=monday + timedelta(minutes=30))["sent"] is False
    assert len(sent) == 1 and "Week Nov 23 - Nov 29" in sent[0]
    assert db.query(Alert).filter_by(kind="weekly_summary").count() == 1


def test_win_graded_at_hard_rock_price_when_known(f, db):
    from datetime import timedelta
    from ttq.core.timeutil import utcnow
    from ttq.services.summary import grade, log_picks
    a, b = f.player(), f.player()
    m = f.match(a, b, at=utcnow() - timedelta(hours=2))
    m.status, m.winner_id = "FINISHED", a.id
    db.flush()
    log_picks(db, [{"match_id": m.id, "side": "p1", "p": 0.6, "min_american": -180, "hr_auto_dec": 1.70}])
    g = grade(db, utcnow() - timedelta(days=1), utcnow())
    assert g["wins"] == 1 and abs(g["units"] - 0.70) < 1e-6


def test_recent_results_shows_win_loss_pending(f, db):
    from datetime import timedelta
    from ttq.core.timeutil import utcnow
    from ttq.services.summary import log_picks, recent_results
    a, b, c, d = f.player(), f.player(), f.player(), f.player()
    m1 = f.match(a, b, at=utcnow() - timedelta(hours=2)); m1.status, m1.winner_id = "FINISHED", a.id
    m2 = f.match(c, d, at=utcnow() + timedelta(hours=1))
    db.flush()
    log_picks(db, [{"match_id": m1.id, "side": "p1", "p": 0.6, "min_american": -150},
                   {"match_id": m2.id, "side": "p2", "p": 0.6, "min_american": 110}])
    res = {r["result"] for r in recent_results(db)}
    assert res == {"WIN", "pending"}


def test_pick_on_replaced_player_is_void(f, db):
    now = utcnow()
    m = _finished(f, db, True)
    log_picks(db, [{"match_id": m.id, "side": "p1", "p": 0.6, "min_american": -150}], now=now - timedelta(days=3))
    m.player1_id = f.player().id          # substitute played instead of the picked player
    m.winner_id = m.player1_id
    db.flush()
    r = grade(db, now - timedelta(days=7), now)
    assert (r["voids"], r["wins"], r["losses"]) == (1, 0, 0)


def test_edge_audit_scores_checked_prices(f, db):
    from ttq.models import AppSetting
    from ttq.services.summary import edge_audit
    w = _finished(f, db, True)          # p1 won
    l = _finished(f, db, False)         # p2 won
    db.add(AppSetting(key="market_checks", value={"items": [
        {"match_id": w.id, "sent": True, "evals": [{"v": "DraftKings Predictions", "s": "p1", "d": 1.6, "mp": 0.72,
                                                    "lo": 0.68, "c": 0.6}]},
        {"match_id": l.id, "sent": False, "reason": "DraftKings Predictions p1 -150: model 66% (+10.0%), "
                                                    "market fair -133 (-6.6%)"}]}))
    db.flush()
    r = edge_audit(db)
    assert r["matches"] == 2 and r["sides"] == 2
    assert r["by_model_minus_fair"]["+0.12..+1.00"] == {"n": 1, "win": 1.0, "units": 0.6, "roi": 0.6, "model": 0.72}
    assert r["by_model_minus_fair"]["+0.08..+0.12"]["units"] == -1.0      # parsed from the old text note
    assert r["sent"]["n"] == 1


def test_weekly_scorecard_includes_what_was_learned(f, db):
    from ttq.services.summary import learned_text
    assert learned_text(db).startswith("What the bot learned")
