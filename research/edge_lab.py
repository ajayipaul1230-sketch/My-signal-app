#!/usr/bin/env python3
"""
edge_lab.py - does a setup have an edge? Measure it BEFORE risking money.

Runs four things on H1 data for your pairs and compares them:
  v1          your current bot logic (EMA 20/50 cross OR supply/demand touch, SL 1.5 ATR)
  v2          candidate: trend-aligned 1st/2nd retest of a fresh zone + rejection candle,
              stop just beyond the zone, trades only 06-20 UTC
  rand        random entries (zero-edge reference - also checks this tool is not fooling you)
  trend_rand  random timing but only in the H4-trend direction (is v2's zone adding anything
              beyond "just trade with the trend"?)

For every setup it shows how often price REALLY gets to 0.5R ... 3R before the stop, and the
expectancy at each level after spread - so you can see where a TP can sit, or that none works.
Results are split into TRAIN (first 70% of the time) and TEST (last 30%).

Run (PowerShell):
    pip install pandas numpy
    $env:TWELVEDATA_API_KEY = "your_key"      # never paste your key into a chat
    python edge_lab.py
Other modes:
    python edge_lab.py --csv-dir data         # data\\EURUSD.csv ... columns: datetime,open,high,low,close
    python edge_lab.py --selftest             # checks the tool itself on synthetic data (no key needed)
Outputs: edge_lab_report.txt (send me this) and edge_lab_trades.csv
"""
import argparse
import http.client
import json
import os
import sys
import time
import urllib.error
import urllib.parse
import urllib.request

import numpy as np
import pandas as pd

PAIRS = {"EURUSD": "EUR/USD", "GBPUSD": "GBP/USD", "AUDUSD": "AUD/USD",
         "USDJPY": "USD/JPY", "XAUUSD": "XAU/USD"}
# one full spread per trade, in price units (typical retail; edit to match your broker)
SPREAD = {"EURUSD": 0.00010, "GBPUSD": 0.00013, "AUDUSD": 0.00013,
          "USDJPY": 0.013, "XAUUSD": 0.30}
GRID = [0.5, 1.0, 1.5, 1.667, 2.0, 2.5, 3.0]          # TP levels tested, in R
ASCONF = {"v1": 1.667, "v2": 2.0, "rand": 1.667, "trend_rand": 2.0}
LABEL = {"v1": "your current bot logic", "v2": "candidate: trend + fresh zone + rejection",
         "rand": "random entries (zero-edge control)", "trend_rand": "random timing, H4-trend direction only"}
MAX_HOLD = 48            # bars; a trade still open after 2 days is closed at the market
COOLDOWN = 4             # bars between signals on one pair (same as the bot's 4h cooldown)
V1_SL_ATR = 1.5
# v2 rules: set once from market logic, NOT tuned on this data
ADX_MIN = 20             # H4 ADX must show a trend
IMPULSE_ATR = 1.5        # departure candle range >= 1.5 ATR ...
BODY_FRAC = 0.55         # ... with a body >= 55% of its range
SL_BUF_ATR = 0.3         # stop beyond the far edge of the zone
ZONE_TTL = 120           # a zone older than 120 bars is dead
MAX_TOUCHES = 2          # a zone weakens with each retest: trade its 1st or 2nd touch only
RISK_MIN_ATR, RISK_MAX_ATR = 0.6, 2.5


# ----------------------------------------------------------------------------- data
def _td_get(params):
    """One TwelveData request that survives rate limits and dropped connections (retries up to 6 times)."""
    q = urllib.parse.urlencode(params)
    last = None
    for attempt in range(6):
        try:
            with urllib.request.urlopen("https://api.twelvedata.com/time_series?" + q, timeout=90) as r:
                data = json.load(r)
        except urllib.error.HTTPError as e:
            if e.code == 429:
                print("  rate limit reached, waiting 65s ...")
                time.sleep(65)
                continue
            if e.code < 500:
                raise RuntimeError("TwelveData HTTP %d: %s" % (e.code, e.read()[:200]))
            last = e
            wait = 10 * (attempt + 1)
            print("  TwelveData server error %d, retrying in %ds ..." % (e.code, wait))
            time.sleep(wait)
            continue
        except (OSError, http.client.HTTPException, ValueError) as e:     # reset / timeout / cut-off reply
            last = e
            wait = 10 * (attempt + 1)
            print("  connection hiccup (%s), retrying in %ds ..." % (type(e).__name__, wait))
            time.sleep(wait)
            continue
        if "values" in data:
            return data
        if data.get("code") == 429:
            print("  rate limit reached, waiting 65s ...")
            time.sleep(65)
            continue
        raise RuntimeError("TwelveData said: %s" % data)
    raise RuntimeError("gave up after repeated network errors: %r" % (last,))


