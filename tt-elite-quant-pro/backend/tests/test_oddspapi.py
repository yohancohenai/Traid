from datetime import timedelta

from ttq.core.timeutil import utcnow
from ttq.providers import oddspapi as op
from ttq.services.targets import decide_with_market


def _book(a, b, **kw):
    return {"markets": {"251": {"outcomes": {"251": {"players": {"0": {"price": a}}},
                                              "252": {"players": {"0": {"price": b}}}}}}, **kw}


BOARD = {"bookmakerOdds": {"hardrockbet": _book(1.625, 2.15), "draftkings": _book(1.741, 1.952),
                           "bet365": _book(1.70, 2.05), "1xbet": _book(1.72, 2.0), "bet365.es": _book(1.70, 2.05),
                           "dead": _book(1.5, 2.5, suspended=True), "demo": _book(9, 9)}}


def test_names_match_either_order_and_comma_format():
    st = utcnow() + timedelta(minutes=30)
    fx = [{"fixtureId": "x1", "startTime": st.isoformat().replace("+00:00", "Z"),
           "participant1Name": "Pyrek, Dawid", "participant2Name": "Brunner, Marian"}]
    f, flipped = op.find_fixture(fx, "Marian Brunner", "Dawid Pyrek", st)
    assert f["fixtureId"] == "x1" and flipped is True
    assert op.find_fixture(fx, "Marian Brunner", "Dawid Pyrek", st + timedelta(hours=2)) is None


def test_board_parsing_skips_suspended_and_test_feeds_and_dedupes():
    pairs = op.winner_pairs(BOARD)
    assert set(pairs) == {"hardrockbet", "draftkings", "bet365", "1xbet", "bet365.es"}
    c = op.consensus_p1(pairs)                      # 4 distinct pairs
    assert 0.53 < c < 0.57


def test_budget_caps_and_counts_every_request(db, monkeypatch):
    monkeypatch.setenv("ODDSPAPI_KEY", "k")
    monkeypatch.setenv("ODDSPAPI_DAILY_CAP", "2")
    calls = []
    class R:
        status_code = 200
        def json(self): return []
    monkeypatch.setattr(op.httpx, "get", lambda *a, **k: calls.append(1) or R())
    now = utcnow()
    assert op.can_spend(db, 1, now)
    op._request(db, "fixtures", now); op._request(db, "fixtures", now)
    assert op.usage(db, now)["today"] == 2 and not op.can_spend(db, 1, now)


def test_no_key_means_no_calls(db, monkeypatch):
    monkeypatch.delenv("ODDSPAPI_KEY", raising=False)
    assert op.market_check(db, "A B", "C D", utcnow() + timedelta(minutes=30)) is None


def test_started_match_is_never_requested(db, monkeypatch):
    monkeypatch.setenv("ODDSPAPI_KEY", "k")
    monkeypatch.setattr(op.httpx, "get", lambda *a, **k: (_ for _ in ()).throw(AssertionError("no call")))
    assert op.market_check(db, "A B", "C D", utcnow() - timedelta(minutes=1)) is None


def test_market_check_orients_to_our_player1(db, monkeypatch):
    monkeypatch.setenv("ODDSPAPI_KEY", "k")
    st = utcnow() + timedelta(minutes=30)
    fx = [{"fixtureId": "x1", "startTime": st.isoformat().replace("+00:00", "Z"), "statusName": "Pre-Game",
           "participant1Name": "Pyrek, Dawid", "participant2Name": "Brunner, Marian"}]
    board = {"bookmakerOdds": {k: _book(b, a) for k, (a, b) in op.winner_pairs(BOARD).items()}}  # Pyrek listed first
    class R:
        def __init__(self, data): self.data, self.status_code = data, 200
        def json(self): return self.data
    monkeypatch.setattr(op.httpx, "get", lambda url, **k: R(fx if url.endswith("fixtures") else board))
    mk = op.market_check(db, "Marian Brunner", "Dawid Pyrek", st)
    assert mk["status"] == "ok" and mk["hard_rock"] == (1.625, 2.15) and mk["consensus_p1"] > 0.5
    assert op.usage(db)["today"] == 2


