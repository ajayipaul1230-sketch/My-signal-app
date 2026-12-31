# Research log - does any setup have an edge?

Written Dec 2026. Short version: no. Nothing tested beat spreads on about 6 years of data.

## Data and method
- TwelveData H1 candles, 12 instruments: EURUSD GBPUSD AUDUSD NZDUSD USDJPY USDCAD USDCHF EURJPY GBPJPY EURGBP
  AUDJPY XAUUSD, Dec 2020 to Dec 2026 (about 40,000 bars each). 4h and daily charts are resampled from the same data.
- Spreads are modelled; stops and targets are checked on candle highs and lows; if one candle touches both, the
  stop counts first. Signals use only information available when they fire (no look-ahead; tested).
- Rules were fixed in advance and not tuned. Every mechanism is compared with random entries.
- Gate for PASS: N >= 150, net expectancy >= +0.05R per trade, t-stat (clustered by week) >= 2.5, positive on the
  last 30% of the data, positive in both halves, positive on at least 60% of pairs.
- The tools were self-tested on synthetic markets: no false passes on random data, and planted edges are found.

## Results
1. The bot's own logic (EMA 20/50 cross or supply/demand touch, 5 pairs, 33,290 signals): -0.12R per trade
   (t = -11.5). TP hit 35.2% against 40.4% needed; random entries hit 35.7%. Negative in both halves, on every pair,
   every hour and at every TP level from 0.5R to 3R. No edge.
2. H1, 12 pairs, 9 mechanisms (trend pullback, London breakout, stop-run fade, RSI(2), hour-of-day drift, double
   top/bottom, head and shoulders, support/resistance bounce, random control): every one fails. Net -0.06R to
   -0.18R per trade. Before spreads they are at or below zero (hour drift +0.016R, far below the ~0.09R spread).
3. 4h and daily charts (same mechanisms plus a 20-bar trend breakout): every one fails. The only positive-looking
   result, daily double top/bottom at +0.08R, has 156 trades, t = 1.1 and a negative test period: treated as luck.
4. Support/resistance "room to target" as a filter on other setups: does not help (-0.03R, t = -2.1 on H1).
5. Carry plus trend (monthly, 8 currencies): see results/carry_trend_report.txt.

## What this means
- Signal count is not the goal. Without an edge every extra trade just pays the spread again.
- A TP that rarely hits is a symptom of entries that carry no information, not of the TP level.
- Do not trade the bot's alerts with real money. If the bot is kept running, keep it on alerts/demo only.
- Any new idea must be tested the same way, on data it was not designed on, before it gets any real money.

## How to rerun
    pip install pandas numpy
    python research\edge_hunt.py --selftest
    python research\edge_hunt.py --chunks 8        # needs $env:TWELVEDATA_API_KEY, downloads into hunt_data
    python research\edge_hunt.py --tf 1d           # or --tf 4h, reuses hunt_data
    python research\carry_trend.py                 # reuses hunt_data, downloads rates from FRED
Never commit API keys. Reports and downloaded data are in .gitignore except the text reports in results/.

## Carry plus trend (monthly, 8 currencies, Jun 2021 - Jan 2026)
Carry +1.5% a year, Sharpe 0.23, t 0.5: not proven (luck alone reaches Sharpe 0.78). Trend -1.8%: no edge. Carry+trend +0.5%: not proven. Nearly all of carry's gain came in 2024 (+8.5%); the other years sum to about -1.3%. 56 months is too short to prove anything either way.

