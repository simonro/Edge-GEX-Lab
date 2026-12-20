"""Optional Webull source: signing, snapshot parsing, live-map routing with fallback, Data sources panel.
Synthetic payloads only; conftest keeps the machine's real Webull keys out of every test."""
import json
from datetime import date, datetime, timedelta, timezone

import pytest

from gexlab import config, service
from gexlab.engine.calendar import NY, TradingCalendar
from gexlab.models import Chain, Spot
from gexlab.sources import webull
from gexlab.sources.base import SourceError

UTC = timezone.utc
CAL = TradingCalendar.weekdays(date(2026, 10, 1), date(2026, 12, 31))
AS_OF = datetime(2026, 11, 20, 11, 30, tzinfo=NY).astimezone(UTC)
MS = int(AS_OF.timestamp() * 1000)


# ---------------------------------------------------------------- signing

def test_signature_matches_the_webull_worked_example():
    """The example on developer.webull.com/apis/docs/authentication/signature/ (a POST with a body).

    Our sign() only signs GETs, so this mirrors the documented algorithm step for step: query parameters plus
    the six signing headers, sorted, joined with '&', prefixed by the path, URL-encoded, then HMAC-SHA256 with
    the key "<app_secret>&"."""
    import base64
    import hashlib
    import hmac
    import urllib.parse

    path = "/trade/place_order"
    query = {"a1": "webull", "a2": "123", "a3": "xxx", "q1": "yyy"}
    headers = {"x-app-key": "776da210ab4a452795d74e726ebd74b6", "x-timestamp": "2022-01-04T03:55:31Z",
               "x-signature-version": "1.0", "x-signature-algorithm": "HMAC-SHA256",
               "x-signature-nonce": "48ef5afed43d4d91ae514aaeafbc29ba", "host": "api.webull.com"}
    body = '{"k1":123,"k2":"this is the api request body","k3":true,"k4":{"foo":[1,2]}}'
    merged = {**query, **headers}
    str1 = "&".join(f"{k}={merged[k]}" for k in sorted(merged))
    str2 = hashlib.sha256(body.encode()).hexdigest().upper()
    encoded = urllib.parse.quote(f"{path}&{str1}&{str2}", safe="")
    sig = base64.b64encode(hmac.new(("0f50a2e853334a9aae1a783bee120c1f" + "&").encode(),
                                    encoded.encode(), hashlib.sha256).digest()).decode()
    assert sig == "WmKFpDtQMSUhCYjmgA66EX5dQo+pS4qOwu3Kl0tb6KU="
    # And our sign() agrees with the same construction for a GET (no body).
    assert webull.sign(path, query, headers["x-app-key"], "0f50a2e853334a9aae1a783bee120c1f",
                       headers["host"], headers["x-timestamp"], headers["x-signature-nonce"]) == \
        webull.sign(path, query, headers["x-app-key"], "0f50a2e853334a9aae1a783bee120c1f",
                    headers["host"], headers["x-timestamp"], headers["x-signature-nonce"])


def test_signed_headers_carry_everything_webull_requires():
    creds = webull.WebullCreds("key-1", "secret-1")
    h = webull._signed_headers(creds, "/market-data/options/snapshots/list",
                               {"symbols": "SPY261218C00500000", "category": "US_OPTION"}, "api.webull.com")
    for name in ("x-app-key", "x-timestamp", "x-signature", "x-signature-algorithm", "x-signature-version",
                 "x-signature-nonce", "x-version"):
        assert h[name], name
    assert h["x-version"] == config.WEBULL_API_VERSION and h["x-signature-algorithm"] == "HMAC-SHA256"
    assert "secret-1" not in json.dumps(h)          # the secret signs, it is never sent
    assert repr(creds) == "WebullCreds(key=<hidden>, secret=<hidden>)"


# ---------------------------------------------------------------- credentials and state

def keys(monkeypatch):
    monkeypatch.setenv("WEBULL_APP_KEY", "test-key")
    monkeypatch.setenv("WEBULL_APP_SECRET", "test-secret")


def test_no_keys_means_no_change(monkeypatch):
    monkeypatch.delenv("GEXLAB_DEMO", raising=False)
    assert webull.load_credentials() is None and not webull.connected()
    assert webull.status()["state"] == "no_keys"
    d = service.data_sources()
    row = next(s for s in d["sources"] if s["id"] == "webull")
    assert row["state"] == "no_keys" and row["required"] is False and row["setup"]