class _Pred:
    def __init__(self, p1, lo, hi):
        self.p1_win, self.p1_ci_low, self.p1_ci_high = p1, lo, hi


def test_decision_rules():
    pred = _Pred(0.64, 0.60, 0.68)
    ok = {"status": "ok", "books": 36, "hard_rock": (1.80, 2.0), "consensus_p1": 0.58}
    send, info = decide_with_market("p1", 0.64, -135, ok, pred)            # HR -125, market fair 58% -> +4.4%
    assert send and info["side"] == "p1" and info["hr_american"] == -125 and info["market_ev_at_hr"] > 0
    send, info = decide_with_market("p1", 0.64, -135, {**ok, "hard_rock": (1.50, 2.5), "consensus_p1": 0.64}, pred)
    assert not send                                                         # -200 but market says -4%
    assert decide_with_market("p1", 0.64, -135, None, pred)[0] is False     # no market -> no pick
    assert decide_with_market("p1", 0.64, -135, {**ok, "hard_rock": None, "refs": {}}, pred)[0] is False


def test_heavy_favourite_outside_band_is_never_sent():
    pred = _Pred(0.88, 0.85, 0.91)
    mk = {"status": "ok", "books": 30, "hard_rock": (1.20, 4.5), "consensus_p1": 0.82}   # -500
    send, info = decide_with_market("p1", 0.88, -550, mk, pred)
    assert not send and "outside -250..+200" in info["reason"]


def test_underdog_can_be_the_misplaced_line():
    pred = _Pred(0.62, 0.58, 0.66)       # model: underdog 38% (low end 34%)
    mk = {"status": "ok", "books": 30, "hard_rock": (1.40, 3.0), "consensus_p1": 0.64}  # dog +200, market dog 36%
    send, info = decide_with_market("p1", 0.62, -135, mk, pred)
    assert send and info["side"] == "p2" and info["hr_american"] == 200



def test_hard_rock_outlier_is_skipped():
    mk = {"status": "ok", "books": 30, "hard_rock": (1.25, 4.0), "consensus_p1": 0.60}   # HR ~76% vs market 60%
    send, info = decide_with_market("p2", 0.62, -135, {**mk}, _Pred(0.38, 0.34, 0.42))
    assert not send and "far from every other book" in info["reason"]


def test_units_flat_until_clv_proven(db):
    from ttq.services.summary import log_picks
    from ttq.services.targets import suggested_units
    assert suggested_units(db, 0.05, 1.8) == 1.0
    log_picks(db, [{"match_id": 10_000 + i, "side": "p1", "p": 0.6, "min_american": -135} for i in range(100)])
    from ttq.models import AppSetting
    row = db.get(AppSetting, "picks_log")
    row.value = {k: {**v, "clv": 0.03} for k, v in row.value.items()}
    db.flush()
    u = suggested_units(db, 0.05, 1.8)
    assert u == 0.8                                   # quarter-Kelly: 0.05 edge at 1.80 -> 0.8 units
    assert suggested_units(db, -0.01, 1.8) == 1.0


def test_closing_line_records_clv(f, db, monkeypatch):
    from ttq.services.summary import log_picks
    from ttq.services.targets import closing_lines
    monkeypatch.setenv("ODDSPAPI_KEY", "k")
    monkeypatch.setenv("ODDSPAPI_CLOSING", "1")
    a, b = f.player(), f.player()
    m = f.match(a, b, at=utcnow() + timedelta(minutes=4))
    log_picks(db, [{"match_id": m.id, "side": "p1", "p": 0.62, "min_american": -135, "fixture_id": "x9",
                    "flipped": False, "hr_auto_dec": 1.80}])
    monkeypatch.setattr(op, "board_by_fixture", lambda *a, **k: {"status": "ok", "books": 30,
                                                                 "hard_rock": (1.70, 2.10), "consensus_p1": 0.58})
    assert closing_lines(db)["closed"] == 1
    from ttq.models import AppSetting
    pk = db.get(AppSetting, "picks_log").value[str(m.id)]
    assert pk["close_checked"] and abs(pk["clv"] - (1.80 * 0.58 - 1)) < 1e-4
    assert closing_lines(db)["closed"] == 0          # never re-checked (no double credit use)


