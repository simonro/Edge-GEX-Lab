"""Heatmap views (1.6): volume parsing, charm, the per-contract book, walls like the map, the session buffer (live,
held, modeled columns), the smile slide and the API in demo mode."""
import dataclasses
import math
from datetime import date, datetime, timedelta, timezone

import numpy as np
import pytest
from fastapi.testclient import TestClient

from gexlab import config, heatmap as H, service
from gexlab.engine import bsm
from gexlab.engine import gex as G
from gexlab.engine.calendar import NY, TradingCalendar
from gexlab.models import Chain, Contract, Spot
from gexlab.sources.alpaca import apply_volume

UTC = timezone.utc
D = date(2026, 12, 9)
CAL = TradingCalendar.weekdays(date(2026, 11, 1), date(2026, 12, 31))


def at(h, m):
    return datetime(2026, 12, 9, h, m, tzinfo=NY).astimezone(UTC)


def contracts(spot=7000.0, now=None, ivs=None, vol=0):
    now = now or at(11, 0)
    out = []
    for k in range(6900, 7105, 5):
        for typ in ("call", "put"):
            iv = (ivs or {}).get(k, 0.15 + 0.0004 * abs(k - spot))
            out.append(Contract(symbol=f"SPXW{k}{typ[0]}", root="SPXW", expiry=D, settlement="PM", strike=float(k),
                                type=typ, oi=100 + (k % 50) * 10, iv=iv, volume=vol))
    return G.finalize(out, spot, now, CAL)


def chain(spot=7000.0, now=None, **kw):
    now = now or at(11, 0)
    return Chain(ticker="SPX", as_of=now, spot=Spot(spot, now, "schwab"), feed="schwab",
                 contracts=contracts(spot, now, **kw), valuation_ts=now)


@pytest.fixture(autouse=True)
def clean():
    H.reset()
    yield
    H.reset()


# ---------------------------------------------------------------- volume

def test_apply_volume_counts_only_todays_bar():
    cs = [Contract(symbol=s, root="SPY", expiry=D, settlement="PM", strike=700.0, type="call")
          for s in ("A", "B", "C", "D")]
    snaps = {"A": {"dailyBar": {"t": "2026-12-09T05:00:00Z", "v": 120}, "latestQuote": {}},
             "B": {"dailyBar": {"t": "2026-12-08T05:00:00Z", "v": 999}, "latestQuote": {"bp": 1}},
             "C": {"latestQuote": {"bp": 1}}}
    apply_volume(cs, snaps, D)
    assert [c.volume for c in cs] == [120, 0, 0, None]


def test_schwab_volume_parse():
    from gexlab.sources.schwab import _vol
    assert _vol(42) == 42 and _vol(0) == 0 and _vol(None) is None and _vol(-1) is None


# ---------------------------------------------------------------- greeks

@pytest.mark.parametrize("K,T,iv", [(7000, 2 / 365, 0.15), (7050, 0.2 / 365, 0.12), (6950, 5 / 365, 0.2)])
def test_charm_matches_finite_difference_of_delta(K, T, iv):
    S, dt = 7010.0, 1e-7
    for typ in ("call", "put"):
        fd = (bsm.delta(S, K, T - dt, 0.0, iv, typ) - bsm.delta(S, K, T, 0.0, iv, typ)) / dt
        assert H.charm_per_year(S, K, T, iv) == pytest.approx(fd, rel=1e-3, abs=1e-6)


def test_book_gex_matches_the_map_contracts():
    cs = contracts()
    book = H.Book.from_contracts(cs, CAL)
    g, _ = H.values(book, 7000.0, at(11, 0).timestamp(), "oi")
    want = sum(c.gex for c in cs if c.valid)
    assert float(g.sum()) == pytest.approx(want, rel=1e-5)


def test_volume_mode_adds_todays_volume():
    cs = contracts(vol=50)
    book = H.Book.from_contracts(cs, CAL)
    g_oi, _ = H.values(book, 7000.0, at(11, 0).timestamp(), "oi")
    g_v, _ = H.values(book, 7000.0, at(11, 0).timestamp(), "oi_vol")
    ratio = (book.oi + book.vol) / book.oi
    assert np.allclose(g_v, g_oi * ratio, rtol=1e-5)


