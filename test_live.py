from datetime import datetime, timedelta

import pytest

import pravin_backtest as B
import pravin_live as L
from pravin_quant import IST, ClosedTrade, DailyGuard, RiskPolicy
from test_backtest import synthetic_market

T0 = datetime(2026, 6, 2, 9, 15, tzinfo=IST)


def at(minutes, seconds=0):
    return T0 + timedelta(minutes=minutes, seconds=seconds)


def test_candle_builder_buckets_and_ignores_outside_hours():
    cb = L.CandleBuilder()
    assert cb.on_tick(T0 - timedelta(minutes=5), 100) == []          # pre-open ignored
    cb.on_tick(at(0, 1), 100)
    cb.on_tick(at(2), 105)
    cb.on_tick(at(4, 59), 98)
    bars = cb.on_tick(at(5, 1), 99)
    assert bars == [{"ts": T0, "open": 100, "high": 105, "low": 98, "close": 98, "ticks": 3}]
    assert cb.flush(at(9)) == [] and len(cb.flush(at(10))) == 1


def test_candle_builder_matches_backtest_bar_convention():
    cb = L.CandleBuilder()
    for k in range(30):
        cb.on_tick(at(k), 100 + k)
    cb.flush(at(31))
    f = cb.frame()
    assert list(f.index[:2]) == [T0, T0 + timedelta(minutes=5)]
    assert f["open"].iloc[1] == 105 and f["close"].iloc[1] == 109


@pytest.fixture
def watcher():
    daily, _ = synthetic_market(n_days=300, seed=5)
    daily = B._date_index(daily)
    day = daily.index[-1]
    w = L.Watcher("NIFTY50", "NIFTY 50", daily.iloc[:-1], day, validated=set(),
                  guard=DailyGuard(RiskPolicy(capital=100_000)), lot_size=65)
    return w


def day_t(w, minutes, seconds=0):
    return datetime(w.day.year, w.day.month, w.day.day, 9, 15, tzinfo=IST) + timedelta(minutes=minutes, seconds=seconds)


def feed(w, prices):
    out = []
    for k, p in enumerate(prices):
        out += w.on_tick(day_t(w, 5 * k, 30), p)
    out += w.check_clock(day_t(w, 5 * len(prices) + 1))
    return out


def test_level_cross_alerts_fire_once(watcher):
    top = watcher.levels["CPR top"]
    alerts = feed(watcher, [top - 20, top + 5, top - 3, top + 6])
    ups = [a for a in alerts if a.key == "CPR top-up"]
    assert len(ups) == 1 and "above CPR top" in ups[0].text


def test_stale_feed_pauses_and_resumes(watcher):
    watcher.on_tick(day_t(watcher, 30), 100)
    a = watcher.check_clock(day_t(watcher, 32))
    assert watcher.stale and a[-1].kind == "feed" and "paused" in a[-1].text
    b = watcher.on_tick(day_t(watcher, 33), 101)
    assert not watcher.stale and "back" in b[0].text


def narrow_long_prices(w):
    c = w.ctx.cpr
    return [c.top + 15, c.top + 16, c.top + 14, c.top + 40, c.top + 41, c.top + 42]


def test_unvalidated_setups_are_silent_by_default(watcher):
    watcher.ctx.width_pct_rank = 5
    alerts = feed(watcher, narrow_long_prices(watcher))
    assert not [a for a in alerts if a.kind == "setup" and not a.key.startswith("setup-LR-")]


def test_validated_setup_alert_includes_stop_target_and_size(watcher):
    watcher.ctx.width_pct_rank = 5
    watcher.validated = {"CPR-NARROW-OPEN"}
    alerts = [a for a in feed(watcher, narrow_long_prices(watcher)) if a.kind == "setup" and not a.key.startswith("setup-LR-")]
    assert len(alerts) == 1
    t = alerts[0].text
    assert "LONG" in t and "Stop" in t and "target" in t and ("lot" in t or "NO TRADE" in t)
    assert "NOT VALIDATED" not in t


