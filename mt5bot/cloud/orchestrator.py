"""The orchestrator: it reads the market, asks every strategy, and decides.

This module has no web code and no MetaTrader import, so it is easy to test.

How the decision is made
------------------------
1. Every strategy gets the same recent bars and returns BUY, SELL or nothing.
2. Each vote is multiplied by the strategy weight. Weights start at 0.5 and
   move after every closed trade: a win raises the weight, a loss lowers it.
   This is learning from its own results, not a trained model.
3. The weighted vote gives a score between -1 and +1. The size of the score is
   the confidence.
4. A hard gate runs before any order: paused, session hours, volatility,
   spread, open-position count, exposure, and the daily realized loss.
5. Stop and target come from ATR, and the lot size comes from the risk budget.
"""
import logging
from dataclasses import dataclass, field
from datetime import datetime, timezone
from typing import Any, Dict, List, Optional

import pandas as pd

logger = logging.getLogger(__name__)

CONTRACT_SIZE = 100.0


@dataclass
class Settings:
    risk_per_trade: float = 0.005        # 0.5% of balance per trade
    max_daily_loss: float = 0.03         # block the day at 3% realized loss
    max_positions: int = 3
    max_total_lots: float = 0.30
    min_confidence: float = 0.55
    min_agreeing: int = 2
    min_atr_pct: float = 0.0006          # skip dead markets
    max_spread: float = 0.60             # USD on gold
    sl_atr: float = 1.5
    tp_atr: float = 2.5
    session_start_utc: int = 6
    session_end_utc: int = 20
    cooldown_bars: int = 2


@dataclass
class Decision:
    action: str = "HOLD"
    confidence: float = 0.0
    lots: float = 0.0
    sl: Optional[float] = None
    tp: Optional[float] = None
    reasons: List[str] = field(default_factory=list)
    votes: Dict[str, str] = field(default_factory=dict)
    price: Optional[float] = None
    strategies: List[str] = field(default_factory=list)

    def as_dict(self) -> Dict[str, Any]:
        return {"action": self.action, "confidence": round(self.confidence, 3),
                "lots": self.lots, "sl": self.sl, "tp": self.tp,
                "reasons": self.reasons, "votes": self.votes, "price": self.price,
                "strategies": self.strategies}


def _atr(bars: pd.DataFrame, period: int = 14) -> float:
    high_low = bars["high"] - bars["low"]
    high_close = (bars["high"] - bars["close"].shift()).abs()
    low_close = (bars["low"] - bars["close"].shift()).abs()
    tr = pd.concat([high_low, high_close, low_close], axis=1).max(axis=1)
    value = tr.rolling(period).mean().iloc[-1]
    return float(value) if pd.notna(value) else 0.0


