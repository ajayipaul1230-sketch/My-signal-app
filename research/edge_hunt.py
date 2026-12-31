#!/usr/bin/env python3
"""
edge_hunt.py - hunt for REAL edges, honestly.

  * Tests five different mechanisms on H1 data for 12 instruments with FIXED rules (nothing is tuned),
    spreads included, stops/targets checked on candle highs/lows.
  * Gives each mechanism a strict PASS / WATCH / FAIL verdict. Results are pooled across instruments so a
    small edge has a chance to show, and the bar includes both halves of the data, per-pair consistency
    and a t-stat high enough that luck does not pass.
  * Combines the mechanisms that PASS into a portfolio: trades per day, drawdown, prop-style limit breaches.
  Trades per day is an OUTPUT. It comes from how many independent edges survive across how many pairs,
  not from loosening rules.

Mechanisms (rules are in the code, each with its reason)
  pullback   trend continuation: first/second retest of a fresh zone, with the H4 trend     exit TP 2R
  orb        London breakout of the Asian range, with the H4 trend                           exit TP 1.5R
  sweep      stop-run fade: sweep of yesterday's / Asia's high or low that closes back in    exit TP 1.5R
  rsi2       short-term overreaction: RSI(2) extreme while the H4 market is not trending     exit TP 1R
  hourdrift  hour-of-day drift learned on the first 70% of data only, traded on the last 30% 1-bar hold
  dtop       double top / double bottom: first close through the neckline                    exit TP 1R
  hns        head & shoulders / inverse: first close through the sloped neckline             exit TP 1.5R
  sr         bounce off support (swing-low cluster) / resistance (swing-high cluster)        exit TP 1.5R
  rand       random entries: the zero-edge control

Chart patterns are the easiest place to cheat by accident: a swing high only exists once price has fallen
away from it. Every pattern here is built from swings that are CONFIRMED (price retraced 2 ATR) and is only
traded after that confirmation, so it cannot see the future.
"Does S/R room help?" is tested too: every trade records the distance to the next opposing S/R level, and the
report compares trades with a clear path to the target against blocked ones (random entries are the control).

Run (PowerShell), with edge_lab.py in the same folder:
    pip install pandas numpy
    $env:TWELVEDATA_API_KEY = "your_key"      # never paste your key into a chat
    python edge_hunt.py                       # ~7 min the first time; data is cached in hunt_data\\
    python edge_hunt.py --selftest            # checks the tool itself on synthetic data
Rule of the game: run it, read it, and do NOT tweak rules until something passes. That is how fake
edges are born. If you change a rule, the TEST period is burned and you need fresh data.
Outputs: edge_hunt_report.txt (send me this) and edge_hunt_trades.csv
"""
import argparse
import bisect
import os
import sys
import time

import numpy as np
import pandas as pd

import edge_lab as E

UNIVERSE = {"EURUSD": "EUR/USD", "GBPUSD": "GBP/USD", "AUDUSD": "AUD/USD", "NZDUSD": "NZD/USD",
            "USDJPY": "USD/JPY", "USDCAD": "USD/CAD", "USDCHF": "USD/CHF", "EURJPY": "EUR/JPY",
            "GBPJPY": "GBP/JPY", "EURGBP": "EUR/GBP", "AUDJPY": "AUD/JPY", "XAUUSD": "XAU/USD"}
SPREADS = dict(E.SPREAD)
SPREADS.update({"NZDUSD": 0.00015, "USDCAD": 0.00016, "USDCHF": 0.00016, "EURJPY": 0.017,
                "GBPJPY": 0.025, "EURGBP": 0.00012, "AUDJPY": 0.018})      # edit to match your broker

SETUPS = {
    "pullback": dict(t0=2.0, hold=48, why="trend continuation: retest of a fresh zone with the H4 trend"),
    "orb": dict(t0=1.5, hold=24, why="London breakout of the Asian range, with the H4 trend"),
    "sweep": dict(t0=1.5, hold=24, why="stop-run fade: sweep of yesterday's/Asia's extreme that closes back in"),
    "rsi2": dict(t0=1.0, hold=12, why="short-term overreaction while the H4 market is not trending"),
    "hourdrift": dict(t0=99.0, hold=1, why="hour-of-day drift learned on the first 70% of data only"),
    "dtop": dict(t0=1.0, hold=48, why="double top/bottom: first close through the neckline"),
    "hns": dict(t0=1.5, hold=48, why="head & shoulders (and inverse): first close through the neckline"),
    "sr": dict(t0=1.5, hold=24, why="bounce off support (swing-low cluster) / resistance (swing-high cluster), never against the H4 trend"),
    "donchian": dict(t0=99.0, hold=30, why="trend breakout: close beyond the previous 20-bar extreme, 2 ATR stop, 30-bar time exit"),
    "rand": dict(t0=1.5, hold=24, why="random entries: zero-edge control"),
}
ORDER = ["pullback", "orb", "sweep", "rsi2", "hourdrift", "dtop", "hns", "sr", "rand"]
# slower charts (--tf 4h / 1d): hour-based mechanisms make no sense there; trend breakout is added
HTF_ORDER = ["pullback", "rsi2", "dtop", "hns", "sr", "donchian", "rand"]
TAGS = {"pullback": "zone touch #", "sweep": "vs H4 trend", "dtop": "vs H4 trend", "hns": "vs H4 trend",
        "sr": "level strength", "donchian": "vs H4 trend"}
TREND_NAME = {1: "with-trend", -1: "against", 0: "no-trend"}
COOLDOWN = E.COOLDOWN
# the gate (set once, before seeing any result)
MIN_N, MIN_EXP, MIN_T, MIN_TEST_N, MIN_PAIR_FRAC, MIN_PAIR_N = 150, 0.05, 2.5, 40, 0.60, 8   # t 2.5 ~ Bonferroni for 8 mechanisms
HOUR_T = 3.5             # |t| needed to select an (instrument, hour) drift on the training data
RISK_PCT = 0.25          # % of account risked per trade in the portfolio view
ZZ_THR = 2.0             # a swing is 'known' only once price has retraced 2 ATR from it
DT_TOL = 0.5             # double top/bottom: the two extremes within 0.5 ATR of each other
PAT_RISK_MAX = 4.0       # pattern stops are wide (the swings themselves are >= 2 ATR)
SR_LOOKBACK, SR_TOL = 300, 0.5     # S/R: pivots from the last 300 bars, clustered within 0.5 ATR


# ----------------------------------------------------------------------------- features
def rsi(close, n):
    ch = close.diff().fillna(0)
    au, ad = E.wilder(ch.clip(lower=0), n), E.wilder((-ch).clip(lower=0), n)
    r = 100 - 100 / (1 + au / ad.replace(0, np.nan))
    return r.where(ad != 0, np.where(au > 0, 100.0, 50.0))