def test_unvalidated_shown_only_when_asked_and_labelled(watcher):
    watcher.ctx.width_pct_rank = 5
    watcher.show_unvalidated = True
    alerts = [a for a in feed(watcher, narrow_long_prices(watcher)) if a.kind == "setup" and not a.key.startswith("setup-LR-")]
    assert alerts and alerts[0].text.split(": ", 1)[1].startswith("NOT VALIDATED")


def test_risk_guard_is_shown_on_setup_alerts(watcher):
    watcher.ctx.width_pct_rank = 5
    watcher.validated = {"CPR-NARROW-OPEN"}
    t = day_t(watcher, 0)
    watcher.guard.trades = [ClosedTrade(t, -300), ClosedTrade(t + timedelta(minutes=1), -300)]
    alerts = feed(watcher, narrow_long_prices(watcher))
    assert not [a for a in alerts if a.kind == "setup" and not a.key.startswith("setup-LR-")]                 # the stance blocks the setup outright
    assert any(a.kind == "stance" and "DONE FOR DAY" in a.text for a in alerts)


def test_live_and_backtest_agree_on_the_same_bars(watcher):
    """The live watcher must find the same signal the backtester would."""
    watcher.ctx.width_pct_rank = 5
    watcher.validated = {"CPR-NARROW-OPEN"}
    feed(watcher, narrow_long_prices(watcher))
    bars = watcher.builder.frame()
    ctx = B.SessionContext(watcher.day, bars, watcher.ctx.prev, watcher.ctx.cpr, watcher.ctx.pivots,
                           "narrow", 5, watcher.ctx.weekly_cpr, watcher.ctx.regime)
    s = B.get_strategy("CPR-NARROW-OPEN")
    assert s.find(ctx, s.params).signal_bar == 3


def test_live_module_cannot_place_orders():
    src = open(L.__file__).read()
    for word in ("place_order", "modify_order", "cancel_order", "place_gtt"):
        assert word not in src


def test_alerted_setup_is_paper_traded_on_the_next_bar(watcher, tmp_path):
    import pravin_journal as J
    con = J.connect(tmp_path / "j.db")
    watcher.paper = J.PaperBook(con, watcher.guard.policy)
    watcher.guard_fn = lambda now: J.guard_for(con, now, watcher.guard.policy, "paper")
    watcher.ctx.width_pct_rank = 5
    watcher.validated = {"CPR-NARROW-OPEN"}
    watcher.lot_size = 1                                     # small so one lot fits the risk budget
    alerts = feed(watcher, narrow_long_prices(watcher))
    setup = [a for a in alerts if a.kind == "setup" and not a.key.startswith("setup-LR-")][0]
    assert "Paper trade queued" in setup.text
    papers = [a for a in alerts if a.kind == "paper"]
    assert papers and "opened long" in papers[0].text
    t = con.execute("SELECT * FROM trades").fetchone()
    assert t["setup"] == "CPR-NARROW-OPEN" and t["from_alert"] == 1 and t["entry"] == narrow_long_prices(watcher)[4]


def test_feed_that_never_starts_is_flagged_stale(watcher):
    a = watcher.check_clock(day_t(watcher, 3))
    assert watcher.stale and "no ticks received since the open" in a[-1].text


def test_paper_book_respects_guard(watcher, tmp_path):
    import pravin_journal as J
    con = J.connect(tmp_path / "j.db")
    pol = watcher.guard.policy
    t = day_t(watcher, 0)
    for k in range(2):
        tid = J.open_trade(con, mode="paper", instrument="X", kind="future", side="long", entry=100, stop=90, target=130,
                           qty=1, policy=pol, now=t + timedelta(minutes=40 * k))
        J.close_trade(con, tid, 90, "stop", t + timedelta(minutes=40 * k + 1))
    pb = J.PaperBook(con, pol)
    pb.queue("X", "long", 90, 130, 1, "S", True)
    msgs = pb.on_bar({"ts": t + timedelta(hours=2), "open": 100, "high": 101, "low": 99, "close": 100})
    assert "blocked by the risk guard" in msgs[0]