def test_set_market_calibration_values():
    from ttq.services.set_markets import fav_minus_1_5
    assert 0.36 < fav_minus_1_5(0.6) < 0.42 and fav_minus_1_5(0.75) > fav_minus_1_5(0.6)


def test_market_must_not_be_clearly_against():
    mk = {"status": "ok", "books": 30, "hard_rock": (1.76, 2.05), "consensus_p1": 0.56}   # market -1.4%: tolerated
    send, info = decide_with_market("p1", 0.64, -135, mk, _Pred(0.64, 0.60, 0.68))
    assert send and info["why"] == "model edge"
    send, _ = decide_with_market("p1", 0.64, -135, {**mk, "consensus_p1": 0.53}, _Pred(0.64, 0.60, 0.68))
    assert not send                                                                         # market -6.7%


def test_credits_are_paced_through_the_day():
    from datetime import datetime, timezone
    at = lambda h: datetime(2026, 11, 25, h, tzinfo=timezone.utc)
    assert op.paced_allowance(8, at(0)) == 2 and op.paced_allowance(8, at(9)) == 5 and op.paced_allowance(8, at(23)) == 8


def test_cached_fixture_list_costs_nothing(db, monkeypatch):
    monkeypatch.setenv("ODDSPAPI_KEY", "k")
    st = utcnow() + timedelta(minutes=30)
    op._put_row(db, "oddspapi_fixtures", {"fixtures": [{"fixtureId": "x1", "startTime": st.isoformat(),
                                                        "participant1Name": "Brunner, Marian",
                                                        "participant2Name": "Pyrek, Dawid"}],
                                          "fetched_at": (utcnow() - timedelta(hours=10)).isoformat(), "until": "2099"})
    urls = []
    class R:
        status_code = 200
        def json(self): return {"bookmakerOdds": {}}
    monkeypatch.setattr(op.httpx, "get", lambda url, **k: urls.append(url) or R())
    monkeypatch.setattr(op, "paced_allowance", lambda cap, now: cap)
    op.market_check(db, "Marian Brunner", "Dawid Pyrek", st)
    assert len(urls) == 1 and urls[0].endswith("/odds")          # no list refresh on a cache hit



def test_bulk_sweep_covers_all_matches_for_three_credits(db, monkeypatch):
    monkeypatch.setenv("ODDSPAPI_KEY", "k")
    monkeypatch.setenv("ODDSPAPI_REF_BOOKS", "draftkings,bet365")
    monkeypatch.setattr(op, "paced_allowance", lambda cap, now: cap)
    monkeypatch.setattr("time.sleep", lambda s: None)
    st = (utcnow() + timedelta(minutes=40)).isoformat()
    fixtures = [{"fixtureId": f"f{i}", "startTime": st, "participant1Name": f"Surname{i}, First{i}",
                 "participant2Name": f"Other{i}, Name{i}", "statusName": "Pre-Game"} for i in range(5)]
    prices = {"hardrockbet": (1.80, 2.00), "draftkings": (1.70, 2.15), "bet365": (1.72, 2.10)}
    calls = []
    class R:
        def __init__(self, d): self.d, self.status_code = d, 200
        def json(self): return self.d
    def get(url, params=None, **k):
        calls.append(url.rsplit("/", 1)[1])
        if url.endswith("/fixtures"):
            return R(fixtures)
        slug = params["bookmaker"]
        return R([{"fixtureId": f"f{i}", "startTime": st, "statusId": 0,
                   "bookmakerOdds": {slug: _book(*prices[slug])}} for i in range(5)])
    monkeypatch.setattr(op.httpx, "get", get)
    r = op.sweep(db)
    assert r["swept"] and r["matches"] == 5 and r["with_hard_rock"] == 5 and r["credits"] == 4   # list + 3 books
    assert calls.count("odds-by-tournaments") == 3 and op.usage(db)["today"] == 4
    assert op.sweep(db)["why"] == "not due"                                  # no double spending
    mk = op.from_sweep(db, "First3 Surname3", "Name3 Other3", utcnow() + timedelta(minutes=40))
    assert mk["status"] == "ok" and mk["hard_rock"] == (1.80, 2.00) and mk["books"] == 2
    assert 0.55 < mk["consensus_p1"] < 0.57
    flipped = op.from_sweep(db, "Name3 Other3", "First3 Surname3", utcnow() + timedelta(minutes=40))
    assert flipped["hard_rock"] == (2.00, 1.80)