def h4_adx(df):
    """H4 ADX per H1 bar, using only completed H4 bars."""
    h4 = df.resample("4h").agg({"open": "first", "high": "max", "low": "min", "close": "last"}).dropna()
    return E.adx(h4).shift(1).reindex(df.index, method="ffill").values


def prepare(df):
    d = E.prepare(df)
    d["day"] = df.index.values.astype("datetime64[D]").astype(np.int64)
    d["adx4"] = h4_adx(df)
    d["rsi2"] = rsi(df["close"], 2).values
    return d


def day_bounds(day):
    starts = np.flatnonzero(np.r_[True, day[1:] != day[:-1]])
    return list(zip(starts, np.r_[starts[1:], len(day)]))


# ----------------------------------------------------------------------------- mechanisms
# every function returns [(signal_bar, direction, stop_price, tag)]; entry = next bar's open
def sig_orb(d):
    """One trade per UTC day: the day's FIRST close beyond the Asian range (00-06 UTC), during 07-10 UTC,
    taken only if it is in the H4 trend direction. Stop at the range midpoint (-0.2 ATR)."""
    o, h, l, c, hour, atr, trend = d["o"], d["h"], d["l"], d["c"], d["hour"], d["atr"], d["trend"]
    out = []
    for s, e in day_bounds(d["day"]):
        idx = np.arange(s, e)
        hrs = hour[s:e]
        asia = idx[hrs <= 6]
        if len(asia) < 5:
            continue
        hi, lo = h[asia].max(), l[asia].min()
        a0 = atr[asia[-1]]
        if not np.isfinite(a0) or a0 <= 0 or not (0.5 * a0 <= hi - lo <= 3.0 * a0):
            continue
        mid = 0.5 * (hi + lo)
        for j in idx[(hrs >= 7) & (hrs <= 10)]:
            if j >= d["n"] - 1:
                break
            up, dn = c[j] > hi, c[j] < lo
            if not (up or dn):
                continue
            dirn = 1 if up else -1
            if trend[j] != dirn:
                break                                   # first breakout is not with the trend: no trade today
            a = atr[j]
            sl = mid - dirn * 0.2 * a
            risk = (o[j + 1] - sl) * dirn
            if np.isfinite(a) and 0.6 * a <= risk <= 2.5 * a:
                out.append((int(j), dirn, sl, 0))
            break
    return out


def sig_sweep(d):
    """Levels: yesterday's high/low and today's Asian high/low. During 07-16 UTC the FIRST bar that pokes
    >= 0.1 ATR beyond a level but closes back inside, in the outer 40% of its range, is faded.
    Stop 0.2 ATR beyond the sweep extreme. Tag: +1 with the H4 trend, -1 against, 0 no trend."""
    o, h, l, c, hour, atr, trend = d["o"], d["h"], d["l"], d["c"], d["hour"], d["atr"], d["trend"]
    out, last = [], -10 ** 9
    bounds = day_bounds(d["day"])
    for k in range(1, len(bounds)):
        ps, pe = bounds[k - 1]
        s, e = bounds[k]
        if pe - ps < 18:
            continue
        idx = np.arange(s, e)
        hrs = hour[s:e]
        asia = idx[hrs <= 6]
        if len(asia) < 5:
            continue
        lv_hi = {"pdh": h[ps:pe].max(), "ah": h[asia].max()}
        lv_lo = {"pdl": l[ps:pe].min(), "al": l[asia].min()}
        for j in idx[(hrs >= 7) & (hrs <= 16)]:
            if j >= d["n"] - 1 or j - last < COOLDOWN:
                continue
            a, rng = atr[j - 1], h[j] - l[j]
            if not np.isfinite(a) or a <= 0 or rng <= 0:
                continue
            hit = None
            for nm, lvl in list(lv_hi.items()):
                if h[j] >= lvl + 0.1 * a:
                    del lv_hi[nm]                       # a level is used up by its first sweep
                    if c[j] < lvl and c[j] <= l[j] + 0.4 * rng and hit is None:
                        hit = (-1, h[j] + 0.2 * a)
            for nm, lvl in list(lv_lo.items()):
                if l[j] <= lvl - 0.1 * a:
                    del lv_lo[nm]
                    if c[j] > lvl and c[j] >= h[j] - 0.4 * rng and hit is None:
                        hit = (1, l[j] - 0.2 * a)
            if hit:
                dirn, sl = hit
                risk = (o[j + 1] - sl) * dirn
                if 0.5 * a <= risk <= 2.5 * a:
                    out.append((int(j), dirn, sl, int(trend[j]) * dirn))
                    last = j
    return out


def sig_rsi2(d, sess):
    """H4 ADX < 18 (no trend) and RSI(2) <= 5 -> buy, >= 95 -> sell, inside the session. Stop 1.5 ATR."""
    out, last = [], -10 ** 9
    r, adx4, atr, c, hour = d["rsi2"], d["adx4"], d["atr"], d["c"], d["hour"]
    for i in range(60, d["n"] - 1):
        if i - last < COOLDOWN or not (sess[0] <= hour[i + 1] <= sess[1]):
            continue
        if not (np.isfinite(adx4[i]) and adx4[i] < 18) or not (np.isfinite(atr[i]) and atr[i] > 0):
            continue
        dirn = 1 if r[i] <= 5 else (-1 if r[i] >= 95 else 0)
        if dirn:
            out.append((i, dirn, c[i] - dirn * 1.5 * atr[i], 0))
            last = i
    return out


def hour_select(d):
    """{hour: direction} for hours whose mean 1-bar move (in ATR) on the TRAINING 70% is significant."""
    n = d["n"]
    cut_i = int(0.7 * n)
    z = np.full(n, np.nan)
    z[1:] = (d["c"][1:] - d["o"][1:]) / d["atr"][:-1]
    sel = {}
    for hr in range(24):
        x = z[:cut_i][(d["hour"][:cut_i] == hr) & np.isfinite(z[:cut_i])]
        if len(x) < 60 or x.std(ddof=1) == 0:
            continue
        t = x.mean() / (x.std(ddof=1) / np.sqrt(len(x)))
        if abs(t) >= HOUR_T:
            sel[hr] = 1 if t > 0 else -1
    return sel


def sig_hourdrift(d):
    sel = hour_select(d)
    out = []
    for i in range(max(int(0.7 * d["n"]) - 1, 60), d["n"] - 1):
        dirn = sel.get(int(d["hour"][i + 1]))
        if dirn and np.isfinite(d["atr"][i]) and d["atr"][i] > 0:
            out.append((i, dirn, d["c"][i] - dirn * 1.5 * d["atr"][i], 0))
    return out