def fetch_twelvedata(ticker, key, chunks=3, page=5000):
    """Newest-first paging: up to chunks*5000 H1 bars (~10 months per 5000), `page` bars per request.
    Use a smaller page (e.g. 2000) if your connection keeps dropping on big downloads."""
    frames, end, got, total = [], None, 0, chunks * 5000
    while got < total:
        size = min(page, total - got)
        params = {"symbol": ticker, "interval": "1h", "outputsize": size, "timezone": "UTC", "apikey": key}
        if end:
            params["end_date"] = end
        df = pd.DataFrame(_td_get(params)["values"])
        df["datetime"] = pd.to_datetime(df["datetime"])
        df = df.set_index("datetime").sort_index()[["open", "high", "low", "close"]].astype(float)
        frames.append(df)
        got += len(df)
        if len(df) < 0.8 * size:                              # reached the start of the available history
            break
        end = (df.index[0] - pd.Timedelta(hours=1)).strftime("%Y-%m-%d %H:%M:%S")
        time.sleep(8)                                         # free plan: 8 requests per minute
    out = pd.concat(frames).sort_index()
    out = out[~out.index.duplicated()]
    return out.iloc[:-1]                                      # newest bar may still be forming


def load_csv(path):
    df = pd.read_csv(path)
    df.columns = [c.strip().lower() for c in df.columns]
    tcol = next(c for c in df.columns if c in ("datetime", "date", "time", "timestamp"))
    df[tcol] = pd.to_datetime(df[tcol])
    return df.set_index(tcol).sort_index()[["open", "high", "low", "close"]].astype(float)


# ----------------------------------------------------------------------------- indicators
def wilder(x, n):
    return x.ewm(alpha=1.0 / n, adjust=False).mean()


def true_atr(df, n=14):
    pc = df["close"].shift(1)
    tr = pd.concat([df["high"] - df["low"], (df["high"] - pc).abs(), (df["low"] - pc).abs()], axis=1).max(axis=1)
    return wilder(tr, n)


def adx(df, n=14):
    up, dn = df["high"].diff(), -df["low"].diff()
    pdm = pd.Series(np.where((up > dn) & (up > 0), up, 0.0), index=df.index)
    mdm = pd.Series(np.where((dn > up) & (dn > 0), dn, 0.0), index=df.index)
    atr = true_atr(df, n)
    pdi, mdi = 100 * wilder(pdm, n) / atr, 100 * wilder(mdm, n) / atr
    dx = 100 * (pdi - mdi).abs() / (pdi + mdi).replace(0, np.nan)
    return wilder(dx.fillna(0), n)


def h4_trend(df):
    """+1 / -1 / 0 per H1 bar, using only COMPLETED H4 bars (no look-ahead)."""
    h4 = df.resample("4h").agg({"open": "first", "high": "max", "low": "min", "close": "last"}).dropna()
    ema = h4["close"].ewm(span=50, adjust=False).mean()
    a = adx(h4)
    t = pd.Series(0, index=h4.index)
    t[(h4["close"] > ema) & (ema > ema.shift(3)) & (a >= ADX_MIN)] = 1
    t[(h4["close"] < ema) & (ema < ema.shift(3)) & (a >= ADX_MIN)] = -1
    t = t.shift(1).fillna(0)                 # row at H4 start s now holds the bar that ENDED at s
    return t.reindex(df.index, method="ffill").fillna(0).astype(int).values


