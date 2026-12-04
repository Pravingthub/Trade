"""First-day setup, end to end, against a simulated Zerodha that follows the real API's shapes."""
from datetime import date, datetime, timedelta
from functools import partial
from types import SimpleNamespace

import numpy as np
import pandas as pd
import pytest

import pravin_kite as K
import pravin_market as M
import pravin_setup as SU
from test_market import FakeKite as ChainKite

TODAY = date(2026, 12, 3)
STOCKS = ["HDFCBANK", "ICICIBANK", "RELIANCE", "BHARTIARTL", "LT", "SBIN", "INFY", "AXISBANK", "KOTAKBANK", "M&M",
          "FEDERALBNK", "INDUSINDBK", "IDFCFIRSTB", "AUBANK", "BANKBARODA"]


class Zerodha(ChainKite):
    def __init__(self, user="AB1234", missing=(), broken_history=False):
        super().__init__(25010)
        self.user, self.missing, self.broken = user, set(missing), broken_history
        self.history_calls = 0

    def profile(self):
        return {"user_id": self.user, "user_name": "Pravin"}

    def instruments(self, exch):
        if exch == "NSE":
            rows = [{"tradingsymbol": "NIFTY 50", "instrument_token": 256265, "instrument_type": "EQ", "segment": "INDICES"},
                    {"tradingsymbol": "NIFTY BANK", "instrument_token": 260105, "instrument_type": "EQ", "segment": "INDICES"},
                    {"tradingsymbol": "INDIA VIX", "instrument_token": 264969, "instrument_type": "EQ", "segment": "INDICES"}]
            rows += [{"tradingsymbol": s, "instrument_token": 1000 + k, "instrument_type": "EQ", "segment": "NSE"}
                     for k, s in enumerate(STOCKS) if s not in self.missing]
            return rows
        rows = super().instruments(exch)
        for r in rows:
            r["lot_size"] = 65 if r["name"] == "NIFTY" else 30
        return rows

    def quote(self, keys):
        out = super().quote(keys)
        for k in keys:                       # BANKNIFTY walls near its own price, not NIFTY's
            if k.startswith("NFO:BANKNIFTY") and k[-2:] in ("CE", "PE"):
                strike = float("".join(ch for ch in k[13:] if ch.isdigit()))
                wall = 56500 if k.endswith("CE") else 55500
                out[k] = {"oi": 5e5 * np.exp(-((strike - wall) / 600) ** 2), "last_price": 200.0}
        return out

    def historical_data(self, token, start, end, interval):
        self.history_calls += 1
        if self.broken and interval == "5minute":
            raise ConnectionError("Too many requests")
        # each session's 5-minute path depends only on (index, date), so any request window gives the
        # same candles; daily candles are built from those bars, as on the exchange
        days = [d for d in pd.bdate_range(start, end) if d.date() < TODAY]
        base = 25000.0 if token == 256265 else 56000.0
        out = []
        for d in days:
            rng = np.random.default_rng([token, d.toordinal()])
            px = base * (1 + 0.04 * np.sin(d.toordinal() / 40))
            bars = []
            for k in range(75):
                t = datetime(d.year, d.month, d.day, 9, 15) + timedelta(minutes=5 * k)
                nx = px * (1 + rng.normal(0, 0.0007))
                bars.append({"date": t, "open": px, "high": max(px, nx) + 2, "low": min(px, nx) - 2, "close": nx, "volume": 0})
                px = nx
            if interval == "day":
                out.append({"date": datetime.combine(d.date(), datetime.min.time()), "open": bars[0]["open"],
                            "high": max(b["high"] for b in bars), "low": min(b["low"] for b in bars),
                            "close": bars[-1]["close"], "volume": 0})
            else:
                out += bars
        return out


def run_setup(tmp_path, kite, **kw):
    store = K.LocalStore(tmp_path / "data")
    market = SimpleNamespace(
        snapshot=partial(M.snapshot, chain_dir=tmp_path / "chain", state_path=tmp_path / "derivs.json"),
        evening=lambda today: {"fii": {"available": False, "reason": "HTTP 403 from NSE"}, "ban_list": {"ok": True, "symbols": ["SAIL"]}})
    sent = []
    st = SU.run(kite, path=tmp_path / "setup.json", store=store, years=kw.pop('years', 1.4), today=TODAY, notify=sent.append,
                build_desk=False, market=market, sleep=lambda s: None, **kw)
    return st, {s["name"]: s for s in st["steps"]}, sent, store


@pytest.fixture(autouse=True)
def results_dir(tmp_path, monkeypatch):
    import pravin_backtest as B
    monkeypatch.setattr(B, "RESULTS_DIR", tmp_path / "results")
    monkeypatch.setattr(K, "load_env", lambda *a, **k: {})


def test_full_first_day_setup(tmp_path):
    # 260 sessions warm up the levels, the backtest then needs 300 more: about 2.3 years
    st, s, sent, store = run_setup(tmp_path, Zerodha(), years=2.4)
    assert st["state"] == "done"
    assert s["Zerodha login"]["status"] == "pass" and "Pravin (AB1234)" in s["Zerodha login"]["detail"]
    assert s["Instruments"]["status"] == "pass" and store.meta()["lot_sizes"] == {"NIFTY50": 65, "BANKNIFTY": 30}
    assert s["History"]["status"] == "pass" and "NIFTY50 5minute" in s["History"]["detail"]
    assert not store.load("NIFTY50", "5minute").empty and not store.load("BANKNIFTY", "day").empty
    assert s["Data checks"]["status"] == "pass" and "agree within 0.00% (open, high, low)" in s["Data checks"]["detail"]
    assert s["Levels to compare"]["status"] == "check" and "Pivot" in s["Levels to compare"]["detail"]
    assert s["Option chain"]["status"] == "check" and "call wall" in s["Option chain"]["detail"]
    assert s["Backtests"]["status"] == "pass" and (tmp_path / "results" / "backtest_NIFTY50.json").exists()
    assert "CPR-NARROW-OPEN" in s["Backtests"]["detail"]
    assert s["NSE files"]["status"] == "warn" and "403" in s["NSE files"]["detail"]
    assert sent and "first-day setup DONE" in sent[0] and "Backtests" in sent[0]