def test_walls_follow_the_maps_rule():
    cs = contracts()
    rows = G.strike_rows(cs, 7000 * 0.9, 7000 * 1.1)
    cw, pw = G.walls(rows, 7000.0)
    book = H.Book.from_contracts(cs, CAL)
    g, _ = H.values(book, 7000.0, at(11, 0).timestamp(), "oi")
    assert H.walls_cp(book, g, 7000.0) == (cw, pw)


def test_per_strike_sums_calls_and_puts():
    cs = contracts()
    book = H.Book.from_contracts(cs, CAL)
    g, _ = H.values(book, 7000.0, at(11, 0).timestamp(), "oi")
    net = H.per_strike(book, g, [7000.0])
    want = sum(c.gex for c in cs if c.valid and c.strike == 7000.0)
    assert net[0] == pytest.approx(want, rel=1e-5)


# ---------------------------------------------------------------- smile slide

def test_slide_iv_is_identity_at_the_same_spot():
    book = H.Book.from_contracts(contracts(), CAL)
    iv, cov = H.slide_iv(book, 7000.0, 7000.0)
    assert np.allclose(iv, book.iv, atol=1e-6) and cov == pytest.approx(1.0)


def test_slide_iv_moves_the_smile_with_price():
    book = H.Book.from_contracts(contracts(), CAL)
    iv, _ = H.slide_iv(book, 7000.0, 7020.0)
    i = int(np.where((book.K == 7020.0) & (book.sign == 1))[0][0])
    j = int(np.where((book.K == 7000.0) & (book.sign == 1))[0][0])
    assert iv[i] == pytest.approx(book.iv[j], abs=2e-4)      # 7020 at spot 7020 takes the ATM vol


# ---------------------------------------------------------------- session buffer

def bars(start, n, px=7000.0):
    return [{"t": start + timedelta(minutes=i), "o": px, "h": px + 1, "l": px - 1, "c": px} for i in range(n)]


def test_observe_keeps_one_column_per_minute_market_hours_only(monkeypatch):
    monkeypatch.setenv("GEXLAB_DEMO", "0")
    H.observe(chain(now=at(11, 0)), CAL)
    H.observe(chain(now=at(11, 0) + timedelta(seconds=30)), CAL)     # same minute: last write wins
    H.observe(chain(now=at(17, 0)), CAL)                              # after the close: ignored
    cols = H.live_columns("SPX", D)
    assert len(cols) == 1 and cols[0].kind == "live"


def test_session_columns_live_held_modeled(monkeypatch):
    monkeypatch.setenv("GEXLAB_DEMO", "0")
    H.observe(chain(now=at(10, 0)), CAL)
    cd = bars(at(9, 55), 12)                                          # 09:55 to 10:06
    book = H.Book.from_contracts(contracts(now=at(10, 6)), CAL)
    cols = H.session_columns("SPX", D, cd, book, 7000.0, ("SPX", 1))
    kinds = [c.kind for c in cols]
    assert kinds[:5] == ["modeled"] * 5
    assert kinds[5] == "live" and kinds[6:9] == ["held"] * 3 and kinds[9:] == ["modeled"] * 3


def test_held_minutes_keep_the_live_volume(monkeypatch):
    """2026-12-14 live: held minutes dropped today's volume, so the flip jumped 25 points and the colors striped."""
    monkeypatch.setenv("GEXLAB_DEMO", "0")
    ch = chain(now=at(10, 0))
    for i, c in enumerate(ch.contracts):
        c.volume = 500 * (i % 7)
    H.observe(ch, CAL)
    cd = bars(at(9, 57), 9)                                           # 09:57 to 10:05: 3 modeled, live, 3 held, 2 modeled
    book = H.Book.from_contracts(contracts(now=at(10, 5)), CAL)
    cols = H.session_columns("SPX", D, cd, book, 7000.0, ("SPX", 9))
    assert [c.kind for c in cols] == ["modeled"] * 3 + ["live"] + ["held"] * 3 + ["modeled"] * 2
    live, held = cols[3], cols[4]
    assert live.book.vol.sum() > 0 and held.book.vol.sum() == live.book.vol.sum()
    assert [H.col_mode(c, "oi_vol") for c in cols] == ["oi"] * 3 + ["oi_vol"] * 4 + ["oi"] * 2

    seen = []
    monkeypatch.setattr(H, "flip_of", lambda b, spot, at_s, mode, *a, **k: seen.append(mode) or {"oi": 1.0, "oi_vol": 2.0}[mode])
    strikes = sorted({float(k) for k in live.book.K})
    s = H._session(cols, None, "oi_vol", strikes)["session"]
    assert s["flip"] == [1.0] * 3 + [2.0] * 4 + [1.0] * 2             # each flip comes from its own kind of positions
    n_live, n_held = np.array(s["net"][3], float), np.array(s["net"][4], float)
    oi_held = np.array(H._session([held], None, "oi", strikes)["session"]["net"][0], float)
    assert np.abs(n_held - n_live).sum() < np.abs(n_held - oi_held).sum()


