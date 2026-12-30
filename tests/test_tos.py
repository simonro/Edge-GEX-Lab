"""thinkorswim export (2026-12-01): level log, thinkScript text, /api/tos in demo mode."""
from datetime import date, datetime, timezone

import pytest
from fastapi.testclient import TestClient

from gexlab import config, tos
from gexlab.engine.calendar import NY, TradingCalendar

UTC = timezone.utc
D = date(2026, 12, 1)
LOG = [
    {"ts": "2026-12-01T14:45:00Z", "expiry": "2026-12-01", "spot": 7060, "call_wall": 7200, "put_wall": 7100, "flip": 7410},
    {"ts": "2026-12-01T15:30:00Z", "expiry": "2026-12-01", "spot": 7080, "call_wall": 7200, "put_wall": 7050, "flip": 7410},
    {"ts": "2026-12-01T16:10:00Z", "expiry": "2026-12-01", "spot": 7090, "call_wall": 7150, "put_wall": 7050, "flip": 7385},
]


def ms(iso):
    return int(datetime.fromisoformat(iso.replace("Z", "+00:00")).timestamp() * 1000)


def test_segments_keep_only_changes():
    assert tos._segments(LOG, "call_wall") == [(ms(LOG[0]["ts"]), 7200.0), (ms(LOG[2]["ts"]), 7150.0)]
    assert tos._segments(LOG, "put_wall") == [(ms(LOG[0]["ts"]), 7100.0), (ms(LOG[1]["ts"]), 7050.0)]


def test_script_steps_colors_and_date_guard():
    s = tos.script("SPX", D, LOG, label="SPX index points")
    assert "def today = GetYYYYMMDD() == 20261201;" in s
    assert f"if t >= {ms(LOG[2]['ts'])} then 7150 else if t >= {ms(LOG[0]['ts'])} then 7200 else Double.NaN" in s
    assert "CallWall.AssignValueColor(if CallWallN <= 0 then Color.CYAN else Color.GREEN);" in s
    assert "PutWall.AssignValueColor(if PutWallN <= 0 then Color.CYAN else Color.MAGENTA);" in s
    assert "GammaFlip.AssignValueColor(if GammaFlipN <= 0 then Color.CYAN else Color.YELLOW);" in s
    assert s.count("AddChartBubble(") == 3 and "—" not in s and "–" not in s


def test_futures_conversion_rounds_to_the_tick():
    s = tos.script("SPX", D, LOG[:1], label="/ESZ26 futures prices", basis=31.13, tick=0.25)
    assert "then 7231.25 else Double.NaN" in s           # 7200 + 31.13 = 7231.13 -> 7231.25


def test_missing_level_is_said_not_plotted():
    s = tos.script("SPX", D, [{**LOG[0], "flip": None}], label="SPX index points")
    assert "# Gamma flip: no value logged yet today." in s and "plot GammaFlip" not in s


def test_flip_rounds_to_the_strike_grid():
    assert tos._round(7409.3, tos.flip_step("SPX", 7060)) == 7410.0
    assert tos.flip_step("SPY", 706) == 1.0 and tos.flip_step("XYZ", 40) == 0.5


def test_record_appends_only_on_change(tmp_path, monkeypatch):
    monkeypatch.setattr(config, "ROOT", tmp_path)
    monkeypatch.setenv("GEXLAB_DEMO", "0")
    cal = TradingCalendar.weekdays(date(2026, 11, 1), date(2026, 12, 31))
    now = datetime(2026, 12, 1, 10, 30, tzinfo=NY).astimezone(UTC)
    levels = iter([{"expiry": "2026-12-01", "spot": 7060, "call_wall": 7200, "put_wall": 7100, "flip": 7410}] * 2
                  + [{"expiry": "2026-12-01", "spot": 7070, "call_wall": 7175, "put_wall": 7100, "flip": 7410}])
    monkeypatch.setattr(tos, "zero_dte_levels", lambda *a: next(levels))

    class Ch:
        class spot:
            ts = now
    assert tos.record("SPX", Ch, cal, now) is not None
    assert tos.record("SPX", Ch, cal, now) is None          # same levels: nothing appended
    assert tos.record("SPX", Ch, cal, now)["call_wall"] == 7175
    assert [r["call_wall"] for r in tos.load("SPX", D)] == [7200, 7175]
    closed = datetime(2026, 12, 1, 17, 0, tzinfo=NY).astimezone(UTC)
    assert tos.record("SPX", Ch, cal, closed) is None        # market hours only


def test_api_demo_returns_a_study(monkeypatch):
    monkeypatch.setenv("GEXLAB_DEMO", "1")
    from gexlab.api import app
    r = TestClient(app, base_url="http://127.0.0.1").get("/api/tos", params={"ticker": "SPX"})
    assert r.status_code == 200
    j = r.json()
    assert j["positions"] == 1 and "plot CallWall" in j["script"] and "declare upper;" in j["script"]
    f = TestClient(app, base_url="http://127.0.0.1").get("/api/tos", params={"ticker": "SPX", "target": "futures"})
    assert f.status_code == 200 and "futures prices" in f.json()["script"]
    assert TestClient(app, base_url="http://127.0.0.1").get("/api/tos", params={"ticker": "SPX", "target": "x"}).status_code == 422
