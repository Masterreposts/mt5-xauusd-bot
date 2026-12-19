"""Bar-by-bar backtest engine for the mt5bot strategies.

Rules that keep the result honest:

* A signal made on bar *i* is filled at the open of bar *i + 1*. No same-bar fill.
* The spread is paid on entry and on exit.
* When a bar touches both the stop and the target, the stop is assumed to fill
  first. That is the pessimistic case.
* Commission is charged per lot per side.
* One position at a time per strategy, so the numbers show the strategy edge,
  not the effect of stacking trades.

Gold contract size is 100 ounces, so 1.00 price move on 1.00 lot is 100 USD.
"""
import logging
from dataclasses import dataclass, field
from typing import Dict, Any, List, Optional

import numpy as np
import pandas as pd

logger = logging.getLogger(__name__)

CONTRACT_SIZE = 100.0  # ounces per lot for XAUUSD / GC


@dataclass
class BacktestConfig:
    initial_balance: float = 10_000.0
    lot: float = 0.01
    spread: float = 0.20          # USD between bid and ask, typical gold retail
    commission_per_lot: float = 7.0  # USD per lot, round turn
    slippage: float = 0.05        # USD on entry and exit
    max_hold_bars: int = 72       # time stop, in bars
    lookback: int = 300           # bars given to the strategy on each call
    warmup: int = 120             # bars skipped before the first signal
    risk_fraction: Optional[float] = None  # size by risk instead of fixed lot
    points_per_pip: float = 0.10  # 1 pip = 0.10 USD on gold


@dataclass
class Trade:
    side: str
    entry_time: Any
    entry_price: float
    exit_time: Any
    exit_price: float
    lots: float
    profit: float
    reason: str
    bars_held: int


def _stats(trades: List[Trade], config: BacktestConfig, equity: List[float]) -> Dict[str, Any]:
    profits = np.array([t.profit for t in trades], dtype=float) if trades else np.array([])
    wins = profits[profits > 0]
    losses = profits[profits < 0]
    net = float(profits.sum()) if len(profits) else 0.0
    gross_win = float(wins.sum()) if len(wins) else 0.0
    gross_loss = float(-losses.sum()) if len(losses) else 0.0
    profit_factor = (gross_win / gross_loss) if gross_loss > 0 else (float("inf") if gross_win > 0 else 0.0)

    peak = config.initial_balance
    max_dd = 0.0
    for value in equity:
        peak = max(peak, value)
        max_dd = max(max_dd, peak - value)

    return {
        "trades": len(trades),
        "wins": int(len(wins)),
        "losses": int(len(losses)),
        "win_rate": round(100.0 * len(wins) / len(trades), 1) if trades else 0.0,
        "net_profit": round(net, 2),
        "return_pct": round(100.0 * net / config.initial_balance, 2),
        "gross_profit": round(gross_win, 2),
        "gross_loss": round(gross_loss, 2),
        "profit_factor": round(profit_factor, 2) if profit_factor != float("inf") else 99.99,
        "avg_win": round(float(wins.mean()), 2) if len(wins) else 0.0,
        "avg_loss": round(float(losses.mean()), 2) if len(losses) else 0.0,
        "expectancy": round(net / len(trades), 2) if trades else 0.0,
        "max_drawdown": round(max_dd, 2),
        "max_drawdown_pct": round(100.0 * max_dd / config.initial_balance, 2),
        "final_balance": round(config.initial_balance + net, 2),
    }


def _lot_size(strategy, signal: str, entry: float, stop: Optional[float],
              balance: float, config: BacktestConfig) -> float:
    if not config.risk_fraction or not stop or stop == entry:
        return config.lot
    risk_money = balance * config.risk_fraction
    per_lot = abs(entry - stop) * CONTRACT_SIZE
    if per_lot <= 0:
        return config.lot
    lots = risk_money / per_lot
    return max(0.01, round(lots, 2))


def _close_price(side: str, raw: float, config: BacktestConfig) -> float:
    """Exit through the spread: a buy sells at bid, a sell buys at ask."""
    half = config.spread / 2.0
    if side == "BUY":
        return raw - half - config.slippage
    return raw + half + config.slippage