def test_sweep_waits_for_budget(db, monkeypatch):
    monkeypatch.setenv("ODDSPAPI_KEY", "k")
    monkeypatch.setattr(op, "paced_allowance", lambda cap, now: 2)
    monkeypatch.setattr(op.httpx, "get", lambda *a, **k: (_ for _ in ()).throw(AssertionError("no call")))
    assert op.sweep(db)["why"].startswith("budget")


def test_sweep_stays_usable_until_next_one_and_status(db, monkeypatch):
    monkeypatch.setenv("ODDSPAPI_FRESH_MINUTES", "435")
    now = utcnow()
    op._put_row(db, "oddspapi_sweep", {"fetched_at": (now - timedelta(hours=5)).isoformat(), "books": [],
                                       "boards": {"f1": {"start": now.isoformat(), "p1": "A B", "p2": "C D",
                                                         "books": {"hardrockbet": [1.8, 2.0], "draftkings": [1.7, 2.1]}}}})
    assert op.from_sweep(db, "A B", "C D", now)["status"] == "ok"           # 5 h old, next sweep not due yet
    op._put_row(db, "oddspapi_sweep", {**op.latest_sweep(db), "fetched_at": (now - timedelta(hours=8)).isoformat()})
    assert op.from_sweep(db, "A B", "C D", now)["status"] == "no fresh sweep"
    st = op.sweep_status(db, now)
    assert st["matches"] == 1 and st["priced_by"] == {"hardrockbet": 1, "draftkings": 1} and st["last_sweep_min_ago"] == 480


def test_no_hard_rock_price_falls_back_to_market_minimum(monkeypatch):
    monkeypatch.setenv("ODDSPAPI_NO_HR_PICKS", "1")
    from ttq.odds.math import american_to_decimal
    pred = _Pred(0.38, 0.33, 0.43)                       # model: p2 62%
    # DraftKings -200 / +165 -> market p2 ~64%; blend ~63% -> need >= 1.02/0.63 = 1.62 (about -160)
    mk = {"status": "ok", "books": 1, "hard_rock": None, "consensus_p1": 0.36, "refs": {"draftkings": (2.65, 1.50)}}
    send, info = decide_with_market("p2", 0.62, -135, mk, pred)
    assert send and info["side"] == "p2" and info["hr_listed"] is False
    assert american_to_decimal(info["min_american"]) >= 1.02 / 0.63 and info["min_decimal"] <= 1.50 * 1.10
    # market makes the other player the favourite -> no pick
    send, info = decide_with_market("p2", 0.62, -135, {**mk, "consensus_p1": 0.55, "refs": {"draftkings": (1.75, 2.1)}}, pred)
    assert not send
    # -500 favourite never qualifies
    send, _ = decide_with_market("p1", 0.88, -550, {**mk, "consensus_p1": 0.85, "refs": {"draftkings": (1.18, 4.8)}},
                                 _Pred(0.88, 0.84, 0.92))
    assert not send


def test_need_triggers_early_sweep(db, monkeypatch):
    monkeypatch.setenv("ODDSPAPI_KEY", "k")
    monkeypatch.setenv("ODDSPAPI_SWEEP_MINUTES", "300")
    now = utcnow()
    op._put_row(db, "oddspapi_sweep", {"fetched_at": (now - timedelta(minutes=30)).isoformat(), "boards": {}, "books": []})
    assert op.sweep(db, now, need=True)["why"] == "not due"                 # 30 min < 40 min gap
    op._put_row(db, "oddspapi_sweep", {"fetched_at": (now - timedelta(minutes=50)).isoformat(), "boards": {}, "books": []})
    assert op.sweep(db, now)["why"] == "not due"                            # background schedule not due
    monkeypatch.setattr(op, "can_spend", lambda db, cost, now: False)
    assert op.sweep(db, now, need=True)["why"].startswith("budget")         # a candidate needs it: due, budget decides