# ----------------------------------------------------------------------------- swings, patterns, S/R
def zigzag(d, thr=ZZ_THR):
    """Causal swing pivots. A swing high/low only becomes KNOWN once price has retraced thr x ATR from it.
    Returns (kind, k, price, conf): +1 high / -1 low, pivot bar, pivot price, bar whose close confirmed it."""
    h, l, atr, n = d["h"], d["l"], d["atr"], d["n"]
    kind, kk, price, conf = [], [], [], []
    trend, hi_p, hi_k, lo_p, lo_k = 0, h[0], 0, l[0], 0
    for i in range(1, n):
        a = atr[i]
        ta = thr * a if np.isfinite(a) and a > 0 else np.inf
        if trend == 0:
            if h[i] > hi_p:
                hi_p, hi_k = h[i], i
            if l[i] < lo_p:
                lo_p, lo_k = l[i], i
            if hi_p - lo_p >= ta and hi_k != lo_k:
                if hi_k > lo_k:                      # rose thr ATR from the low: the low is now known
                    kind.append(-1); kk.append(lo_k); price.append(lo_p); conf.append(i)
                    trend = 1
                else:
                    kind.append(1); kk.append(hi_k); price.append(hi_p); conf.append(i)
                    trend = -1
        elif trend == 1:                             # up-leg: tracking the high
            if h[i] > hi_p:
                hi_p, hi_k = h[i], i
            elif hi_p - l[i] >= ta:
                kind.append(1); kk.append(hi_k); price.append(hi_p); conf.append(i)
                trend, lo_p, lo_k = -1, l[i], i
        else:                                        # down-leg: tracking the low
            if l[i] < lo_p:
                lo_p, lo_k = l[i], i
            elif h[i] - lo_p >= ta:
                kind.append(-1); kk.append(lo_k); price.append(lo_p); conf.append(i)
                trend, hi_p, hi_k = 1, h[i], i
    return (np.array(kind), np.array(kk), np.array(price), np.array(conf))


def _clusters(prices, tol_abs):
    """price clusters (>= 2 swings within tol_abs of the cluster's lowest member): (centres, swing counts)"""
    pr = sorted(prices)
    lv, st, start = [], [], 0
    for m in range(1, len(pr) + 1):
        if m == len(pr) or pr[m] - pr[start] > tol_abs:
            if m - start >= 2:
                lv.append(sum(pr[start:m]) / (m - start))
                st.append(m - start)
            start = m
    return np.array(lv, dtype=float), np.array(st, dtype=int)


def build_levels(d, zz, lookback=SR_LOOKBACK, tol=SR_TOL):
    """S/R levels from recent CONFIRMED swings (last `lookback` bars), clustered within tol ATR.
    Returns (event_bars, snapshots); snapshot i is known from event_bars[i] onwards and holds
    (all_levels, all_strength, resistance_levels, resistance_strength, support_levels, support_strength):
    'all' mixes swing highs and lows (used for the room test), resistance = clusters of swing HIGHS only,
    support = clusters of swing LOWS only (used by the sr mechanism)."""
    kind, kk, price, conf = zz
    ev, snaps = [], []
    for p in range(len(kind)):
        j = int(conf[p])
        tol_abs = tol * d["atr"][j]
        allp, hip, lop = [], [], []
        for q in range(p, -1, -1):
            if kk[q] < j - lookback:
                break
            allp.append(price[q])
            (hip if kind[q] == 1 else lop).append(price[q])
        ev.append(j)
        snaps.append(_clusters(allp, tol_abs) + _clusters(hip, tol_abs) + _clusters(lop, tol_abs))
    return ev, snaps


def room_of(d, lv, i, dirn, sl):
    """Distance, in R, from the entry to the next OPPOSING S/R level (99 = none known)."""
    ev, snaps = lv
    e = d["o"][i + 1]
    risk = (e - sl) * dirn
    if risk <= 0:
        return np.nan
    idx = bisect.bisect_right(ev, i) - 1
    if idx < 0:
        return 99.0
    lp = snaps[idx][0]
    if dirn > 0:
        up = lp[lp > e]
        return float((up.min() - e) / risk) if len(up) else 99.0
    dn = lp[lp < e]
    return float((e - dn.max()) / risk) if len(dn) else 99.0


def sig_dtop(d, zz, sess):
    """Double top (short) / double bottom (long). Two confirmed swing extremes within 0.5 ATR of each other,
    6-100 bars apart, with the swing between them as the neckline. Trade the FIRST close through the neckline
    (within 30 bars, not if it was already broken before the pattern was known, not if the extreme is exceeded).
    Stop 0.2 ATR beyond the extremes. Tag: +1 with the H4 trend, -1 against it, 0 no trend."""
    kind, kk, price, conf = zz
    o, c, h, l, atr, trend, hour = d["o"], d["c"], d["h"], d["l"], d["atr"], d["trend"], d["hour"]
    by_conf = {int(cf): p for p, cf in enumerate(conf)}
    pend, out, last = [], [], -10 ** 9
    for j in range(60, d["n"] - 1):
        a = atr[j]
        p = by_conf.get(j)
        if p is not None and p >= 2 and a > 0:
            k1, k2 = kk[p - 2], kk[p]
            p1, p2, pv = price[p - 2], price[p], price[p - 1]
            if abs(p1 - p2) <= DT_TOL * a and 6 <= k2 - k1 <= 100:
                if kind[p] == 1 and not np.any(c[k2 + 1:j] < pv):
                    pend.append((-1, pv, max(p1, p2), j + 30))
                elif kind[p] == -1 and not np.any(c[k2 + 1:j] > pv):
                    pend.append((1, pv, min(p1, p2), j + 30))
        keep = []
        for dirn, neck, ext, exp in pend:
            if j > exp or (dirn < 0 and h[j] > ext + 0.3 * a) or (dirn > 0 and l[j] < ext - 0.3 * a):
                continue
            if (dirn < 0 and c[j] < neck) or (dirn > 0 and c[j] > neck):       # neckline broken: used up
                sl = ext - dirn * 0.2 * a
                risk = (o[j + 1] - sl) * dirn
                if j - last >= COOLDOWN and sess[0] <= hour[j + 1] <= sess[1] and 0.6 * a <= risk <= PAT_RISK_MAX * a:
                    out.append((j, dirn, sl, int(trend[j]) * dirn))
                    last = j
                continue
            keep.append((dirn, neck, ext, exp))
        pend = keep
    return out