def prepare(df):
    return {"n": len(df), "ts": df.index.values, "hour": df.index.hour.values,
            "o": df["open"].values, "h": df["high"].values, "l": df["low"].values, "c": df["close"].values,
            "atr": true_atr(df).values,
            "atr_simple": (df["high"] - df["low"]).rolling(14).mean().values,   # what the live bot uses
            "ema20": df["close"].ewm(span=20, adjust=False).mean().values,
            "ema50": df["close"].ewm(span=50, adjust=False).mean().values,
            "trend": h4_trend(df)}


# ----------------------------------------------------------------------------- setups
# each returns [(signal_bar, direction, stop_price)]; entry is the NEXT bar's open
def sig_v1(d):
    o, h, l, c, a_arr = d["o"], d["h"], d["l"], d["c"], d["atr_simple"]
    e20, e50 = d["ema20"], d["ema50"]
    out, last = [], -10 ** 9
    for i in range(60, d["n"] - 1):
        if i - last < COOLDOWN:
            continue
        a = a_arr[i]
        if not np.isfinite(a) or a <= 0:
            continue
        dirn = 0
        if e20[i - 1] < e50[i - 1] and e20[i] > e50[i]:
            dirn = 1
        elif e20[i - 1] > e50[i - 1] and e20[i] < e50[i]:
            dirn = -1
        else:
            buf = 0.1 * a
            for k in range(i - 4, i - 49, -1):
                if abs(c[k] - o[k]) >= 1.0 * a:
                    if l[k - 1] - buf <= c[i] <= h[k - 1] + buf:
                        dirn = 1 if c[k] > o[k] else -1
                        break
        if dirn:
            out.append((i, dirn, c[i] - dirn * V1_SL_ATR * a, 0))
            last = i
    return out


def sig_v2(d, sess):
    """Zone = small base candle followed by a strong departure candle. A zone stays alive until a candle
    CLOSES through its far edge, it is 120 bars old, it has been touched more than MAX_TOUCHES times, or it
    was traded. A trade needs: touch bar closes back out of the zone in the trade direction, H4 trend in the
    zone's direction, entry bar inside the session, stop 0.3 ATR beyond the far edge."""
    o, h, l, c, atr, trend, hour = d["o"], d["h"], d["l"], d["c"], d["atr"], d["trend"], d["hour"]
    zones, out, last = [], [], -10 ** 9
    for j in range(30, d["n"] - 1):
        ap, a = atr[j - 1], atr[j]
        if not (np.isfinite(ap) and np.isfinite(a)) or ap <= 0:
            continue
        keep, cands = [], []
        for z in zones:
            if (z["dir"] > 0 and c[j] < z["lo"]) or (z["dir"] < 0 and c[j] > z["hi"]) or j - z["born"] > ZONE_TTL:
                continue                                           # broken or too old -> dropped
            touched = (l[j] <= z["hi"]) if z["dir"] > 0 else (h[j] >= z["lo"])
            if not touched or j < z["born"] + 2:
                z["in"] = False
                keep.append(z)
                continue
            if not z["in"]:                                        # a new visit to the zone
                z["touches"] += 1
                z["in"] = True
            if z["touches"] > MAX_TOUCHES:
                continue                                           # stale -> dropped
            keep.append(z)
            rng = h[j] - l[j]
            if rng <= 0 or j - last < COOLDOWN or trend[j] != z["dir"]:
                continue
            if not (sess[0] <= hour[j + 1] <= sess[1]):
                continue
            if z["dir"] > 0:
                ok = l[j] >= z["lo"] - 0.3 * ap and c[j] > z["hi"] and c[j] > o[j]
                sl = z["lo"] - SL_BUF_ATR * a
                risk = o[j + 1] - sl
            else:
                ok = h[j] <= z["hi"] + 0.3 * ap and c[j] < z["lo"] and c[j] < o[j]
                sl = z["hi"] + SL_BUF_ATR * a
                risk = sl - o[j + 1]
            if ok and RISK_MIN_ATR * a <= risk <= RISK_MAX_ATR * a:
                cands.append((z["born"], z["dir"], sl, z))
        zones = keep
        if cands:
            _, dirn, sl, zt = max(cands, key=lambda x: x[0])        # newest zone wins
            out.append((j, dirn, sl, zt["touches"]))
            last = j
            zones = [z for z in zones if z is not zt]             # a traded zone is used up
        # does bar j itself create a new zone? (known at its close)
        rng, body = h[j] - l[j], c[j] - o[j]
        if rng >= IMPULSE_ATR * ap and abs(body) >= BODY_FRAC * rng:
            b = j - 1
            brng = h[b] - l[b]
            if 0.1 * ap <= brng <= 1.0 * ap:
                if body > 0 and c[j] > h[b]:
                    zhi, zlo = max(o[b], c[b]), l[b]
                    if zhi - zlo >= 0.1 * ap:
                        zones.append({"dir": 1, "hi": zhi, "lo": zlo, "born": j, "touches": 0, "in": False})
                elif body < 0 and c[j] < l[b]:
                    zhi, zlo = h[b], min(o[b], c[b])
                    if zhi - zlo >= 0.1 * ap:
                        zones.append({"dir": -1, "hi": zhi, "lo": zlo, "born": j, "touches": 0, "in": False})
    return out


