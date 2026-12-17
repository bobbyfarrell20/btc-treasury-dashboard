#!/usr/bin/env python3
"""Refresh all dashboard data from free public sources and recompute signals.

Sources
- Prices (daily close): Yahoo Finance chart API (query1.finance.yahoo.com/v8/finance/chart).
- Extended-hours quotes (display only, never used for signals/mNAV/flywheel rules): Yahoo 1-minute chart bars with includePrePost=true.
- MSTR BTC holdings & Assumed Diluted Shares history: btcexposure.com MSTR mNAV CSV (built from Strategy filings),
  overridden for holdings by Strategy's weekly 8-Ks on SEC EDGAR when newer.
- MSTR STRC ATM issuance / repurchases: Strategy weekly 8-Ks (SEC EDGAR).
- ASST BTC holdings, share counts, SATA shares outstanding: Strive 8-K/10-Q/10-K filings (SEC EDGAR) +
  data/asst_seed.json for the pre-weekly-table period.
- Capital structure for the all-in (EV) mNAV (basic shares, debt, preferred notional, cash/USD reserve):
  scripts/capital.py -> data/capital_timeline.json (10-Q/10-K covers, XBRL companyfacts, weekly 8-Ks,
  Strategy KPI API, data/capital_events.json). EUR/USD (for STRE) from Yahoo EURUSD=X.
"""
import json, re, html, time, math, os, sys, datetime as dt
from pathlib import Path
import requests
sys.path.insert(0, str(Path(__file__).resolve().parent))
import analytics as AN
import flywheel as FW
PREF_OF = {"MSTR": "STRC", "ASST": "SATA"}

ROOT = Path(__file__).resolve().parent.parent
DATA = ROOT / "data"
CFG = json.loads((ROOT / "config.json").read_text())
UA_SEC = {"User-Agent": os.environ.get("SEC_USER_AGENT", "BtcTreasuryDashboard research contact@example.com"),
          "Accept-Encoding": "gzip, deflate"}
UA_WEB = {"User-Agent": "Mozilla/5.0"}
TICKERS = ["MSTR", "ASST", "BTC-USD", "STRC", "SATA", "SATS", "EURUSD=X"]
PARSER_VERSION = 3
CIK = {"MSTR": "1050446", "ASST": "1920406"}
MONTHS = {m: i for i, m in enumerate(["January","February","March","April","May","June","July","August",
                                       "September","October","November","December"], 1)}

def log(*a): print(*a, file=sys.stderr, flush=True)

def num(s):
    s = s.replace(",", "").strip()
    if s in ("-", "—", "–", ""): return 0.0
    return float(s)

def pdate(s):
    m = re.match(r"([A-Z][a-z]+) (\d{1,2}), (\d{4})", s.strip())
    return dt.date(int(m.group(3)), MONTHS[m.group(1)], int(m.group(2))).isoformat()

# ---------------- prices ----------------
OHLCV = {}  # STRC / SATA / SATS daily OHLCV (flywheel engine)

def fetch_prices():
    out = {}
    for t in TICKERS:
        for attempt in range(6):
            host = "query1" if attempt % 2 == 0 else "query2"
            url = f"https://{host}.finance.yahoo.com/v8/finance/chart/{t}?range=2y&interval=1d&events=split"
            try:
                r = requests.get(url, headers=UA_WEB, timeout=30); r.raise_for_status()
                res = r.json()["chart"]["result"][0]; break
            except Exception as e:
                log("yahoo retry", t, e); time.sleep(3 + attempt * 3)
        else:
            if t in ("SATS", "EURUSD=X"):
                log("optional ticker unavailable", t); out[t] = {}; continue
            raise RuntimeError(f"Yahoo fetch failed for {t}")
        tz = dt.timezone(dt.timedelta(seconds=res["meta"].get("gmtoffset", 0)))
        q = res["indicators"]["quote"][0]
        closes, opens = q["close"], q.get("open") or []
        # Yahoo sometimes leaves the latest daily bar's close null after the session; fill it from meta.regularMarketPrice (same date only)
        m_ = res["meta"]; ts_ = res.get("timestamp") or []
        if ts_ and closes and closes[-1] is None and t != "BTC-USD" and m_.get("regularMarketPrice") and m_.get("regularMarketTime") \
                and dt.datetime.fromtimestamp(m_["regularMarketTime"], tz).date() == dt.datetime.fromtimestamp(ts_[-1], tz).date():
            closes = list(closes); closes[-1] = m_["regularMarketPrice"]; log(t, "null latest close patched from regularMarketPrice", closes[-1])
        ser = {}
        if t in ("STRC", "SATA", "SATS"):
            od = OHLCV.setdefault(t, {})
            for i, ts in enumerate(res["timestamp"]):
                if closes[i] is None: continue
                od[dt.datetime.fromtimestamp(ts, tz).date().isoformat()] = {
                    "o": (q.get("open") or [None] * len(closes))[i], "h": (q.get("high") or [None] * len(closes))[i],
                    "l": (q.get("low") or [None] * len(closes))[i], "c": round(float(closes[i]), 4), "v": (q.get("volume") or [None] * len(closes))[i]}
        for i, (ts, c) in enumerate(zip(res["timestamp"], closes)):
            if c is None and t == "BTC-USD" and i + 1 < len(opens) and opens[i + 1] is not None:
                # Yahoo occasionally publishes a null daily BTC bar; a 24/7 UTC day's close == next day's open
                c = opens[i + 1]
                log("BTC-USD null close patched from next open", dt.datetime.fromtimestamp(ts, dt.timezone.utc).date(), c)
            if c is None: continue
            d = dt.datetime.fromtimestamp(ts, tz).date().isoformat()
            ser[d] = round(float(c), 4)
        # use live regular market price for today's bar if present
        out[t] = ser
        log(t, len(ser), "rows, last", max(ser), ser[max(ser)])
    return out


def fetch_ext_quotes():
    """Latest pre-market / after-hours prints for display only.

    Signals, mNAV, zones, flywheel state and recommendation stay on regular-session closes.
    Missing quotes are skipped so an off-hours run never fails the job.
    """
    tickers = ("MSTR", "ASST", "STRC", "SATA", "SATS")
    out = {}
    now = dt.datetime.now(dt.timezone.utc)
    for t in tickers:
        try:
            res = None
            for attempt in range(4):
                host = "query1" if attempt % 2 == 0 else "query2"
                url = f"https://{host}.finance.yahoo.com/v8/finance/chart/{t}?range=5d&interval=1m&includePrePost=true"
                try:
                    r = requests.get(url, headers=UA_WEB, timeout=20); r.raise_for_status()
                    res = r.json()["chart"]["result"][0]; break
                except Exception as e:
                    log("ext quote retry", t, e); time.sleep(1 + attempt)
            if not res:
                log("ext quote unavailable", t); continue
            meta = res.get("meta") or {}
            close = meta.get("regularMarketPrice")
            close_ts = meta.get("regularMarketTime")
            tz = dt.timezone(dt.timedelta(seconds=meta.get("gmtoffset") if meta.get("gmtoffset") is not None else -18000))
            ts_list = res.get("timestamp") or []
            q = ((res.get("indicators") or {}).get("quote") or [{}])[0]
            c_list = q.get("close") or []
            last = None
            for i in range(len(ts_list) - 1, -1, -1):
                if i < len(c_list) and c_list[i] is not None:
                    last = (int(ts_list[i]), float(c_list[i])); break
            if not last or close is None or not close_ts:
                continue
            last_ts, last_px = last
            t_et = dt.datetime.fromtimestamp(last_ts, tz)
            hm = t_et.hour * 60 + t_et.minute
            if 9 * 60 + 30 <= hm < 16 * 60:
                sess = "regular"
            elif 4 * 60 <= hm < 9 * 60 + 30:
                sess = "pre"
            elif 16 * 60 <= hm < 20 * 60:
                sess = "post"
            else:
                continue
            now_et = now.astimezone(tz)
            now_hm = now_et.hour * 60 + now_et.minute
            in_regular = now_et.weekday() < 5 and (9 * 60 + 30 <= now_hm < 16 * 60)
            # Hide during regular hours; only keep a print that is after the official close.
            if in_regular or sess == "regular" or last_ts <= int(close_ts):
                continue
            if close == 0:
                continue
            rec = {
                "price": round(last_px, 4),
                "close": round(float(close), 4),
                "change_pct_vs_close": round(last_px / float(close) - 1, 6),
                "session": sess,
                "as_of": dt.datetime.fromtimestamp(last_ts, dt.timezone.utc).isoformat(timespec="seconds").replace("+00:00", "Z"),
            }
            out[t] = rec
            log("ext", t, sess, rec["price"], "vs close", rec["close"], rec["change_pct_vs_close"])
        except Exception as e:
            log("ext quote failed", t, e)
    return out

def add_ext_mnav_estimates(ext, row):
    """DISPLAY ONLY: estimated signal-basis mNAV at the extended-hours price.

    Recomputes the official EV mNAV formula ((price x basic shares + debt + preferred - cash) / BTC NAV)
    with the extended-hours stock price, keeping the same shares, debt/pref/cash and the same BTC close
    the official mNAV used (only the stock price changes). Implemented as official mNAV plus the price
    delta x shares / BTC NAV, which is algebraically identical and avoids rounding of the stored $M
    components. Written only into dashboard.json -> ext; signals, zones, tiers and rows.csv never read it.
    """
    try:
        btc = row.get("btc")
        for A, a in (("MSTR", "mstr"), ("ASST", "asst")):
            rec = (ext or {}).get(A)
            if not rec or rec.get("session") not in ("pre", "post") or rec.get("price") is None:
                continue
            px, sh, bt, off = row.get(A), row.get(a + "_basic_shares"), row.get(a + "_btc"), row.get(a + "_mnav_ev")
            if not (px and sh and bt and btc and off is not None):
                continue
            if CFG["mnav"].get("ev_share_basis", "basic") == "diluted" and row.get(a + "_shares"):
                sh = row[a + "_shares"]
            nav = bt * btc
            rec["mnav_est"] = round(off + (float(rec["price"]) - float(px)) * sh / nav, 4)
            rec["mnav_official"] = off
            basic, bsh = row.get(a + "_mnav_basic"), row.get(a + "_basic_shares")
            if basic is not None and bsh:
                rec["mnav_basic_est"] = round(basic * float(rec["price"]) / float(px), 4)
            rec["mnav_est_note"] = "display only; official mNAV, zones, tiers and call use the regular-session close"
    except Exception as e:
        log("ext mnav estimate skipped", e)
    return ext

