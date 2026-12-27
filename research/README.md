# research/ - does any setup have an edge?

edge_lab.py   tests the bot's own logic against a stricter candidate and random controls (5 pairs)
edge_hunt.py  hunts across 12 pairs and 9 mechanisms (trend pullback, London breakout, stop-run fade,
              RSI(2), hour drift, double top, head and shoulders, support/resistance) with a strict
              pass/fail gate and a combined-portfolio view

Run from the repo root (PowerShell):

    pip install pandas numpy
    $env:TWELVEDATA_API_KEY = "your_key"        # never commit keys
    python research\edge_hunt.py --selftest
    python research\edge_hunt.py --chunks 8

Rule: read the report, do not tweak rules until something passes.
Outputs (edge_hunt_report.txt, edge_hunt_trades.csv, hunt_data/) are git-ignored.
