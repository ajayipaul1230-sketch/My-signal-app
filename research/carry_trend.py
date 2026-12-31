#!/usr/bin/env python3
"""
carry_trend.py - does carry-plus-trend work on your data? An honest monthly test on the 8 major currencies.

Every month-end the 8 currencies (USD EUR GBP JPY AUD NZD CAD CHF) are ranked, the top 2 are bought and the
bottom 2 sold (equal weight, dollar-neutral), held for one month. Three pre-registered variants:
  carry         rank by interest-rate differential vs USD (buy high yielders, sell low yielders)
  trend         rank by 6-month price momentum vs USD
  carry+trend   rank by (carry rank + momentum rank)
Return per month = spot move + one month of interest differential - trading cost (1 pip per unit traded).
Signals use only information available at that month-end; the position earns the NEXT month.
A random control (2000 random long-2/short-2 portfolios) shows what luck alone looks like.

Needs: your saved H1 prices (hunt_data folder from edge_hunt.py) and monthly interest rates, which are
downloaded from FRED (no key needed). Run from the folder that contains hunt_data:
    python carry_trend.py --selftest
    python carry_trend.py
If the download fails, put rates in a CSV (date,USD,EUR,GBP,JPY,AUD,NZD,CAD,CHF; monthly, in percent) and use
    python carry_trend.py --rates-csv rates.csv
Output: carry_trend_report.txt (send me this).

HONEST LIMIT: ~5 years of monthly data is about 60 observations. Even a real edge usually cannot be proven
with that few, so the likely verdicts are "NOT PROVEN" or "NO EDGE". The report says how strong the evidence is.
"""
import argparse
import io
import os
import sys
import time
import urllib.error
import urllib.request

import numpy as np
import pandas as pd

CCY = ["USD", "EUR", "GBP", "JPY", "AUD", "NZD", "CAD", "CHF"]
PAIRS = {"EUR": ("EURUSD", False), "GBP": ("GBPUSD", False), "AUD": ("AUDUSD", False), "NZD": ("NZDUSD", False),
         "JPY": ("USDJPY", True), "CAD": ("USDCAD", True), "CHF": ("USDCHF", True)}     # (pair, inverted)
FRED_3M = {"USD": "IR3TIB01USM156N", "EUR": "IR3TIB01EZM156N", "GBP": "IR3TIB01GBM156N", "JPY": "IR3TIB01JPM156N",
           "AUD": "IR3TIB01AUM156N", "NZD": "IR3TIB01NZM156N", "CAD": "IR3TIB01CAM156N", "CHF": "IR3TIB01CHM156N"}
FRED_ON = {"USD": "IRSTCI01USM156N", "EUR": "IRSTCI01EZM156N", "GBP": "IRSTCI01GBM156N", "JPY": "IRSTCI01JPM156N",
           "AUD": "IRSTCI01AUM156N", "NZD": "IRSTCI01NZM156N", "CAD": "IRSTCI01CAM156N", "CHF": "IRSTCI01CHM156N"}
MOM_DAYS = 126          # about 6 months of trading days
K = 2                   # currencies bought / sold
COST = 0.0001           # per unit of notional traded (about 1 pip)
VARIANTS = ["carry", "trend", "carry+trend"]
MAX_STALE = 6           # months a rate series may lag behind the prices


# ----------------------------------------------------------------------------- data
def load_daily(path):
    df = pd.read_csv(path)
    df.columns = [c.strip().lower() for c in df.columns]
    tcol = next(c for c in df.columns if c in ("datetime", "date", "time", "timestamp"))
    df[tcol] = pd.to_datetime(df[tcol])
    s = df.set_index(tcol).sort_index()["close"].astype(float)
    s.index = s.index + pd.Timedelta(hours=2)                  # the FX day rolls at 22:00 UTC
    return s.resample("1D").last().dropna()


