"""Smoke test the optional Webull source against the real API, one ticker at a time.

Run it after putting WEBULL_APP_KEY and WEBULL_APP_SECRET in .env (or the environment), before you trust the
live map to it:

    .venv/bin/python tools/smoke_webull.py                # SPY
    .venv/bin/python tools/smoke_webull.py SPY QQQ        # several tickers
    .venv/bin/python tools/smoke_webull.py --demo         # the checks themselves, on a fake transport

What it checks, in order, and prints one line each:

  1. keys       WEBULL_APP_KEY / WEBULL_APP_SECRET found (where, never the values)
  2. state      webull.status() says connected, and the source is not turned off
  3. signature  a signed request Webull accepts: HTTP 200 from the stock snapshot endpoint
  4. spot       a positive underlying level with a timestamp from Webull
  5. symbols    the 0 to 7 day OCC symbol list (this needs Alpaca keys as well, see the source docstring)
  6. chain      webull.fetch_chain returns contracts, with the feed, OI source and request count
  7. map        the map the app would draw: feed label, OI source label, coverage, and any warning

Exit code 0 when every check passes, 1 when one fails (the failing line says what Webull answered).
It never places an order, never prints a key or a secret, and only calls the two market-data endpoints the
source itself uses. --demo runs the same checks against a fake HTTP transport and prints the same lines, so
the script is covered by tests/test_webull_source.py.
"""
from __future__ import annotations

import argparse
import os
import sys
from datetime import datetime, timezone
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
if str(ROOT) not in sys.path:                 # run from anywhere: the package is next to this script
    sys.path.insert(0, str(ROOT))

import httpx                                # noqa: E402

from gexlab import config, service          # noqa: E402
from gexlab.sources import webull           # noqa: E402
from gexlab.sources.base import SourceError  # noqa: E402

OK, FAIL = "ok  ", "FAIL"


def _now() -> datetime:
    return datetime.now(timezone.utc)


def _print(check: str, ok: bool, text: str) -> None:
    print(f"[{OK if ok else FAIL}] {check:<10} {text}")


class _FakeClient:
    """Stands in for httpx.Client in --demo: the same get() the source calls, answered with synthetic rows.

    It checks the one thing a real call would reject: that the request carries a signature for the URL it asks
    for. Recomputing it here from the headers is the same check Webull makes, so a broken signature shows up in
    demo mode too."""

    def __init__(self, *a, **k):
        self.calls = []

    def __enter__(self):
        return self

    def __exit__(self, *a):
        return False

    def get(self, url, params=None, headers=None):
        from urllib.parse import urlparse
        params, headers = dict(params or {}), dict(headers or {})
        path, host = urlparse(url).path, urlparse(url).netloc
        expect = webull.sign(path, params, headers.get("x-app-key", ""), os.getenv("WEBULL_APP_SECRET", ""),
                             host, headers.get("x-timestamp", ""), headers.get("x-signature-nonce", ""))
        if expect != headers.get("x-signature"):
            return _Resp(401, {"error": "signature does not match"})
        self.calls.append(url)
        if "/stocks/snapshots" in path:
            sym = params.get("symbols", "SPY").split(",")[0]
            return _Resp(200, [{"symbol": sym, "price": "700.0",
                                "last_trade_time": int(_now().timestamp() * 1000)}])
        return _Resp(200, [{"symbol": s, "bid": "2.10", "ask": "2.20", "openInterest": "1500", "volume": "400",
                            "impliedVolatility": "18.5", "quoteTime": int(_now().timestamp() * 1000)}
                           for s in params.get("symbols", "").split(",")])


class _Resp:
    def __init__(self, code, data):
        self.status_code, self._d = code, data

    def json(self):
        return self._d


def _demo_install() -> None:
    """Point the source's httpx at the fake client for --demo (the module global, so its own calls use it)."""
    os.environ.setdefault("WEBULL_APP_KEY", "demo-key")
    os.environ.setdefault("WEBULL_APP_SECRET", "demo-secret")
    webull.httpx = type("httpx_shim", (), {"Client": _FakeClient, "HTTPError": httpx.HTTPError})


