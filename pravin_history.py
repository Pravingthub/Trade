"""Downloads NSE's daily F&O archives for past years (runs on your server; NSE blocks most others).

For each trading day:
  participant-wise OI   who holds index futures and options: FII / DII / Pro / Client, long and short
  F&O bhavcopy          every contract's close, settlement price, open interest and OI change

It keeps only what Vriddhi needs (small files under data/nse/):
  daily_NIFTY.csv, daily_BANKNIFTY.csv   per day: near-month future close / OI / OI change, total and
                                          near-expiry put-call ratio, call and put walls (biggest OI),
                                          call and put OI added near expiry
  participants.csv                        per day: FII / DII / Pro / Client index futures and options
  nifty_options_eod.csv.gz                REAL closing prices of NIFTY options (two nearest expiries,
                                          strikes within 7% of the future): lets the condor be tested
                                          on real prices instead of estimates

Resumable: days already saved are skipped, so it can be stopped and started again. Polite: one
request a second. Takes a few hours for 5 years; start it in the background:

    sudo systemd-run --unit=vriddhi-history --uid=vriddhi --working-directory=/home/vriddhi/vriddhi \\
        /home/vriddhi/vriddhi/.venv/bin/python pravin_history.py --years 5
    journalctl -u vriddhi-history -f          # watch progress (Ctrl+C stops watching, not the download)
"""
from __future__ import annotations

import argparse
import csv
import gzip
import io
import time as _time
import urllib.error
import urllib.request
import zipfile
from datetime import date, datetime, timedelta
from pathlib import Path

import pravin_participants as PP
from pravin_quant import IST

ROOT = Path(__file__).resolve().parent
OUT = ROOT / "data" / "nse"
SYMBOLS = ("NIFTY", "BANKNIFTY")
NEW_FMT_FROM = date(2024, 7, 8)              # NSE switched the F&O bhavcopy to the new (UDiFF) format
URL_NEW = "https://nsearchives.nseindia.com/content/fo/BhavCopy_NSE_FO_0_0_0_{d:%Y%m%d}_F_0000.csv.zip"
URL_OLD = "https://archives.nseindia.com/content/historical/DERIVATIVES/{d:%Y}/{mon}/fo{d:%d}{mon}{d:%Y}bhav.csv.zip"
DAILY_COLS = ["date", "fut_close", "fut_oi", "fut_chg_oi", "fut_expiry", "ce_oi", "pe_oi", "pcr", "near_expiry",
              "near_ce_oi", "near_pe_oi", "near_pcr", "call_wall", "put_wall", "near_ce_chg_oi", "near_pe_chg_oi"]
PART_COLS = ["date"] + [f"{who}_{k}" for who in ("FII", "DII", "Pro", "Client") for k in PP.COLS]
OPT_COLS = ["date", "expiry", "strike", "type", "close", "settle", "oi"]


# ====================================================================== parsing
def _num(x) -> float:
    try:
        return float(str(x).replace(",", "").strip() or 0)
    except ValueError:
        return 0.0


def _date(x: str) -> date | None:
    x = (x or "").strip()
    for fmt in ("%Y-%m-%d", "%d-%b-%Y", "%d-%b-%y", "%d-%m-%Y", "%d/%m/%Y"):
        try:
            return datetime.strptime(x, fmt).date()
        except ValueError:
            continue
    return None