# ---------------- EDGAR ----------------
def edgar_docs(ticker, since, cache):
    cik = CIK[ticker]
    sub = requests.get(f"https://data.sec.gov/submissions/CIK{int(cik):010d}.json", headers=UA_SEC, timeout=30).json()
    r = sub["filings"]["recent"]
    docs = []
    for f, d, acc, doc, items in zip(r["form"], r["filingDate"], r["accessionNumber"], r["primaryDocument"], r["items"]):
        if f not in ("8-K",) or d < since or "8.01" not in items: continue
        url = f"https://www.sec.gov/Archives/edgar/data/{cik}/{acc.replace('-', '')}/{doc}"
        if acc not in cache or cache[acc].get("v") != PARSER_VERSION:
            time.sleep(0.2)
            try:
                t = requests.get(url, headers=UA_SEC, timeout=30).text
            except Exception as e:
                log("edgar fail", url, e); continue
            t = re.sub(r"<[^>]+>", " ", t); t = html.unescape(t); t = re.sub(r"\s+", " ", t)
            cache[acc] = {"filed": d, "url": url, "v": PARSER_VERSION, "parsed": parse_doc(ticker, t)}
        docs.append(cache[acc])
    return docs

def parse_doc(ticker, t):
    p = {}
    if ticker == "ASST":
        m = re.search(r"As of ([A-Z][a-z]+ \d{1,2}, \d{4}) As of ([A-Z][a-z]+ \d{1,2}, \d{4})", t)
        if m:
            d1, d2 = pdate(m.group(1)), pdate(m.group(2))
            def row(label):
                mm = re.search(label + r"(?: \(\d\))? (?:\$ )?([0-9,.—-]+) (?:\$ )?([0-9,.—-]+)", t)
                return (num(mm.group(1)), num(mm.group(2))) if mm else None
            btc = row(r"Bitcoin held")
            eff = row(r"Effective Common Shares Outstanding")
            a, b = row(r"Class A common stock"), row(r"Class B common stock")
            sata = row(r"SATA Stock")
            fd = row(r"Assumed Fully Diluted Shares(?: Outstanding)?")
            sats = row(r"SATS Stock")
            cash = row(r"Cash and cash equivalents \(in thousands\)")
            strc_fv = row(r"Fair value of STRC Stock \(in thousands\)")
            if btc:
                ev = []
                for i, d in enumerate((d1, d2)):
                    e = {"date": d, "btc": btc[i]}
                    basic = eff[i] if eff else (a[i] + b[i] if a and b else None)
                    if basic: e["shares_basic"] = basic
                    if fd and fd[i]: e["shares"] = fd[i]; e["shares_basis"] = "assumed_fully_diluted"
                    elif basic: e["shares"] = basic; e["shares_basis"] = "effective_common"
                    if sata: e["sata"] = sata[i]
                    if sats is not None and sats: e["sats"] = sats[i]
                    if cash: e["cash_k"] = cash[i]
                    if strc_fv: e["strc_fv_k"] = strc_fv[i]
                    ev.append(e)
                p["events"] = ev
    else:  # MSTR
        atm, rep = [], []
        for seg in re.split(r"During Period ", t)[1:]:
            m = re.match(r"([A-Z][a-z]+ \d{1,2}, \d{4}) to ([A-Z][a-z]+ \d{1,2}, \d{4})", seg)
            if not m: continue
            start, end = pdate(m.group(1)), pdate(m.group(2))
            seg = seg[:2500]
            ma = re.search(r"STRC Stock (?:Variable Rate Series A Perpetual Stretch Preferred Stock )?([0-9,]+|-|—) \$ ?([0-9.,]+|-|—) \$ ?([0-9.,]+|-|—) \$ ?([0-9.,]+)", seg)
            if ma and "Shares Sold" in seg[:1500]:
                atm.append({"start": start, "end": end, "shares": num(ma.group(1)), "notional_m": num(ma.group(2)), "net_m": num(ma.group(3))})
            mr = re.search(r"STRC Stock \(1\) ([0-9,]+|-|—) \$ ?([0-9.,]+|-|—)", seg)
            if mr and "Repurchased" in seg[:600]:
                rep.append({"start": start, "end": end, "shares": num(mr.group(1)), "usd_m": num(mr.group(2))})
            mh = re.search(r"Aggregate BTC Holdings .{0,120}?Average Purchase Price \(2\) [0-9,]+ \$ [0-9.,]+ \$ [0-9,]+ ([0-9,]+) \$", seg)
            if mh: p.setdefault("holdings", []).append({"date": end, "btc": num(mh.group(1))})
        mh2 = re.search(r"As of ([A-Z][a-z]+ \d{1,2}, \d{4}), Strategy holds approximately ([0-9,]+) bitcoin", t)
        if mh2: p.setdefault("holdings", []).append({"date": pdate(mh2.group(1)), "btc": num(mh2.group(2))})
        if atm: p["strc_atm"] = atm
        if rep: p["strc_repurchase"] = rep
    return p

# ---------------- helpers ----------------
def step_lookup(events, key):
    ev = sorted([(e["date"], e[key]) for e in events if key in e])
    def f(d):
        v = None
        for ed, val in ev:
            if ed <= d: v = val
            else: break
        return v
    return f

def pct_rank(window, x):
    w = [v for v in window if v is not None]
    if not w: return None
    return sum(1 for v in w if v <= x) / len(w)

def quant(w, q):
    w = sorted(v for v in w if v is not None)
    if not w: return None
    i = q * (len(w) - 1); lo = int(i); hi = min(lo + 1, len(w) - 1)
    return round(w[lo] + (w[hi] - w[lo]) * (i - lo), 4)

def mean_std(w):
    w = [v for v in w if v is not None]
    if len(w) < 20: return None, None
    m = sum(w) / len(w); s = math.sqrt(sum((v - m) ** 2 for v in w) / len(w))
    return m, s

def buyback_flag_series(mdocs, bc, state_f):
    """'Par held up by buybacks' (config.buyback_support). Weeks come from Strategy's weekly 8-Ks (STRC ATM table +
    STRC repurchase table). A week with a repurchase but no STRC ATM row counts as 0 sales (Strategy omits the ATM table
    when nothing was sold). Sticky: on when a week shows buybacks > min and 0 sales; off when a later week shows sales.
    Returns (changes [(effective_date, flag, week)], latest dict, weeks by week_end). On a parse failure the last known
    state is kept. ATM-day overrides are applied by apply_atm_buyback_override after this runs."""
    prev = json.loads(state_f.read_text()) if state_f.exists() else None
    try:
        wk = {}
        for doc in sorted(mdocs, key=lambda x: x["filed"]):
            for a in doc["parsed"].get("strc_atm", []):
                w = wk.setdefault(a["end"], {"start": a["start"], "end": a["end"], "filed": doc["filed"], "url": doc["url"]})
                w["sales_m"] = a.get("notional_m") or 0.0; w["sales_shares"] = a.get("shares") or 0.0
            for a in doc["parsed"].get("strc_repurchase", []):
                w = wk.setdefault(a["end"], {"start": a["start"], "end": a["end"], "filed": doc["filed"], "url": doc["url"]})
                w["buyback_m"] = a.get("usd_m") or 0.0; w["buyback_shares"] = a.get("shares") or 0.0
        if not wk: raise ValueError("no STRC weekly rows parsed from 8-Ks")
        flag, ch = False, []
        for e in sorted(wk):
            w = wk[e]; w.setdefault("buyback_m", 0.0)
            if "sales_m" not in w: w["sales_m"], w["sales_inferred"] = 0.0, True
            if w["buyback_m"] > bc.get("min_buyback_m", 0.0) and w["sales_m"] == 0: nf = True
            elif w["sales_m"] > 0: nf = False
            else: nf = flag
            if nf != flag or not ch: ch.append((w["filed"], nf, w))
            flag = nf
        lw = wk[max(wk)]
        latest = {"flag": flag, "week_start": lw["start"], "week_end": lw["end"], "filed": lw["filed"], "source": lw["url"],
                  "buyback_m": lw["buyback_m"], "sales_m": lw["sales_m"], "sales_inferred": bool(lw.get("sales_inferred")),
                  "since": ch[-1][0], "stale": False}
        if prev and prev.get("week_end", "") > latest["week_end"]:
            raise ValueError(f"parsed week {latest['week_end']} older than last known {prev['week_end']}")
        state_f.write_text(json.dumps(latest, indent=1))
        return ch, latest, wk
    except Exception as e:
        log("buyback flag parse failed; keeping last known", e)
        if not prev: return [], {"flag": False, "stale": True, "error": str(e)}, {}
        prev = dict(prev, stale=True, error=str(e), note=f"8-K parse failed; last known value from the week ending {prev.get('week_end')} (8-K filed {prev.get('filed')})")
        weeks = {}
        if prev.get("week_end"):
            weeks[prev["week_end"]] = {"start": prev.get("week_start"), "end": prev["week_end"],
                                       "filed": prev.get("filed"), "url": prev.get("source"),
                                       "buyback_m": prev.get("buyback_m"), "sales_m": prev.get("sales_m")}
        return [(prev.get("since") or prev.get("filed"), prev["flag"], prev)], prev, weeks

def apply_atm_buyback_override(flag, row_date, atm_map, weeks):
    """Keep the buyback flag off after a STRC ATM sale that is newer than the latest 8-K week.

    Bobby's rule: active ATM issuance means the buyback flag is OFF. Any day in
    data/atm_activity.json with shares_sold > 0 that is dated AFTER the end of the
    latest 8-K week known as of row_date (filed by then) clears the flag. Only a
    newer 8-K week ending after that ATM date (and already filed as of row_date)
    restores the 8-K-derived flag: repurchases with no sales turn it back on;
    reported sales keep it off. Returns (flag, latest_atm_date_on_or_before_row).
    """
    sales = [d for d, v in (atm_map or {}).items() if d <= row_date and ((v or {}).get("shares_sold") or 0) > 0]
    atm_d = max(sales) if sales else None
    known_ends = [e for e, w in (weeks or {}).items() if (w.get("filed") or e) <= row_date]
    latest_end = max(known_ends) if known_ends else None
    if atm_d and (latest_end is None or atm_d > latest_end):
        return False, atm_d
    return flag, atm_d