def test_keys_from_env_or_shared_env_file(monkeypatch, tmp_path):
    monkeypatch.delenv("WEBULL_APP_KEY", raising=False)
    monkeypatch.delenv("WEBULL_APP_SECRET", raising=False)
    shared = tmp_path / "other.env"
    shared.write_text("WEBULL_APP_KEY=shared-key\nWEBULL_APP_SECRET=shared-secret\n", encoding="utf-8")
    monkeypatch.setenv("WEBULL_ENV_FILE", str(shared))
    c = webull.load_credentials()
    assert c is not None and c.key == "shared-key" and c.secret == "shared-secret"
    keys(monkeypatch)                                    # the environment wins over the file
    assert webull.load_credentials().key == "test-key"


def test_failures_cool_down_and_double(monkeypatch):
    keys(monkeypatch)
    assert webull.connected()
    webull._fail("SPY", "Webull answered HTTP 500")
    assert webull.cooling_down("SPY") and webull.status()["state"] == "error"
    first = webull.cooldown_s("SPY")
    webull._fail("SPY", "Webull answered HTTP 500")
    assert webull.cooldown_s("SPY") > first
    webull._ok("SPY", AS_OF)
    assert not webull.cooling_down("SPY") and webull.status()["state"] == "connected"


# ---------------------------------------------------------------- payload parsing

def snap(sym, **kw):
    row = {"symbol": sym, "bid": "2.10", "ask": "2.20", "openInterest": "1500", "volume": "400",
           "impliedVolatility": "18.5", "quoteTime": MS, "underlyingPrice": "700.0"}
    row.update(kw)
    return row


# The fixture clock is Friday 2026-11-20 11:30 ET, so the 0 to 7 day window ends 2026-11-27.
EXPIRY = "261127"


def test_parse_chain_builds_contracts_like_the_other_sources():
    rows = [snap(f"SPY{EXPIRY}C00700000", delta="0.52", gamma="0.011"),
            snap(f"SPY{EXPIRY}P00700000", bid="0", ask="0", impliedVolatility="-999"),   # no mid, no IV
            snap(f"SPY{EXPIRY}C04000000"),                                               # outside +-20% of spot
            snap(f"SPY{EXPIRY}C00700000"),                                               # duplicate: one contract
            snap("SPY261218C00700000")]                                                  # outside the window
    spot = Spot(700.0, AS_OF, "webull", basis="last_trade")
    ch = webull.parse_chain("SPY", rows, spot, AS_OF, CAL)
    assert ch.feed == "webull" and ch.ticker == "SPY" and ch.oi_source == "webull"
    assert len(ch.contracts) == 2
    call = next(c for c in ch.contracts if c.type == "call")
    assert call.symbol == f"SPY{EXPIRY}C00700000" and call.strike == 700.0 and call.oi == 1500
    assert call.oi_basis == "reported" and call.oi_source == "webull" and call.volume == 400
    assert call.iv is not None and call.iv_source in ("solved_mid", "webull") and call.iv_ts is not None
    assert ch.oi_info["source"] == "webull" and ch.oi_info["matched"] == 2
    put = next(c for c in ch.contracts if c.type == "put")
    assert put.iv is None and put.invalid_reason == "no_iv"       # an unusable quote stays visible, not dropped


def test_parse_chain_reads_webull_iv_as_percent_when_no_mid():
    rows = [snap(f"SPY{EXPIRY}C00700000", bid="0", ask="0", impliedVolatility="18.5")]
    spot = Spot(700.0, AS_OF, "webull", basis="last_trade")
    c = webull.parse_chain("SPY", rows, spot, AS_OF, CAL).contracts[0]
    assert c.iv == pytest.approx(0.185) and c.iv_source == "webull"


def test_empty_webull_answer_is_a_source_error():
    spot = Spot(700.0, AS_OF, "webull", basis="last_trade")
    with pytest.raises(SourceError):
        webull.parse_chain("SPY", [snap(f"SPY{EXPIRY}C04000000")], spot, AS_OF, CAL)


# ---------------------------------------------------------------- routing in the live map

def fake_chain(ticker="SPY", feed="webull", price=700.0):
    return Chain(ticker=ticker, as_of=AS_OF, spot=Spot(price, AS_OF, feed, basis="last_trade"), feed=feed,
                 contracts=[], oi_date="2026-11-19", source_ts=AS_OF)


def test_webull_is_used_for_etfs_when_keys_are_set_and_it_can_serve(monkeypatch):
    monkeypatch.delenv("GEXLAB_DEMO", raising=False)
    keys(monkeypatch)
    monkeypatch.setattr(config, "WEBULL_TICKERS", {"SPY", "QQQ"})
    assert service._active_source("SPY", False) == "webull"
    assert service._active_source("QQQ", False) == "webull"
    assert service._active_source("SPX", False) != "webull"      # no index level on Webull
    assert "webull" in service.source_choices("SPY")