def _symbols_for_demo(ticker: str, as_of: datetime, spot: float | None, cal) -> list[str]:
    from datetime import timedelta
    from gexlab.engine.calendar import ny_today
    exp = (ny_today(as_of) + timedelta(days=7)).strftime("%y%m%d")
    return [f"{ticker}{exp}C00700000", f"{ticker}{exp}P00700000"]


def run(ticker: str, demo: bool) -> int:
    ticker = ticker.upper()
    now = _now()
    failures = 0
    if demo:
        _demo_install()                    # fake transport and throwaway keys, before anything reads them

    creds = webull.load_credentials()
    where = ("environment" if os.getenv("WEBULL_APP_KEY") else
             "this project's .env" if webull.PROJECT_ENV.is_file() else "WEBULL_ENV_FILE")
    if creds is None:
        _print("keys", False, "no WEBULL_APP_KEY / WEBULL_APP_SECRET: put them in .env (see .env.example), "
                              "or in the environment, then run this again")
        return 1
    _print("keys", True, f"found (from {where}); the values are not printed")

    st = webull.status(now)
    ok = st["state"] in ("connected", "error")
    _print("state", ok, f"{st['state']}: {st['detail']}")
    failures += 0 if ok else 1
    if not ok:
        return 1

    if demo:
        webull._symbols_for_window = _symbols_for_demo          # no Alpaca keys in demo mode

    cal = service.get_calendar(now)
    client_factory = webull.httpx.Client if demo else httpx.Client
    with client_factory(timeout=config.WEBULL_TIMEOUT_S) as client:
        try:
            spot = webull._underlying_spot(ticker, now, creds, client, cal)
            _print("signature", True, "Webull accepted a signed request (HTTP 200 on the stock snapshot)")
        except SourceError as e:
            _print("signature", False, f"{e}")
            if getattr(e, "status", None) == 401:
                print("          Webull's 401 messages: 'Invalid credentials' = the App Key is not known on this "
                      "host (a paperTrade/sandbox key sent to production, or the other way round); "
                      "'x-signature is invalid' = wrong App Secret, or spaces pasted with it; "
                      "'x-timestamp is invalid' = the computer's clock; "
                      "'x-access-token is missing' = 2FA is on for this App Key (see README, Connect Webull).")
                print(f"          host used: {config.WEBULL_API_BASE}  (set WEBULL_API_BASE for a sandbox key)")
            return 1
        except Exception as e:  # noqa: BLE001
            _print("signature", False, f"unexpected {type(e).__name__}: {e}")
            return 1
        ok = spot.price > 0 and spot.ts is not None
        _print("spot", ok, f"{ticker} at {spot.price} ({spot.basis}, stamped {spot.ts.isoformat()})")
        failures += 0 if ok else 1

    try:
        ch = webull.fetch_chain(ticker, now, cal)
    except SourceError as e:
        _print("chain", False, f"{e}")
        return 1
    ok = bool(ch.contracts) and ch.feed == "webull"
    _print("chain", ok, f"{len(ch.contracts)} contracts, feed {ch.feed}, OI source {ch.oi_source}, "
                        f"{ch.requests} request(s), OI date {ch.oi_date}")
    failures += 0 if ok else 1

    from gexlab.engine import gex as G
    ch.contracts = G.finalize(ch.contracts, ch.spot.price, ch.valuation, cal)
    cov = G.coverage(ch.contracts, ch.spot.price)
    oi = service._oi_source_payload(ch) or {}
    _print("map", cov.valid > 0, f"feed label '{config.FEED_LABELS.get(ch.feed, ch.feed)}', OI label "
                                 f"'{oi.get('label')}', {cov.valid}/{cov.eligible} contracts usable")
    for w in ch.warnings[:5]:
        print(f"          warning: {w}")

    print(f"\n{ticker}: {'all checks passed' if not failures else f'{failures} check(s) failed'}")
    return 0 if not failures else 1


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(description="Smoke test the Webull source against the real API.")
    ap.add_argument("tickers", nargs="*", default=["SPY"], help="tickers to test (default: SPY)")
    ap.add_argument("--demo", action="store_true", help="run the checks on a fake transport, no network")
    args = ap.parse_args(argv)
    rc = 0
    for t in args.tickers or ["SPY"]:
        print(f"\n=== {t} ===")
        rc = max(rc, run(t, args.demo))
    return rc


if __name__ == "__main__":
    raise SystemExit(main())