def atm_verified_periods(bb_weeks, a_ev, manual):
    """8-K-verified ATM periods per preferred (data/atm_8k_overrides.json, fix 2026-11-15).

    Automatic: STRC from Strategy's weekly 8-K weeks (ATM table + repurchase table; sales_m == 0 -> 'no_sales'),
    SATA from Strive's weekly 8-K SATA shares-outstanding table (consecutive 8-K dates <= 10 days apart; unchanged
    count -> 'no_sales', increase -> 'sales'). Manual entries (verified_periods in the overrides file) are listed
    first and win for the dates they cover. Returns {pref: [period, ...]} (manual first, then auto)."""
    out = {"STRC": [], "SATA": []}
    for m in (manual or []):
        if m.get("preferred") in out and m.get("start") and m.get("end"):
            out[m["preferred"]].append(dict(m, origin="manual"))
    for e, w in sorted((bb_weeks or {}).items()):
        if not w.get("start") or not w.get("end"): continue
        sm = w.get("sales_m") or 0.0
        out["STRC"].append({"preferred": "STRC", "issuer": "MSTR", "start": w["start"], "end": w["end"], "filed": w.get("filed"),
                            "verdict": "sales" if sm > 0 else "no_sales", "sec_notional_m": sm, "sec_shares_sold": w.get("sales_shares") or 0,
                            "buyback_m": w.get("buyback_m"), "source_url": w.get("url"), "origin": "auto_8k"})
    pts = sorted({e["date"]: e for e in (a_ev or []) if e.get("src") and e.get("sata") is not None}.values(), key=lambda e: e["date"])
    for a_, b_ in zip(pts, pts[1:]):
        d0, d1 = dt.date.fromisoformat(a_["date"]), dt.date.fromisoformat(b_["date"])
        if (d1 - d0).days > 10: continue
        add = (b_["sata"] or 0) - (a_["sata"] or 0)
        out["SATA"].append({"preferred": "SATA", "issuer": "ASST", "start": (d0 + dt.timedelta(days=1)).isoformat(), "end": b_["date"],
                            "filed": b_.get("filed"), "verdict": "sales" if add > 0 else "no_sales", "sec_shares_sold": max(add, 0),
                            "source_url": b_.get("src"), "origin": "auto_8k"})
    return out

def verify_atm(atm_raw, periods):
    """Apply 8-K verification to @STRC_live ATM rows. A row with shares_sold > 0 inside a 'no_sales' period is
    cancelled (effective shares_sold / btc_raised = 0; the reported values are kept). Rows not covered by any
    period are marked provisional. Returns (effective {pref: {date: row}}, cancellations list)."""
    eff, canc = {}, []
    for pref, rows_ in (atm_raw or {}).items():
        P = periods.get(pref) or []
        eff[pref] = {}
        for d, v in rows_.items():
            v = dict(v or {})
            per = next((x for x in P if x["start"] <= d <= x["end"]), None)
            v["verified_by_8k"] = bool(per)
            if not per: v["provisional"] = True
            if per and per.get("verdict") == "no_sales" and (v.get("shares_sold") or 0) > 0:
                v["reported_shares_sold"], v["reported_btc_raised"] = v.get("shares_sold"), v.get("btc_raised")
                v["shares_sold"], v["btc_raised"] = 0, 0
                v["cancelled_by_8k"] = {k: per.get(k) for k in ("start", "end", "filed", "source_url", "origin", "buyback_m", "note") if per.get(k) is not None}
                canc.append({"date": d, "preferred": pref, "reported_shares_sold": v["reported_shares_sold"],
                             "reported_btc_raised": v["reported_btc_raised"], "x_source": v.get("source_url"), **{"by_8k": v["cancelled_by_8k"]}})
            eff[pref][d] = v
    return eff, canc

def halving_bonus(d, hc, ticker):
    """Halving-cycle time bonus (valuation.halving_bonus, Bobby 2026-11-12) added to the DISPLAY cheap cap and
    overvalued floor for one stock on date d (ISO). Zero until ramp_days before the next halving estimate, quadratic
    ramp (ramp_shape) up to the halving, full for hold_days, linear fade to 0 over fade_days, then zero (bear_bonus,
    never negative by default). Amplitude per stock is amp_next[ticker] for the next halving and x decay_per_cycle
    for each later cycle (spaced cycle_days apart). Earlier halvings are not back-cast. Returns (bonus, weight, phase)."""
    if not hc or not hc.get("enabled"):
        return 0.0, 0.0, "off"
    amp0 = float((hc.get("amp_next") or {}).get(ticker, 0.0))
    h0 = dt.date.fromisoformat(hc["next_halving_est"]); D = dt.date.fromisoformat(d)
    ramp, hold, fade = int(hc.get("ramp_days", 365)), int(hc.get("hold_days", 365)), int(hc.get("fade_days", 180))
    shape, decay, step = float(hc.get("ramp_shape", 2.0)), float(hc.get("decay_per_cycle", 0.6)), int(hc.get("cycle_days", 1458))
    best = (float(hc.get("bear_bonus", 0.0)), 0.0, "bear")
    for n in range(0, 4):
        h = h0 + dt.timedelta(days=step * n); t = (D - h).days
        if -ramp <= t < 0: w, ph = ((t + ramp) / ramp) ** shape, "ramp"
        elif 0 <= t <= hold: w, ph = 1.0, "hold"
        elif hold < t <= hold + fade: w, ph = 1.0 - (t - hold) / fade, "fade"
        else: continue
        b = amp0 * decay ** n * w
        if b >= best[0]: best = (b, w, ph)
    return round(best[0], 4), round(best[1], 4), best[2]

def _clamp(x, lo, hi):
    return lo if x < lo else hi if x > hi else x

def smooth_close(rows, i, pref, sm):
    """SMA or EMA of the preferred's regular-session closes ending at row i (missing closes skipped)."""
    if not (0 <= i < len(rows)) or rows[i].get(pref) is None: return None
    n = max(1, int(sm.get("days", 3)))
    if (sm.get("method") or "sma").lower() == "ema":
        a = 2.0 / (n + 1); v = None
        for r in rows[max(0, i - 8 * n): i + 1]:
            x = r.get(pref)
            if x is None: continue
            v = x if v is None else a * x + (1 - a) * v
        return v
    w = [r.get(pref) for r in rows[max(0, i - n + 1): i + 1] if r.get(pref) is not None]
    return sum(w) / len(w) if w else None

def anticipation(rows, i, pref, code, mc=None):
    """Preferred-driven sliding premium and 0-1 score (config mnav.anticipation).

    Off-state: clamp(max_premium * proximity + tilt, 0, max_premium), with
    proximity = clamp((close - low) / (on_trade_threshold - low), 0, 1) and tilt
    from the preferred's trend_days change. ON / RUNNING_HOT: premium =
    max(the matching overheated_bonus_*, max_premium), score = 1, so the floor
    never drops below the off-state maximum. Returns (premium, score, extras).
    """
    mc = mc or CFG["mnav"]
    ac = mc.get("anticipation") or {}
    bonus_hot = mc.get("overheated_bonus_running_hot", 0.30)
    bonus_on = mc.get("overheated_bonus_on", 0.15)
    if not ac.get("enabled"):
        prem = bonus_hot if code == "RUNNING_HOT" else (bonus_on if code == "ON" else 0.0)
        return prem, (1.0 if code in FW.ON_CODES else 0.0), {}
    max_p = float(ac.get("max_premium", 0.30))
    low = float(ac.get("low", 95.0))
    thresh = float(ac.get("on_trade_threshold", (CFG.get("peg") or {}).get("on_trade_threshold", 99.8)))
    tilt_m = float(ac.get("tilt", 0.05))
    dead = float(ac.get("tilt_dead_zone", 0.10))
    n = int(ac.get("trend_days", 5))
    if code in FW.ON_CODES:
        prem = max(bonus_hot if code == "RUNNING_HOT" else bonus_on, max_p)
        return prem, 1.0, {"proximity": 1.0, "tilt": 0.0, "chg": None}
    raw = rows[i].get(pref) if 0 <= i < len(rows) else None
    # Optional smoothing of the preferred's close for the par slide (research branch 2026-11-19,
    # mnav.anticipation.smoothing): {"enabled", "method": "sma"|"ema", "days", "preferreds": [...],
    # "tilt_from_smoothed": bool}. Only the slide's proximity (and optionally its tilt) uses the smoothed close;
    # flywheel states and the ON trigger ($100.00 / $99.80 closes) are untouched.
    sm = ac.get("smoothing") or {}
    use_sm = bool(sm.get("enabled")) and pref in (sm.get("preferreds") or [])
    px = smooth_close(rows, i, pref, sm) if (use_sm and raw is not None) else raw
    prox = 0.0 if px is None or thresh <= low else _clamp((px - low) / (thresh - low), 0.0, 1.0)
    chg = None
    if i >= n:
        if use_sm and sm.get("tilt_from_smoothed"):
            a0, a1 = smooth_close(rows, i - n, pref, sm), px
        else:
            a0, a1 = rows[i - n].get(pref), raw
        if a0 is not None and a1 is not None:
            chg = a1 - a0
    tilt = 0.0 if chg is None or abs(chg) < dead else (tilt_m if chg > 0 else -tilt_m)
    prem = _clamp(max_p * prox + tilt, 0.0, max_p)
    score = 0.0 if max_p <= 0 else prem / max_p
    return prem, score, {"proximity": prox, "tilt": tilt, "chg": chg}

