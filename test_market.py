from datetime import date

import numpy as np
import pandas as pd

import pravin_market as M

D1, D2 = date(2026, 12, 1), date(2026, 12, 2)          # Tuesday, Wednesday (both NSE sessions)
EXP = date(2026, 12, 8)


class FakeKite:
    """Realistic Kite responses: NFO instruments, quotes with oi/ohlc, VIX, heavyweights."""
    def __init__(self, nifty, oi_mult=1.0, fut_oi=10_000_000, fut_px=25080.0):
        self.nifty, self.oi_mult, self.fut_oi, self.fut_px = nifty, oi_mult, fut_oi, fut_px

    def instruments(self, exch):
        out = []
        for name, step, centre in (("NIFTY", 50, 25000), ("BANKNIFTY", 100, 56000)):
            for k in range(-20, 21):
                for t in ("CE", "PE"):
                    out.append({"name": name, "instrument_type": t, "expiry": EXP, "strike": centre + k * step,
                                "tradingsymbol": f"{name}{centre + k * step}{t}", "instrument_token": 1})
            out.append({"name": name, "instrument_type": "FUT", "expiry": date(2026, 12, 29), "strike": 0,
                        "tradingsymbol": f"{name}DECFUT", "instrument_token": 99})
        return out

    def quote(self, keys):
        out = {}
        for k in keys:
            if k == "NSE:NIFTY 50":
                out[k] = {"last_price": self.nifty, "ohlc": {"close": 24950.0}}
            elif k == "NSE:NIFTY BANK":
                out[k] = {"last_price": 56100.0, "ohlc": {"close": 56000.0}}
            elif k == "NSE:INDIA VIX":
                out[k] = {"last_price": 14.2}
            elif k.endswith("FUT"):
                out[k] = {"last_price": self.fut_px, "oi": self.fut_oi, "ohlc": {"close": 25000.0}}
            elif k.startswith("NFO:"):
                strike = float("".join(ch for ch in k[4:].split("NIFTY")[-1] if ch.isdigit()))
                base = 1e6 * np.exp(-((strike - (25300 if k.endswith("CE") else 24700)) / 400) ** 2)
                out[k] = {"oi": base * self.oi_mult, "last_price": 100.0}
            elif k.startswith("NSE:"):
                out[k] = {"last_price": 101.0, "ohlc": {"close": 100.0}}
        return out


def fut_bars(day):
    idx = pd.date_range(f"{day} 09:15", periods=75, freq="5min", tz="Asia/Kolkata")
    px = 25000 + 30 * np.sin(np.arange(75) / 10)
    return pd.DataFrame({"open": px, "high": px + 10, "low": px - 10, "close": px, "volume": 1000.0}, index=idx)


def test_two_days_close_then_live(tmp_path):
    st, cd = tmp_path / "derivs.json", tmp_path / "chain"
    M.snapshot(FakeKite(25010), D1, save_close=True, chain_dir=cd, state_path=st,
               history=lambda tok, s, e, iv: fut_bars(D1))
    s = M.snapshot(FakeKite(25060, oi_mult=1.2, fut_oi=11_000_000, fut_px=25120), D2, chain_dir=cd, state_path=st)
    n = s["indices"]["NIFTY50"]
    assert n["chain"]["available"] and n["chain"]["resistance"][0]["strike"] == 25300
    assert n["chain"]["support"][0]["strike"] == 24700 and n["chain"]["fresh_call_writing"] is not None
    assert n["futures"]["buildup"] == "long build-up" and n["futures"]["oi_change"] == 1_000_000
    assert n["profile_prev"]["available"] and 24970 <= n["profile_prev"]["poc"] <= 25030
    assert n["expiry"]["days_to_expiry"] == 6
    assert s["vix"]["available"] and s["breadth"]["available"]
    lines = M.summary_lines(s, "NIFTY50")
    assert any(l.startswith("Option chain: call wall 25,300") for l in lines)
    assert any("long build-up" in l for l in lines) and any("value area" in l for l in lines)


def test_one_failing_source_does_not_stop_the_rest(tmp_path):
    class Broken(FakeKite):
        def quote(self, keys):
            if "NSE:NIFTY BANK" in keys:
                raise ConnectionError("timeout")
            return super().quote(keys)
    s = M.snapshot(Broken(25010), D1, chain_dir=tmp_path / "c", state_path=tmp_path / "s.json")
    assert s["indices"]["NIFTY50"]["chain"]["available"]
    assert s["indices"]["BANKNIFTY"]["available"] is False and "timeout" in s["indices"]["BANKNIFTY"]["reason"]


def test_evening_fii_and_ban_list(tmp_path):
    from test_participants import report
    pages = {"01122026": report(30000, 70000), "02122026": report(35000, 66000)}

    def getter(url):
        if "secban" in url:
            return "Securities in Ban For Trade Date 03-DEC-2026:\n1,SAIL\n"
        return pages[url.rsplit("_", 1)[1][:8]]
    M.evening(D1, tmp_path / "s.json", getter, tmp_path / "p")
    s = M.evening(D2, tmp_path / "s.json", getter, tmp_path / "p")
    assert s["fii"]["available"] and "supportive" in " ".join(s["fii"]["summary"])
    assert s["ban_list"]["symbols"] == ["SAIL"]


def test_preopen_message():
    days = pd.bdate_range("2026-10-01", periods=40)
    daily = pd.DataFrame({"open": 25000.0, "high": 25100.0, "low": 24900.0, "close": 25000.0}, index=days)
    msg = M.preopen(FakeKite(25210), {"NIFTY50": daily, "BANKNIFTY": None}, D2)
    assert "NIFTY: Pre-open: indicative 25,210.00" in msg and "LONG case" in msg
    assert "BANKNIFTY: not available yet" in msg