def test_past_marks_never_compare_open_interest_with_volume(monkeypatch):
    """2026-12-16 live: after a relaunch the 15, 30 and 60 minute marks were open interest beside bars with volume."""
    monkeypatch.setenv("GEXLAB_DEMO", "0")
    ch = chain(now=at(10, 40))
    for c in ch.contracts:
        c.volume = 500 if c.type == "call" else 0
    H.observe(ch, CAL)
    book = H.Book.from_contracts(contracts(now=at(10, 55)), CAL)
    cols = H.session_columns("SPX", D, bars(at(9, 30), 86), book, 7000.0, ("SPX", 11))   # to 10:55, live at 10:40
    strikes = sorted({float(k) for k in book.K})
    oi, none_missing = H._ago(cols, None, "oi", strikes, True)
    vol, missing = H._ago(cols, None, "oi_vol", strikes, True)
    assert none_missing == [] and all(oi[k] for k in ("15", "30", "60"))
    assert missing == [30, 60] and vol["30"] is None and vol["60"] is None
    assert vol["15"]["kind"] == "live"
    size = lambda s: sum(abs(x or 0) for x in s["gex"])                                   # noqa: E731
    assert size(vol["15"]) != pytest.approx(size(oi["15"]), rel=1e-3)                     # it counts that minute's volume


def test_modeled_column_matches_live_when_nothing_moved(monkeypatch):
    monkeypatch.setenv("GEXLAB_DEMO", "0")
    ch = chain(now=at(10, 0))
    live = H.Book.from_contracts(ch.contracts, CAL)
    g_live, _ = H.values(live, 7000.0, at(10, 1).timestamp(), "oi")
    cols = H.session_columns("SPX", D, bars(at(10, 0), 1), live, 7000.0, ("SPX", 2))
    g_mod, _ = H.values(cols[0].book, cols[0].spot, cols[0].at_s, "oi")
    assert cols[0].kind == "modeled" and np.allclose(g_mod, g_live, rtol=1e-4)


def test_buffer_keeps_the_most_recent_tickers(monkeypatch):
    monkeypatch.setenv("GEXLAB_DEMO", "0")
    for t in ("SPX", "SPY", "QQQ", "IWM", "AAPL", "TSLA", "NVDA"):
        ch = chain(now=at(11, 0))
        ch.ticker = t
        H.observe(ch, CAL)
    assert "SPX" not in H._SESS and "NVDA" in H._SESS
    assert len(H.live_columns("SPX", D)) == 1 and len(H._SESS) == H.MAX_TICKERS        # its minute comes back from disk


def vol_chain(now, vol=500, ticker="SPX"):
    ch = chain(now=now)
    ch.ticker = ticker
    for c in ch.contracts:
        c.volume = vol if c.type == "call" else 0
    return ch