def test_stance_set_at_open_and_against_stance_setups_suppressed(watcher):
    watcher.ctx.width_pct_rank = 5
    watcher.validated = {"CPR-NARROW-OPEN"}
    alerts = feed(watcher, narrow_long_prices(watcher))
    st = [a for a in alerts if a.kind == "stance"]
    assert st and "LONG BIAS" in st[0].text
    assert any(a.kind == "setup" and not a.key.startswith("setup-LR-") for a in alerts)
    w2_alerts = []
    watcher2 = watcher
    watcher2.sent.clear()
    watcher2.stance.stance = "STAND_ASIDE"
    watcher2.stance.stand_aside_until = None
    w2_alerts = watcher2._setups(day_t(watcher2, 20))
    assert w2_alerts == []                                   # no setup alert while standing aside


def test_news_and_proxy_change_the_stance(watcher):
    feed(watcher, narrow_long_prices(watcher))
    a = watcher.on_news("high", "check", "HDFC Bank - Financial Results", day_t(watcher, 40))
    assert a and "STAND ASIDE" in a[0].text
    b = watcher.on_proxy("Crude (MCX)", 2.5, 2.0, day_t(watcher, 45))
    assert b == [] or "Crude" in b[0].text                  # already standing aside: no duplicate change


def test_resolve_proxies_picks_nearest_future_and_vix():
    from datetime import date

    import pravin_kite as K

    class Fake:
        def instruments(self, exch):
            if exch == "MCX":
                return [{"name": "CRUDEOIL", "instrument_type": "FUT", "expiry": date(2026, 12, 18), "instrument_token": 2, "tradingsymbol": "CRUDEOIL26DEC"},
                        {"name": "CRUDEOIL", "instrument_type": "FUT", "expiry": date(2026, 11, 19), "instrument_token": 1, "tradingsymbol": "CRUDEOIL26NOV"},
                        {"name": "GOLD", "instrument_type": "FUT", "expiry": date(2026, 10, 1), "instrument_token": 9, "tradingsymbol": "OLD"}]
            if exch == "CDS":
                return [{"name": "USDINR", "instrument_type": "FUT", "expiry": date(2026, 11, 26), "instrument_token": 5, "tradingsymbol": "USDINR26NOV"}]
            return [{"tradingsymbol": "INDIA VIX", "instrument_token": 264969}]
    p = K.resolve_proxies(Fake(), date(2026, 11, 11))
    assert p["Crude (MCX)"]["symbol"] == "CRUDEOIL26NOV" and p["India VIX"]["token"] == 264969
    assert "Gold (MCX)" not in p                             # only an expired contract: not used


def test_setup_alert_gets_order_flow_chain_and_phase_context(watcher):
    from datetime import datetime

    from pravin_live import Alert, enrich_setup
    from pravin_quant import IST
    a = Alert("k", "setup", "NIFTY: CPR-NARROW-OPEN long triggered", datetime(2026, 12, 2, 9, 40, tzinfo=IST),
              {"side": "long"})
    derivs = {"indices": {"NIFTY50": {"chain": {"available": True, "resistance": [{"strike": 25300}],
                                                "support": [{"strike": 24700}], "pcr": 1.1, "max_pain": 25000}}}}
    of = [{"delta": 50, "cum_delta": 50}, {"delta": 120, "cum_delta": 170}]
    out = enrich_setup(a, "NIFTY50", datetime(2026, 12, 2, 9, 40, tzinfo=IST), derivs, of)
    assert "buyers behind the breakout" in out.text and "call wall 25,300" in out.text and "trend window" in out.text
    level = Alert("l", "level", "crossed", datetime(2026, 12, 2, 9, 40, tzinfo=IST))
    assert enrich_setup(level, "NIFTY50", datetime(2026, 12, 2, 9, 40, tzinfo=IST), derivs, of).text == "crossed"