def main():
    cache_f = DATA / "edgar_cache.json"
    cache = json.loads(cache_f.read_text()) if cache_f.exists() else {}
    prices = fetch_prices()

    # ---- MSTR holdings/shares
    mstr_hist = {}
    try:
        r = requests.get("https://www.btcexposure.com/data/mstr-mnav-history.csv", headers=UA_WEB, timeout=30); r.raise_for_status()
        lines = r.text.strip().splitlines(); hdr = lines[0].split(",")
        for ln in lines[1:]:
            row = dict(zip(hdr, ln.split(",")))
            mstr_hist[row["date"]] = {"btc": float(row["mstr_btc_holdings"]), "shares": float(row["mstr_diluted_shares"]),
                                      "shares_source": row["shares_source"], "mnav_ref": float(row["mnav_simple"])}
        (DATA / "mstr_btcexposure.json").write_text(json.dumps(mstr_hist))
    except Exception as e:
        log("btcexposure fetch failed, using cached copy", e)
        if (DATA / "mstr_btcexposure.json").exists():
            mstr_hist = json.loads((DATA / "mstr_btcexposure.json").read_text())
    mdocs = edgar_docs("MSTR", "2025-10-01", cache)
    adocs = edgar_docs("ASST", "2026-05-20", cache)
    cache_f.write_text(json.dumps(cache, indent=0))

    m_ev = [{"date": d, "btc": v["btc"], "shares": v["shares"]} for d, v in mstr_hist.items()]
    edgar_h = sorted({h["date"]: h["btc"] for doc in mdocs for h in doc["parsed"].get("holdings", [])}.items())
    last_bx = max(mstr_hist) if mstr_hist else "0000"
    # EDGAR holdings override from the first EDGAR date onward (exact company figure)
    m_btc_edgar = step_lookup([{"date": d, "btc": b} for d, b in edgar_h], "btc")
    m_btc_bx = step_lookup(m_ev, "btc"); m_sh = step_lookup(m_ev, "shares")

    seed = json.loads((DATA / "asst_seed.json").read_text())
    a_ev = list(seed["events"])
    for doc in adocs:
        for e in doc["parsed"].get("events", []):
            e = dict(e); e["src"] = doc["url"]; e["filed"] = doc["filed"]; a_ev.append(e)
    a_ev.sort(key=lambda e: e["date"])
    a_btc = step_lookup(a_ev, "btc"); a_sh = step_lookup(a_ev, "shares")
    sata_ev = sorted({e["date"]: e["sata"] for e in a_ev + seed.get("sata_other", []) if "sata" in e}.items())

    # ---- capital-structure timelines for the all-in (EV) mNAV
    sys.path.insert(0, str(ROOT / "scripts")); import capital
    cap = capital.build(UA_SEC, UA_WEB, cache, a_ev, seed)
    cache_f.write_text(json.dumps(cache, indent=0))
    (DATA / "capital_timeline.json").write_text(json.dumps(cap, indent=1))
    fx_ser = sorted(prices.get("EURUSD=X", {}).items())
    def eurusd(d):
        v = None
        for fd, fv in fx_ser:
            if fd <= d: v = fv
            else: break
        return v
    mc0 = CFG["mnav"]; BASIS = mc0.get("signal_basis", "ev"); EV_SH = mc0.get("ev_share_basis", "basic")
    BASES = ("basic", "ev", "diluted")

    # ---- build daily table on trading days (MSTR calendar)
    btc = prices["BTC-USD"]
    days = sorted(prices["MSTR"])
    rows = []
    for d in days:
        b = btc.get(d)
        if b is None: continue
        r = {"date": d, "btc": b}
        for t in ("MSTR", "ASST", "STRC", "SATA"): r[t] = prices[t].get(d)
        mb = m_btc_edgar(d) if (edgar_h and d >= edgar_h[0][0]) else m_btc_bx(d)
        ms = m_sh(d)
        if r["MSTR"] and mb and ms:
            r["mstr_btc"], r["mstr_shares"] = mb, ms
            r["mstr_mnav_diluted"] = round(r["MSTR"] * ms / (mb * b), 4)
            r["mstr_nav_ps"] = round(mb * b / ms, 2)
        ab, ash = a_btc(d), a_sh(d)
        if r["ASST"] and ab and ash:
            r["asst_btc"], r["asst_shares"] = ab, ash
            r["asst_mnav_diluted"] = round(r["ASST"] * ash / (ab * b), 4)
            r["asst_nav_ps"] = round(ab * b / ash, 2)
        for A, a, bt, dil in (("MSTR", "mstr", mb, ms), ("ASST", "asst", ab, ash)):
            if not (r[A] and bt): continue
            x = capital.ev_inputs(cap, A, d, eurusd, CFG.get("capital"))
            if not x or x.get("missing_fx"): continue
            nav = bt * b
            r[a + "_basic_shares"] = x["basic_shares"]
            r[a + "_mnav_basic"] = round(r[A] * x["basic_shares"] / nav, 4)
            eq_sh = dil if (EV_SH == "diluted" and dil) else x["basic_shares"]
            evv = r[A] * eq_sh + x["debt"] + x["pref"] - x["cash"]
            r[a + "_mnav_ev"] = round(evv / nav, 4)
            r[a + "_ev_m"] = round(evv / 1e6, 1)
            r[a + "_debt_m"], r[a + "_pref_m"], r[a + "_cash_m"] = round(x["debt"] / 1e6, 1), round(x["pref"] / 1e6, 1), round(x["cash"] / 1e6, 1)
        for a in ("mstr", "asst"):
            if r.get(a + "_mnav_" + BASIS) is not None: r[a + "_mnav"] = r[a + "_mnav_" + BASIS]
        rows.append(r)

    # ---- rolling stats
    pc, mc, dc = CFG["peg"], CFG["mnav"], CFG["dip"]
    L = mc["lookback_trading_days"]
    for i, r in enumerate(rows):
        win = rows[max(0, i - L + 1): i + 1]
        for bs in BASES + ("",):
            sfx = "_" + bs if bs else ""
            for k in ("mstr_mnav" + sfx, "asst_mnav" + sfx):
                if r.get(k) is not None:
                    wv = [w.get(k) for w in win]
                    r[k + "_pct"] = round(pct_rank(wv, r[k]), 3)
                    for q in (25, 50, 75, 90): r[k + f"_q{q}"] = quant(wv, q / 100)
            m_, a_ = r.get("mstr_mnav" + sfx), r.get("asst_mnav" + sfx)
            if m_ and a_:
                r["mnav_spread" + sfx] = round(a_ - m_, 4)
                r["mnav_avg" + sfx] = round((a_ + m_) / 2, 4)
                m, s = mean_std([w.get("mnav_spread" + sfx) for w in win[:-1]] + [r["mnav_spread" + sfx]])
                if s: r["spread_z" + sfx] = round((r["mnav_spread" + sfx] - m) / s, 3)
                # display-only relative-value stats (same trailing window as spread_z; the rule still uses spread_z)
                if m is not None:
                    r["spread_mean" + sfx], r["spread_sd" + sfx] = round(m, 4), round(s, 4)
                r["spread_pct" + sfx] = round(pct_rank([w.get("mnav_spread" + sfx) for w in win], r["mnav_spread" + sfx]), 3)
                if m_ > 0:
                    r["mnav_ratio" + sfx] = round(a_ / m_, 4)
                    rw = [w["asst_mnav" + sfx] / w["mstr_mnav" + sfx] for w in win[:-1]
                          if w.get("asst_mnav" + sfx) and w.get("mstr_mnav" + sfx)] + [r["mnav_ratio" + sfx]]
                    rm, rs = mean_std(rw)
                    if rm is not None:
                        r["ratio_mean" + sfx], r["ratio_sd" + sfx] = round(rm, 4), round(rs, 4)
                        srt = sorted(rw); r["ratio_median" + sfx] = round(srt[len(srt) // 2] if len(srt) % 2 else (srt[len(srt) // 2 - 1] + srt[len(srt) // 2]) / 2, 4)
                        if rs: r["ratio_z" + sfx] = round((r["mnav_ratio" + sfx] - rm) / rs, 3)
                    r["ratio_pct" + sfx] = round(pct_rank(rw, r["mnav_ratio" + sfx]), 3)
        if r["MSTR"] and r["ASST"]: r["ratio"] = round(r["ASST"] / r["MSTR"], 5)
        # short-window changes for the dip rule (trading days, no reliance on prior highs)
        n = dc["lookback_days"]
        if i >= n:
            b = rows[i - n]
            for key, out in (("btc", "btc_chg"), ("MSTR", "mstr_chg"), ("ASST", "asst_chg"), ("mstr_mnav", "mstr_mnav_chg"), ("asst_mnav", "asst_mnav_chg")):
                if r.get(key) and b.get(key): r[out] = round(r[key] / b[key] - 1, 4)

    dates = [r["date"] for r in rows]
    FLYDETAIL, BARS = {}, {}
    def yj(url):
        for attempt in range(4):
            try:
                r_ = requests.get(url.replace("query1", "query2") if attempt % 2 else url, headers=UA_WEB, timeout=30); r_.raise_for_status(); return r_.json()
            except Exception as e:
                log("yahoo intraday retry", url, e); time.sleep(2 + attempt * 2)
        raise RuntimeError("intraday fetch failed " + url)
    try: ATMJ = json.loads((ROOT / pc.get("atm", {}).get("file", "data/atm_activity.json")).read_text())
    except Exception as e: ATMJ = {}; log("atm activity file missing", e)
    ATM_RAW = {p_: {d: v[p_] for d, v in ATMJ.items() if not d.startswith("_") and isinstance(v, dict) and p_ in v} for p_ in ("STRC", "SATA")}
    # ---- par held up by buybacks (STRC) weeks from the 8-Ks (also feeds the ATM verification below)
    bc = CFG.get("buyback_support", {})
    if bc.get("enabled"):
        BB_CH, BB, BB_WEEKS = buyback_flag_series(mdocs, bc, DATA / "strc_buyback_state.json")
    else:
        BB_CH, BB, BB_WEEKS = [], {"flag": False}, {}
    # ---- 8-K verification of @STRC_live ATM rows (provisional until the weekly 8-K): contradicted rows are cancelled
    vcfg = pc.get("atm", {}).get("verify_8k", {})
    try: OVR = json.loads((ROOT / vcfg.get("file", "data/atm_8k_overrides.json")).read_text())
    except Exception as e: OVR = {}; log("atm 8-K overrides file missing", e)
    if vcfg.get("enabled", True):
        ATM_PERIODS = atm_verified_periods(BB_WEEKS, a_ev, OVR.get("verified_periods"))
        ATM, ATM_CANCELLED = verify_atm(ATM_RAW, ATM_PERIODS)
    else:
        ATM_PERIODS, ATM, ATM_CANCELLED = {"STRC": [], "SATA": []}, ATM_RAW, []
    for c_ in ATM_CANCELLED: log("ATM row cancelled by 8-K", c_["preferred"], c_["date"], c_["reported_shares_sold"], c_["by_8k"].get("source_url"))
    for pref in ("STRC", "SATA"):
        bars = FW.fetch_bars(yj, pref)
        BARS[pref] = bars
        log(pref, "intraday days", len(bars), "1m days", sum(1 for B in bars.values() if B[0][1] == 1))
        fd = FW.compute(dates, OHLCV.get(pref, {}), bars, pc, pref=pref, atm=ATM.get(pref))
        FLYDETAIL[pref] = fd
        for r in rows:
            x = fd.get(r["date"])
            r["fly_" + pref] = x["code"] if x else None
            r["peg_" + pref] = FW.LEGACY[x["code"]] if x else None
            if x and x.get("vol_mult") is not None: r["volx_" + pref] = x["vol_mult"]
    # ---- par held up by buybacks (STRC): MSTR's flywheel is not on for the call while flagged
    bpref = bc.get("preferred", "STRC")
    last_clearing_atm = None
    for r in rows:
        f = False
        for eff, fl, _w in BB_CH:
            if eff and eff <= r["date"]: f = fl
        f, atm_d = apply_atm_buyback_override(f, r["date"], ATM.get(bpref), BB_WEEKS)
        if atm_d and not f:
            last_clearing_atm = atm_d
        r["bb_" + bpref] = f
        if f and r.get("fly_" + bpref) in FW.ON_CODES:
            r["held_" + bpref] = True
            r["peg_" + bpref] = "WATCH"   # off for the call
    if rows and BB.get("flag") and not rows[-1].get("bb_" + bpref):
        BB = dict(BB, flag=False, cleared_by_atm=last_clearing_atm or rows[-1]["date"],
                  note="8-K flag overridden: STRC ATM issuance after the latest 8-K week (data/atm_activity.json) stays active until a later 8-K week reports buybacks with no sales")
    # ---- per-stock overheated floor + CHEAP gate: cheap cap + gap, + anticipation / ON premium
    vc0 = CFG.get("valuation", {})
    ac0 = mc.get("anticipation") or {}
    qc0 = vc0.get("cheap_max_percentile", 0.25)
    cap_bump = float(ac0.get("cheap_cap_bump", 0.0) if ac0.get("enabled") else 0.0)
    pct_relax = float(ac0.get("cheap_percentile_relax", 0.0) if ac0.get("enabled") else 0.0)
    hc0 = vc0.get("halving_bonus") or {}
    for i, r in enumerate(rows):
        base_cap = float(hc0.get("base_cap", 1.10))
        r["cheap_line"] = base_cap   # structural base cap (kept for page fallbacks); per-stock caps add the halving bonus
        r["oh_floor_base"] = round(base_cap + mc.get("overheated_gap_above_cheap", 0.15), 4)
        for A in (CFG.get("assets") or []):
            k = A["key"]
            gap = mc.get("overheated_gap_above_cheap", 0.15)
            code = r.get("fly_" + A["preferred"])
            # preferred-par slide (proximity + 5-day tilt; ON / RUNNING_HOT = max_premium) - applies to zones AND the call
            prem, score, extra = anticipation(rows, i, A["preferred"], code, mc)
            # Fix 2026-11-15: par held up by the issuer's own buybacks (buyback_support flag, STRC) is not demand,
            # so it earns no par-slide credit: premium and score are 0 while flagged (cheap-cap bump, cheap
            # percentile relax and overvalued-floor premium all drop out; halving bonus + base gap unchanged).
            bb_held = bool(r.get("bb_" + A["preferred"])) and bool(ac0.get("zero_while_buyback_held", True))
            r[k + "_anticip_bb_zeroed"] = bb_held and (prem > 0 or score > 0)
            if bb_held:
                r[k + "_anticip_raw_prem"], r[k + "_anticip_raw_score"] = round(prem, 4), round(score, 4)
                prem, score = 0.0, 0.0
            hb, hw, hph = halving_bonus(r["date"], hc0, A["ticker"])
            r[k + "_halving_bonus"], r[k + "_halving_weight"], r[k + "_halving_phase"] = hb, hw, hph
            r[k + "_cheap_cap"], r[k + "_cap_mode"] = round(base_cap + hb, 4), "halving"
            base = round(r[k + "_cheap_cap"] + gap, 4)
            r[k + "_oh_floor_base"] = base
            r[k + "_oh_prem"] = round(prem, 4)
            r[k + "_oh_floor"] = round(base + prem, 4)
            # Call's overheated filter (Bobby 2026-11-12): same floor as the zones = base cap + halving bonus + gap +
            # preferred slide; the call still also needs mNAV >= the 90th percentile.
            r[k + "_oh_floor_call"] = r[k + "_oh_floor"]
            r[k + "_anticip_score"] = round(score, 4)
            if extra.get("proximity") is not None:
                r[k + "_anticip_prox"] = round(extra["proximity"], 4)
            if extra.get("chg") is not None:
                r[k + "_pref_chg5"] = round(extra["chg"], 4)
            cap0 = r[k + "_cheap_cap"]
            r[k + "_cheap_cap_eff"] = round((cap0 if cap0 is not None else r["cheap_line"]) + cap_bump * score, 4)
            r[k + "_cheap_pct"] = round(qc0 + pct_relax * score, 4)
            # Effective chart lines (same rule, backfilled through history): cheap gate =
            # min(cap_eff, trailing-window quantile at cheap_pct); overvalued line =
            # min(floor, 90th pct) — the first mNAV that would print that zone.
            cap_e = r[k + "_cheap_cap_eff"]
            for bs in ("", "basic", "ev"):
                sfx = "_" + bs if bs else ""
                key = k + "_mnav" + sfx
                win = [w.get(key) for w in rows[max(0, i - L + 1): i + 1]]
                q_ch = quant(win, r[k + "_cheap_pct"]) if r.get(k + "_cheap_pct") is not None else None
                if q_ch is not None and cap_e is not None:
                    r[k + "_cheap_gate" + sfx] = round(min(cap_e, q_ch), 4)
                elif cap_e is not None:
                    r[k + "_cheap_gate" + sfx] = cap_e
                elif q_ch is not None:
                    r[k + "_cheap_gate" + sfx] = round(q_ch, 4)
                q90 = r.get(key + "_q90")
                fl = r.get(k + "_oh_floor")
                if fl is not None and q90 is not None:
                    r[k + "_ov_line" + sfx] = round(min(fl, q90), 4)
                elif fl is not None:
                    r[k + "_ov_line" + sfx] = fl

    # ---- signals per day
    def day_signal(r):
        out = {}
        oh = {}
        for a in ("mstr", "asst"):
            v, p = r.get(a + "_mnav"), r.get(a + "_mnav_pct")
            oh[a] = bool(v is not None and p is not None and p >= mc["overheated_percentile"] and v >= r.get(a + "_oh_floor_call", r.get(a + "_oh_floor", mc["overheated_min_mnav"])))
        both_oh = oh["mstr"] and oh["asst"]
        z = r.get("spread_z")
        rot = "NEUTRAL"
        if z is not None and z <= mc["spread_z_favor_asst"]: rot = "FAVOR_ASST"
        elif z is not None and z >= mc["spread_z_favor_mstr"]: rot = "FAVOR_MSTR"
        dip = r.get("btc_chg") is not None and r["btc_chg"] <= -dc["btc_drop_pct"]
        hardest = None
        m, a_ = r.get("mstr_mnav_chg"), r.get("asst_mnav_chg")
        if m is not None and a_ is not None:
            if abs(m - a_) > dc.get("tie_tolerance", 0.005): hardest = "MSTR" if m < a_ else "ASST"
            elif r.get("mstr_chg") is not None and r.get("asst_chg") is not None: hardest = "MSTR" if r["mstr_chg"] < r["asst_chg"] else "ASST"
        per = {}
        for asset, pref in (("MSTR", "STRC"), ("ASST", "SATA")):
            ps = r.get("peg_" + pref)
            act = {"ON": "BUY", "NEAR": "HOLD", "WATCH": "WATCH", "SELL": "SELL", None: "NO_DATA"}[ps]
            if both_oh: act = CFG["mnav"].get("both_overheated_action", "SELL_TO_BTC")
            per[asset] = {"peg_state": ps, "preferred": pref, "preferred_flywheel_state": AN.fly_label(ps, r.get("fly_" + pref), r.get("held_" + pref)), "buyback_held": bool(r.get("held_" + pref)), "flywheel_code": r.get("fly_" + pref), "overheated_floor": r.get(asset.lower() + "_oh_floor_call", r.get(asset.lower() + "_oh_floor")), "action": act, "mnav": r.get(asset.lower() + "_mnav"),
                          "mnav_pct_1y": r.get(asset.lower() + "_mnav_pct"), "overheated": oh[asset.lower()],
                          "price_chg_dip_window": r.get(asset.lower() + "_chg"), "mnav_chg_dip_window": r.get(asset.lower() + "_mnav_chg")}
        out.update(per=per, both_overheated=both_oh, rotation=rot, dip=dip, dip_target=hardest if dip else None, cheapened_most=hardest)
        # headline
        if both_oh: head = "BOTH OVERHEATED -> SELL_TO_BTC: trim / sell MSTR + ASST; no buy right now"
        else:
            buys = [a for a in ("MSTR", "ASST") if per[a]["action"] == "BUY"]
            sells = [a for a in ("MSTR", "ASST") if per[a]["action"] == "SELL"]
            parts = []
            if buys:
                if len(buys) == 2 and rot != "NEUTRAL": parts.append("BUY " + ("ASST" if rot == "FAVOR_ASST" else "MSTR") + " (both flywheels ON; mNAV rotation tilts it)")
                else: parts.append("; ".join(f"BUY {a} ({PREF_OF[a]} {per[a]['preferred_flywheel_state']} \u2192 flywheel on for {a})" for a in buys))
            if sells: parts.append("; ".join(f"SELL/TRIM {a} ({PREF_OF[a]} {per[a]['preferred_flywheel_state']} \u2192 flywheel off for {a})" for a in sells))
            watch = [a for a in ("MSTR", "ASST") if per[a]["action"] == "WATCH"]
            if watch: parts.append("; ".join(f"WATCH {a} ({PREF_OF[a]} {per[a]['preferred_flywheel_state']} \u2192 flywheel off for {a})" for a in watch))
            if dip: parts.append(f"DIP-BUY: BTC {r['btc_chg']*100:.0f}% in {dc['lookback_days']} trading days; buy {hardest} (mNAV fell most)")
            if not parts: parts.append("No strong signal - hold cash / stay patient")
            head = "; ".join(parts)
        out["headline"] = head
        return out

    for r in rows: r["sig"] = day_signal(r)

    # ---- single recommendation (BUY_MSTR / BUY_ASST / BUY_BOTH / STAY_BTC) per day
    import analytics
    ASSETS = CFG.get("assets") or [{"ticker": "MSTR", "key": "mstr", "preferred": "STRC"}, {"ticker": "ASST", "key": "asst", "preferred": "SATA"}]
    for r in rows:
        r["rec"] = analytics.recommendation(r, ASSETS, CFG)
        r["rec_hash"] = analytics.rec_hash(r["rec"])
        for A in ASSETS:
            a = A["key"]
            if r.get(a + "_btc") and r.get(a + "_shares"): r[a + "_bps"] = round(r[a + "_btc"] / r[a + "_shares"] * 1e3, 6)
            if r.get(a + "_btc") and r.get(a + "_basic_shares"): r[a + "_bps_basic"] = round(r[a + "_btc"] / r[a + "_basic_shares"] * 1e3, 6)

    # ---- valuation zones (who's cheap vs expensive)
    vc = CFG.get("valuation", {})
    QC, QR = vc.get("cheap_max_percentile", 0.25), vc.get("rich_above_percentile", 0.75)
    def zone(v, p, cap, fl, cheap_pct=None):
        """Own trailing-1y percentile zones; the (possibly anticipation-raised) cap and
        cheap_pct block CHEAP; OVERVALUED = floor or top decile."""
        if v is None: return None
        if v >= fl or (p is not None and p >= mc["overheated_percentile"]): return "OVERVALUED"
        qc = QC if cheap_pct is None else cheap_pct
        if p is not None and p <= qc and v <= cap: return "CHEAP"
        if p is None or p <= QR: return "FAIR"
        return "RICH"
    # Zone hysteresis (fix 2026-11-15, valuation.zone_buffer_mnav): a label only changes once mNAV is at least
    # `buf` beyond the line it crossed (re-evaluating the zone at mNAV -/+ buf, percentile recomputed on the same
    # trailing window); otherwise yesterday's label is kept. Display labels only; the call is unchanged.
    ZORD = {"CHEAP": 0, "FAIR": 1, "RICH": 2, "OVERVALUED": 3}
    ZBUF = float(vc.get("zone_buffer_mnav", 0.0) or 0.0)
    for i, r in enumerate(rows):
        for a in ("mstr", "asst"):
            capv = r.get(a + "_cheap_cap_eff", r.get(a + "_cheap_cap", r["cheap_line"]))
            qc = r.get(a + "_cheap_pct", QC)
            fl = r.get(a + "_oh_floor", mc["overheated_min_mnav"])
            for out_k, bs in ((a + "_zone", ""), (a + "_zone_basic", "basic"), (a + "_zone_ev", "ev")):
                key = a + "_mnav" + ("_" + bs if bs else "")
                v, p = r.get(key), r.get(key + "_pct")
                raw = zone(v, p, capv, fl, qc)
                r[out_k + "_raw"] = raw
                prev = rows[i - 1].get(out_k) if i > 0 else None
                z = raw
                if ZBUF > 0 and raw and prev and raw != prev:
                    win = [w.get(key) for w in rows[max(0, i - L + 1): i]]
                    def zat(x):
                        pr = pct_rank(win + [x], x)
                        return zone(x, round(pr, 3) if pr is not None else None, capv, fl, qc)
                    if ZORD[raw] > ZORD[prev]:
                        up = zat(v - ZBUF); z = up if ZORD[up] > ZORD[prev] else prev
                    else:
                        dn = zat(v + ZBUF); z = dn if ZORD[dn] < ZORD[prev] else prev
                r[out_k] = z
    # ---- tiered display call (Bobby 2026-11-23, DISPLAY ONLY: recommendation / headline / signal_hash unchanged)
    for r in rows: r["tier"] = analytics.tiers(r, r["rec"], ASSETS, CFG)

    def verdict(r, bs=""):
        sfx = "_" + bs if bs else ""
        z, m, s = r.get("spread_z" + sfx), r.get("mstr_mnav" + sfx), r.get("asst_mnav" + sfx)
        if m is None or s is None: return None
        lower = "MSTR" if m < s else "ASST"
        if z is not None and z <= mc["spread_z_favor_asst"]:
            return f"ASST is cheaper than MSTR right now (spread z {z:+.2f}: ASST's premium is unusually low vs MSTR's)"
        if z is not None and z >= mc["spread_z_favor_mstr"]:
            return f"MSTR is cheaper than ASST right now (spread z {z:+.2f}: ASST's premium is unusually high vs MSTR's)"
        zt = f"{z:+.2f}" if z is not None else "n/a"
        return (f"Neither is clearly cheaper vs its usual gap (spread z {zt}, within ±1); "
                f"{lower} has the lower mNAV today ({min(m, s):.2f}x vs {max(m, s):.2f}x)")

    def rel_value(r, bs):
        """Display/alert summary of the ASST-vs-MSTR relationship. Verdict uses the existing rotation rule
        (spread_z on the ASST-MSTR mNAV difference vs config thresholds); ratio stats are context."""
        sfx = "_" + bs
        z = r.get("spread_z" + sfx)
        if r.get("mstr_mnav" + sfx) is None or r.get("asst_mnav" + sfx) is None: return None
        if z is not None and z <= mc["spread_z_favor_asst"]: code, txt = "ASST_CHEAP", "ASST cheap vs usual spread"
        elif z is not None and z >= mc["spread_z_favor_mstr"]: code, txt = "MSTR_CHEAP", "MSTR cheap vs usual spread"
        else: code, txt = "NORMAL", "Spread normal"
        return {"basis": bs, "lookback_trading_days": mc["lookback_trading_days"],
                "mstr_mnav": r.get("mstr_mnav" + sfx), "asst_mnav": r.get("asst_mnav" + sfx),
                "ratio_now": r.get("mnav_ratio" + sfx), "ratio_mean_1y": r.get("ratio_mean" + sfx), "ratio_median_1y": r.get("ratio_median" + sfx),
                "ratio_sd_1y": r.get("ratio_sd" + sfx), "ratio_z": r.get("ratio_z" + sfx), "ratio_pct_1y": r.get("ratio_pct" + sfx),
                "diff_now": r.get("mnav_spread" + sfx), "diff_mean_1y": r.get("spread_mean" + sfx), "diff_sd_1y": r.get("spread_sd" + sfx),
                "diff_z": z, "diff_pct_1y": r.get("spread_pct" + sfx),
                "verdict": code, "verdict_text": txt, "cheaper_vs_usual": {"ASST_CHEAP": "ASST", "MSTR_CHEAP": "MSTR"}.get(code),
                "rule": f"verdict from spread_z (ASST-MSTR mNAV difference vs trailing {mc['lookback_trading_days']}d mean/sd): "
                        f"<= {mc['spread_z_favor_asst']} ASST cheap, >= {mc['spread_z_favor_mstr']} MSTR cheap; ratio stats are context only"}

    # ---- flywheel fuel series
    strc_atm = {}
    strc_rep = {}
    for doc in mdocs:
        for a in doc["parsed"].get("strc_atm", []): strc_atm[a["end"]] = a
        for a in doc["parsed"].get("strc_repurchase", []): strc_rep[a["end"]] = a
    fuel = {"strc_atm": sorted(strc_atm.values(), key=lambda a: a["end"]),
            "strc_repurchase": sorted(strc_rep.values(), key=lambda a: a["end"]),
            "sata_outstanding": [{"date": d, "shares": s} for d, s in sata_ev]}

    # ---- big moves (close-to-close), within window
    start = CFG["window_start"]
    big = []
    for t, key in (("MSTR", "MSTR"), ("ASST", "ASST"), ("BTC", "BTC-USD")):
        thr = CFG["big_moves"][t]; ser = sorted(prices[key].items()); prev = None
        for d, c in ser:
            if prev and d >= start:
                ch = c / prev[1] - 1
                if abs(ch) >= thr:
                    big.append({"date": d, "asset": t, "change": round(ch, 4), "close": c, "prev_close": prev[1],
                                "threshold": thr, "btc_change_same_day": None})
            prev = (d, c)
    bser = dict(sorted(prices["BTC-USD"].items()))
    bkeys = sorted(bser)
    for m in big:
        i = bkeys.index(m["date"]) if m["date"] in bser else None
        if i: m["btc_change_same_day"] = round(bser[bkeys[i]] / bser[bkeys[i - 1]] - 1, 4)
    big.sort(key=lambda m: (m["date"], m["asset"]), reverse=True)

    # ---- events
    evf = json.loads((DATA / "events.json").read_text())["events"]
    today = dt.date.today()
    horizon = (today + dt.timedelta(days=CFG["events"]["upcoming_window_days"])).isoformat()
    upcoming = [e for e in evf if e.get("date") and today.isoformat() <= e["date"] <= horizon]

    last = rows[-1]
    # Display labels (2026-11-19): the zone code OVERVALUED stays in the data (routines read it) but is shown as
    # VERY RICH, because it is a zone (floor OR 90th pct) and never blocks a buy by itself. Only the call's
    # overheated filter (floor AND 90th pct) blocks buys; overheated_check spells that out per stock.
    ZONE_DISPLAY = {"CHEAP": "CHEAP", "FAIR": "FAIR", "RICH": "RICH", "OVERVALUED": "VERY RICH"}
    def overheated_check(T):
        x = (last.get("sig") or {}).get("per", {}).get(T, {})
        fl, v, p, q = x.get("overheated_floor"), x.get("mnav"), x.get("mnav_pct_1y"), mc["overheated_percentile"]
        oh = bool(x.get("overheated"))
        return {"overheated": oh, "blocks_buys": oh, "basis": BASIS, "mnav": v, "mnav_pct_1y": p,
                "floor": fl, "percentile_min": q,
                "above_floor": bool(v is not None and fl is not None and v >= fl),
                "above_percentile": bool(p is not None and p >= q),
                "label": ("OVERHEATED (blocks buys)" if oh else "Not overheated (buys not blocked)"),
                "rule": "overheated = mNAV >= floor AND 1y percentile >= percentile_min; the zone label (VERY RICH = floor OR 90th pct) does not block buys"}
    def asset_val(A, a, bs):
        v = last.get(a + "_mnav_" + bs)
        k = a + "_mnav_" + bs
        zc = last.get(a + "_zone_" + bs)
        return {"mnav": v, "mnav_pct_1y": last.get(k + "_pct"), "zone": zc, "zone_display": ZONE_DISPLAY.get(zc, zc),
                "cutoffs": {"p25": last.get(k + "_q25"), "median": last.get(k + "_q50"), "p75": last.get(k + "_q75"), "p90": last.get(k + "_q90"),
                            "cheap_cap": last.get(a + "_cheap_cap"), "cheap_cap_eff": last.get(a + "_cheap_cap_eff", last.get(a + "_cheap_cap")),
                            "cheap_pct": last.get(a + "_cheap_pct"), "cheap_gate": last.get(a + "_cheap_gate_" + bs, last.get(a + "_cheap_gate")),
                            "cap_mode": last.get(a + "_cap_mode"),
                            "halving_bonus": last.get(a + "_halving_bonus"), "halving_phase": last.get(a + "_halving_phase"),
                            "call_filter_floor": last.get(a + "_oh_floor_call"),
                            "overheated_floor": last.get(a + "_oh_floor"), "overheated_premium": last.get(a + "_oh_prem"),
                            "ov_line": last.get(a + "_ov_line_" + bs, last.get(a + "_ov_line")),
                            "anticip_score": last.get(a + "_anticip_score")}}
    BASIS_LABEL = {"basic": "mNAV stock only: stock market value / bitcoin held (price x basic shares / BTC NAV)",
                   "ev": "mNAV incl. debt & preferreds: adds debt and preferreds, minus cash ((price x basic shares + debt + preferred notional - cash) / BTC NAV)",
                   "diluted": "diluted equity mNAV: price x assumed-diluted shares / BTC NAV"}

    # ---- prediction markets
    pm = []
    try:
        sys.path.insert(0, str(ROOT / "scripts")); import markets
        pm = markets.fetch_all(CFG["prediction_markets"])
    except Exception as e:
        log("prediction markets failed", e)
    pm_out = {"generated_utc": dt.datetime.now(dt.timezone.utc).isoformat(timespec="seconds"), "events": pm}
    if not [x for x in pm if not x.get("error")] and (DATA / "markets.json").exists():
        log("prediction markets all failed; keeping previous markets.json")
    else:
        (DATA / "markets.json").write_text(json.dumps(pm_out, separators=(",", ":")))
    # ---- odds jumps (from whatever markets.json now holds)
    oj = {"jumps": [], "summary": []}
    try:
        import odds_jumps
        src = json.loads((DATA / "markets.json").read_text()).get("events", []) if (DATA / "markets.json").exists() else pm
        oj = odds_jumps.build(src, CFG["odds_jumps"], today)
        oj["generated_utc"] = dt.datetime.now(dt.timezone.utc).isoformat(timespec="seconds")
        (DATA / "odds_jumps.json").write_text(json.dumps(oj, indent=1, ensure_ascii=False))
    except Exception as e:
        log("odds jumps failed", e)

    # ---- analytics
    start = CFG["window_start"]
    rb = CFG.get("recommendation", {}).get("overheat_basis", "ev")
    dil_from = {"ASST": min([e["date"] for e in a_ev if e.get("shares_basis") == "assumed_fully_diluted"] or [None])}
    pc_ = CFG["peg"]
    flips = analytics.signal_flips(rows, ASSETS, start, rb)
    lc = None
    for p_, r_ in zip(rows, rows[1:]):
        if p_["rec_hash"] != r_["rec_hash"]: lc = {"date": r_["date"], "old": p_["rec"]["action"], "new": r_["rec"]["action"],
                                                    "old_hash": p_["rec_hash"], "new_hash": r_["rec_hash"]}
    lrc = None
    for p_, r_ in zip(rows, rows[1:]):
        if p_["rec"]["action"] != r_["rec"]["action"]: lrc = {"date": r_["date"], "old": p_["rec"]["action"], "new": r_["rec"]["action"]}
    if lc:
        po = next(r_ for r_ in rows if r_["rec_hash"] == lc["old_hash"])
        pn = next(r_ for r_ in rows if r_["rec_hash"] == lc["new_hash"])
        lc["what"] = ", ".join(f"{x['preferred']} {AN.fly_label(po['rec']['per_asset'][t]['peg_state'], po['rec']['per_asset'][t].get('flywheel_code'), po['rec']['per_asset'][t].get('buyback_held'))} \u2192 {AN.fly_label(x['peg_state'], x.get('flywheel_code'), x.get('buyback_held'))} (flywheel for {t})" for t, x in pn["rec"]["per_asset"].items()
                               if po["rec"]["per_asset"][t]["peg_state"] != x["peg_state"]) or "recommendation/overheat change"
    sources = {
        "MSTR": {"holdings": max(([h["date"], doc["url"]] for doc in mdocs for h in doc["parsed"].get("holdings", [])), default=None),
                 **{k: (lambda e: [e[0], e[2], e[3]])(cap["MSTR"][k][-1]) for k in ("basic_shares", "debt_m", "pref_usd_shares", "cash_m") if cap["MSTR"].get(k)},
                 "kpi_api": "https://api.strategy.com/btc/mstrKpiData"},
        "ASST": {"holdings": [a_ev[-1]["date"], a_ev[-1].get("src")] if a_ev else None,
                 **{k: (lambda e: [e[0], e[2], e[3]])(cap["ASST"][k][-1]) for k in ("basic_shares", "debt_m", "sata_shares", "sats_shares", "cash_m") if cap["ASST"].get(k)}}}
    ana = {
        "assets": ASSETS,
        "flywheel": {A["preferred"]: analytics.flywheel(rows, A["preferred"], A["ticker"], pc_, FLYDETAIL.get(A["preferred"]), bars=BARS.get(A["preferred"]), atm_hist=ATM.get(A["preferred"])) for A in ASSETS},
        "btc_yield": analytics.btc_yield(rows, ASSETS, dil_from),
        "btc_yield_diluted_from": dil_from,
        "backtest": {"btc_idle": analytics.backtest(rows, ASSETS, start, "BTC"), "cash_idle": analytics.backtest(rows, ASSETS, start, "CASH"),
                     "tiered_cash_idle": analytics.backtest_tiered(rows, ASSETS, start)},
        "peg_stretches": [s_ for A in ASSETS for s_ in analytics.peg_stretches(rows, A["preferred"], A["key"], A["ticker"])],
        "atm": analytics.atm_summary(fuel, prices, pc_, cap["ASST"].get("sats_shares", []), rows[-1]["date"]),
        "buy_flags": analytics.buy_flags(rows[-1], ASSETS, CFG),
        "signal_events": analytics.signal_events(rows, ASSETS, rb),
        "signal_flips": flips, "last_changed": lc, "last_recommendation_change": lrc, "sources": sources}
    # ---- 8-K verification summary (display + routines)
    def _last_period(pref):
        P = [x for x in ATM_PERIODS.get(pref, [])]
        return max(P, key=lambda x: x["end"]) if P else None
    ana["atm_verification"] = {
        "rule": "@STRC_live ATM rows are provisional until the issuer's weekly 8-K covering that date; a row with shares sold inside an 8-K period that shows no sales of that preferred is cancelled (does not turn the flywheel ON or clear the STRC buyback flag). Manual entries: data/atm_8k_overrides.json.",
        "cancelled": ATM_CANCELLED,
        "latest_verified": {p_: _last_period(p_) for p_ in ("STRC", "SATA")},
        "provisional_after": {p_: (_last_period(p_) or {}).get("end") for p_ in ("STRC", "SATA")}}
    for p_, fcard in ana["flywheel"].items():
        if isinstance(fcard, dict):
            cs = [c_ for c_ in ATM_CANCELLED if c_["preferred"] == p_]
            fcard["atm_cancelled"] = cs[-1] if cs else None
            fcard["atm_verified_through"] = ana["atm_verification"]["provisional_after"].get(p_)
    for k in ("cash_idle",):  # keep only stats + curve for the variant
        ana["backtest"][k].pop("dates", None); ana["backtest"][k].pop("positions", None); ana["backtest"][k].pop("periods", None)
        ana["backtest"][k]["curves"] = {"rules": ana["backtest"][k]["curves"]["rules"]}
    gen0 = dt.datetime.now(dt.timezone.utc).isoformat(timespec="seconds")
    slog = analytics.update_signal_log(DATA / "signal_log.json", rows[-1]["rec"], rows[-1]["date"], gen0, rows, ASSETS, rb)
    ana["signal_log"] = slog["entries"]

    out_rows = [r for r in rows if r["date"] >= (dt.date.fromisoformat(start) - dt.timedelta(days=200)).isoformat()]
    gen = dt.datetime.now(dt.timezone.utc).isoformat(timespec="seconds")
    try:
        ext = fetch_ext_quotes()
    except Exception as e:
        log("ext quotes skipped", e); ext = {}
    dash = {"generated_utc": gen, "config": CFG, "rows": out_rows, "fuel": fuel,
            "asst_events": a_ev, "mstr_holdings_edgar": edgar_h,
            "latest_btc_spot": {"date": max(btc), "price": btc[max(btc)]}, "big_moves": big, "signal_basis": BASIS, "basis_labels": BASIS_LABEL,
            "capital_residuals": cap["MSTR"]["residuals"], "strategy_kpi_latest": cap["MSTR"].get("strategy_kpi_latest"),
            "sats": prices.get("SATS", {}), "ext": add_ext_mnav_estimates(ext, rows[-1] if rows else {}), "analytics": ana}
    (DATA / "dashboard.json").write_text(json.dumps(dash, separators=(",", ":")))

    # ---- SATS context (display only, never a trigger)
    sc = CFG.get("sats_context", {})
    sser = sorted(prices.get("SATS", {}).items())
    spts = [x for x in cap["ASST"].get("sats_shares", []) if x and x[1]]
    sata_ch = [{"date": b_[0], "prev_date": a_[0], "shares_added": b_[1] - a_[1], "stated_value_m": round((b_[1] - a_[1]) * sc.get("stated_value", 100) / 1e6, 1),
                "source": b_[2] if len(b_) > 2 else None} for a_, b_ in zip(spts, spts[1:]) if b_[1] > a_[1]]
    SATS_CTX = None
    if sser:
        sd, spx = sser[-1]
        SATS_CTX = {"date": sd, "price": spx, "stated_value": sc.get("stated_value", 100.0), "issue_price": sc.get("issue_price", 90.0),
                    "vs_stated": round(spx - sc.get("stated_value", 100.0), 3), "vs_issue": round(spx - sc.get("issue_price", 90.0), 3),
                    "shares_outstanding": spts[-1][1] if spts else None, "shares_date": spts[-1][0] if spts else None,
                    "shares_source": (spts[-1][2] if spts and len(spts[-1]) > 2 else None),
                    "latest_atm": sata_ch[-1] if sata_ch else None,
                    "atm_note": None if sata_ch else "no SATS ATM sales reported yet (ATM opened 2026-10-26; Strive's weekly 8-K is the source)",
                    "note": "Context only, not a trigger."}

    lrec = last["rec"]
    sig = {"recommendation": lrec["action"], "recommendation_label": AN.REC_LABEL.get(lrec["action"], lrec["action"]), "recommendation_subline": AN.rec_subline(lrec), "recommendation_lean": lrec.get("lean"),
           "recommendation_reason": lrec["reason"], "also_valid": lrec.get("also_valid"),
           "recommendation_notes": lrec.get("notes", []),
           "signal_hash": last["rec_hash"], "last_changed": lc, "last_recommendation_change": lrc,
           "_hash_note": "signal_hash changes when the recommendation, also_valid, any preferred peg state (on for the call = RUNNING_HOT/ON, hashed alike; WARMING_UP and COOLING_OFF hash as WATCH, STALLED as SELL; ON held by buybacks hashes as WATCH) or any overheated flag changes; last_changed is the most recent trading day it changed.",
           "generated_utc": gen, "as_of": last["date"], "disclaimer": "Rules-based indicator, not financial advice.",
           "recommendation_detail": lrec,
           "flywheel": ana["flywheel"],
           "flywheel_state": {p: ana["flywheel"][p].get("flywheel_code") for p in ana["flywheel"]},
           "cheap_line": {"today": last.get("cheap_line"), "_note": "structural base cap; per-stock caps = base + halving_bonus (see halving_bonus)"},
           "halving_bonus": {"config": CFG["valuation"].get("halving_bonus"),
                             **{A["ticker"]: {"bonus": last.get(A["key"] + "_halving_bonus"), "weight": last.get(A["key"] + "_halving_weight"),
                                              "phase": last.get(A["key"] + "_halving_phase"), "cheap_cap": last.get(A["key"] + "_cheap_cap"),
                                              "overvalued_floor": last.get(A["key"] + "_oh_floor"), "call_filter_floor": last.get(A["key"] + "_oh_floor_call")}
                                for A in (CFG.get("assets") or [])}},
           "buy_flags": ana["buy_flags"],
           "btc_yield": {t: {k: (v.get("value") if isinstance(v, dict) else v) for k, v in y.items()} for t, y in ana["btc_yield"].items()},
           "headline": last["sig"]["headline"], "per_asset": last["sig"]["per"],
           "both_overheated": last["sig"]["both_overheated"], "rotation": last["sig"]["rotation"],
           "dip": {"active": last["sig"]["dip"], "target": last["sig"]["dip_target"], "lookback_trading_days": dc["lookback_days"],
                   "trigger_btc_drop": dc["btc_drop_pct"], "btc_change": last.get("btc_chg"), "cheapened_most": last["sig"]["cheapened_most"],
                   "mstr_price_change": last.get("mstr_chg"), "asst_price_change": last.get("asst_chg"),
                   "mstr_mnav_change": last.get("mstr_mnav_chg"), "asst_mnav_change": last.get("asst_mnav_chg")},
           "strc_buyback_support": BB.get("flag"), "buyback_support": BB,
           "atm_verification": ana["atm_verification"],
           "zone_buffer_mnav": CFG["valuation"].get("zone_buffer_mnav"),
           "sats_context": SATS_CTX,
           "peg": {p: {"price": last.get(p), "state": last.get("peg_" + p), "flywheel_state": AN.fly_label(last.get("peg_" + p), last.get("fly_" + p), last.get("held_" + p)),
                       "flywheel_code": last.get("fly_" + p),
                       "distance_from_par": round(last[p] - pc["par"], 3) if last.get(p) else None} for p in ("STRC", "SATA")},
           "signal_basis": BASIS, "signal_basis_label": BASIS_LABEL[BASIS],
           "values": {k: last.get(k) for k in ("MSTR", "ASST", "btc", "mstr_mnav", "asst_mnav", "mnav_avg", "mnav_spread",
                                               "spread_z", "ratio", "mstr_mnav_basic", "asst_mnav_basic", "mstr_mnav_ev", "asst_mnav_ev",
                                               "mstr_mnav_diluted", "asst_mnav_diluted", "mstr_ev_m", "asst_ev_m", "btc_chg", "mstr_chg", "asst_chg", "mstr_mnav_chg", "asst_mnav_chg", "mstr_nav_ps", "asst_nav_ps")},
           "zone_display_labels": ZONE_DISPLAY,
           "valuation": {**{A: {"signal_basis": BASIS, "zone": last.get(a + "_zone"),
                                 "zone_display": ZONE_DISPLAY.get(last.get(a + "_zone"), last.get(a + "_zone")),
                                 "overheated_check": overheated_check(A),
                                 "market_standard": asset_val(A, a, "basic"), "all_in_ev": asset_val(A, a, "ev"),
                                 "diluted_equity_mnav": last.get(a + "_mnav_diluted"),
                                 "price": last.get(A), "btc_held": last.get(a + "_btc"), "basic_shares": last.get(a + "_basic_shares"),
                                 "debt_m": last.get(a + "_debt_m"), "preferred_notional_m": last.get(a + "_pref_m"), "cash_m": last.get(a + "_cash_m"),
                                 "enterprise_value_m": last.get(a + "_ev_m"), "btc_nav_m": round(last[a + "_btc"] * last["btc"] / 1e6) if last.get(a + "_btc") else None,
                                 "btc_nav_per_basic_share": round(last[a + "_btc"] * last["btc"] / last[a + "_basic_shares"], 2) if last.get(a + "_basic_shares") else None}
                             for A, a in (("MSTR", "mstr"), ("ASST", "asst"))},
                         "spread_z": {"basic": last.get("spread_z_basic"), "ev": last.get("spread_z_ev")},
                         "relative_verdict": {"basic": verdict(last, "basic"), "ev": verdict(last, "ev")},
                         "relative_value": {bs: rel_value(last, bs) for bs in ("ev", "basic")}},
           "latest_big_move": big[0] if big else None,
           "big_moves_last_30d": [m for m in big if m["date"] >= (today - dt.timedelta(days=30)).isoformat()],
           "upcoming_events_7d": upcoming,
           "odds_jumps": oj.get("jumps", []), "key_odds": oj.get("summary", []),
           "prediction_markets": [{"source": x["source"], "label": x.get("label"), "url": x.get("url"),
                                   "top": sorted([{"outcome": o["outcome"], "yes": o["yes"]} for o in x.get("outcomes", []) if o.get("yes") is not None],
                                                 key=lambda o: -o["yes"])[:4]} for x in pm if not x.get("error")],
           "thresholds": {k: v for k, v in CFG.items() if k != "prediction_markets"}}
    # ---- tiered display call (additive fields; routines keep reading recommendation / headline / signal_hash)
    T_last = last["tier"]; th = analytics.tier_hash(T_last); tlc = None
    for i_ in range(len(rows) - 1, 0, -1):
        if analytics.tier_hash(rows[i_ - 1]["tier"]) != analytics.tier_hash(rows[i_]["tier"]):
            tlc = {"date": rows[i_]["date"], "old": {t: x["tier"] for t, x in rows[i_ - 1]["tier"].items()},
                   "new": {t: x["tier"] for t, x in rows[i_]["tier"].items()}}
            break
    sig.update({"tiers": T_last, "tier_sizes": analytics.tier_sizes(CFG), "tier_headline": analytics.tier_line(T_last),
                "tier_hash": th, "tier_last_changed": tlc,
                "_tier_note": "DISPLAY ONLY (Bobby 2026-11-23), not part of the call: recommendation, headline, headline_legacy and signal_hash are unchanged. Per stock: STRONG_BUY = in the official call (flywheel ON, not overheated) + zone CHEAP (100% of that stock's allocation); BUY = in the official call (60%); NIBBLE = CHEAP or mNAV below 1.00x, not overheated, flywheel off for the call (25%; par held by buybacks is a caveat, not a block); otherwise WAIT (0%). tier_hash changes only when a stock's tier changes. Not yet proven: in the 2025-10-27 to 2026-11-18 backtest most of the gain came from one ASST CHEAP stretch (Feb-Apr 2026). Rules-based, not financial advice."})
    # state-change log (for monitors)
    prev = rows[-2]["sig"] if len(rows) > 1 else None
    sig["changed_since_prev_close"] = bool(prev and (prev["headline"] != last["sig"]["headline"]))
    sig["prev_headline"] = prev["headline"] if prev else None
    (ROOT / "signals.json").write_text(json.dumps(sig, indent=2))
    # flat CSV of the daily table (for spreadsheets)
    import csv
    cols = sorted({k for r in out_rows for k, v in r.items() if not isinstance(v, (dict, list))})
    cols = ["date"] + [c for c in cols if c != "date"]
    with open(DATA / "rows.csv", "w", newline="") as fh:
        TK = [A["ticker"] for A in ASSETS]
        w = csv.writer(fh); w.writerow(cols + ["recommendation", "headline_legacy"] + [t.lower() + "_tier" for t in TK] + [t.lower() + "_tier_w" for t in TK] + ["tier_hash"])
        for r in out_rows: w.writerow([r.get(c, "") for c in cols] + [r["rec"]["action"], r["sig"]["headline"]]
                                      + [r["tier"][t]["tier"] for t in TK] + [r["tier"][t]["size"] for t in TK] + [analytics.tier_hash(r["tier"])])
    # past BUY/SELL events per asset (display-only replay of the daily recommendation)
    with open(DATA / "signal_events.csv", "w", newline="") as fh:
        w = csv.writer(fh); w.writerow(["date", "asset", "signal", "all_in_mnav_ev", "held_since", "from", "to", "reason", "full_reason"])
        for e in ana["signal_events"]["events"]:
            w.writerow([e["date"], e["asset"], e["signal"], e["mnav_ev"], e["held_since"] or "", e["from"] or "", e["to"], e["reason"], e["full_reason"]])
    log("latest", json.dumps(sig, indent=1)[:3000])

if __name__ == "__main__":
    main()