def test_saved_minutes_survive_a_relaunch(monkeypatch):
    monkeypatch.setenv("GEXLAB_DEMO", "0")
    H.observe(vol_chain(at(10, 0)), CAL)
    H.observe(vol_chain(at(10, 1), 900), CAL)
    H.observe(vol_chain(at(10, 0), 70, "BRK.B"), CAL)
    before = H.live_columns("SPX", D)
    H.reset()                                                         # what a relaunch does to memory
    after = H.live_columns("SPX", D)
    assert [(c.t, c.spot, c.at_s, c.kind) for c in after] == [(c.t, c.spot, c.at_s, c.kind) for c in before]
    for a, b in zip(after, before):
        assert a.book.expiries == b.book.expiries
        for k in H._ARRAYS:
            x, y = getattr(a.book, k), getattr(b.book, k)
            assert x.dtype == y.dtype and np.array_equal(x, y)
    H.reset()
    H.observe(vol_chain(at(10, 20), 950), CAL)                        # or the first live chain comes before any view
    assert [c.t for c in H.live_columns("SPX", D)] == [at(10, 0), at(10, 1), at(10, 20)]
    assert H._dir("../x", D).parent == H._dir("SPX", D).parent
    assert len(H.live_columns("BRK.B", D)) == 1 and H.live_columns("SPY", D) == []
    assert H.live_columns("SPX", D + timedelta(days=1)) == []


def test_damaged_saved_minutes_are_skipped(monkeypatch):
    monkeypatch.setenv("GEXLAB_DEMO", "0")
    for m in (0, 1, 2):
        H.observe(vol_chain(at(10, m)), CAL)
    files = sorted(H._dir("SPX", D).glob("*.npz"))
    files[0].write_bytes(b"not a zip")
    files[1].write_bytes(files[1].read_bytes()[:200])
    H.reset()
    assert [c.t for c in H.live_columns("SPX", D)] == [at(10, 2)]


def test_saving_drops_earlier_sessions_and_nothing_else(monkeypatch):
    monkeypatch.setenv("GEXLAB_DEMO", "0")
    root = config.HEAT_DIR
    for name in ("2026-12-08", "2026-12-10", "notes"):
        (root / name / "t_SPX").mkdir(parents=True)
    H.observe(vol_chain(at(10, 0)), CAL)
    assert sorted(p.name for p in root.iterdir()) == ["2026-12-09", "2026-12-10", "notes"]


def test_a_failed_save_never_breaks_the_map(monkeypatch):
    monkeypatch.setenv("GEXLAB_DEMO", "0")
    def full(*a, **k):
        raise OSError("disk full")
    monkeypatch.setattr(H, "atomic_write_bytes", full)
    H.observe(vol_chain(at(10, 0)), CAL)
    assert len(H.live_columns("SPX", D)) == 1


def test_session_not_modeled_for_another_day(monkeypatch):
    monkeypatch.setenv("GEXLAB_DEMO", "0")
    book = H.Book.from_contracts(contracts(), CAL)
    cols = H.session_columns("SPX", D, bars(at(10, 0), 5), book, 7000.0, ("SPX", 3), model=False)
    assert cols == []


def test_flip_counts_strikes_far_from_spot_like_the_map():
    """2026-12-15 live: strikes beyond 10% of spot were dropped, so SPY's flip sat 4 points from the map's."""
    far = date(2026, 12, 31)
    cs = [Contract(symbol=f"F{k}{typ[0]}", root="SPXW", expiry=far, settlement="PM", strike=float(k), type=typ, iv=0.35,
                   oi=9000 if (k < 6300 and typ == "put") else 900 if (k >= 7000 and typ == "call") else 50)
          for k in range(5700, 8305, 50) for typ in ("call", "put")]
    cs = G.finalize(cs, 7000.0, at(11, 0), CAL)
    lv, _, _ = G.compute_levels("SPX", cs, 7000.0)
    book = H.Book.from_contracts(cs, CAL)
    grid = G.sweep_grid("SPX", 7000.0)
    flip = H.flip_of(book, 7000.0, at(11, 0).timestamp(), "oi", grid=grid)
    assert flip == pytest.approx(lv.nearest_zero_gamma, abs=1e-2)
    cut = book.subset(np.abs(book.K / 7000.0 - 1) <= 0.10)                # what the old band kept
    old = H.flip_of(cut, 7000.0, at(11, 0).timestamp(), "oi", grid=grid)
    assert old is None or abs(old - lv.nearest_zero_gamma) > 1            # so this chain would catch it