def sig_hns(d, zz, sess):
    """Head & shoulders (short) / inverse (long) from five alternating confirmed swings: shoulder, trough,
    head, trough, shoulder. Head beyond both shoulders by >= 0.5 ATR, shoulders within 1 ATR, troughs within
    1.5 ATR, whole pattern 15-150 bars. Neckline = line through the two troughs. Trade the FIRST close through
    it (within 40 bars, not if already broken before the pattern was known, not if the head is exceeded).
    Stop 0.2 ATR beyond the right shoulder."""
    kind, kk, price, conf = zz
    o, c, h, l, atr, trend, hour = d["o"], d["c"], d["h"], d["l"], d["atr"], d["trend"], d["hour"]
    by_conf = {int(cf): p for p, cf in enumerate(conf)}
    pend, out, last = [], [], -10 ** 9
    for j in range(60, d["n"] - 1):
        a = atr[j]
        p = by_conf.get(j)
        if p is not None and p >= 4 and a > 0:
            sgn = int(kind[p])                                   # +1 top pattern, -1 inverse
            ks, pr = kk[p - 4:p + 1], price[p - 4:p + 1]
            ls, t1, hd, t2, rs = (float(x) for x in pr)
            head_gap = (hd - max(ls, rs)) if sgn == 1 else (min(ls, rs) - hd)
            if (head_gap >= 0.5 * a and abs(ls - rs) <= 1.0 * a and abs(t1 - t2) <= 1.5 * a
                    and 15 <= ks[4] - ks[0] <= 150 and ks[3] > ks[1]):
                slope = (t2 - t1) / float(ks[3] - ks[1])
                xs = np.arange(ks[4] + 1, j)
                neck_then = t1 + slope * (xs - ks[1])
                broke = np.any(c[ks[4] + 1:j] < neck_then) if sgn == 1 else np.any(c[ks[4] + 1:j] > neck_then)
                if not broke:
                    pend.append((-sgn, float(ks[1]), t1, slope, rs, hd, j + 40))
        keep = []
        for dirn, k1, t1, slope, rs, hd, exp in pend:
            if j > exp or (dirn < 0 and h[j] > hd) or (dirn > 0 and l[j] < hd):
                continue
            neck = t1 + slope * (j - k1)
            if (dirn < 0 and c[j] < neck) or (dirn > 0 and c[j] > neck):
                sl = rs - dirn * 0.2 * a
                risk = (o[j + 1] - sl) * dirn
                if j - last >= COOLDOWN and sess[0] <= hour[j + 1] <= sess[1] and 0.6 * a <= risk <= PAT_RISK_MAX * a:
                    out.append((j, dirn, sl, int(trend[j]) * dirn))
                    last = j
                continue
            keep.append((dirn, k1, t1, slope, rs, hd, exp))
        pend = keep
    return out


def sig_sr(d, lv, sess):
    """Bounce off a level that has been tested by >= 2 confirmed swings of the SAME kind.
    Support = cluster of swing lows, approached from above: previous close above it, this bar's low within
    [-0.35, +0.15] ATR of it, closes back above it with a bullish bar in its upper half -> long.
    Resistance = cluster of swing highs, approached from below, mirrored -> short.
    Never against the H4 trend. Stop 0.5 ATR beyond the level. 12 bars between trades per level.
    Tag = number of swings that built the level (2, or 3 meaning 3+)."""
    ev, snaps = lv
    o, c, h, l, atr, trend, hour = d["o"], d["c"], d["h"], d["l"], d["atr"], d["trend"], d["hour"]
    out, last, lastb, ptr = [], -10 ** 9, {}, -1
    for j in range(60, d["n"] - 1):
        while ptr + 1 < len(ev) and ev[ptr + 1] <= j - 1:
            ptr += 1
        if ptr < 0 or j - last < COOLDOWN or not (sess[0] <= hour[j + 1] <= sess[1]):
            continue
        a, rng = atr[j - 1], h[j] - l[j]
        if not (np.isfinite(a) and a > 0) or rng <= 0:
            continue
        _, _, res_lv, res_st, sup_lv, sup_st = snaps[ptr]
        hit = None
        if trend[j] >= 0:
            for L, st in zip(sup_lv, sup_st):
                if c[j - 1] > L and L - 0.35 * a <= l[j] <= L + 0.15 * a and c[j] > L and c[j] > o[j] and c[j] >= l[j] + 0.5 * rng:
                    hit = (1, L, st)
                    break
        if hit is None and trend[j] <= 0:
            for L, st in zip(res_lv, res_st):
                if c[j - 1] < L and L - 0.15 * a <= h[j] <= L + 0.35 * a and c[j] < L and c[j] < o[j] and c[j] <= h[j] - 0.5 * rng:
                    hit = (-1, L, st)
                    break
        if hit is None:
            continue
        dirn, L, st = hit
        sl = L - dirn * 0.5 * a
        bucket = int(L / (0.5 * a))
        if j - lastb.get(bucket, -10 ** 9) < 12:
            continue
        if 0.6 * a <= (o[j + 1] - sl) * dirn <= 2.5 * a:
            out.append((j, dirn, sl, min(int(st), 3)))
            last, lastb[bucket] = j, j
    return out


def sig_donchian(d, n=20):
    """Trend breakout: a close beyond the highest high / lowest low of the previous n bars. Stop 2 ATR, time exit
    after 30 bars (see SETUPS). One signal per 10 bars per pair so trades do not pile up. Tag: with/against trend."""
    h, l, c, atr, trend = d["h"], d["l"], d["c"], d["atr"], d["trend"]
    out, last = [], -10 ** 9
    for i in range(max(n, 60), d["n"] - 1):
        a = atr[i]
        if i - last < 10 or not (np.isfinite(a) and a > 0):
            continue
        if c[i] > h[i - n:i].max():
            out.append((i, 1, c[i] - 2.0 * a, int(trend[i]))); last = i
        elif c[i] < l[i - n:i].min():
            out.append((i, -1, c[i] + 2.0 * a, -int(trend[i]))); last = i
    return out


def to_tf(df, tf):
    """Resample H1 candles to 4h or daily (FX day rolls at 22:00 UTC, so Sunday evening joins Monday)."""
    agg = {"open": "first", "high": "max", "low": "min", "close": "last"}
    if tf == "4h":
        return df.resample("4h").agg(agg).dropna()
    out = df.copy()
    out.index = out.index + pd.Timedelta(hours=2)
    return out.resample("1D").agg(agg).dropna()


def all_signals(d, sess, seed, zz, lv):
    make = {"pullback": lambda: E.sig_v2(d, sess), "orb": lambda: sig_orb(d), "sweep": lambda: sig_sweep(d),
            "rsi2": lambda: sig_rsi2(d, sess), "hourdrift": lambda: sig_hourdrift(d),
            "dtop": lambda: sig_dtop(d, zz, sess), "hns": lambda: sig_hns(d, zz, sess),
            "sr": lambda: sig_sr(d, lv, sess), "donchian": lambda: sig_donchian(d),
            "rand": lambda: E.sig_rand(d, seed, False, sess)}
    return {n: make[n]() for n in ORDER}


