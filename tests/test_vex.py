"""Unit tests for Board VEX (Vanna Exposure): bsm.vanna() guards, heatmap._board() aggregation, and demo API."""
from __future__ import annotations

import math
from datetime import date, datetime, timezone

import pytest
from fastapi.testclient import TestClient

from gexlab import config, heatmap as H
from gexlab.engine import bsm
from gexlab.engine import gex as G
from gexlab.engine.calendar import NY, TradingCalendar
from gexlab.models import Contract

UTC = timezone.utc
D0 = date(2026, 12, 18)
D1 = date(2026, 12, 21)
CAL = TradingCalendar.weekdays(date(2026, 12, 1), date(2026, 12, 31))


def _make_contract(
    symbol: str,
    strike: float,
    expiry: date,
    opt_type: str = "call",
    oi: int = 1000,
    volume: int = 0,
    iv: float = 0.20,
    multiplier: int = 100,
) -> Contract:
    return Contract(
        symbol=symbol,
        root="SPXW",
        expiry=expiry,
        settlement="PM",
        strike=strike,
        type=opt_type,
        multiplier=multiplier,
        oi=oi,
        volume=volume,
        iv=iv,
    )


def test_bsm_vanna_matches_finite_difference_delta_wrt_sigma():
    S, K, T, r, sigma, q = 6000.0, 6050.0, 14.0 / 365.0, 0.0, 0.18, 0.0
    eps = 1e-5
    ana = bsm.vanna(S, K, T, r, sigma, q)
    assert math.isfinite(ana)
    for opt_type in ("call", "put"):
        d_up = bsm.delta(S, K, T, r, sigma + eps, opt_type, q)
        d_dn = bsm.delta(S, K, T, r, sigma - eps, opt_type, q)
        fd = (d_up - d_dn) / (2.0 * eps)
        assert ana == pytest.approx(fd, rel=1e-6, abs=1e-6)


def test_bsm_vanna_boundary_guards():
    min_t = config.VEX_MIN_T_H / H.HOURS_PER_YEAR
    assert bsm.vanna(0.0, 100.0, 0.05, 0.0, 0.2) == 0.0
    assert bsm.vanna(-100.0, 100.0, 0.05, 0.0, 0.2) == 0.0
    assert bsm.vanna(100.0, 0.0, 0.05, 0.0, 0.2) == 0.0
    assert bsm.vanna(100.0, 100.0, 0.0, 0.0, 0.2) == 0.0
    assert bsm.vanna(100.0, 100.0, -0.01, 0.0, 0.2) == 0.0
    assert bsm.vanna(True, 100.0, 0.05, 0.0, 0.2) == 0.0
    # 0DTE T < VEX_MIN_T_H guardrail returns 0.0.
    assert bsm.vanna(100.0, 100.0, min_t * 0.5, 0.0, 0.2) == 0.0
    assert bsm.vanna(100.0, 100.0, min_t * 1.1, 0.0, 0.2) != 0.0
    # IV <= 0 or outside [IV_MIN, IV_MAX] returns 0.0.
    assert bsm.vanna(100.0, 100.0, 0.05, 0.0, 0.0) == 0.0
    assert bsm.vanna(100.0, 100.0, 0.05, 0.0, -0.2) == 0.0
    assert bsm.vanna(100.0, 100.0, 0.05, 0.0, config.IV_MIN * 0.5) == 0.0
    assert bsm.vanna(100.0, 100.0, 0.05, 0.0, config.IV_MAX * 1.5) == 0.0
    # Non-finite inputs return 0.0.
    assert bsm.vanna(math.nan, 100.0, 0.05, 0.0, 0.2) == 0.0
    assert bsm.vanna(100.0, 100.0, math.inf, 0.0, 0.2) == 0.0


