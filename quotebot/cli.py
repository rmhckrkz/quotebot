"""Command line entry point for testing the engine without Teams.

python -m quotebot.cli --request samples/requests/x.yaml --quote samples/quotes/y.pdf \
    --margin 15 --mode markup --out out/report.xlsx
"""
from __future__ import annotations

import argparse
from datetime import date
from decimal import Decimal

from .matcher import check
from .normalize import parse_date
from .parsers import read_quote
from .pricing import MarginRules, build_estimate, totals
from .report import write_report
from .requests import load_request


def main(argv=None):
    ap = argparse.ArgumentParser(description="Check a vendor quote against a client request")
    ap.add_argument("--request", required=True)
    ap.add_argument("--quote", required=True)
    ap.add_argument("--margin", type=Decimal, default=Decimal("15"))
    ap.add_argument("--mode", choices=["markup", "margin"], default="markup")
    ap.add_argument("--rounding", choices=["cent", "whole", "up_whole"], default="cent")
    ap.add_argument("--today", help="check date (YYYY-MM-DD), default today")
    ap.add_argument("--out", required=True)
    a = ap.parse_args(argv)

    today = parse_date(a.today) if a.today else date.today()
    req, quote = load_request(a.request), read_quote(a.quote)
    res = check(req, quote, today=today)
    rules = MarginRules(default_pct=a.margin, mode=a.mode, rounding=a.rounding)
    est = build_estimate(res, rules)
    write_report(a.out, res, est, rules, today=today)
    t = totals(est)
    print(f"{req.rfq_id}: {res.status} | {len(res.blocking)} decisions | "
          f"cost {t['cost']:,.2f} -> price {t['subtotal']:,.2f} + VAT {t['vat']:,.2f} = {t['total']:,.2f} SAR")
    for i in res.blocking:
        print("  -", i.message)
    print("Report:", a.out)


if __name__ == "__main__":
    main()