def sig_rand(d, seed, trend_only, sess):
    rng = np.random.default_rng(seed)
    draws, dirs = rng.random(d["n"]), rng.choice([-1, 1], size=d["n"])
    out, last = [], -10 ** 9
    for i in range(60, d["n"] - 1):
        if draws[i] > 0.04 or i - last < COOLDOWN:
            continue
        if trend_only:
            if d["trend"][i] == 0 or not (sess[0] <= d["hour"][i + 1] <= sess[1]):
                continue
            dirn, a = int(d["trend"][i]), d["atr"][i]
        else:
            dirn, a = int(dirs[i]), d["atr_simple"][i]
        if not np.isfinite(a) or a <= 0:
            continue
        out.append((i, dirn, d["c"][i] - dirn * V1_SL_ATR * a, 0))
        last = i
    return out


# ----------------------------------------------------------------------------- simulation
COLS = ["strat", "sym", "ts", "dir", "risk_atr", "mfe", "sl_hit", "sl_r", "r_close", "cost", "hour", "split", "tag", "room"]


def simulate(sym, d, sigs, spread, strat, cut, max_hold=None):
    mh = MAX_HOLD if max_hold is None else max_hold
    o, h, l, c, n = d["o"], d["h"], d["l"], d["c"], d["n"]
    rows = []
    for sig in sigs:
        i, dirn, sl, tag = sig[:4]
        room = sig[4] if len(sig) > 4 else np.nan
        e = o[i + 1]
        risk = (e - sl) if dirn > 0 else (sl - e)
        if risk <= 0:
            continue
        mfe, sl_hit, sl_r, last = 0.0, False, -1.0, i + 1
        for j in range(i + 1, min(n, i + 1 + mh)):
            if dirn > 0:
                if o[j] <= sl:
                    sl_hit, sl_r = True, (o[j] - e) / risk       # gapped through the stop
                    break
                if l[j] <= sl:
                    sl_hit = True                                  # same-bar TP/SL ambiguity -> stop first
                    break
                fav = (h[j] - e) / risk
            else:
                if o[j] >= sl:
                    sl_hit, sl_r = True, (e - o[j]) / risk
                    break
                if h[j] >= sl:
                    sl_hit = True
                    break
                fav = (e - l[j]) / risk
            mfe = max(mfe, fav)
            last = j
        r_close = ((c[last] - e) / risk) if dirn > 0 else ((e - c[last]) / risk)
        ts = d["ts"][i + 1]
        rows.append((strat, sym, ts, dirn, risk / d["atr"][i], mfe, sl_hit, sl_r, r_close,
                     spread / risk, int(d["hour"][i + 1]), "train" if ts < cut else "test", tag, room))
    return rows


def outcome(df, t):
    base = np.where(df["sl_hit"].values, df["sl_r"].values, df["r_close"].values)
    return np.where(df["mfe"].values >= t, t, base) - df["cost"].values