def build_values(data_dir):
    """Value of each currency in USD, daily (USD itself = 1)."""
    series = {}
    for ccy, (pair, inv) in PAIRS.items():
        path = os.path.join(data_dir, pair + ".csv")
        if not os.path.exists(path):
            sys.exit("missing %s - run this from the folder that contains hunt_data (or use --data)" % path)
        s = load_daily(path)
        series[ccy] = 1.0 / s if inv else s
    v = pd.DataFrame(series).dropna()
    v["USD"] = 1.0
    return v[CCY]


def _get(url, tries=4):
    last = None
    for k in range(tries):
        try:
            req = urllib.request.Request(url, headers={"User-Agent": "Mozilla/5.0 (carry_trend.py)"})
            with urllib.request.urlopen(req, timeout=60) as r:
                return r.read().decode("utf-8", "replace")
        except (OSError, urllib.error.URLError) as e:
            last = e
            print("  download hiccup (%s), retrying ..." % type(e).__name__)
            time.sleep(5 * (k + 1))
    raise RuntimeError("download failed: %r" % (last,))


def fred_series(sid):
    df = pd.read_csv(io.StringIO(_get("https://fred.stlouisfed.org/graph/fredgraph.csv?id=" + sid)))
    df.columns = ["date", "rate"]
    df["date"] = pd.to_datetime(df["date"], errors="coerce")
    df["rate"] = pd.to_numeric(df["rate"], errors="coerce")
    s = df.dropna().set_index("date")["rate"]
    s.index = s.index.to_period("M")
    return s


def get_rates(last_price_month):
    for label, table in (("3-month interbank", FRED_3M), ("overnight interbank", FRED_ON)):
        out, ok = {}, True
        for ccy in CCY:
            try:
                s = fred_series(table[ccy])
            except Exception as e:                                     # noqa: BLE001
                print("  %s %s: %s" % (ccy, table[ccy], str(e)[:80]))
                ok = False
                break
            if len(s) < 24 or (last_price_month - s.index[-1]).n > MAX_STALE:
                print("  %s %s is too short or too old (last %s)" % (ccy, table[ccy], s.index[-1] if len(s) else "none"))
                ok = False
                break
            out[ccy] = s
        if ok:
            return pd.DataFrame(out)[CCY], label + " from FRED"
    raise RuntimeError("could not download recent interest rates from FRED; use --rates-csv (see the top of this file)")


def load_rates_csv(path):
    df = pd.read_csv(path)
    df.columns = [c.strip() for c in df.columns]
    df[df.columns[0]] = pd.to_datetime(df[df.columns[0]])
    df = df.set_index(df.columns[0])
    df.index = df.index.to_period("M")
    missing = [c for c in CCY if c not in df.columns]
    if missing:
        sys.exit("rates csv is missing columns: %s" % missing)
    return df[CCY].astype(float)


# ----------------------------------------------------------------------------- strategy
def prepare(values, rates):
    per = values.index.to_period("M")
    me = values.groupby(per).last()                              # month-end value vs USD
    mom = values.pct_change(MOM_DAYS).groupby(per).last()        # 6-month momentum at month end
    r = rates.reindex(me.index).ffill()                          # rate in force during each month (percent)
    carry = r.sub(r["USD"], axis=0)                              # differential vs USD, percent per year
    ret = me.pct_change() + carry / 1200.0                       # return over the month: spot + carry
    return me.index, mom, carry, ret


def score(variant, carry_row, mom_row):
    if variant == "carry":
        return carry_row
    if variant == "trend":
        return mom_row
    return carry_row.rank(method="first") + mom_row.rank(method="first")


def weights_for(sc):
    order = sc.sort_values(kind="mergesort").index
    w = pd.Series(0.0, index=sc.index)
    w[order[-K:]] = 1.0 / K
    w[order[:K]] = -1.0 / K
    return w