def _entry_price(side: str, raw: float, config: BacktestConfig) -> float:
    half = config.spread / 2.0
    if side == "BUY":
        return raw + half + config.slippage
    return raw - half - config.slippage


def run_strategy(strategy, data: pd.DataFrame, config: BacktestConfig = None) -> Dict[str, Any]:
    """Run one strategy over one data frame. Returns stats plus the trade list."""
    config = config or BacktestConfig()
    if len(data) < config.warmup + 10:
        return {"strategy": getattr(strategy, "name", "unknown"), "error": "not enough bars",
                "trades": 0, "net_profit": 0.0}

    # Signal cooldown is a live throttle; it must not hide bars in a replay.
    if hasattr(strategy, "last_signal_time"):
        strategy.last_signal_time = 0

    trades: List[Trade] = []
    equity: List[float] = []
    balance = config.initial_balance
    open_trade: Optional[Dict[str, Any]] = None

    start = max(config.warmup, strategy.get_minimum_bars() + 2)
    for i in range(start, len(data) - 1):
        bar = data.iloc[i]
        nxt = data.iloc[i + 1]

        if open_trade:
            side = open_trade["side"]
            bars_held = i - open_trade["index"]
            hit_sl = hit_tp = False

            if side == "BUY":
                hit_sl = bar["low"] <= open_trade["sl"]
                hit_tp = bar["high"] >= open_trade["tp"]
            else:
                hit_sl = bar["high"] >= open_trade["sl"]
                hit_tp = bar["low"] <= open_trade["tp"]

            exit_raw = None
            reason = ""
            if hit_sl:  # pessimistic: stop first when both are touched
                exit_raw, reason = open_trade["sl"], "stop_loss"
            elif hit_tp:
                exit_raw, reason = open_trade["tp"], "take_profit"
            elif bars_held >= config.max_hold_bars:
                exit_raw, reason = bar["close"], "time_stop"

            if exit_raw is not None:
                exit_price = _close_price(side, exit_raw, config)
                direction = 1.0 if side == "BUY" else -1.0
                gross = (exit_price - open_trade["entry"]) * direction * CONTRACT_SIZE * open_trade["lots"]
                cost = config.commission_per_lot * open_trade["lots"]
                profit = gross - cost
                balance += profit
                trades.append(Trade(
                    side=side, entry_time=open_trade["time"], entry_price=round(open_trade["entry"], 2),
                    exit_time=data.index[i], exit_price=round(exit_price, 2),
                    lots=open_trade["lots"], profit=round(profit, 2), reason=reason,
                    bars_held=bars_held,
                ))
                open_trade = None
            else:
                equity.append(balance)
                continue

        if open_trade is None:
            window = data.iloc[max(0, i - config.lookback): i + 1].copy()
            strategy.last_signal_time = 0
            try:
                signal = strategy.get_signal(window)
            except Exception as exc:
                logger.debug("strategy error at %s: %s", data.index[i], exc)
                signal = None

            if signal in ("BUY", "SELL"):
                try:
                    stop = strategy.get_stop_loss(window, signal, nxt["open"])
                    target = strategy.get_take_profit(window, signal, nxt["open"])
                except Exception:
                    stop = target = None

                if stop and target and float(stop) > 0 and float(target) > 0:
                    entry = _entry_price(signal, float(nxt["open"]), config)
                    lots = _lot_size(strategy, signal, entry, float(stop), balance, config)
                    if (signal == "BUY" and float(stop) < entry) or (signal == "SELL" and float(stop) > entry):
                        open_trade = {"side": signal, "entry": entry, "sl": float(stop),
                                      "tp": float(target), "lots": lots, "time": data.index[i + 1],
                                      "index": i + 1}

        equity.append(balance)

    result = {"strategy": getattr(strategy, "name", "unknown"), "symbol": str(data.index.name or "XAUUSD")}
    result.update(_stats(trades, config, equity))
    result["bars"] = len(data)
    result["from"] = str(data.index[0])
    result["to"] = str(data.index[-1])
    result["trade_list"] = trades
    return result