def collect(frames, sess):
    rows = []
    for sym, df in frames.items():
        d = prepare(df)
        zz = zigzag(d)
        lv = build_levels(d, zz)
        cut = d["ts"][int(0.7 * d["n"])]
        sigs = all_signals(d, sess, sum(ord(ch) for ch in sym), zz, lv)
        for name in ORDER:
            tagged = [sg + (room_of(d, lv, sg[0], sg[1], sg[2]),) for sg in sigs[name]]
            rows += E.simulate(sym, d, tagged, SPREADS.get(sym, 0.0), name, cut, SETUPS[name]["hold"])
    return pd.DataFrame(rows, columns=E.COLS)


# ----------------------------------------------------------------------------- evaluation
def S(sub, t0):
    st = E.stats(sub, t0)
    if st is None:
        return None
    st["gross"] = st["exp"] + sub["cost"].mean()
    st["win"] = (E.outcome(sub, t0) > 0).mean() * 100
    return st


def evaluate(trs, name):
    t0 = SETUPS[name]["t0"]
    df = trs[trs["strat"] == name]
    res = {"name": name, "n": len(df), "verdict": "FAIL", "fails": ["no trades"], "pairs": {}}
    if len(df) == 0:
        return res
    res["all"] = S(df, t0)
    res["train"] = S(df[df["split"] == "train"], t0)
    res["test"] = S(df[df["split"] == "test"], t0)
    med = df["ts"].median()
    res["h1"], res["h2"] = S(df[df["ts"] < med], t0), S(df[df["ts"] >= med], t0)
    for sym, sub in df.groupby("sym"):
        if len(sub) >= MIN_PAIR_N:
            res["pairs"][sym] = (E.stats(sub, t0)["exp"], len(sub))
    pos = sum(v[0] > 0 for v in res["pairs"].values())
    res["pos"], res["npairs"] = pos, len(res["pairs"])
    a, te, h1, h2 = res["all"], res["test"], res["h1"], res["h2"]
    checks = {
        "N>=%d" % MIN_N: a["n"] >= MIN_N,
        "net expR>=%+.2f" % MIN_EXP: a["exp"] >= MIN_EXP,
        "t(wk)>=%.1f" % MIN_T: a["t"] >= MIN_T,
        "TEST expR>0 (N>=%d)" % MIN_TEST_N: te is not None and te["n"] >= MIN_TEST_N and te["exp"] > 0,
        "both halves>0": h1 is not None and h2 is not None and h1["exp"] > 0 and h2["exp"] > 0,
        ">=%d%% of pairs>0" % int(MIN_PAIR_FRAC * 100): res["npairs"] >= 4 and pos / res["npairs"] >= MIN_PAIR_FRAC,
    }
    res["fails"] = [k for k, v in checks.items() if not v]
    if not res["fails"]:
        res["verdict"] = "PASS"
    elif a["n"] < MIN_N and a["exp"] > 0:
        res["verdict"] = "TOO FEW"
    elif a["exp"] > 0 and a["t"] >= 1.5:
        res["verdict"] = "WATCH"
    return res


def fmt(x, spec, na="  n/a"):
    return format(x, spec) if x == x else na


def block(P, trs, name, res, ndays):
    cfg = SETUPS[name]
    t0 = cfg["t0"]
    timed = t0 >= 50
    P("")
    P("=" * 78)
    P("%s - %s" % (name, cfg["why"]))
    P("exit: stop as defined, %s" % ("time exit after %d bar" % cfg["hold"] if timed
                                      else "TP %.1fR, max hold %d bars" % (t0, cfg["hold"])))
    P("=" * 78)
    if res["n"] == 0:
        P("no trades")
        return
    df = trs[trs["strat"] == name]
    P("%-6s %6s %7s %8s %8s %9s %7s" % ("", "N", "hit%" if not timed else "win%", "needed%", "netExpR", "grossExpR", "t(wk)"))
    for nm in ("all", "train", "test"):
        st = res[nm]
        if st is None:
            P("%-6s %6d" % (nm.upper(), 0))
            continue
        P("%-6s %6d %7.1f %8s %+8.3f %+9.3f %7s" % (nm.upper(), st["n"], st["win"] if timed else st["hit"],
                                                  "n/a" if timed else "%.1f" % st["need"], st["exp"], st["gross"],
                                                  fmt(st["t"], "7.1f")))
    if res["h1"] and res["h2"]:
        P("first half of the data net %+.3fR (n=%d) | second half %+.3fR (n=%d)"
          % (res["h1"]["exp"], res["h1"]["n"], res["h2"]["exp"], res["h2"]["n"]))
    items = ["%s %+.2f(%d)" % (k, v[0], v[1]) for k, v in sorted(res["pairs"].items())]
    P("net expR by pair (n>=%d): %d/%d positive" % (MIN_PAIR_N, res["pos"], res["npairs"]))
    for k in range(0, len(items), 4):
        P("   " + "   ".join(items[k:k + 4]))
    if name in TAGS:
        lab = (lambda g: TREND_NAME.get(g, g)) if TAGS[name] == "vs H4 trend" else (lambda g: "%s" % g)
        parts = ["%s %+.2fR (n=%d)" % (lab(g), E.stats(sub, t0)["exp"], len(sub))
                 for g, sub in df.groupby("tag") if len(sub) >= 20]
        if parts:
            P("by %s: %s" % (TAGS[name], "   ".join(parts)))
    per_day = df.groupby(pd.DatetimeIndex(df["ts"]).normalize()).size()
    P("signals per trading day (all pairs): avg %.2f | days with none %.0f%% | busiest day %d"
      % (len(df) / ndays, 100 * (ndays - len(per_day)) / ndays, per_day.max()))
    P("verdict: %s%s" % (res["verdict"], "" if not res["fails"] else "   (fails: %s)" % ", ".join(res["fails"])))


