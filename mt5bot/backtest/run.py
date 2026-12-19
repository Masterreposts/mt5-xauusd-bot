"""Run every strategy on real gold history and print a score table.

Examples
--------
    python -m mt5bot.backtest.run
    python -m mt5bot.backtest.run --interval 1h --range 730d
    python -m mt5bot.backtest.run --data data/backtest/my_xauusd_m5.csv --risk 0.005

The engine needs only pandas and numpy. It never imports MetaTrader5.
"""
import argparse
import json
import logging
import sys
from datetime import datetime, timezone
from pathlib import Path

from mt5bot.backtest.data import fetch_yahoo, load_csv
from mt5bot.backtest.engine import BacktestConfig, run_strategy
from mt5bot.paths import BACKTEST_DIR, ensure_dir

from mt5bot.strategies.ema_crossover import EMACrossoverStrategy
from mt5bot.strategies.rsi_divergence import RSIDivergenceStrategy
from mt5bot.strategies.bollinger_scalp import BollingerScalpStrategy
from mt5bot.strategies.stochastic_momentum import StochasticMomentumStrategy
from mt5bot.strategies.macd_signal_cross import MACDSignalCrossStrategy
from mt5bot.strategies.aggressive_scalp import AggressiveScalpStrategy
from mt5bot.strategies.momentum_breakout import MomentumBreakoutStrategy
from mt5bot.strategies.mean_reversion import MeanReversionStrategy
from mt5bot.strategies.hft_ema_scalper import HFTEMAScalper

STRATEGIES = [
    EMACrossoverStrategy,
    RSIDivergenceStrategy,
    BollingerScalpStrategy,
    StochasticMomentumStrategy,
    MACDSignalCrossStrategy,
    AggressiveScalpStrategy,
    MomentumBreakoutStrategy,
    MeanReversionStrategy,
    HFTEMAScalper,
]

COLUMNS = ["strategy", "trades", "win_rate", "net_profit", "return_pct",
           "profit_factor", "max_drawdown", "expectancy"]


def print_table(results):
    header = f"{'strategy':<24}{'trades':>7}{'win%':>7}{'net $':>11}{'return%':>9}{'PF':>7}{'maxDD $':>10}{'avg $':>9}"
    print(header)
    print("-" * len(header))
    for row in results:
        print(f"{row['strategy']:<24}{row['trades']:>7}{row['win_rate']:>7}"
              f"{row['net_profit']:>11}{row['return_pct']:>9}{row['profit_factor']:>7}"
              f"{row['max_drawdown']:>10}{row['expectancy']:>9}")
    print("-" * len(header))


def main(argv=None):
    parser = argparse.ArgumentParser(description="Backtest the mt5bot strategies on gold history")
    parser.add_argument("--symbol", default="GC=F", help="Yahoo symbol (default GC=F)")
    parser.add_argument("--interval", default="5m", help="5m, 15m, 1h, 1d")
    parser.add_argument("--range", dest="range_", default="60d", help="60d, 730d, 5y")
    parser.add_argument("--data", help="Use a local CSV instead of a download")
    parser.add_argument("--balance", type=float, default=10_000.0)
    parser.add_argument("--lot", type=float, default=0.01)
    parser.add_argument("--spread", type=float, default=0.20)
    parser.add_argument("--commission", type=float, default=7.0)
    parser.add_argument("--max-hold", type=int, default=72)
    parser.add_argument("--risk", type=float, default=None,
                        help="Risk this share of balance per trade instead of a fixed lot")
    parser.add_argument("--strategy", help="Run one strategy by class name")
    parser.add_argument("--json", help="Write the report to this path")
    args = parser.parse_args(argv)

    logging.basicConfig(level=logging.WARNING, format="%(levelname)s %(message)s")

    if args.data:
        data = load_csv(args.data)
        source = args.data
    else:
        data = fetch_yahoo(args.symbol, args.interval, args.range_)
        source = f"{args.symbol} {args.interval} {args.range_}"

    config = BacktestConfig(
        initial_balance=args.balance,
        lot=args.lot,
        spread=args.spread,
        commission_per_lot=args.commission,
        max_hold_bars=args.max_hold,
        risk_fraction=args.risk,
    )

    classes = STRATEGIES
    if args.strategy:
        classes = [c for c in STRATEGIES if c.__name__.lower().startswith(args.strategy.lower())]
        if not classes:
            parser.error(f"unknown strategy {args.strategy}")

    print(f"Data: {source}")
    print(f"Bars: {len(data)}  from {data.index[0]}  to {data.index[-1]}")
    print(f"Costs: spread {config.spread}  commission {config.commission_per_lot}/lot  "
          f"lot {config.lot}  balance {config.initial_balance}")
    print()

    results = []
    for cls in classes:
        try:
            result = run_strategy(cls(), data, config)
        except Exception as exc:
            print(f"{cls.__name__}: failed - {exc}")
            continue
        results.append(result)

    results.sort(key=lambda r: r.get("net_profit", 0), reverse=True)
    print_table(results)

    ensure_dir(BACKTEST_DIR)
    stamp = datetime.now(timezone.utc).strftime("%Y%m%d_%H%M%S")
    out = Path(args.json) if args.json else BACKTEST_DIR / f"report_{stamp}.json"
    payload = {
        "generated": datetime.now(timezone.utc).isoformat(),
        "source": source,
        "bars": len(data),
        "first_bar": str(data.index[0]),
        "last_bar": str(data.index[-1]),
        "config": config.__dict__,
        "results": [{k: v for k, v in r.items() if k != "trade_list"} for r in results],
    }
    out.write_text(json.dumps(payload, indent=2))

    trades_path = out.with_suffix(".trades.csv")
    lines = ["strategy,side,entry_time,entry_price,exit_time,exit_price,lots,profit,reason,bars_held"]
    for r in results:
        for t in r.get("trade_list", []):
            lines.append(f"{r['strategy']},{t.side},{t.entry_time},{t.entry_price},"
                         f"{t.exit_time},{t.exit_price},{t.lots},{t.profit},{t.reason},{t.bars_held}")
    trades_path.write_text("\n".join(lines))

    print(f"\nReport: {out}")
    print(f"Trades: {trades_path}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