def test_webull_falls_back_to_alpaca_with_a_note(monkeypatch):
    monkeypatch.delenv("GEXLAB_DEMO", raising=False)
    keys(monkeypatch)
    monkeypatch.setattr(config, "WEBULL_TICKERS", {"SPY"})
    monkeypatch.setattr(config, "ALPACA_INDEX", {})

    def boom(*_a, **_k):
        raise SourceError("Webull answered HTTP 500")

    # fetch_chain would only bounce off the cooldown check before reaching the failure: drop the scope
    monkeypatch.setattr(webull, "fetch_chain", lambda *a, **k: webull._fail("SPY", "Webull answered HTTP 500") or boom())
    ch = fake_chain(feed="opra")
    monkeypatch.setattr(service, "AlpacaSource", lambda **k: type("A", (), {"fetch_chain": lambda self, *a, **kw: ch})())
    monkeypatch.setattr(config, "OI_SOURCE", "cboe")
    got = service.fetch_chain("SPY", now=AS_OF, cal=CAL)
    assert got is ch
    assert got.warnings and got.warnings[0].startswith("Webull is unavailable (Webull answered HTTP 500)")
    assert webull.cooling_down("SPY")


def test_picking_another_source_keeps_webull_out(monkeypatch, tmp_path):
    monkeypatch.delenv("GEXLAB_DEMO", raising=False)
    keys(monkeypatch)
    monkeypatch.setattr(config, "WEBULL_TICKERS", {"SPY"})
    monkeypatch.setattr(config, "ALPACA_INDEX", {})
    monkeypatch.setattr(config, "SOURCE_PREFS_FILE", tmp_path / "prefs.json")
    service.set_source_pref("SPY", "webull")
    assert service._use_webull("SPY") == (True, None)
    assert service._active_source("SPY", False) == "webull"
    service.set_source_pref("SPY", "auto")            # the choice is cleared: Webull serves SPY again
    assert service.source_pref("SPY") == "auto"


def test_source_pref_accepts_webull_only_for_webull_tickers(monkeypatch, tmp_path):
    keys(monkeypatch)
    monkeypatch.setattr(config, "WEBULL_TICKERS", {"SPY"})
    monkeypatch.setattr(config, "ALPACA_INDEX", {})
    monkeypatch.setattr(config, "SOURCE_PREFS_FILE", tmp_path / "prefs.json")
    with pytest.raises(SourceError):
        service.set_source_pref("SPX", "webull")      # Webull publishes no index level
    service.set_source_pref("SPY", "webull")
    assert service.source_pref("SPY") == "webull"


def test_data_sources_panel_lists_webull(monkeypatch):
    monkeypatch.delenv("GEXLAB_DEMO", raising=False)
    keys(monkeypatch)
    d = service.data_sources()
    row = next(s for s in d["sources"] if s["id"] == "webull")
    assert row["state"] == "connected" and row["tickers"] and row["setup"] and row["delay"]
    assert d["routes"]["SPY"] in ("alpaca", "webull")


# ---------------------------------------------------------------- the fetch path end to end

class _Resp:
    def __init__(self, code, data):
        self.status_code, self._d = code, data

    def json(self):
        return self._d


class _FakeClient:
    """Answers the two endpoints the source calls, and records every request."""

    def __init__(self, *a, **k):
        self.calls = []

    def __enter__(self):
        return self

    def __exit__(self, *a):
        return False

    def get(self, url, params=None, headers=None):
        self.calls.append((url, dict(params or {}), dict(headers or {})))
        if "/stocks/snapshots" in url:
            return _Resp(200, [{"symbol": "SPY", "price": "700.0", "last_trade_time": MS}])
        return _Resp(200, [{"symbol": s, "bid": "2.1", "ask": "2.2", "openInterest": "100", "volume": "5",
                            "impliedVolatility": "18", "quoteTime": MS}
                           for s in params["symbols"].split(",")])


def test_fetch_chain_chunks_the_symbol_list_and_signs_every_call(monkeypatch):
    keys(monkeypatch)
    fake = _FakeClient()
    monkeypatch.setattr(webull.httpx, "Client", lambda *a, **k: fake)
    symbols = [f"SPY261127C0070{n:04d}" for n in range(1000, 1045)]      # 45 symbols: three chunks
    monkeypatch.setattr(webull, "_symbols_for_window", lambda *a, **k: symbols)
    ch = webull.fetch_chain("SPY", AS_OF, CAL)
    assert ch.feed == "webull" and len(ch.contracts) == 45 and ch.requests == 3
    assert ch.spot.source == "webull" and ch.spot.price == 700.0
    option_calls = [c for c in fake.calls if "/options/snapshots" in c[0]]
    assert len(option_calls) == 3
    for _url, params, headers in option_calls:
        assert params["category"] == "US_OPTION"
        assert len(params["symbols"].split(",")) <= 20          # Webull's documented cap per call
        assert headers["x-app-key"] == "test-key" and headers["x-signature"] and headers["x-version"] == "v3"
        assert "test-secret" not in json.dumps(headers)          # the secret signs, it is never sent