def portfolio(P, trs, results, ndays, risk_pct):
    passing = [n for n in ORDER if n != "rand" and results[n]["verdict"] == "PASS"]
    watch = [n for n in ORDER if n != "rand" and results[n]["verdict"] == "WATCH"]
    P("")
    P("=" * 78)
    P("PORTFOLIO of PASSing mechanisms: %s" % (", ".join(passing) if passing else "none"))
    P("=" * 78)
    if not passing:
        P("Nothing passed the gate, so there is nothing here to trade. WATCH list: %s."
          % (", ".join(watch) if watch else "empty"))
        P("That is a real answer: it means these mechanisms do not beat spreads on this data, or the data is")
        P("too short to prove they do. More history (--chunks 8) is the first thing to try; loosening is not.")
        return
    parts = []
    for n in passing:
        d = trs[trs["strat"] == n].copy()
        d["x"] = E.outcome(d, SETUPS[n]["t0"])
        parts.append(d)
    p = pd.concat(parts).sort_values("ts")
    x = p["x"].values
    day = pd.DatetimeIndex(p["ts"]).normalize()
    daily = p.groupby(day)["x"].sum()
    eq = np.cumsum(x) * risk_pct
    dd = (np.maximum.accumulate(eq) - eq).max()
    P("trades: %d  (%.2f per trading day, days with none %.0f%%, busiest day %d)"
      % (len(p), len(p) / ndays, 100 * (ndays - len(daily)) / ndays, p.groupby(day).size().max()))
    P("mean net R per trade: %+.3f   t(wk): %.1f   total: %+.1fR" % (x.mean(), E.clustered_t(x, p["ts"].values), x.sum()))
    P("at %.2f%% risk per R: total %+.1f%% over %.0f trading days (about %+.1f%% per month), max drawdown %.1f%%"
      % (risk_pct, eq[-1], ndays, eq[-1] / max(ndays / 21.0, 1), dd))
    P("worst day %+.1f%%; days at or below -1.8%%: %d; peak-to-trough above 4%%: %s"
      % (daily.min() * risk_pct, int((daily * risk_pct <= -1.8).sum()), "YES" if dd > 4 else "no"))
    if len(passing) > 1:
        wk = p.groupby([pd.DatetimeIndex(p["ts"]).to_period("W"), "strat"])["x"].sum().unstack(fill_value=0)
        P("weekly-R correlation between mechanisms (low = they diversify each other):")
        P(wk.corr().round(2).to_string())
    P("All trades taken, no concurrency or correlation limits; sized by stop distance. Idealised: spreads")
    P("are modelled, slippage and requotes are not. Forward-test at tiny size before trusting any of it.")


def diff_t(y, g, ts):
    """mean(y | g) - mean(y | not g) and its t-stat, standard errors clustered by calendar week"""
    y, g = np.asarray(y, float), np.asarray(g, bool)
    n1, n0 = int(g.sum()), int((~g).sum())
    if n1 < 20 or n0 < 20:
        return float("nan"), float("nan")
    m1, m0, p1 = y[g].mean(), y[~g].mean(), n1 / len(y)
    psi = np.where(g, (y - m1) / p1, -(y - m0) / (1 - p1))
    codes, _ = pd.factorize(pd.DatetimeIndex(ts).to_period("W"))
    se = np.sqrt((np.bincount(codes, weights=psi) ** 2).sum()) / len(y)
    return m1 - m0, ((m1 - m0) / se if se > 0 else float("nan"))


def room_section(P, trs):
    """Does a clear path to the target (no opposing S/R level in the way) improve results?"""
    P("")
    P("=" * 78)
    P("DOES S/R ROOM HELP?  (clear path to the target vs an opposing S/R level in the way)")
    P("=" * 78)
    P("clear = the next opposing S/R level is at least as far as the target; blocked = it is closer.")
    P("Same causal swing-cluster levels as the 'sr' mechanism. rand (random entries) is the control.")
    P("%-10s %7s %9s %7s %9s %8s %7s" % ("mechanism", "n clear", "clear exp", "n blkd", "blkd exp", "diff", "t(wk)"))
    Y, G, T = [], [], []
    rand_diff = float("nan")
    for n in ORDER:
        t0 = SETUPS[n]["t0"]
        df = trs[(trs["strat"] == n) & trs["room"].notna()].sort_values("ts")
        if len(df) < 60:
            continue
        y, g = E.outcome(df, t0), df["room"].values >= (t0 if t0 < 50 else 1.0)
        dd, tt = diff_t(y, g, df["ts"].values)
        if g.sum() and (~g).sum():
            P("%-10s %7d %+9.3f %7d %+9.3f %+8.3f %7s" % (n, g.sum(), y[g].mean(), (~g).sum(), y[~g].mean(), dd, fmt(tt, "7.1f")))
        if n == "rand":
            rand_diff = dd
        else:
            Y.append(y); G.append(g); T.append(df["ts"].values)
    if Y:
        dd, tt = diff_t(np.concatenate(Y), np.concatenate(G), np.concatenate(T))
        good = dd == dd and dd >= 0.05 and tt >= 2.5 and not (rand_diff < 0)
        P("pooled over all mechanisms (not rand): clear minus blocked = %+.3fR, t(wk) %s" % (dd, fmt(tt, ".1f")))
        P("ROOM FILTER: %s  (needs pooled diff >= +0.05R, t(wk) >= 2.5, and the random-entry control not negative)"
          % ("SUPPORTED - worth adding as a filter, then re-test" if good else "NOT SUPPORTED - do not add it"))


def report(trs, ndays, sess_txt, risk_pct=RISK_PCT):
    out = []
    P = out.append
    results = {n: evaluate(trs, n) for n in ORDER}
    P("edge_hunt report - %d trades simulated, %d trading days, session %s (pullback/rsi2)"
      % (len(trs), ndays, sess_txt))
    P("Stops/targets are checked on candle highs/lows; if one candle touches both, the STOP counts first.")
    P("Gate for PASS: N>=%d, net expR>=%+.2f, t(wk)>=%.1f, TEST expR>0, both halves>0, >=%d%% of pairs>0."
      % (MIN_N, MIN_EXP, MIN_T, int(MIN_PAIR_FRAC * 100)))
    for n in ORDER:
        block(P, trs, n, results[n], ndays)
    P("")
    P("=" * 78)
    P("SUMMARY")
    P("=" * 78)
    P("%-10s %6s %7s %8s %9s %7s %7s  %s" % ("mechanism", "N", "perday", "netExpR", "grossExpR", "t(wk)", "pairs>0", "verdict"))
    for n in ORDER:
        r = results[n]
        if r["n"] == 0:
            P("%-10s %6d" % (n, 0))
            continue
        a = r["all"]
        P("%-10s %6d %7.2f %+8.3f %+9.3f %7s %7s  %s" % (n, a["n"], a["n"] / ndays, a["exp"], a["gross"],
                                                      fmt(a["t"], "7.1f"), "%d/%d" % (r["pos"], r["npairs"]), r["verdict"]))
    P("grossExpR = before spread. gross > 0 but net < 0 means a real-but-too-small effect: spreads eat it.")
    room_section(P, trs)
    portfolio(P, trs, results, ndays, risk_pct)
    return out, results