def parse_bhav(text: str) -> list[dict]:
    """Rows of the old (fo..bhav.csv) or new (BhavCopy_NSE_FO..) format, normalised to:
    kind FUT/OPT, symbol, expiry, strike, opt CE/PE/'', close, settle, oi, chg_oi."""
    rdr = csv.DictReader(io.StringIO(text))
    rdr.fieldnames = [f.strip() for f in (rdr.fieldnames or [])]
    new = "TckrSymb" in rdr.fieldnames
    out = []
    for r in rdr:
        if new:
            tp = (r.get("FinInstrmTp") or "").strip()
            if tp not in ("IDF", "IDO"):
                continue
            kind, sym = ("FUT" if tp == "IDF" else "OPT"), r["TckrSymb"].strip()
            exp, strike, opt = _date(r.get("XpryDt")), _num(r.get("StrkPric")), (r.get("OptnTp") or "").strip()
            close, settle = _num(r.get("ClsPric")), _num(r.get("SttlmPric"))
            oi, chg = _num(r.get("OpnIntrst")), _num(r.get("ChngInOpnIntrst"))
        else:
            ins = (r.get("INSTRUMENT") or "").strip()
            if ins not in ("FUTIDX", "OPTIDX"):
                continue
            kind, sym = ("FUT" if ins == "FUTIDX" else "OPT"), r["SYMBOL"].strip()
            exp, strike, opt = _date(r.get("EXPIRY_DT")), _num(r.get("STRIKE_PR")), (r.get("OPTION_TYP") or "").strip()
            close, settle = _num(r.get("CLOSE")), _num(r.get("SETTLE_PR"))
            oi, chg = _num(r.get("OPEN_INT")), _num(r.get("CHG_IN_OI"))
        if sym not in SYMBOLS or exp is None:
            continue
        out.append({"kind": kind, "symbol": sym, "expiry": exp, "strike": strike, "opt": opt if kind == "OPT" else "",
                    "close": close, "settle": settle, "oi": oi, "chg_oi": chg})
    return out


def aggregate(rows: list[dict], sym: str, day: date) -> dict | None:
    fut = sorted((r for r in rows if r["symbol"] == sym and r["kind"] == "FUT" and r["expiry"] >= day),
                 key=lambda r: r["expiry"])
    opts = [r for r in rows if r["symbol"] == sym and r["kind"] == "OPT" and r["expiry"] >= day]
    if not fut or not opts:
        return None
    f = fut[0]
    near = min(r["expiry"] for r in opts)
    ce = sum(r["oi"] for r in opts if r["opt"] == "CE")
    pe = sum(r["oi"] for r in opts if r["opt"] == "PE")
    nce = [r for r in opts if r["expiry"] == near and r["opt"] == "CE"]
    npe = [r for r in opts if r["expiry"] == near and r["opt"] == "PE"]
    n_ce, n_pe = sum(r["oi"] for r in nce), sum(r["oi"] for r in npe)
    return {"date": day.isoformat(), "fut_close": f["close"] or f["settle"], "fut_oi": f["oi"], "fut_chg_oi": f["chg_oi"],
            "fut_expiry": f["expiry"].isoformat(), "ce_oi": ce, "pe_oi": pe, "pcr": round(pe / ce, 4) if ce else "",
            "near_expiry": near.isoformat(), "near_ce_oi": n_ce, "near_pe_oi": n_pe,
            "near_pcr": round(n_pe / n_ce, 4) if n_ce else "",
            "call_wall": max(nce, key=lambda r: r["oi"])["strike"] if nce else "",
            "put_wall": max(npe, key=lambda r: r["oi"])["strike"] if npe else "",
            "near_ce_chg_oi": sum(r["chg_oi"] for r in nce), "near_pe_chg_oi": sum(r["chg_oi"] for r in npe)}


def option_rows(rows: list[dict], day: date, fut_close: float, sym: str = "NIFTY", band: float = 0.07) -> list[dict]:
    opts = [r for r in rows if r["symbol"] == sym and r["kind"] == "OPT" and r["expiry"] >= day]
    exps = sorted({r["expiry"] for r in opts})[:2]
    lo, hi = fut_close * (1 - band), fut_close * (1 + band)
    return [{"date": day.isoformat(), "expiry": r["expiry"].isoformat(), "strike": r["strike"], "type": r["opt"],
             "close": r["close"], "settle": r["settle"], "oi": r["oi"]}
            for r in opts if r["expiry"] in exps and lo <= r["strike"] <= hi]


# ====================================================================== storage
def _done_dates(path: Path) -> set[str]:
    if not path.exists():
        return set()
    with path.open() as fh:
        return {row["date"] for row in csv.DictReader(fh)}


def _append(path: Path, cols: list[str], rows: list[dict]) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    new = not path.exists()
    with path.open("a", newline="") as fh:
        w = csv.DictWriter(fh, fieldnames=cols)
        if new:
            w.writeheader()
        w.writerows(rows)


def _append_gz(path: Path, cols: list[str], rows: list[dict]) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    new = not path.exists()
    with gzip.open(path, "at", newline="") as fh:
        w = csv.DictWriter(fh, fieldnames=cols)
        if new:
            w.writeheader()
        w.writerows(rows)