def test_alt_mode_alternates_hard_rock_and_logs_coverage(db, monkeypatch):
    monkeypatch.setenv("ODDSPAPI_KEY", "k")
    monkeypatch.setenv("ODDSPAPI_SWEEP_HARDROCK", "alt")
    monkeypatch.setattr(op, "paced_allowance", lambda cap, now: cap)
    monkeypatch.setattr("time.sleep", lambda s: None)
    op._put_row(db, "oddspapi_fixtures", {"fetched_at": utcnow().isoformat(), "fixtures": []})
    st = (utcnow() + timedelta(minutes=20)).isoformat()
    class R:
        status_code = 200
        def __init__(self, slug): self.slug = slug
        def json(self):
            return [{"fixtureId": "f1", "startTime": st, "statusId": 0, "bookmakerOdds": {self.slug: _book(1.8, 2.0)}}]
    monkeypatch.setattr(op.httpx, "get", lambda url, params=None, **k: R(params["bookmaker"]))
    assert op.sweep(db, force=True)["with_hard_rock"] == 1
    assert op.sweep(db, force=True)["with_hard_rock"] == 0          # next sweep skips Hard Rock
    cov = op._get_row(db, "oddspapi_coverage")["items"]
    assert cov[0]["priced"]["hardrockbet"] == 1 and 19 <= cov[0]["hardrockbet_leads"][0] <= 20


def test_model_edge_qualifies_without_a_misplaced_line():
    pred = _Pred(0.70, 0.64, 0.76)
    # Hard Rock -150 (1.667) = exactly the other books' fair price (60%): not misplaced, but the model says 70%
    mk = {"status": "ok", "books": 8, "hard_rock": (1.667, 2.30), "consensus_p1": 0.60}
    send, info = decide_with_market("p1", 0.70, -150, mk, pred)
    assert send and info["why"] == "model edge"
    # market clearly against (fair 66% vs Hard Rock -150 -> -0% fine; make it 55% fav for the other side)
    send, info = decide_with_market("p1", 0.70, -150, {**mk, "consensus_p1": 0.52}, pred)
    assert not send                                    # books say -13%: model alone is not enough
    # model below 60%: only a misplaced line can qualify
    send, info = decide_with_market("p1", 0.57, -150, mk, _Pred(0.57, 0.52, 0.62))
    assert not send


def test_floor_never_below_band_and_still_qualifies():
    from ttq.services.targets import qualifying_floor
    F = {"min_ev": 0.03, "min_ev_low": 0.0}
    # misplaced line on a heavy favourite: floor must not drop below -250 (1.40)
    info = {"why": "misplaced line", "side": "p1", "p": 0.71, "model_p": 0.72, "consensus_p": 0.70, "hr_decimal": 1.55}
    assert qualifying_floor(info, _Pred(0.72, 0.68, 0.76), F) >= 1.40
    # at its own floor the pick must still pass every rule of its route
    info = {"why": "misplaced line", "side": "p1", "p": 0.64, "model_p": 0.62, "consensus_p": 0.66, "hr_decimal": 1.70}
    f = qualifying_floor(info, _Pred(0.62, 0.58, 0.66), F)
    assert 0.66 * f - 1 >= 0.015 - 1e-9 and 0.64 * f - 1 >= 0.015 - 1e-9 and 0.62 * f - 1 >= -0.03 - 1e-9