# ----------------------------------------------------------------------------- synthetic data for the self-test
def synth(n, seed, base, kind="random"):
    rng = np.random.default_rng(seed)
    sigma = base * 0.0007
    idx = pd.date_range("2026-01-05", periods=n, freq="h")
    eps = rng.normal(0, sigma, n)
    ret = eps.copy()
    if kind == "hourdrift":
        ret = eps + np.where(idx.hour.values == 14, 0.5 * sigma, 0.0)
    elif kind == "meanrev":
        for i in range(1, n):
            ret[i] = -0.4 * ret[i - 1] + eps[i]
    elif kind in ("trend", "mixed"):
        mu = np.zeros(n)
        for i in range(1, n):
            mu[i] = 0.995 * mu[i - 1] + rng.normal(0, 0.03 * sigma)
        ret = eps + mu
        if kind == "mixed":
            ret = ret + np.where(idx.hour.values == 14, 0.5 * sigma, 0.0)
    if kind == "levels":              # a support and a resistance that genuinely hold: price reflects off both
        close, p, push, left = np.empty(n), base, 0.0, 0
        top, bot = base + 7 * sigma, base - 7 * sigma
        for i in range(n):
            if left > 0:                              # a bounce carries a little momentum for 8 bars
                p += push
                left -= 1
            p += eps[i]
            if p > top:
                p, push, left = top - (p - top), -LEVEL_PUSH * sigma, 8
            elif p < bot:
                p, push, left = bot + (bot - p), LEVEL_PUSH * sigma, 8
            close[i] = p
    else:
        close = base + np.cumsum(ret)
    open_ = np.r_[base, close[:-1]]
    wig = np.abs(rng.normal(0, 0.4 * sigma, (2, n)))
    return pd.DataFrame({"open": open_, "high": np.maximum(open_, close) + wig[0],
                         "low": np.minimum(open_, close) - wig[1], "close": close}, index=idx)


LEVEL_PUSH = 0.6         # self-test only: a STRONG planted bounce; weak ones show as "gross > 0, net < 0" (spreads eat them)

BASES = {"EURUSD": 1.10, "GBPUSD": 1.30, "AUDUSD": 0.66, "NZDUSD": 0.60, "USDJPY": 150.0, "USDCAD": 1.35,
         "USDCHF": 0.90, "EURJPY": 160.0, "GBPJPY": 190.0, "EURGBP": 0.85, "AUDJPY": 95.0, "XAUUSD": 2000.0}


def frames_of(kind, n, seed0):
    return {s: synth(n, seed0 + i, b, kind) for i, (s, b) in enumerate(BASES.items())}


def ndays_of(frames):
    return len(set().union(*(set(f.index.normalize()) for f in frames.values())))


def path_df(waypoints, step=0.5, wick=0.3):
    """hourly candles that walk straight between the waypoints (ATR is about 1.1 price units)"""
    closes = [waypoints[0]]
    for x, y in zip(waypoints[:-1], waypoints[1:]):
        k = max(1, int(round(abs(y - x) / step)))
        closes += list(np.linspace(x, y, k + 1)[1:])
    c = np.array(closes)
    o = np.r_[c[0], c[:-1]]
    return pd.DataFrame({"open": o, "high": np.maximum(o, c) + wick, "low": np.minimum(o, c) - wick, "close": c},
                        index=pd.date_range("2026-01-05", periods=len(c), freq="h"))


def same_signals(a, b):
    return len(a) == len(b) and all(x[0] == y[0] and x[1] == y[1] and abs(x[2] - y[2]) < 1e-9 for x, y in zip(a, b))


def selftest(sess):
    lines, ok = [], True
    # 1) causality: signals on truncated data == the same signals on the full data
    df = synth(4000, 3, 1.10)
    cut = 3200
    full, part = prepare(df), prepare(df.iloc[:cut])
    fns = {"pullback": lambda d: E.sig_v2(d, sess), "orb": sig_orb, "sweep": sig_sweep, "rsi2": lambda d: sig_rsi2(d, sess)}
    for name, fn in fns.items():
        a = [x for x in fn(full) if x[0] < cut - 3]
        b = [x for x in fn(part) if x[0] < cut - 3]
        same = same_signals(a, b)
        ok &= same
        lines.append("causality %-9s %s (%d signals compared)" % (name, "PASS" if same else "FAIL", len(a)))
    df2 = df.copy()
    df2.iloc[int(0.7 * len(df)):] = df.iloc[int(0.7 * len(df)):].values * 1.5      # change the future (test part)
    same = hour_select(prepare(df)) == hour_select(prepare(df2))
    ok &= same
    lines.append("causality hourdrift: hours chosen from training data only: %s" % ("PASS" if same else "FAIL"))
    tot, same_all, room_same = {"dtop": 0, "hns": 0, "sr": 0}, {"dtop": True, "hns": True, "sr": True}, True
    for i, base in enumerate((1.10, 150.0, 2000.0, 0.66, 1.30, 95.0)):
        d3 = synth(6000, 40 + i, base)
        c3 = 4800
        f3, p3 = prepare(d3), prepare(d3.iloc[:c3])
        zf, zp = zigzag(f3), zigzag(p3)
        lf, lp = build_levels(f3, zf), build_levels(p3, zp)
        for name, fn in (("dtop", lambda d, z, lv: sig_dtop(d, z, sess)), ("hns", lambda d, z, lv: sig_hns(d, z, sess)),
                         ("sr", lambda d, z, lv: sig_sr(d, lv, sess))):
            a = [x for x in fn(f3, zf, lf) if x[0] < c3 - 3]
            b = [x for x in fn(p3, zp, lp) if x[0] < c3 - 3]
            same_all[name] &= same_signals(a, b)
            tot[name] += len(a)
            for x in a:
                r1, r2 = room_of(f3, lf, x[0], x[1], x[2]), room_of(p3, lp, x[0], x[1], x[2])
                room_same &= (r1 == r2) or (r1 != r1 and r2 != r2)
    for name in ("dtop", "hns", "sr"):
        ok &= same_all[name]
        lines.append("causality %-9s %s (%d signals compared)" % (name, "PASS" if same_all[name] else "FAIL", tot[name]))
    ok &= room_same
    lines.append("causality S/R room   %s" % ("PASS" if room_same else "FAIL"))
    # 2) the pattern detectors find hand-built patterns, on the right side, with the stop beyond the pattern
    warm = [100, 101] * 20 + [100]
    top, hs = [110, 107.2, 110.1, 104], [109, 106.5, 112, 106.6, 109.1, 103]
    cases = (("double top", warm + top, "dtop", -1), ("double bottom", [200 - v for v in warm + top], "dtop", 1),
             ("head & shoulders", warm + hs, "hns", -1), ("inverse H&S", [200 - v for v in warm + hs], "hns", 1))
    for label, wp, which, want in cases:
        d = prepare(path_df(wp))
        zz = zigzag(d)
        sg = sig_dtop(d, zz, (0, 23)) if which == "dtop" else sig_hns(d, zz, (0, 23))
        good = len(sg) == 1 and sg[0][1] == want and (sg[0][2] - d["o"][sg[0][0] + 1]) * want < 0
        ok &= good
        lines.append("detector finds a hand-built %-16s %s (%d signal%s)" % (label + ":", "PASS" if good else "FAIL", len(sg), "" if len(sg) == 1 else "s"))
    # 3) random markets: nothing may PASS
    fp = 0
    for rep in range(3):
        fr = frames_of("random", 6000, 1000 + 50 * rep)
        trs = collect(fr, sess)
        res = {n: evaluate(trs, n) for n in ORDER}
        fp += sum(res[n]["verdict"] == "PASS" for n in ORDER)
        lines.append("random market #%d: %s" % (rep + 1, ", ".join("%s=%s(%+.2f)" % (n, res[n]["verdict"], res[n]["all"]["exp"] if res[n]["n"] else 0)
                                                               for n in ORDER if n != "rand")))
        if rep == 0:
            ro = [r for r in trs["room"] if r == r]
            lines.append("    (S/R room is computed for %d of %d random trades)" % (len(ro), len(trs)))
    good = fp == 0
    ok &= good
    lines.append("false positives on random data: %d (want 0): %s" % (fp, "PASS" if good else "FAIL"))
    # 4) planted edges must be found by the matching mechanism
    for kind, name in (("hourdrift", "hourdrift"), ("meanrev", "rsi2"), ("trend", "pullback"), ("levels", "sr")):
        fr = frames_of(kind, 12000, 2000)
        res = evaluate(collect(fr, sess), name)
        good = res["verdict"] == "PASS"
        ok &= good
        a = res.get("all")
        lines.append("planted '%s' edge -> %s: %s (n=%d, net %+.3fR, t=%.1f)%s"
                     % (kind, name, res["verdict"], res["n"], a["exp"] if a else 0, a["t"] if a else 0,
                        "" if good else "  failed: " + ", ".join(res["fails"])))
    # 5) slower charts (4h / daily built from H1): causality, no false passes, a planted trend is found
    saved = list(ORDER)
    try:
        ORDER[:] = HTF_ORDER
        d1 = prepare(to_tf(synth(30000, 77, 1.10), "1d"))
        cut = int(0.8 * d1["n"])
        p1 = prepare(to_tf(synth(30000, 77, 1.10), "1d").iloc[:cut])
        a = [x for x in sig_donchian(d1) if x[0] < cut - 3]
        b = [x for x in sig_donchian(p1) if x[0] < cut - 3]
        same = same_signals(a, b)
        ok &= same
        lines.append("causality donchian (daily bars) %s (%d signals compared)" % ("PASS" if same else "FAIL", len(a)))
        fp_htf = 0
        for rep_i in range(3):
            r1 = frames_of("random", 30000, 3000 + 40 * rep_i)
            for tf in ("1d", "4h"):
                tr = collect({k: to_tf(v, tf) for k, v in r1.items()}, (0, 23))
                fp_htf += sum(evaluate(tr, n)["verdict"] == "PASS" for n in ORDER)
        good = fp_htf == 0
        ok &= good
        lines.append("false positives on random data, 4h and daily bars: %d (want 0): %s" % (fp_htf, "PASS" if good else "FAIL"))
        tr = collect({k: to_tf(v, "1d") for k, v in frames_of("trend", 30000, 6000).items()}, (0, 23))
        res = evaluate(tr, "donchian")
        good = res["verdict"] == "PASS"
        ok &= good
        lines.append("planted 'trend' edge on daily bars -> donchian: %s (n=%d, net %+.3fR, t=%.1f)"
                     % (res["verdict"], res["n"], res["all"]["exp"], res["all"]["t"]))
    finally:
        ORDER[:] = saved
    lines.append("not power-tested: orb, sweep, dtop, hns (planting a realistic edge for them would mean building the answer into the data)")
    lines.append("SELF-TEST " + ("PASSED" if ok else "FAILED"))
    return lines