def run(values, rates):
    idx, mom, carry, ret = prepare(values, rates)
    ok = [m for m in idx if not carry.loc[m].isna().any() and not mom.loc[m].isna().any()]
    res = {"months": [], "ret_next": []}
    for v in VARIANTS:
        pnl, wts, prev = {}, {}, pd.Series(0.0, index=CCY)
        for m in ok:
            nxt = m + 1
            if nxt not in ret.index or ret.loc[nxt].isna().any():
                continue
            w = weights_for(score(v, carry.loc[m], mom.loc[m]))
            pnl[nxt] = float((w * ret.loc[nxt]).sum()) - COST * float((w - prev).abs().sum())
            wts[m] = w
            prev = w
        res[v] = {"pnl": pd.Series(pnl), "w": pd.DataFrame(wts).T}
    traded = list(res["carry"]["pnl"].index)
    res["months"] = traded
    res["ret_next"] = ret.loc[traded, CCY].values
    return res


def stats(p):
    p = pd.Series(p).dropna()
    n = len(p)
    m, sd = p.mean(), p.std(ddof=1)
    eq = (1 + p).cumprod()
    return {"n": n, "ann": m * 12 * 100, "vol": sd * np.sqrt(12) * 100, "sharpe": m / sd * np.sqrt(12) if sd > 0 else float("nan"),
            "dd": float((1 - eq / eq.cummax()).max() * 100), "worst": p.min() * 100, "hit": (p > 0).mean() * 100,
            "t": m / (sd / np.sqrt(n)) if sd > 0 and n > 1 else float("nan")}


def random_sharpes(ret_next, runs=2000, seed=1):
    rng = np.random.default_rng(seed)
    T = ret_next.shape[0]
    order = np.argsort(rng.random((runs, T, len(CCY))), axis=2)
    ti = np.arange(T)[None, :, None]
    r = ret_next[ti, order[:, :, -K:]].mean(axis=2) - ret_next[ti, order[:, :, :K]].mean(axis=2)
    return r.mean(axis=1) / r.std(axis=1, ddof=1) * np.sqrt(12)


def verdict(st, pct, years_pos, years):
    if st["sharpe"] >= 0.5 and st["t"] >= 2.0 and pct >= 95 and years_pos >= max(3, int(0.6 * years)):
        return "SUPPORTED - worth a careful forward test"
    if st["sharpe"] > 0:
        return "NOT PROVEN - positive but not distinguishable from luck on this much data"
    return "NO EDGE shown"


def report(res, rates, label, note):
    out = []
    P = out.append
    months = res["months"]
    P("carry_trend report - %d monthly trades, %s to %s" % (len(months), months[0], months[-1]))
    P("rates: %s%s" % (label, note))
    last = rates.dropna().iloc[-1]
    P("latest rates used (% p.a., check these look right): " + "  ".join("%s %.2f" % (c, last[c]) for c in CCY))
    P("Buy top %d / sell bottom %d of 8 currencies each month, dollar-neutral, cost 1 pip per unit traded." % (K, K))
    P("Return is on 100% long + 100% short notional (not on margin).")
    rs = random_sharpes(res["ret_next"])
    P("")
    P("%-12s %7s %6s %7s %7s %8s %6s %6s %12s" % ("variant", "ann.ret", "vol", "Sharpe", "maxDD", "worst mo", "hit%", "t", "beats random"))
    verdicts = {}
    for v in VARIANTS:
        p = res[v]["pnl"]
        st = stats(p)
        pct = float((rs < st["sharpe"]).mean() * 100)
        yr = p.groupby(p.index.year).sum() * 100
        verdicts[v] = verdict(st, pct, int((yr > 0).sum()), len(yr))
        P("%-12s %6.1f%% %5.1f%% %7.2f %6.1f%% %7.1f%% %5.0f%% %6.1f %10.0f%%"
          % (v, st["ann"], st["vol"], st["sharpe"], st["dd"], st["worst"], st["hit"], st["t"], pct))
    P("random 5th / 50th / 95th percentile Sharpe: %.2f / %.2f / %.2f   (this is how wide luck alone is on %d months)"
      % (np.percentile(rs, 5), np.percentile(rs, 50), np.percentile(rs, 95), len(months)))
    P("")
    P("return by calendar year, % of notional (sum of months):")
    years = sorted({m.year for m in months})
    P("%-12s " % "" + " ".join("%7d" % y for y in years))
    for v in VARIANTS:
        p = res[v]["pnl"]
        yr = (p.groupby(p.index.year).sum() * 100).reindex(years)
        P("%-12s " % v + " ".join("%+7.1f" % x if x == x else "    n/a" for x in yr))
    P("")
    for v in VARIANTS:
        P("%-12s %s" % (v, verdicts[v]))
    P("")
    P("Bar for SUPPORTED: Sharpe >= 0.5, t >= 2, above the 95th percentile of random, positive in 60%+ of years.")
    P("With about %d months even a genuine edge usually cannot clear that bar, so a NOT PROVEN is not a surprise;" % len(months))
    P("a NO EDGE with a negative Sharpe is the more informative outcome. Costs of rolling forwards beyond the 1 pip")
    P("assumed, and financing of the notional, are not modelled.")
    return out