def test_lab_candidate_alert_says_exactly_what_to_buy(watcher):
    w = watcher
    w.validated = {"ORB-15-2R"}
    c = w.ctx.cpr
    mid = (c.top + c.bottom) / 2                        # open inside the CPR: both sides allowed
    up = [mid, mid + 2, mid - 2, mid + 1, mid + 3]      # 09:15-09:35: opening range is the first three candles
    out = []
    for k, p in enumerate(up):
        out += w.on_tick(day_t(w, 5 * k, 30), p)
    out += w.on_tick(day_t(w, 5 * len(up), 30), mid + 40)       # 09:40 candle closes far above the range
    out += w.on_tick(day_t(w, 5 * len(up) + 5, 30), mid + 41)
    alerts = [a for a in out if a.kind == "setup" and not a.key.startswith("setup-LR-")]
    assert alerts, [a.text for a in out]
    t = alerts[0].text
    assert "PAPER CANDIDATE" in t and "NOT VALIDATED" not in t
    strike = round((mid + 40) / 50) * 50
    assert f"BUY NIFTY {strike:,.0f} CE (nearest weekly expiry)" in t and "by 15:15" in t
    assert alerts[0].data["setup"] == "ORB-15-2R" and alerts[0].data["validated"] is True


def test_lab_rules_stay_silent_until_they_pass(watcher):
    w = watcher
    w.show_unvalidated = True                            # even the demo does not show untested lab rules
    c = w.ctx.cpr
    mid = (c.top + c.bottom) / 2
    out = []
    for k, p in enumerate([mid, mid + 2, mid - 2, mid + 1, mid + 3, mid + 40, mid + 41]):
        out += w.on_tick(day_t(w, 5 * k, 30), p)
    assert not any(a.data and str(a.data.get("setup", "")).startswith("ORB") for a in out if a.kind == "setup" and not a.key.startswith("setup-LR-"))


def test_option_line_strikes_and_expiries():
    assert "BUY BANKNIFTY 63,700 PE (current monthly expiry)" in L.option_line("BANKNIFTY", 63_712.4, -1)
    assert "BUY NIFTY 25,650 CE (nearest weekly expiry)" in L.option_line("NIFTY50", 25_660.0, 1)


def test_hypothesis_h1_alerts_on_banknifty_even_against_the_stance(monkeypatch):
    import pravin_lab as LAB
    daily, _ = synthetic_market(n_days=300, seed=5)
    daily = B._date_index(daily)
    day = daily.index[-1]
    fake = B.Strategy("H1-R1S1", "1.0", "R1/S1 rejection (hypothesis H1, paper only)", "x",
                      lambda ctx, p: B.Setup(len(ctx.bars) - 1, -1, float(ctx.bars["close"].iloc[-1]) * 1.002,
                                             float(ctx.bars["close"].iloc[-1]) * 0.98),
                      {"exit": "close", "rr": 10.0, "only": ["BANKNIFTY"], "ignore_stance": True, "cpr_mid_only": True})
    monkeypatch.setattr(LAB, "HYPOTHESES", [fake])
    monkeypatch.setattr(L, "h1_mid", lambda rank: (rank == 50, "H1B condition met"))
    out = {}
    for iid in ("BANKNIFTY", "NIFTY50"):
        w = L.Watcher(iid, iid, daily.iloc[:-1], day, validated=set(), guard=DailyGuard(RiskPolicy(capital=100_000)),
                      lot_size=30, show_unvalidated=True)
        for k, p in enumerate([100.0, 100.5, 101.0, 101.5, 102.0, 102.5]):
            w.on_tick(day_t(w, 5 * k, 30), p * 500)
        w.stance.stance = "LONG_BIAS"                                  # a short against a long stance
        w.ctx.width_pct_rank = 50
        w.sent.clear()
        out[iid] = [a for a in w._setups(day_t(w, 31)) if "H1" in a.key]
    assert out["BANKNIFTY"] and "PAPER HYPOTHESIS H1" in out["BANKNIFTY"][0].text
    assert "H1B condition" in out["BANKNIFTY"][0].text and "not an option buy" in out["BANKNIFTY"][0].text
    assert out["NIFTY50"] == []
    w = L.Watcher("BANKNIFTY", "BANKNIFTY", daily.iloc[:-1], day, validated=set(),
                  guard=DailyGuard(RiskPolicy(capital=100_000)), lot_size=30, show_unvalidated=True)
    for k, p in enumerate([100.0, 100.5, 101.0, 101.5, 102.0, 102.5]):
        w.on_tick(day_t(w, 5 * k, 30), p * 500)
    w.ctx.width_pct_rank, w.stance.stance = 10, "LONG_BIAS"           # narrow CPR day: H1B condition not met
    w.sent.clear()
    assert [a for a in w._setups(day_t(w, 31)) if "H1" in a.key] == []