def test_session_flip_uses_the_wide_sweep(monkeypatch):
    monkeypatch.setenv("GEXLAB_DEMO", "0")
    book = H.Book.from_contracts(contracts(), CAL)
    narrow = H.flip_of(book, 7000.0, at(11, 0).timestamp(), "oi", 0.001, 11)
    wide = H.flip_of(book, 7000.0, at(11, 0).timestamp(), "oi", config.SWEEP_BAND, 161)
    full = H.flip_of(book, 7000.0, at(11, 0).timestamp(), "oi", grid=G.sweep_grid("SPX", 7000.0))
    assert narrow is None or wide is not None
    if full is not None:
        assert wide == pytest.approx(full, abs=2.0)


def test_observe_never_raises_without_a_calendar(monkeypatch):
    monkeypatch.setenv("GEXLAB_DEMO", "0")
    from gexlab import service

    def boom():
        raise RuntimeError("calendar down")
    monkeypatch.setattr(service, "get_calendar", boom)
    H.observe(chain(now=at(11, 0)))                                   # swallowed: the map request is unaffected
    assert H.live_columns("SPX", D) == []


def test_apply_volume_survives_a_malformed_bar():
    cs = [Contract(symbol="A", root="SPY", expiry=D, settlement="PM", strike=700.0, type="call")]
    apply_volume(cs, {"A": {"dailyBar": {"t": "2026-12-09T05:00:00Z", "v": "lots"}}}, D)
    assert cs[0].volume is None


# ---------------------------------------------------------------- API (demo)

@pytest.fixture
def client(monkeypatch):
    monkeypatch.setenv("GEXLAB_DEMO", "1")
    from gexlab import api, service
    service._CHAINS.clear()
    service._LEVEL_CACHE.clear()
    return TestClient(api.app, base_url="http://127.0.0.1")


@pytest.mark.parametrize("view", ["board", "session", "profiles", "pane"])
def test_api_views_demo(client, view):
    r = client.get("/api/heatmap", params={"ticker": "SPX", "view": view, "positions": "oi", "range": 3})
    assert r.status_code == 200
    j = r.json()
    assert j["view"] == view and j["strikes"] and j["levels"]["call_wall"] is not None
    if view == "board":
        assert len(j["expiries"]) >= 1 and len(j["expiries"][0]["call"]) == len(j["strikes"])
    else:
        assert j["candles"]["bars"] and j["candles"]["source"] == "demo"
    if view == "session":
        s = j["session"]
        assert len(s["times"]) == len(s["net"]) == len(s["kind"]) and len(s["net"][0]) == len(j["strikes"])
    if view == "profiles":
        assert set(j["ago"]) == {"15", "30", "60"}


def test_api_levels_match_the_map(client):
    m = client.get("/api/map", params={"ticker": "SPY"}).json()["levels"]
    h = client.get("/api/heatmap", params={"ticker": "SPY", "view": "pane"}).json()["levels"]
    assert (h["call_wall"], h["put_wall"]) == (m["call_wall"], m["put_wall"])
    assert h["flip"] == pytest.approx(m["nearest_zero_gamma"], abs=1e-3)


@pytest.fixture
def volume_client(client, monkeypatch):
    """The demo chain with today's volume on it: calls trade far more than puts."""
    real = service.cached_chain

    def cached(ticker, *a, **k):
        ch, slot, stale = real(ticker, *a, **k)
        ch = dataclasses.replace(ch, contracts=[dataclasses.replace(c, volume=3000 if c.type == "call" else 200)
                                                for c in ch.contracts])
        return ch, slot, stale
    monkeypatch.setattr(service, "cached_chain", cached)
    service._LEVEL_CACHE.clear()
    yield client
    service._LEVEL_CACHE.clear()


def test_map_with_volume_moves_every_number_together(volume_client):
    """2026-12-14: the chart switched to OI + volume while Levels now stayed on open interest."""
    get = lambda **k: volume_client.get("/api/map", params={"ticker": "SPY", **k}).json()   # noqa: E731
    oi, vol = get(), get(positions="oi_vol")
    assert oi["positions_used"] == "oi" and vol["positions_used"] == "oi_vol" and vol["volume_available"]
    assert vol["totals"]["net_gex"] > oi["totals"]["net_gex"] and vol["dex"]["call_usd"] > oi["dex"]["call_usd"]
    assert vol["totals"]["net_gex"] == pytest.approx(vol["totals"]["call_gex"] + vol["totals"]["put_gex"])
    assert sum(r["net_gex"] for r in vol["by_expiry"]) == pytest.approx(vol["totals"]["net_gex"], rel=1e-9)
    assert vol["levels"]["regime"] == "positive" and vol["profile_curve"] != oi["profile_curve"]
    # what stays on open interest: the OI counts, coverage, quotes and the 10:00 capture
    assert [(r["call_oi"], r["put_oi"]) for r in vol["strikes"]] == [(r["call_oi"], r["put_oi"]) for r in oi["strikes"]]
    assert vol["coverage"] == oi["coverage"] and vol["frozen_today"]["status"] == oi["frozen_today"]["status"]
    if vol["magnitude"]:
        assert vol["magnitude"]["percentile"] is None and vol["magnitude"]["percentile_note"]
    assert get()["totals"] == oi["totals"]                              # the switch never leaks into open interest