# ----------------------------------------------------------------------------- main
def get_frames(args):
    key = os.environ.get("TWELVEDATA_API_KEY", "").strip()
    folder = args.csv_dir or args.cache
    if not args.csv_dir:
        os.makedirs(folder, exist_ok=True)
    frames = {}
    for sym in (p.strip().upper() for p in args.pairs.split(",")):
        path = os.path.join(folder, sym + ".csv")
        if os.path.exists(path) and not args.refresh:
            df = E.load_csv(path)
        elif args.csv_dir:
            sys.exit("missing file %s" % path)
        else:
            if not key:
                sys.exit("Set your key first:  $env:TWELVEDATA_API_KEY = \"your_key\"   (or use --csv-dir)")
            print("fetching %s ..." % sym)
            df = E.fetch_twelvedata(UNIVERSE[sym], key, args.chunks, getattr(args, "page", 5000))
            df.index.name = "datetime"
            df.to_csv(path)
            time.sleep(8)                                       # free plan: 8 requests per minute
        frames[sym] = df
        print("  %s: %d bars  %s -> %s" % (sym, len(df), df.index[0], df.index[-1]))
    return frames


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--csv-dir", help="folder with SYMBOL.csv files (datetime,open,high,low,close)")
    ap.add_argument("--cache", default="hunt_data", help="where downloaded data is kept between runs")
    ap.add_argument("--refresh", action="store_true", help="re-download even if cached")
    ap.add_argument("--selftest", action="store_true")
    ap.add_argument("--session", default="6-20", help="UTC entry hours for pullback / rsi2 / rand")
    ap.add_argument("--pairs", default=",".join(UNIVERSE))
    ap.add_argument("--chunks", type=int, default=4, help="x5000 H1 bars per pair (~10 months each)")
    ap.add_argument("--page", type=int, default=5000, help="bars per download request; lower (e.g. 2000) if downloads keep dropping")
    ap.add_argument("--tf", choices=["1h", "4h", "1d"], default="1h",
                    help="chart timeframe: 4h / 1d resample your cached H1 data (no new download)")
    ap.add_argument("--risk", type=float, default=RISK_PCT, help="%% of account risked per trade (portfolio view)")
    args = ap.parse_args()
    lo, hi = (int(v) for v in args.session.split("-"))
    sess = (lo, hi)
    if args.selftest:
        print("\n".join(selftest(sess)))
        return
    frames = get_frames(args)
    sfx, sess_txt = "", "%s UTC" % args.session
    if args.tf != "1h":
        frames = {s: to_tf(f, args.tf) for s, f in frames.items()}
        ORDER[:] = HTF_ORDER
        sess, sfx, sess_txt = (0, 23), "_" + args.tf, "none (%s bars)" % args.tf
        for s, f in frames.items():
            print("  %s: %d %s bars" % (s, len(f), args.tf))
    trs = collect(frames, sess)
    lines, _ = report(trs, ndays_of(frames), sess_txt, args.risk)
    if args.tf != "1h":
        lines = [ln.replace("H4 trend", "chart-timeframe trend").replace("H4 market", "chart-timeframe market") for ln in lines]
    print("\n".join(lines))
    rep_name, csv_name = "edge_hunt_report%s.txt" % sfx, "edge_hunt_trades%s.csv" % sfx
    with open(rep_name, "w", encoding="utf-8") as fh:
        fh.write("\n".join(lines))
    trs.to_csv(csv_name, index=False)
    print("\nSaved %s and %s" % (rep_name, csv_name))


if __name__ == "__main__":
    main()