def test_board_vex_matches_scalar_vanna_and_preserves_gex():
    spot = 100.0
    now = datetime(2026, 12, 18, 12, 0, tzinfo=NY).astimezone(UTC)
    raw = [
        _make_contract("C104", 104.0, D1, "call", oi=5000, iv=0.20),
        _make_contract("P96", 96.0, D1, "put", oi=4000, iv=0.22),
        _make_contract("P104", 104.0, D1, "put", oi=3000, iv=0.21),
    ]
    contracts = G.finalize(raw, spot, now, CAL)
    book = H.Book.from_contracts(contracts, CAL)
    grid = G.sweep_grid("SPX", spot)
    board = H._board(book, spot, now.timestamp(), "oi", 5.0, None, grid)

    assert board["vex_min_t_hours"] == config.VEX_MIN_T_H
    assert board["align_rel_floor"] == config.NEUTRAL_FRAC
    # strikes = [104.0, 96.0]
    assert board["strikes"] == [104.0, 96.0]
    col = board["expiries"][0]
    assert col["expiry"] == D1.isoformat()
    assert col["vex_clamped"] == [False, False]

    # Existing GEX values stay identical to values().
    g_arr, _ = H.values(book, spot, now.timestamp(), "oi")
    g_calls = H._round(H.per_strike(book, g_arr * (book.sign > 0), board["strikes"]))
    g_puts = H._round(H.per_strike(book, g_arr * (book.sign < 0), board["strikes"]))
    assert col["call"] == g_calls
    assert col["put"] == g_puts

    # Verify each VEX cell against scalar bsm.vanna.
    t_d1 = (book.settle_s[0] - now.timestamp()) / (365.0 * 24.0 * 3600.0)
    c104_expected = round(bsm.vanna(spot, 104.0, t_d1, 0.0, 0.20, 0.0) * 5000 * 100 * spot * 0.01)
    p104_expected = round(-bsm.vanna(spot, 104.0, t_d1, 0.0, 0.21, 0.0) * 3000 * 100 * spot * 0.01)
    p96_expected = round(-bsm.vanna(spot, 96.0, t_d1, 0.0, 0.22, 0.0) * 4000 * 100 * spot * 0.01)

    assert col["vex_call"] == [c104_expected, 0.0]
    assert col["vex_put"] == [p104_expected, p96_expected]

    # Sign alignment checks:
    # OTM call (K > S): GEX > 0, VEX > 0 -> aligned +/+
    assert col["call"][0] > 0 and col["vex_call"][0] > 0
    # ITM put (K > S): GEX < 0, VEX < 0 -> aligned -/-
    assert col["put"][0] < 0 and col["vex_put"][0] < 0
    # OTM put (K < S): GEX < 0, VEX > 0 -> diverged
    assert col["put"][1] < 0 and col["vex_put"][1] > 0


def test_board_vex_clamps_near_expiry_contracts():
    spot = 100.0
    # 15 minutes before 16:00 ET settlement (< 0.5h cutoff).
    near_close = datetime(2026, 12, 18, 15, 45, tzinfo=NY).astimezone(UTC)
    raw = [
        _make_contract("C100_0DTE", 100.0, D0, "call", oi=2000, iv=0.20),
        _make_contract("P100_0DTE", 100.0, D0, "put", oi=2000, iv=0.20),
        _make_contract("C104_NEXT", 104.0, D1, "call", oi=2000, iv=0.20),
    ]
    contracts = G.finalize(raw, spot, near_close, CAL)
    book = H.Book.from_contracts(contracts, CAL)
    grid = G.sweep_grid("SPX", spot)
    board = H._board(book, spot, near_close.timestamp(), "oi", 5.0, None, grid)

    # strikes = [104.0, 100.0]
    d0_col = next(c for c in board["expiries"] if c["expiry"] == D0.isoformat())
    d1_col = next(c for c in board["expiries"] if c["expiry"] == D1.isoformat())

    assert d0_col["vex_call"][1] == 0.0
    assert d0_col["vex_put"][1] == 0.0
    assert d0_col["vex_clamped"] == [False, True]
    assert d1_col["vex_clamped"] == [False, False]
    assert d1_col["vex_call"][0] > 0


def test_board_vex_oi_vol_uses_same_position_weights():
    spot = 100.0
    now = datetime(2026, 12, 18, 12, 0, tzinfo=NY).astimezone(UTC)
    raw = [
        _make_contract("C104", 104.0, D1, "call", oi=1000, volume=500, iv=0.20),
        _make_contract("P96", 96.0, D1, "put", oi=800, volume=200, iv=0.22),
    ]
    contracts = G.finalize(raw, spot, now, CAL)
    book = H.Book.from_contracts(contracts, CAL)
    grid = G.sweep_grid("SPX", spot)

    b_oi = H._board(book, spot, now.timestamp(), "oi", 5.0, None, grid)
    b_vol = H._board(book, spot, now.timestamp(), "oi_vol", 5.0, None, grid)

    c_oi = b_oi["expiries"][0]["vex_call"][0]
    c_vol = b_vol["expiries"][0]["vex_call"][0]
    p_oi = b_oi["expiries"][0]["vex_put"][1]
    p_vol = b_vol["expiries"][0]["vex_put"][1]

    assert c_vol == pytest.approx(c_oi * 1.5, abs=1.0)
    assert p_vol == pytest.approx(p_oi * 1.25, abs=1.0)


def test_api_board_exposes_vex_fields_in_demo(monkeypatch):
    monkeypatch.setenv("GEXLAB_DEMO", "1")
    from gexlab import api, service

    service._CHAINS.clear()
    service._LEVEL_CACHE.clear()
    client = TestClient(api.app, base_url="http://127.0.0.1")
    r = client.get("/api/heatmap", params={"ticker": "SPX", "view": "board", "positions": "oi", "range": 3})
    assert r.status_code == 200
    j = r.json()
    assert j["vex_min_t_hours"] == config.VEX_MIN_T_H
    assert j["align_rel_floor"] == config.NEUTRAL_FRAC
    n = len(j["strikes"])
    assert len(j["expiries"]) >= 1
    for col in j["expiries"]:
        assert len(col["call"]) == n
        assert len(col["put"]) == n
        assert len(col["vex_call"]) == n
        assert len(col["vex_put"]) == n
        assert len(col["vex_clamped"]) == n
