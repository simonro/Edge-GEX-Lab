"""Straddle move (2026-12-08): the 0DTE straddle, its quote checks, the daily anchor and the thinkorswim lines."""
from datetime import date, datetime, timedelta, timezone

import pytest
from fastapi.testclient import TestClient

from gexlab import config, straddle, tos
from gexlab.engine import straddle_move as SM
from gexlab.engine.calendar import NY, TradingCalendar
from gexlab.models import Chain, Contract, Spot

UTC = timezone.utc
D = date(2026, 12, 9)
CAL = TradingCalendar.weekdays(date(2026, 11, 1), date(2026, 12, 31))


def at(h, m, s=0):
    return datetime(2026, 12, 9, h, m, s, tzinfo=NY).astimezone(UTC)


def leg(strike, typ, bid, ask, ts, expiry=D, settlement="PM", root="SPXW"):
    return Contract(symbol=f"{root}{strike}{typ}", root=root, expiry=expiry, settlement=settlement, strike=strike,
                    type=typ, bid=bid, ask=ask, quote_ts=ts)


def chain(now, spot=7402.0, legs=None, feed="opra", ts=None):
    ts = ts or now - timedelta(seconds=20)
    legs = legs if legs is not None else [
        leg(7400.0, "call", 22.0, 22.4, ts), leg(7400.0, "put", 19.8, 20.2, ts),
        leg(7405.0, "call", 19.4, 19.8, ts), leg(7405.0, "put", 22.2, 22.6, ts),
        leg(7400.0, "call", 1.0, 1.2, ts, expiry=D + timedelta(days=1)),    # next day: ignored
    ]
    return Chain(ticker="SPX", as_of=now, spot=Spot(spot, now, "schwab"), feed=feed, contracts=legs)


@pytest.fixture(autouse=True)
def live_mode(monkeypatch, tmp_path):
    monkeypatch.setenv("GEXLAB_DEMO", "0")
    monkeypatch.setattr(config, "ROOT", tmp_path)


def test_interpolates_between_the_bracketing_strikes():
    now = at(10, 30)
    r = SM.compute(chain(now), CAL, now)
    # 7400 straddle 22.2 + 20.0 = 42.2; 7405 straddle 19.6 + 22.4 = 42.0; spot 7402 is 40% of the way.
    assert r["reason"] is None and r["strikes"] == [7400.0, 7405.0] and r["straddles"] == [42.2, 42.0]
    assert r["move"] == pytest.approx(42.12) and r["upper"] == pytest.approx(7444.12)
    assert r["lower"] == pytest.approx(7359.88) and r["expiry"] == "2026-12-09"


def test_spot_on_a_strike_uses_that_strike_alone():
    now = at(10, 30)
    r = SM.compute(chain(now, spot=7400.0), CAL, now)
    assert r["strikes"] == [7400.0] and r["move"] == pytest.approx(42.2)


def test_am_monthly_on_the_same_date_is_never_mixed_in():
    now = at(10, 30)
    ts = now - timedelta(seconds=20)
    legs = chain(now).contracts + [leg(7400.0, "call", 90.0, 91.0, ts, settlement="AM", root="SPX"),
                                   leg(7400.0, "put", 90.0, 91.0, ts, settlement="AM", root="SPX")]
    assert SM.compute(chain(now, legs=legs), CAL, now)["move"] == pytest.approx(42.12)
    am_only = [c for c in legs if c.settlement == "AM"]
    assert SM.compute(chain(now, legs=am_only), CAL, now)["reason"] == "no_0dte"


@pytest.mark.parametrize("bid,ask,reason", [(0.0, 22.4, "bad_quote"), (None, 22.4, "bad_quote"),
                                            (22.5, 22.4, "bad_quote"), (15.0, 25.0, "wide_quote")])
def test_a_bad_leg_gives_a_reason_not_a_number(bid, ask, reason):
    now = at(10, 30)
    c = chain(now)
    c.contracts[0].bid, c.contracts[0].ask = bid, ask
    r = SM.compute(c, CAL, now)
    assert r["move"] is None and r["reason"] == reason