def test_boost_window_switches_settings_and_turns_itself_off(monkeypatch):
    from datetime import timedelta
    monkeypatch.setenv("ODDSPAPI_DAILY_CAP", "8")
    monkeypatch.setenv("ODDSPAPI_BOOST_DAILY_CAP", "45")
    monkeypatch.setenv("ODDSPAPI_SWEEP_MINUTES", "100000")
    monkeypatch.setenv("ODDSPAPI_BOOST_UNTIL", (utcnow() + timedelta(hours=1)).isoformat())
    assert op.boost_on() and op.caps()[0] == 45 and op.sweep_minutes() == 75
    monkeypatch.setenv("ODDSPAPI_BOOST_UNTIL", (utcnow() - timedelta(hours=1)).isoformat())
    assert not op.boost_on() and op.caps()[0] == 8 and op.sweep_minutes() == 100000


def test_boost_reads_books_on_their_own_clock_and_merges(db, monkeypatch):
    from datetime import timedelta
    monkeypatch.setenv("ODDSPAPI_KEY", "k")
    monkeypatch.setenv("ODDSPAPI_BOOST_UNTIL", (utcnow() + timedelta(hours=5)).isoformat())
    monkeypatch.setenv("ODDSPAPI_BOOST_DAILY_CAP", "45")
    monkeypatch.setattr(op, "paced_allowance", lambda cap, now: cap)
    monkeypatch.setattr("time.sleep", lambda s: None)
    op._put_row(db, "oddspapi_fixtures", {"fetched_at": utcnow().isoformat(), "fixtures": []})
    far = (utcnow() + timedelta(minutes=90)).isoformat()
    soon = (utcnow() + timedelta(minutes=15)).isoformat()
    calls = []
    class R:
        status_code = 200
        def __init__(self, slug): self.slug = slug
        def json(self):
            rows = [{"fixtureId": "far", "startTime": far, "statusId": 0, "bookmakerOdds": {self.slug: _book(1.8, 2.0)}}]
            if self.slug == "hardrockbet":
                rows = [{"fixtureId": "soon", "startTime": soon, "statusId": 0, "bookmakerOdds": {self.slug: _book(1.7, 2.1)}}]
            return rows
    monkeypatch.setattr(op.httpx, "get", lambda url, params=None, **k: calls.append(params["bookmaker"]) or R(params["bookmaker"]))
    now = utcnow()
    op.sweep(db, now)
    assert sorted(calls) == ["draftkings", "hardrockbet"]
    calls.clear()
    assert op.sweep(db, now + timedelta(minutes=10))["why"] == "not due"
    op.sweep(db, now + timedelta(minutes=41))                       # only Hard Rock is due again
    assert calls == ["hardrockbet"]
    boards = op.latest_sweep(db)["boards"]
    assert "draftkings" in boards["far"]["books"] and "hardrockbet" in boards["soon"]["books"]


def test_draftkings_predictions_is_a_bet_venue_without_hard_rock():
    pred = _Pred(0.70, 0.64, 0.76)
    # no Hard Rock; DK Predictions -150 / +125 (fair ~58.6%); model 70% -> model edge at DK Predictions
    mk = {"status": "ok", "books": 1, "hard_rock": None, "consensus_p1": 0.586,
          "refs": {"draftkings-predictions": (1.667, 2.25)}}
    send, info = decide_with_market("p1", 0.70, -150, mk, pred)
    assert send and info["venue"] == "DraftKings Predictions" and info["why"] == "model edge"
    # model agrees with the market -> no pick
    send, _ = decide_with_market("p1", 0.59, -150, mk, _Pred(0.59, 0.55, 0.63))
    assert not send


def test_quiet_hours_spend_nothing(db, monkeypatch):
    from datetime import datetime, timezone
    monkeypatch.setenv("ODDSPAPI_KEY", "k")
    monkeypatch.setenv("ODDSPAPI_QUIET_HOURS_ET", "1-8")
    night = datetime(2026, 12, 17, 9, 0, tzinfo=timezone.utc)      # 4 AM ET
    day = datetime(2026, 12, 17, 18, 0, tzinfo=timezone.utc)       # 1 PM ET
    assert op.in_quiet_hours(night) and not op.in_quiet_hours(day)
    assert op.sweep(db, night, need=True)["why"].startswith("quiet hours")