def _bars(rows):
    import pandas as pd
    idx = pd.date_range("2026-12-09 09:15", periods=len(rows), freq="5min", tz=IST)
    return pd.DataFrame(rows, columns=["open", "high", "low", "close"], index=idx)


LV = {"CPR top": 64403.0, "CPR bottom": 64238.0, "PDL": 64098.0, "Put wall": 64000.0, "S1": 63933.0, "R1": 64544.0}


def test_level_reactions_break_reject_and_reclaim():
    brk = L.level_reactions(_bars([(64300, 64320, 64260, 64280), (64280, 64290, 64200, 64210)]), LV)
    assert len(brk) == 1 and brk[0]["kind"] == "break_down" and brk[0]["level"] == "CPR bottom"
    assert brk[0]["direction"] == -1 and brk[0]["stop"] > 64238 and brk[0]["target"] == 64098.0     # next level: PDL
    rec = L.level_reactions(_bars([(64050, 64060, 64020, 64030), (64030, 64110, 63990, 64090)]), LV)
    assert rec[0]["kind"] == "reclaim" and rec[0]["level"] == "Put wall" and rec[0]["direction"] == 1
    assert rec[0]["target"] == 64098.0 or rec[0]["target"] > 64090                                 # next level above
    rej = L.level_reactions(_bars([(64480, 64520, 64470, 64500), (64520, 64560, 64490, 64505)]), LV)
    assert rej[0]["kind"] == "reject" and rej[0]["level"] == "R1" and rej[0]["stop"] > 64560
    assert L.level_reactions(_bars([(64300, 64320, 64290, 64310), (64310, 64330, 64300, 64320)]), LV) == []


def test_reaction_cards_fire_against_the_stance_and_rearm():
    daily, _ = synthetic_market(n_days=300, seed=5)
    daily = B._date_index(daily)
    w = L.Watcher("BANKNIFTY", "BANKNIFTY", daily.iloc[:-1], daily.index[-1], validated=set(),
                  guard=DailyGuard(RiskPolicy(capital=10_000_000)), lot_size=30, show_unvalidated=True)
    lvl = float(w.ctx.cpr.bottom)
    w.extra_levels = {}
    prices = [lvl * 1.004] * 3 + [lvl * 1.003, lvl * 0.998]          # the 5th candle closes below the CPR bottom
    alerts = []
    for k, p in enumerate(prices):
        alerts += w.on_tick(day_t(w, 5 * k + 15, 30), p)              # from 09:30
    alerts += w.check_clock(day_t(w, 5 * len(prices) + 16))
    lr = [a for a in alerts if a.key.startswith("setup-LR-")]
    assert lr and "LEVEL REACTION" in lr[0].text and lr[0].data["reaction"] and lr[0].data["side"] == "short"
    assert "broke below" in lr[0].text and "Option way: BUY BANKNIFTY" in lr[0].text and " PE " in lr[0].text