# ----------------------------------------------------------------------------- self-test
RATES_DEMO = {"USD": 2.0, "EUR": 0.5, "GBP": 3.0, "JPY": -0.5, "AUD": 4.0, "NZD": 5.0, "CAD": 2.5, "CHF": -1.0}


def synth_values(days=2400, seed=1, sigma=0.001, mode="zero", rates=RATES_DEMO):
    rng = np.random.default_rng(seed)
    idx = pd.bdate_range("2014-01-01", periods=days)
    cols = {}
    for c in CCY:
        if c == "USD":
            cols[c] = np.ones(days)
            continue
        diff = (rates[c] - rates["USD"]) / 100.0
        if mode == "uip":
            mu = np.full(days, -diff / 252.0)
        elif mode == "trend":
            mu = np.zeros(days)
            for t in range(1, days):
                mu[t] = 0.99 * mu[t - 1] + rng.normal(0, 0.0003)
        else:
            mu = np.zeros(days)
        cols[c] = np.exp(np.cumsum(mu + rng.normal(0, sigma, days)))
    return pd.DataFrame(cols, index=idx)[CCY]


def const_rates(idx, rates=RATES_DEMO):
    months = pd.period_range(idx[0].to_period("M"), idx[-1].to_period("M"), freq="M")
    return pd.DataFrame({c: rates[c] for c in CCY}, index=months)