def test_old_quote_is_refused():
    now = at(10, 30)
    c = chain(now)
    c.contracts[1].quote_ts = now - timedelta(seconds=SM.MAX_AGE_S + 1)
    assert SM.compute(c, CAL, now)["reason"] == "stale_quote"


@pytest.mark.parametrize("feed", ["indicative", "cboe_delayed"])
def test_delayed_or_widened_feeds_are_off(feed):
    now = at(10, 30)
    assert SM.compute(chain(now, feed=feed), CAL, now)["reason"] == "feed"


def test_indicative_can_be_switched_on(monkeypatch):
    monkeypatch.setattr(config, "STRADDLE_INDICATIVE", True)
    now = at(10, 30)
    assert SM.compute(chain(now, feed="indicative"), CAL, now)["move"] == pytest.approx(42.12)


def test_closed_market_and_stale_chain():
    assert SM.compute(chain(at(17, 0)), CAL, at(17, 0))["reason"] == "closed"
    assert SM.compute(chain(at(10, 30)), CAL, at(10, 30), stale=True)["reason"] == "stale_chain"


def test_no_bracket_when_spot_is_outside_the_pairs():
    now = at(10, 30)
    assert SM.compute(chain(now, spot=7500.0), CAL, now)["reason"] == "no_bracket"


def test_before_ten_shows_the_live_band_and_writes_nothing():
    now = at(9, 50)
    p = straddle.payload("SPX", chain(now), CAL, now)
    assert p["phase"] == "pre_anchor" and p["band"]["move"] == pytest.approx(42.12)
    assert p["band"]["anchored_at"] is None and straddle.load_anchor("SPX", D) is None


def test_first_valid_move_after_ten_is_kept_for_the_day():
    now = at(10, 1)
    p = straddle.payload("SPX", chain(now), CAL, now)
    assert p["phase"] == "anchored" and p["band"]["move"] == pytest.approx(42.12)
    later = at(13, 0)
    cheaper = chain(later, spot=7430.0, legs=[
        leg(7430.0, "call", 9.9, 10.1, later - timedelta(seconds=5)),
        leg(7430.0, "put", 9.9, 10.1, later - timedelta(seconds=5))])
    p2 = straddle.payload("SPX", cheaper, CAL, later)
    assert p2["band"]["move"] == pytest.approx(42.12) and p2["band"]["spot"] == 7402.0   # anchor unchanged
    assert p2["live"]["move"] == pytest.approx(20.0)                                     # what is left, live
    after = straddle.payload("SPX", cheaper, CAL, at(16, 30))
    assert after["phase"] == "anchored" and after["live"]["reason"] == "closed"


def test_no_valid_move_after_ten_is_pending_not_zero():
    now = at(10, 2)
    p = straddle.payload("SPX", chain(now, feed="cboe_delayed"), CAL, now)
    assert p["phase"] == "pending" and p["band"] is None and p["reason"] == "feed"
    assert straddle.load_anchor("SPX", D) is None


def test_stale_chain_keeps_the_anchor():
    straddle.payload("SPX", chain(at(10, 1)), CAL, at(10, 1))
    p = straddle.payload("SPX", chain(at(11, 0)), CAL, at(11, 0), stale=True)
    assert p["phase"] == "anchored" and p["live"]["reason"] == "stale_chain"


def test_corrupt_anchor_file_is_ignored(tmp_path):
    f = straddle._path("SPX", D)
    f.parent.mkdir(parents=True, exist_ok=True)
    f.write_text("{not json", encoding="utf-8")
    assert straddle.load_anchor("SPX", D) is None


def test_payload_never_raises(monkeypatch):
    monkeypatch.setattr(SM, "compute", lambda *a, **k: 1 / 0)
    p = straddle.payload("SPX", chain(at(10, 30)), CAL, at(10, 30))
    assert p["phase"] == "none" and p["reason"] == "error"


