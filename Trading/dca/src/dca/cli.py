"""Command line.

  dca now                  # what to do with this month's payment
  dca report [--quick]     # the full study against plain DCA, one page per rule (a few minutes)

Exit codes: 0 ok, 3 data error.
"""

from __future__ import annotations

import argparse
import sys


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(prog="dca", description="Beat monthly DCA into the S&P 500: this month's instruction, or the full report.")
    ap.add_argument("action", choices=["now", "report"])
    ap.add_argument("--payment", type=float, default=2000.0, help="monthly payment in dollars")
    ap.add_argument("--quick", action="store_true", help="report: skip the sensitivity table and the other markets")
    ap.add_argument("--out", default="runs")
    args = ap.parse_args(argv)

    from dca.data import load_market
    from dca.signals import features
    from dca.strategy import EXPOSURE_RECOMMENDED, RECOMMENDED, decision, exposure_decision

    try:
        market = load_market()
    except Exception as e:
        print(f"data error: {e}", file=sys.stderr)
        return 3
    if args.action == "now":
        n = decision(market, features(market), RECOMMENDED)
        print(f"{n['date']}: {n['text']}")
        print(f"  S&P 500 {n['px']:,.0f}, {n['vs_avg']:+.1%} against its {RECOMMENDED.ma}-day average ({n['avg']:,.0f}), "
              f"{n['days_in_state']} trading days {'above' if n['above'] else 'below'}")
        print(f"  10-year yield {n['y10']:.2f}% ({n['y10_rise']:+.2f} points over {RECOMMENDED.guard_days} trading days; "
              f"the guard trips above +{RECOMMENDED.guard_rise})")
        x = exposure_decision(market, features(market), EXPOSURE_RECOMMENDED)
        print(f"  account-sized variant (trend {EXPOSURE_RECOMMENDED.up:g} / {EXPOSURE_RECOMMENDED.down:g}, it sells): {x['text']}")
        return 0
    from dca.report import build_payload, summary_md, write_report

    print("running every policy over every start month (a few minutes) ...")
    payload = build_payload(RECOMMENDED, payment=args.payment, quick=args.quick)
    pages = None
    if not args.quick:
        from dca.pages import build_pages

        print("one page per rule (about 45 simulations on every core) ...")
        pages = build_pages()
    run_dir = write_report(payload, args.out, pages=pages)
    print(summary_md(payload))
    print(f"run: {run_dir}\nreport: {run_dir / 'report.html'}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