def test_watcher_adds_extra_levels_and_warm_indicators():
    daily, intra = synthetic_market(n_days=300, seed=5)
    daily = B._date_index(daily)
    day = daily.index[-1]
    w = L.Watcher("NIFTY50", "NIFTY 50", daily.iloc[:-1], day, validated=set(),
                  guard=DailyGuard(RiskPolicy(capital=10_000_000)), lot_size=65, show_unvalidated=True)
    lv = w.reaction_levels()
    assert {"Cam H3", "Cam L4", "R3", "S3", "Weekly CPR top", "Monthly pivot"} <= set(lv)
    assert lv["CPR top"] == w.levels["CPR top"]                     # the desk's own levels win on a name clash
    assert w.indicators_now() is None
    w.history = intra[intra.index.tz_convert(IST).date < day].iloc[-300:]
    p = float(w.ctx.prev["close"])
    for k in range(6):
        w.on_tick(day_t(w, 5 * k, 30), p + k)
    w.check_clock(day_t(w, 31))
    row = w.indicators_now()
    assert row is not None and row["ema50"] == row["ema50"]          # warmed up: no NaN after 5 candles
    assert len(w.indicator_frame()) == len(w.builder.frame())


def test_a_cooling_level_never_hides_another_levels_break_and_vwap_is_a_level():
    import pandas as pd
    daily, intra = synthetic_market(n_days=300, seed=5)
    daily = B._date_index(daily)
    day = daily.index[-1]
    w = L.Watcher("NIFTY50", "NIFTY 50", daily.iloc[:-1], day, validated=set(),
                  guard=DailyGuard(RiskPolicy(capital=10_000_000)), lot_size=65, show_unvalidated=True)
    w.vwap_level = 12345.0
    assert w.reaction_levels()["VWAP"] == 12345.0
    near, far = 25000.0, 24990.0
    w.reaction_levels = lambda: {"Near": near, "Far": far}                   # two levels broken by one candle
    w._react_mem = {"Near": (day_t(w, 0), near)}                              # the nearer one fired a minute ago
    b = pd.DataFrame({"open": [25010.0, 25008.0], "high": [25012.0, 25009.0], "low": [25004.0, 24980.0],
                      "close": [25006.0, 24985.0]}, index=pd.DatetimeIndex([day_t(w, 30), day_t(w, 35)]))
    w.builder.frame = lambda: b
    got = w._reactions(day_t(w, 40))
    assert [x.data["level"] for x in got if x.data] == ["Far"]


def test_levels_close_together_act_as_one_zone_and_a_candle_never_gives_both_directions():
    import pandas as pd
    lv = {"Weekly pivot": 25888.0, "Weekly CPR top": 25900.0, "R1": 26000.0, "S1": 25700.0}
    up = pd.DataFrame({"open": [25880.0, 25885.0], "high": [25886.0, 25897.0], "low": [25875.0, 25884.0],
                       "close": [25884.0, 25895.0]})
    assert L.level_reactions(up, lv) == []          # inside the zone 25,888-25,900: no CE at the lower edge
    up2 = up.assign(high=[25886.0, 25915.0], close=[25884.0, 25910.0])
    got = L.level_reactions(up2, lv)
    assert len(got) == 1 and got[0]["kind"] == "break_up" and got[0]["level"] == "Weekly pivot / Weekly CPR top"
    assert got[0]["members"] == ["Weekly pivot", "Weekly CPR top"] and got[0]["rr"] >= 1.0
    both = pd.DataFrame({"open": [25960.0, 25995.0], "high": [25990.0, 26010.0], "low": [25950.0, 25940.0],
                         "close": [25985.0, 25945.0]})
    lv2 = {"A": 25950.0, "B": 26000.0}               # reject at 26,000 and bounce at 25,950 in one candle
    assert all(len({e["direction"] for e in L.level_reactions(both, lv2)}) <= 1 for _ in [0])