def test_levels_line_matches_the_engine(tmp_path):
    import pravin_quant as Q
    _, s, _, store = run_setup(tmp_path, Zerodha())
    last = store.load("NIFTY50", "day").iloc[-1]
    assert f"Pivot {Q.cpr(last.high, last.low, last.close).pivot:,.2f}" in s["Levels to compare"]["detail"]


def test_missing_heavyweight_is_a_warning_not_a_failure(tmp_path):
    st, s, _, _ = run_setup(tmp_path, Zerodha(missing={"M&M"}))
    assert s["Instruments"]["status"] == "warn" and "M&M" in s["Instruments"]["detail"] and st["state"] == "done"


def test_broken_history_fails_clearly_but_other_steps_still_report(tmp_path):
    st, s, _, _ = run_setup(tmp_path, Zerodha(broken_history=True))
    assert st["state"] == "failed" and s["History"]["status"] == "fail" and "Too many requests" in s["History"]["detail"]
    assert s["Option chain"]["status"] in ("check", "warn") and s["NSE files"]["status"] == "warn"


def test_wrong_account_and_bad_token(tmp_path, monkeypatch):
    monkeypatch.setattr(K, "load_env", lambda *a, **k: {"KITE_CLIENT_ID": "XY9999"})
    st, s, _, _ = run_setup(tmp_path, Zerodha(user="AB1234"))
    assert s["Zerodha login"]["status"] == "fail" and "XY9999" in s["Zerodha login"]["detail"]

    class Expired(Zerodha):
        def profile(self):
            raise PermissionError("Incorrect `api_key` or `access_token`.")
    st2, s2, _, _ = run_setup(tmp_path / "b", Expired())
    assert st2["state"] == "failed" and "Log in again" in s2["Zerodha login"]["detail"]
    assert s2["Instruments"]["status"] == "waiting"                  # nothing else attempted


def test_only_one_setup_at_a_time(tmp_path):
    assert SU._lock.acquire(blocking=False)
    try:
        st = SU.run(Zerodha(), path=tmp_path / "x.json", store=K.LocalStore(tmp_path / "d"), today=TODAY, build_desk=False)
        assert st["state"] == "not_started"                         # the second run returned without doing anything
    finally:
        SU._lock.release()


def test_inconsistent_data_is_caught(tmp_path):
    class Bad(Zerodha):
        def historical_data(self, token, start, end, interval):
            rows = super().historical_data(token, start, end, interval)
            if interval == "day":
                rows[-1] = {**rows[-1], "high": rows[-1]["high"] * 1.02}          # a bad daily candle
            return rows
    st, s, _, _ = run_setup(tmp_path, Bad())
    assert s["Data checks"]["status"] == "fail" and st["state"] == "failed"


def test_short_history_reports_per_index(tmp_path):
    st, s, _, _ = run_setup(tmp_path, Zerodha(), years=0.25)
    assert s["Backtests"]["status"] == "warn" and "not run" in s["Backtests"]["detail"] and st["state"] == "done"


def test_zero_open_interest_is_reported_not_crashed():
    import pravin_derivs as D
    rows = [D.Row(25000, 0, 0), D.Row(25100, 0, 0)]
    a = D.analyse(rows, 25010, 100)
    assert a["available"] is False and "no open interest" in a["reason"]


def test_one_odd_old_day_is_named_not_failed(tmp_path):
    class OneOddDay(Zerodha):
        def historical_data(self, token, start, end, interval):
            rows = super().historical_data(token, start, end, interval)
            if interval == "day" and token == 256265 and len(rows) > 300:
                rows[100] = {**rows[100], "high": rows[100]["high"] * 1.009}     # one bad day years ago
            return rows
    st, s, _, _ = run_setup(tmp_path, OneOddDay(), years=2.4)
    dc = s["Data checks"]
    assert dc["status"] == "pass" and "1 odd day(s)" in dc["detail"] and "0.9" in dc["detail"]
    assert "NIFTY50: last 60 sessions" in dc["detail"]


def test_closing_auction_jump_is_not_a_data_error(tmp_path):
    """30 Nov 2026: NIFTY closed at its high, 0.7% above the last 5-minute candle, in the closing auction."""
    class Auction(Zerodha):
        def historical_data(self, token, start, end, interval):
            rows = super().historical_data(token, start, end, interval)
            if interval == "day" and rows:
                c = rows[-3]["close"] * 1.007
                rows[-3] = {**rows[-3], "close": c, "high": max(rows[-3]["high"], c)}
            return rows
    st, s, _, _ = run_setup(tmp_path, Auction(), years=2.4)
    dc = s["Data checks"]
    assert dc["status"] == "pass", dc["detail"]
    assert "closing auction" in dc["detail"] and "0.70%" in dc["detail"]


def test_a_wrong_recent_high_still_fails(tmp_path):
    class BadHigh(Zerodha):
        def historical_data(self, token, start, end, interval):
            rows = super().historical_data(token, start, end, interval)
            if interval == "day" and rows:
                rows[-5] = {**rows[-5], "high": rows[-5]["high"] * 1.01}     # a high nobody traded at
            return rows
    st, s, _, _ = run_setup(tmp_path, BadHigh(), years=2.4)
    assert s["Data checks"]["status"] == "fail"