def test_empty_board_retries_soon_and_old_list_costs_nothing(db, monkeypatch):
    from datetime import timedelta
    monkeypatch.setenv("ODDSPAPI_KEY", "k")
    monkeypatch.setenv("ODDSPAPI_SWEEP_HARDROCK", "0")
    monkeypatch.setenv("ODDSPAPI_REF_BOOKS", "draftkings-predictions")
    monkeypatch.setenv("ODDSPAPI_NEED_GAP_MINUTES", "120")
    monkeypatch.setenv("ODDSPAPI_FRESH_MINUTES", "120")
    monkeypatch.setattr(op, "NEED_GAP_MIN", 120)
    monkeypatch.setattr(op, "paced_allowance", lambda cap, now: cap)
    old = (utcnow() - timedelta(days=3)).isoformat()
    op._put_row(db, "oddspapi_fixtures", {"fetched_at": old, "fixtures": [{"fixtureId": "f1", "startTime": old,
                                                                           "participant1Name": "A", "participant2Name": "B"}]})
    calls = []
    class R:
        status_code = 200
        def json(self):        # listed, but no Winner prices
            return [{"fixtureId": "f1", "startTime": (utcnow() + timedelta(minutes=40)).isoformat(), "statusId": 0,
                     "bookmakerOdds": {}}]
    monkeypatch.setattr(op.httpx, "get", lambda url, params=None, **k: calls.append(url) or R())
    now = utcnow()
    r = op.sweep(db, now, need=True)
    assert r["credits"] == 1 and len(calls) == 1                 # old fixture list did not add a credit
    assert op.sweep(db, now + timedelta(minutes=10), need=True)["why"] == "not due"
    op.sweep(db, now + timedelta(minutes=31), need=True)         # retried after ~30 min, not 2 h
    assert len(calls) == 2


def test_dk_predictions_own_margin_does_not_block_model_edge():
    # DK Predictions -194 / +144 (~6.9% margin): the only market price is the venue's own
    mk = {"status": "ok", "books": 1, "hard_rock": None, "consensus_p1": 0.384,
          "refs": {"draftkings-predictions": (2.44, 1.515)}}
    send, info = decide_with_market("p2", 0.76, -194, mk, _Pred(0.24, 0.19, 0.29))   # model 76% on p2
    assert send and info["side"] == "p2" and info["venue"] == "DraftKings Predictions"
    # model barely above the market: average of model+market doesn't clear 2% -> no pick
    send, _ = decide_with_market("p2", 0.64, -194, mk, _Pred(0.36, 0.33, 0.39))
    assert not send


def test_heavier_favourites_down_to_minus_250_allowed():
    # DK Predictions -230 / +175: model 80% on the favourite -> model edge, inside the new -250 band
    mk = {"status": "ok", "books": 1, "hard_rock": None, "consensus_p1": 0.67,
          "refs": {"draftkings-predictions": (1.435, 2.75)}}
    send, info = decide_with_market("p1", 0.80, -230, mk, _Pred(0.80, 0.76, 0.84))
    assert send and info["side"] == "p1"
    mk["refs"] = {"draftkings-predictions": (1.33, 3.3)}      # -300: still outside the band
    send, _ = decide_with_market("p1", 0.85, -300, mk, _Pred(0.85, 0.81, 0.89))
    assert not send


def test_dk_favourite_three_points_over_fair_is_a_pick():
    # DK -150 / +120 (no-vig fav ~58.3%); model 62% on the favourite: 3.7 pts over fair, +3% EV at -150
    mk = {"status": "ok", "books": 1, "hard_rock": None, "consensus_p1": 0.583,
          "refs": {"draftkings-predictions": (1.667, 2.2)}}
    send, info = decide_with_market("p1", 0.62, -150, mk, _Pred(0.62, 0.55, 0.69))
    assert send and info["side"] == "p1"
    # only 2 points over fair -> no pick; a 56% "favourite" -> no pick
    assert not decide_with_market("p1", 0.60, -150, mk, _Pred(0.60, 0.55, 0.65))[0]
    mk2 = dict(mk, consensus_p1=0.52, refs={"draftkings-predictions": (1.85, 1.92)})
    assert not decide_with_market("p1", 0.56, -118, mk2, _Pred(0.56, 0.5, 0.62))[0]