def decide(bars: pd.DataFrame, strategies: List[Any], weights: Dict[str, float],
           account: Dict[str, Any], settings: Settings = None,
           positions: Optional[List[Dict[str, Any]]] = None,
           paused: bool = False, now: Optional[datetime] = None) -> Decision:
    """Turn bars into one order decision."""
    settings = settings or Settings()
    positions = positions or []
    now = now or datetime.now(timezone.utc)
    result = Decision()

    if bars is None or len(bars) < 60:
        result.reasons.append("not enough bars")
        return result

    price = float(bars["close"].iloc[-1])
    result.price = round(price, 2)
    atr = _atr(bars)
    atr_pct = atr / price if price else 0.0
    result.votes["_atr"] = round(atr, 2)
    result.votes["_atr_pct"] = round(atr_pct, 5)

    # ---------------------------------------------------------------- votes
    score = 0.0
    total_weight = 0.0
    buys, sells = 0, 0
    buyers: List[str] = []
    sellers: List[str] = []
    for strategy in strategies:
        name = getattr(strategy, "name", type(strategy).__name__)
        weight = float(weights.get(name, 0.5))
        try:
            window = bars.iloc[-300:].copy()
            if hasattr(strategy, "last_signal_time"):
                strategy.last_signal_time = 0
            signal = strategy.get_signal(window)
        except Exception as exc:
            logger.warning("strategy %s failed: %s", name, exc)
            signal = None

        result.votes[name] = signal or "flat"
        if signal == "BUY":
            score += weight
            buys += 1
            buyers.append(name)
        elif signal == "SELL":
            score -= weight
            sells += 1
            sellers.append(name)
        total_weight += weight
    result.votes["_buys"] = buys
    result.votes["_sells"] = sells

    if total_weight == 0:
        result.reasons.append("no strategy weights")
        return result

    net_score = score / total_weight
    result.confidence = abs(net_score)
    direction = "BUY" if net_score > 0 else "SELL"
    agreeing = buys if direction == "BUY" else sells
    result.strategies = buyers if direction == "BUY" else sellers

    # ---------------------------------------------------------------- gates
    gates = []
    if paused:
        gates.append("paused by operator")

    hour = now.hour
    if settings.session_start_utc <= settings.session_end_utc:
        in_session = settings.session_start_utc <= hour < settings.session_end_utc
    else:
        in_session = hour >= settings.session_start_utc or hour < settings.session_end_utc
    if not in_session:
        gates.append(f"outside session {settings.session_start_utc:02d}-{settings.session_end_utc:02d} UTC")

    if now.weekday() >= 5:
        gates.append("weekend")

    if atr_pct < settings.min_atr_pct:
        gates.append(f"low volatility (ATR {atr_pct:.4%})")

    spread = float(account.get("spread") or 0)
    if spread > settings.max_spread:
        gates.append(f"spread too wide ({spread:.2f})")

    balance = float(account.get("balance") or 0)
    equity = float(account.get("equity") or balance)
    if balance <= 0:
        gates.append("no balance")

    daily_realized = float(account.get("daily_realized") or 0)
    if daily_realized <= -(balance * settings.max_daily_loss):
        gates.append(f"daily loss limit reached ({daily_realized:.2f})")

    used_lots = sum(float(p.get("volume") or 0) for p in positions)
    if len(positions) >= settings.max_positions:
        gates.append(f"position cap reached ({len(positions)})")
    if used_lots >= settings.max_total_lots:
        gates.append(f"exposure cap reached ({used_lots:.2f} lots)")

    open_risk = 0.0
    for position in positions:
        stop = float(position.get("sl") or 0)
        entry = float(position.get("price_open") or 0)
        if stop > 0 and entry > 0:
            open_risk += abs(entry - stop) * CONTRACT_SIZE * float(position.get("volume") or 0)
    if balance and open_risk >= balance * settings.risk_per_trade * 3:
        gates.append(f"open risk too high ({open_risk:.2f})")

    if result.confidence < settings.min_confidence:
        gates.append(f"low confidence ({result.confidence:.2f})")
    if agreeing < settings.min_agreeing:
        gates.append(f"only {agreeing} agreeing strategy(ies)")

    if gates:
        result.action = "HOLD"
        result.reasons = gates
        return result

    # ---------------------------------------------------------------- sizing
    sl_distance = atr * settings.sl_atr
    tp_distance = atr * settings.tp_atr
    if sl_distance <= 0:
        result.reasons.append("ATR is zero")
        return result

    sl = round(price - sl_distance if direction == "BUY" else price + sl_distance, 2)
    tp = round(price + tp_distance if direction == "BUY" else price - tp_distance, 2)

    risk_money = max(balance, equity) * settings.risk_per_trade
    lots = risk_money / (sl_distance * CONTRACT_SIZE)
    lots = max(0.01, round(lots / 0.01) * 0.01)
    lots = min(lots, max(0.01, settings.max_total_lots - used_lots))

    result.action = direction
    result.lots = round(lots, 2)
    result.sl = sl
    result.tp = tp
    result.reasons = [f"weighted score {net_score:+.2f}",
                      f"{agreeing} of {len(strategies)} strategies agree",
                      f"ATR {atr:.2f}, target {settings.tp_atr}x ATR"]
    return result