def clustered_t(x, ts):
    """t-stat of the mean R with standard errors clustered by calendar week (overlapping trades and
    USD-wide moves make trades in the same week move together, so plain t-stats are too optimistic)."""
    n = len(x)
    if n < 3:
        return float("nan")
    m = x.mean()
    codes, _ = pd.factorize(pd.DatetimeIndex(ts).to_period("W"))
    se = np.sqrt((np.bincount(codes, weights=x - m) ** 2).sum()) / n
    return m / se if se > 0 else float("nan")


def stats(df, t):
    if len(df) == 0:
        return None
    df = df.sort_values("ts")
    x = outcome(df, t)
    n = len(x)
    wins, losses = x[x > 0].sum(), -x[x < 0].sum()
    eq = np.cumsum(x)
    return {"n": n, "hit": (df["mfe"].values >= t).mean() * 100,
            "need": (1 + df["cost"].mean()) / (1 + t) * 100, "exp": x.mean(),
            "pf": wins / losses if losses > 0 else float("inf"),
            "t": clustered_t(x, df["ts"].values),
            "dd": float((np.maximum.accumulate(eq) - eq).max())}


def verdict(train, test):
    if test is None or test["n"] < 50:
        return "TOO FEW TRADES to judge (need 50+ in TEST, ideally 200+)"
    if test["exp"] <= 0:
        return "NO EDGE shown (negative after costs on unseen data)"
    if test["exp"] >= 0.10 and test["t"] >= 1.5 and train is not None and train["exp"] > 0:
        return "CANDIDATE - positive in TRAIN and TEST; forward-test at tiny size before trusting"
    return "UNPROVEN - positive but not distinguishable from luck"


# ----------------------------------------------------------------------------- report
def f(x, spec):
    return format(x, spec) if x == x else "  n/a"


def report(tr, sess_txt, ndays):
    out = []
    P = out.append
    P("edge_lab report - %d trades simulated, session %s UTC, spreads: %s" % (len(tr), sess_txt, SPREAD))
    P("Stops/targets are checked on candle highs/lows. If one candle touches both, the STOP counts first.")
    summary = []
    for s in ("v1", "v2", "rand", "trend_rand"):
        d = tr[tr["strat"] == s]
        t0 = ASCONF[s]
        P("")
        P("=" * 78)
        P("%s: %s   (as-configured TP = %.3fR)" % (s, LABEL[s], t0))
        P("=" * 78)
        P("%-6s %5s %7s %8s %7s %6s %6s %8s" % ("", "N", "TPhit%", "needed%", "expR", "PF", "t(wk)", "maxDD_R"))
        res = {}
        for nm, sub in (("ALL", d), ("TRAIN", d[d["split"] == "train"]), ("TEST", d[d["split"] == "test"])):
            r = stats(sub, t0)
            res[nm] = r
            if r is None:
                P("%-6s %5d" % (nm, 0))
            else:
                P("%-6s %5d %7.1f %8.1f %+7.2f %6s %6s %8.1f" % (nm, r["n"], r["hit"], r["need"], r["exp"],
                                                               f(r["pf"], "6.2f"), f(r["t"], "6.1f"), r["dd"]))
        if len(d):
            P("")
            P("TP level (R)   " + " ".join("%7.3f" % g for g in GRID))
            P("hit %  (ALL)   " + " ".join("%7.1f" % (100 * (d["mfe"] >= g).mean()) for g in GRID))
            P("needed % (ALL) " + " ".join("%7.1f" % ((1 + d["cost"].mean()) / (1 + g) * 100) for g in GRID))
            P("expR (ALL)     " + " ".join("%+7.2f" % outcome(d, g).mean() for g in GRID))
            dt = d[d["split"] == "test"]
            if len(dt):
                P("expR (TEST)    " + " ".join("%+7.2f" % outcome(dt, g).mean() for g in GRID))
            P("avg stop size: %.2f ATR   avg spread cost: %.3fR per trade" % (d["risk_atr"].mean(), d["cost"].mean()))
            per_day = d.groupby(pd.DatetimeIndex(d["ts"]).normalize()).size()
            P("signals per trading day (all pairs): avg %.2f | days with none %.0f%% | busiest day %d"
              % (len(d) / ndays, 100 * (ndays - len(per_day)) / ndays, per_day.max()))
        if s in ("v1", "v2") and len(d):
            P("")
            bands = pd.cut(d["hour"], [-1, 6, 11, 16, 23], labels=["00-06", "07-11", "12-16", "17-23"])
            groups = [("by pair", d["sym"]), ("by entry hour UTC", bands),
                      ("by direction", d["dir"].map({1: "long", -1: "short"}))]
            if s == "v2":
                groups.append(("by zone touch (1 = first retest)", d["tag"]))
            for title, key in groups:
                parts = []
                for g, sub in d.groupby(key, observed=True):
                    r = stats(sub, t0)
                    parts.append("%s n=%d hit=%.0f%% exp=%+.2fR" % (g, r["n"], r["hit"], r["exp"]))
                P("%s:" % title)
                for p in parts:
                    P("   " + p)
        res["verdict"] = verdict(res.get("TRAIN"), res.get("TEST"))
        summary.append((s, t0, res, len(d) / ndays))
    P("")
    P("=" * 78)
    P("SUMMARY (TEST period = data the setup was not tuned on)")
    P("=" * 78)
    P("%-11s %5s %7s %8s %7s %6s %6s  %s" % ("setup", "N", "TPhit%", "needed%", "expR", "t(wk)", "perday", "verdict"))
    for s, t0, res, perday in summary:
        r = res.get("TEST")
        if r is None:
            P("%-11s %5d" % (s, 0))
        else:
            P("%-11s %5d %7.1f %8.1f %+7.2f %6s %6.2f  %s" % (s, r["n"], r["hit"], r["need"], r["exp"],
                                                             f(r["t"], "6.1f"), perday, res["verdict"]))
    P("")
    P("How to read it: TPhit% must beat needed% by enough to leave positive expR AFTER spread.")
    P("t(wk) = t-stat of expR with errors clustered by week (2+ is the bar for 'not luck').")
    P("perday = signals per trading day across all pairs, before any daily cap (N is the TEST period only).")
    P("rand should sit near -spread (no edge by construction); if v2 cannot beat trend_rand,")
    P("the zone logic adds nothing beyond trading with the trend. A 'CANDIDATE' is a reason to")
    P("forward-test at tiny size, not a green light. One data sample can still mislead - rerun on")
    P("more history (--csv-dir) before trusting any result.")
    return out