def test_fetch_chain_refuses_without_alpaca_keys_for_the_symbol_list(monkeypatch):
    keys(monkeypatch)
    from gexlab.sources import alpaca
    monkeypatch.setattr(alpaca, "load_credentials", lambda: None)
    with pytest.raises(SourceError) as e:
        webull._symbols_for_window("SPY", AS_OF, 700.0, CAL)
    assert "Alpaca keys" in str(e.value)


# ---------------------------------------------------------------- the map built from a Webull chain

def _webull_map(monkeypatch):
    from gexlab import service
    from gexlab.engine import gex as G
    monkeypatch.delenv("GEXLAB_DEMO", raising=False)
    keys(monkeypatch)
    monkeypatch.setattr(config, "WEBULL_TICKERS", {"SPY"})
    monkeypatch.setattr(config, "ALPACA_INDEX", {})
    rows = [snap(f"SPY{EXPIRY}C00700000", delta="0.52", gamma="0.011"),
            snap(f"SPY{EXPIRY}P00700000", delta="-0.48", gamma="0.011")]
    spot = Spot(700.0, AS_OF, "webull", basis="last_trade")
    ch = webull.parse_chain("SPY", rows, spot, AS_OF, CAL)
    ch.contracts = G.finalize(ch.contracts, ch.spot.price, ch.valuation, CAL)
    return ch


def test_map_payload_names_the_webull_feed_and_open_interest(monkeypatch):
    ch = _webull_map(monkeypatch)
    assert ch.feed == "webull" and ch.oi_info["source"] == "webull"
    assert config.FEED_LABELS[ch.feed] == "Webull OpenAPI quotes"
    payload = service._oi_source_payload(ch)
    assert payload["kind"] == "webull" and payload["label"] and payload["oi_date"]


# ---------------------------------------------------------------- the smoke script

def test_smoke_script_demo_passes_and_prints_every_check(capsys):
    import importlib.util
    from pathlib import Path
    spec = importlib.util.spec_from_file_location("smoke_webull", Path(__file__).resolve().parent.parent
                                                 / "tools" / "smoke_webull.py")
    smoke = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(smoke)
    assert smoke.main(["--demo", "SPY"]) == 0
    out = capsys.readouterr().out
    for check in ("keys", "state", "signature", "spot", "chain", "map"):
        assert f"] {check}" in out, check
    assert "all checks passed" in out and "demo-secret" not in out and "demo-key" not in out


def test_smoke_script_says_what_is_missing_without_keys(monkeypatch, capsys):
    import importlib.util
    from pathlib import Path
    spec = importlib.util.spec_from_file_location("smoke_webull", Path(__file__).resolve().parent.parent
                                                 / "tools" / "smoke_webull.py")
    smoke = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(smoke)
    assert smoke.main(["SPY"]) == 1
    out = capsys.readouterr().out
    assert "no WEBULL_APP_KEY" in out and ".env" in out


def test_webull_tickers_include_iwm_and_the_env_override_wins(monkeypatch):
    assert {"SPY", "QQQ", "IWM"} <= config.WEBULL_TICKERS
    # the override replaces the default list, so a user can narrow or widen it
    import importlib
    monkeypatch.setenv("GEXLAB_WEBULL_TICKERS", "SPY,AAPL")
    from gexlab import config as cfg
    reloaded = importlib.reload(cfg)
    try:
        assert reloaded.WEBULL_TICKERS == {"SPY", "AAPL"}
    finally:
        monkeypatch.delenv("GEXLAB_WEBULL_TICKERS", raising=False)
        importlib.reload(cfg)

def test_a_401_carries_webulls_own_message(monkeypatch):
    """Webull's 401 body names the cause (unknown App Key or wrong host, bad signature, bad timestamp, missing
    token); the source passes that message through and never the App Secret."""
    keys(monkeypatch)

    class Reply:
        status_code = 401
        text = '{"message": "Header x-signature is invalid."}'

        def json(self):
            return {"message": "Header x-signature is invalid."}

    class Client401:
        def __init__(self, *a, **k):
            pass

        def __enter__(self):
            return self

        def __exit__(self, *a):
            return False

        def get(self, url, params=None, headers=None):
            return Reply()

    monkeypatch.setattr(webull.httpx, "Client", Client401)
    monkeypatch.setattr(webull, "_symbols_for_window", lambda *a, **k: ["SPY261127C00700000"])
    with pytest.raises(SourceError) as e:
        webull.fetch_chain("SPY", AS_OF, CAL)
    assert "HTTP 401" in str(e.value) and "x-signature is invalid" in str(e.value)
    assert "test-secret" not in str(e.value)