def test_map_with_volume_matches_the_heat_views(volume_client):
    exp = volume_client.get("/api/expirations", params={"ticker": "SPY"}).json()["expirations"][0]["date"]
    for pos in ("oi", "oi_vol"):
        m = volume_client.get("/api/map", params={"ticker": "SPY", "expiries": exp, "positions": pos}).json()
        h = volume_client.get("/api/heatmap", params={"ticker": "SPY", "view": "pane", "expiries": exp, "positions": pos,
                                                      "range": 5}).json()
        assert (h["levels"]["call_wall"], h["levels"]["put_wall"]) == (m["levels"]["call_wall"], m["levels"]["put_wall"])
        if m["levels"]["nearest_zero_gamma"] is None:
            assert h["levels"]["flip"] is None
        else:
            assert h["levels"]["flip"] == pytest.approx(m["levels"]["nearest_zero_gamma"], abs=0.1)
        net = {r["strike"]: r["net_gex"] for r in m["strikes"]}
        for k, g in zip(h["strikes"], h["now"]["gex"]):
            assert g == pytest.approx(net[k], rel=1e-3, abs=5)


def test_map_without_volume_says_so(client):
    ch, _, _ = service.cached_chain("SPY")
    if any(c.volume for c in ch.contracts):
        pytest.skip("the demo chain carries volume")
    m = client.get("/api/map", params={"ticker": "SPY", "positions": "oi_vol"}).json()
    assert m["positions"] == "oi_vol" and m["positions_used"] == "oi" and not m["volume_available"]
    assert client.get("/api/map", params={"ticker": "SPY", "positions": "flow"}).status_code == 422


def test_board_levels_follow_the_selected_expiry(client):
    exps = client.get("/api/expirations", params={"ticker": "SPY"}).json()["expirations"]
    first = exps[0]["date"]
    m = client.get("/api/map", params={"ticker": "SPY", "expiries": first}).json()["levels"]
    b = client.get("/api/heatmap", params={"ticker": "SPY", "view": "board", "expiries": first}).json()
    assert (b["levels"]["call_wall"], b["levels"]["put_wall"]) == (m["call_wall"], m["put_wall"])
    assert b["levels"]["flip"] == pytest.approx(m["nearest_zero_gamma"], abs=1e-3)   # the map rounds to 4 places
    assert len(b["expiries"]) > 1                                       # the cells still show every expiry
    # the wall sizes are the selected expiry's own call and put GEX at those strikes
    e = next(x for x in b["expiries"] if x["expiry"] == first)
    ks = b["strikes"]
    if b["levels"]["call_wall"] in ks:
        i = ks.index(b["levels"]["call_wall"])
        assert b["levels"]["call_wall_gex"] == pytest.approx(e["call"][i], rel=1e-3, abs=1.0)
        assert b["levels"]["call_wall_gex"] > 0
    if b["levels"]["put_wall"] in ks:
        i = ks.index(b["levels"]["put_wall"])
        assert b["levels"]["put_wall_gex"] == pytest.approx(e["put"][i], rel=1e-3, abs=1.0)
        assert b["levels"]["put_wall_gex"] < 0


def test_api_rejects_bad_params(client):
    assert client.get("/api/heatmap", params={"ticker": "SPX", "view": "nope"}).status_code == 422
    assert client.get("/api/heatmap", params={"ticker": "SPX", "positions": "flow"}).status_code == 422
    assert client.get("/api/heatmap", params={"ticker": "SPX", "range": 25}).status_code == 422