# ----------------------------------------------------------------------------- pipeline
def analyse(frames, sess):
    rows = []
    for sym, df in frames.items():
        d = prepare(df)
        cut = d["ts"][int(0.7 * d["n"])]
        seed = sum(ord(ch) for ch in sym)
        sigs = {"v1": sig_v1(d), "v2": sig_v2(d, sess),
                "rand": sig_rand(d, seed, False, sess), "trend_rand": sig_rand(d, seed + 1, True, sess)}
        for name, s in sigs.items():
            rows += simulate(sym, d, s, SPREAD.get(sym, 0.0), name, cut)
    return pd.DataFrame(rows, columns=COLS)


# ----------------------------------------------------------------------------- self-test
def synth(n=5000, seed=1, base=1.10, trending=False):
    rng = np.random.default_rng(seed)
    sigma = base * 0.0007
    mu = np.zeros(n)
    if trending:
        for i in range(1, n):
            mu[i] = 0.995 * mu[i - 1] + rng.normal(0, 0.03 * sigma)
    close = base + np.cumsum(mu + rng.normal(0, sigma, n))
    open_ = np.r_[base, close[:-1]]
    wig = np.abs(rng.normal(0, 0.4 * sigma, (2, n)))
    return pd.DataFrame({"open": open_, "high": np.maximum(open_, close) + wig[0],
                         "low": np.minimum(open_, close) - wig[1], "close": close},
                        index=pd.date_range("2026-01-05", periods=n, freq="h"))