def test_tos_lines_start_at_the_anchor_and_convert():
    band = {"move": 42.12, "spot": 7402.0, "upper": 7444.12, "lower": 7359.88, "anchored_at": "2026-12-09T15:01:00Z"}
    s = tos.script("SPX", D, [], label="SPX index points", straddle=band)
    start = int(datetime(2026, 12, 9, 15, 1, tzinfo=UTC).timestamp() * 1000)
    assert f"def ExpMoveUpV = if t >= {start} and today then 7444.12 else Double.NaN;" in s
    assert "ExpMoveDn.SetStyle(Curve.MEDIUM_DASH);" in s and "anchored at 10:01 ET" in s
    f = tos.script("SPX", D, [], label="/ESZ26", basis=31.13, tick=0.25, straddle=band)
    assert "then 7475.25 else Double.NaN" in f            # 7444.12 + 31.13 = 7475.25
    assert "\u2014" not in s and "\u2013" not in s
    assert "plot ExpMoveUp" not in tos.script("SPX", D, [], label="x")


def test_demo_map_carries_an_anchored_band(monkeypatch):
    monkeypatch.setenv("GEXLAB_DEMO", "1")
    from gexlab.api import app
    m = TestClient(app, base_url="http://127.0.0.1").get("/api/map", params={"ticker": "SPX"}).json()
    sm = m["straddle_move"]
    assert sm["phase"] == "anchored" and sm["demo"] is True
    assert 15 < sm["band"]["move"] < 30 and sm["band"]["lower"] < m["spot"]["price"] < sm["band"]["upper"]
    t = TestClient(app, base_url="http://127.0.0.1").get("/api/tos", params={"ticker": "SPX"}).json()
    assert t["straddle"] is True and "plot ExpMoveUp" in t["script"]


# ---- audit fixes (2026-12-08)

def test_a_missing_leg_fails_instead_of_widening_the_bracket():
    now = at(10, 30)
    ts = now - timedelta(seconds=20)
    legs = [c for c in chain(now).contracts if not (c.strike == 7400.0 and c.type == "put" and c.expiry == D)]
    legs += [leg(7395.0, "call", 25.0, 25.4, ts), leg(7395.0, "put", 18.0, 18.4, ts)]
    r = SM.compute(chain(now, legs=legs), CAL, now)
    assert r["move"] is None and r["reason"] == "bad_quote"


def test_an_adjusted_root_on_the_same_strike_never_replaces_the_main_one():
    now = at(10, 30)
    ts = now - timedelta(seconds=20)
    legs = chain(now).contracts + [leg(7400.0, "call", 80.0, 80.4, ts, root="SPXW1")]
    assert SM.compute(chain(now, legs=legs), CAL, now)["move"] == pytest.approx(42.12)


def test_a_half_written_anchor_file_gives_pending_not_a_moving_band():
    f = straddle._path("SPX", D)
    f.parent.mkdir(parents=True, exist_ok=True)
    f.write_text("", encoding="utf-8")
    p = straddle.payload("SPX", chain(at(10, 1)), CAL, at(10, 1))
    assert p["phase"] == "pending" and p["band"] is None and p["live"]["move"] == pytest.approx(42.12)


def test_an_anchor_file_missing_keys_is_ignored():
    f = straddle._path("SPX", D)
    f.parent.mkdir(parents=True, exist_ok=True)
    f.write_text('{"move": 40}', encoding="utf-8")
    assert straddle.load_anchor("SPX", D) is None


def test_a_chain_priced_before_ten_is_not_the_anchor():
    c = chain(at(9, 59, 20))
    p = straddle.payload("SPX", c, CAL, at(10, 0, 10))
    assert p["phase"] == "pre_anchor" and straddle.load_anchor("SPX", D) is None
    p2 = straddle.payload("SPX", chain(at(10, 0, 40)), CAL, at(10, 0, 50))
    assert p2["phase"] == "anchored" and p2["band"]["anchored_at"] == "2026-12-09T15:00:40Z"


def test_tos_comment_is_in_futures_units():
    band = {"move": 2.23, "spot": 702.35, "upper": 704.58, "lower": 700.12, "anchored_at": "2026-12-09T15:01:00Z"}
    s = tos.script("SPY", D, [], label="/ESZ26", ratio=10.05, basis=40.0, tick=0.25, straddle=band)
    assert "+/-22.41 around 7098.5" in s        # 2.23 x 10.05 = 22.41; 702.35 x 10.05 + 40 = 7098.62 -> 7098.5