# ====================================================================== download
def _get(url: str) -> bytes:
    req = urllib.request.Request(url, headers={"User-Agent": "Mozilla/5.0 (Vriddhi personal research)",
                                               "Accept": "*/*", "Referer": "https://www.nseindia.com/"})
    with urllib.request.urlopen(req, timeout=40) as r:
        return r.read()


def bhav_text(day: date, getter=_get) -> str:
    mon = day.strftime("%b").upper()
    urls = [URL_NEW.format(d=day), URL_OLD.format(d=day, mon=mon)] if day >= NEW_FMT_FROM else \
        [URL_OLD.format(d=day, mon=mon), URL_NEW.format(d=day)]
    last = None
    for u in urls:
        try:
            raw = getter(u)
            with zipfile.ZipFile(io.BytesIO(raw)) as z:
                return z.read(z.namelist()[0]).decode("utf-8", "ignore")
        except Exception as e:                       # try the other format before giving up
            last = e
    raise last


def collect(days: list[date], getter=_get, out: Path = OUT, pause: float = 1.0, log=print) -> dict:
    done_bhav = _done_dates(out / "daily_NIFTY.csv")
    done_part = _done_dates(out / "participants.csv")
    stats = {"bhav": 0, "participants": 0, "missing": 0, "failed": 0}
    for n, d in enumerate(days, 1):
        iso = d.isoformat()
        if iso not in done_bhav:
            try:
                rows = parse_bhav(bhav_text(d, getter))
                aggs = {s: aggregate(rows, s, d) for s in SYMBOLS}
                if aggs["NIFTY"]:
                    for s, a in aggs.items():
                        if a:
                            _append(out / f"daily_{s}.csv", DAILY_COLS, [a])
                    _append_gz(out / "nifty_options_eod.csv.gz", OPT_COLS, option_rows(rows, d, aggs["NIFTY"]["fut_close"]))
                    stats["bhav"] += 1
                else:
                    stats["missing"] += 1
            except urllib.error.HTTPError as e:
                stats["missing" if e.code == 404 else "failed"] += 1
            except Exception as e:
                stats["failed"] += 1
                log(f"{iso}: bhavcopy failed ({type(e).__name__}: {str(e)[:80]})")
            _time.sleep(pause)
        if iso not in done_part:
            try:
                data = PP.parse(getter(PP.URL.format(d=d)).decode("utf-8", "ignore"))
                row = {"date": iso}
                for who in ("FII", "DII", "Pro", "Client"):
                    for k in PP.COLS:
                        row[f"{who}_{k}"] = (data.get(who) or {}).get(k, "")
                _append(out / "participants.csv", PART_COLS, [row])
                stats["participants"] += 1
            except urllib.error.HTTPError as e:
                stats["missing" if e.code == 404 else "failed"] += 1
            except Exception as e:
                stats["failed"] += 1
                log(f"{iso}: participant OI failed ({type(e).__name__}: {str(e)[:80]})")
            _time.sleep(pause)
        if n % 50 == 0:
            log(f"{n}/{len(days)} days · {stats}")
    return stats


def sessions(years: float, cal, today: date | None = None) -> list[date]:
    today = today or datetime.now(IST).date()
    start = today - timedelta(days=int(365 * years))
    return [start + timedelta(days=k) for k in range((today - start).days)
            if cal.is_session(start + timedelta(days=k))]


def main(argv=None):
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--years", type=float, default=5.0)
    ap.add_argument("--pause", type=float, default=1.0)
    a = ap.parse_args(argv)
    from pravin_schedule import trading_calendar
    days = sessions(a.years, trading_calendar())
    print(f"NSE archives: {len(days)} sessions from {days[0]} to {days[-1]}")
    st = collect(days, pause=a.pause)
    text = (f"📦 NSE history downloaded: {st['bhav']} days of F&O data, {st['participants']} days of FII/DII "
            f"positioning ({st['missing']} not published, {st['failed']} failed). Next: run pravin_flow.py.")
    print(text)
    try:
        import pravin_notify as NT
        nt = NT.from_env()
        if nt:
            nt.notify(text, loud=False, key=f"history-{datetime.now(IST):%Y%m%d%H%M}", force=True)
    except Exception as e:
        print("telegram:", e)


if __name__ == "__main__":
    main()