def selftest(sess):
    bases = {"EURUSD": 1.10, "GBPUSD": 1.30, "AUDUSD": 0.66, "USDJPY": 150.0, "XAUUSD": 2000.0}
    lines, ok = [], True
    # 1) causality: signals on truncated data must equal the same signals on the full data
    df = synth(4000, 7)
    cut = 3200
    full, part = prepare(df), prepare(df.iloc[:cut])
    for name, fn in (("v1", sig_v1), ("v2", lambda d: sig_v2(d, sess))):
        a = [s for s in fn(full) if s[0] < cut - 3]
        b = [s for s in fn(part) if s[0] < cut - 3]
        same = len(a) == len(b) and all(x[0] == y[0] and x[1] == y[1] and abs(x[2] - y[2]) < 1e-9 for x, y in zip(a, b))
        lines.append("causality (no look-ahead) %-3s: %s  (%d signals compared)" % (name, "PASS" if same else "FAIL", len(a)))
        ok &= same
    # 2) random-walk market: NO setup may find an edge in random data (pooled over 4 synthetic years)
    reps = []
    for rep in range(4):
        rw = {sy: synth(5000, 100 * rep + i, b) for i, (sy, b) in enumerate(bases.items())}
        reps.append(analyse(rw, sess))
    tr = pd.concat(reps, ignore_index=True)
    lines.append("random-walk market (no edge exists), pooled GROSS of spread - every |t| should be < 3:")
    for sname in ASCONF:
        r = tr[tr["strat"] == sname].sort_values("ts")
        x = outcome(r, ASCONF[sname]) + r["cost"].values
        z = clustered_t(x, r["ts"].values)
        good = abs(z) < 3
        ok &= good
        lines.append("    %-10s n=%6d  hit=%.1f%% (random-walk expects %.1f%%)  gross expR=%+.3f  t=%+.2f  %s"
                     % (sname, len(r), 100 * (r["mfe"] >= ASCONF[sname]).mean(), 100 / (1 + ASCONF[sname]),
                        x.mean(), z, "PASS" if good else "FAIL"))
    # 3) trending market: an edge that really exists must be detected
    tm = {sy: synth(5000, 20 + i, b, trending=True) for i, (sy, b) in enumerate(bases.items())}
    tt = analyse(tm, sess)
    st = stats(tt[tt["strat"] == "trend_rand"], ASCONF["trend_rand"])
    good = st is not None and st["exp"] > 0.1 and st["t"] > 2
    lines.append("trending market, trend_rand expR=%+.2f t=%.1f (should be clearly positive): %s"
                 % (st["exp"], st["t"], "PASS" if good else "FAIL"))
    ok &= good
    lines.append("SELF-TEST " + ("PASSED" if ok else "FAILED"))
    return lines


# ----------------------------------------------------------------------------- main
def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--csv-dir")
    ap.add_argument("--selftest", action="store_true")
    ap.add_argument("--session", default="6-20", help="UTC entry hours for v2 / trend_rand, e.g. 6-20")
    ap.add_argument("--pairs", default=",".join(PAIRS))
    ap.add_argument("--chunks", type=int, default=3, help="x5000 H1 bars per pair (~10 months each)")
    args = ap.parse_args()
    lo, hi = (int(v) for v in args.session.split("-"))
    sess = (lo, hi)

    if args.selftest:
        print("\n".join(selftest(sess)))
        return

    frames = {}
    key = os.environ.get("TWELVEDATA_API_KEY", "").strip()
    for k, sym in enumerate(p.strip().upper() for p in args.pairs.split(",")):
        if args.csv_dir:
            frames[sym] = load_csv(os.path.join(args.csv_dir, sym + ".csv"))
        else:
            if not key:
                sys.exit("Set your key first:  $env:TWELVEDATA_API_KEY = \"your_key\"   (or use --csv-dir)")
            print("fetching %s ..." % sym)
            frames[sym] = fetch_twelvedata(PAIRS[sym], key, args.chunks)
            time.sleep(8)
        print("  %s: %d bars  %s -> %s" % (sym, len(frames[sym]), frames[sym].index[0], frames[sym].index[-1]))

    tr = analyse(frames, sess)
    ndays = len(set().union(*(set(fr.index.normalize()) for fr in frames.values())))
    lines = report(tr, args.session, ndays)
    print("\n".join(lines))
    with open("edge_lab_report.txt", "w", encoding="utf-8") as fh:
        fh.write("\n".join(lines))
    tr.to_csv("edge_lab_trades.csv", index=False)
    print("\nSaved edge_lab_report.txt and edge_lab_trades.csv")


if __name__ == "__main__":
    main()