def selftest():
    lines, ok = [], True
    expected = ((RATES_DEMO["NZD"] + RATES_DEMO["AUD"]) / 2) - ((RATES_DEMO["CHF"] + RATES_DEMO["JPY"]) / 2)
    # A) no spot drift, fixed rates: carry must earn about the rate gap between the top-2 and bottom-2 currencies
    anns = []
    for seed in range(5):
        v = synth_values(seed=seed)
        anns.append(stats(run(v, const_rates(v.index))["carry"]["pnl"])["ann"])
    good = abs(np.mean(anns) - expected) < 1.0
    ok &= good
    lines.append("carry earns the rate gap when spot is flat: %.2f%% a year vs %.2f%% expected: %s" % (np.mean(anns), expected, "PASS" if good else "FAIL"))
    # B) uncovered interest parity holds (spot drifts against the carry): carry must earn about nothing
    anns = []
    for seed in range(5):
        v = synth_values(seed=10 + seed, mode="uip")
        anns.append(stats(run(v, const_rates(v.index))["carry"]["pnl"])["ann"])
    good = abs(np.mean(anns)) < 1.0
    ok &= good
    lines.append("carry earns about nothing when parity holds: %.2f%% a year: %s" % (np.mean(anns), "PASS" if good else "FAIL"))
    # C) planted persistent trends: the trend variant must find them
    v = synth_values(seed=21, mode="trend", sigma=0.004)
    res = run(v, const_rates(v.index))
    st, stc = stats(res["trend"]["pnl"]), stats(res["carry"]["pnl"])
    good = st["sharpe"] > 0.8 and st["t"] > 2.5
    ok &= good
    lines.append("planted trends -> trend variant Sharpe %.2f, t %.1f (carry %.2f): %s" % (st["sharpe"], st["t"], stc["sharpe"], "PASS" if good else "FAIL"))
    # D) causality: cutting the future off must not change earlier decisions
    v = synth_values(seed=31, mode="trend", sigma=0.004)
    full = run(v, const_rates(v.index))
    cutd = v.index[1800]
    part = run(v[v.index <= cutd], const_rates(v.index[v.index <= cutd]))
    same = True
    for var in VARIANTS:
        wa, wb = full[var]["w"], part[var]["w"]
        common = [m for m in wb.index if m < pd.Period(cutd, "M")]
        same &= len(common) > 20 and np.allclose(wa.loc[common].values, wb.loc[common].values)
    ok &= same
    lines.append("causality (decisions do not change when the future is removed): %s" % ("PASS" if same else "FAIL"))
    # E) worlds with no edge: 'SUPPORTED' may appear only at about the false-alarm rate the bar implies (~2-3%)
    fp, total = 0, 0
    for seed in range(24):
        v = synth_values(seed=100 + seed, mode="uip")
        res = run(v, const_rates(v.index))
        rs = random_sharpes(res["ret_next"], runs=1000, seed=seed)
        for var in VARIANTS:
            p = res[var]["pnl"]
            yr = p.groupby(p.index.year).sum()
            fp += verdict(stats(p), float((rs < stats(p)["sharpe"]).mean() * 100), int((yr > 0).sum()), len(yr)).startswith("SUPPORTED")
            total += 1
    good = fp / total <= 0.07
    ok &= good
    lines.append("false 'SUPPORTED' verdicts in worlds with no edge: %d of %d (%.1f%%, want <= 7%%): %s" % (fp, total, 100.0 * fp / total, "PASS" if good else "FAIL"))
    lines.append("SELF-TEST " + ("PASSED" if ok else "FAILED"))
    return lines


# ----------------------------------------------------------------------------- main
def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--data", default="hunt_data", help="folder with the saved H1 csv files")
    ap.add_argument("--rates-csv", help="monthly rates in percent: date,USD,EUR,GBP,JPY,AUD,NZD,CAD,CHF")
    ap.add_argument("--selftest", action="store_true")
    args = ap.parse_args()
    if args.selftest:
        print("\n".join(selftest()))
        return
    values = build_values(args.data)
    print("prices: %d daily bars %s -> %s" % (len(values), values.index[0].date(), values.index[-1].date()))
    last_month = values.index[-1].to_period("M")
    if args.rates_csv:
        rates, label = load_rates_csv(args.rates_csv), "your csv file"
    else:
        print("downloading interest rates from FRED ...")
        rates, label = get_rates(last_month)
    last_rate = min(rates[c].dropna().index[-1] for c in CCY)
    note = ""
    if last_rate < last_month:
        values = values[values.index.to_period("M") <= last_rate]
        note = " (rates end %s, so the test ends there)" % last_rate
    res = run(values, rates)
    if len(res["months"]) < 12:
        sys.exit("only %d usable months - check the data and rates" % len(res["months"]))
    lines = report(res, rates, label, note)
    print("\n".join(lines))
    with open("carry_trend_report.txt", "w", encoding="utf-8") as fh:
        fh.write("\n".join(lines))
    print("\nSaved carry_trend_report.txt")


if __name__ == "__main__":
    main()
