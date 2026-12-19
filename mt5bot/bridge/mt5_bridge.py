"""Bridge between your MetaTrader 5 terminal and the cloud orchestrator.

Run this on the Windows PC that holds the MT5 terminal and the Exness login.
It does four things in a loop:

1. reads bars and account state from the local terminal,
2. sends them to the cloud service,
3. executes the answer through the normal risk layer and TradeManager,
4. reports closed trades back, so the orchestrator can learn from them.

Short test that sends nothing:

    set BRIDGE_DRY_RUN=1
    py -3 -m mt5bot.bridge.mt5_bridge

Environment
-----------
CLOUD_URL       https://your-app.fly.dev
BRIDGE_TOKEN    same value as the Fly secret
SYMBOL          XAUUSD (Exness uses XAUUSDm or XAUUSD on some servers)
TIMEFRAME       M5
LOOP_SECONDS    10
BRIDGE_DRY_RUN  1 = log decisions, send no order
"""
import logging
import os
import sys
import time
from datetime import datetime, timezone
from typing import Any, Dict, List, Optional

import httpx

from mt5bot.config import RISK_SETTINGS, TRADING_SETTINGS
from mt5bot.core.risk_manager import RiskManager
from mt5bot.core.trade_manager import TradeManager

logging.basicConfig(level=logging.INFO,
                    format="%(asctime)s %(levelname)s %(name)s %(message)s")
logger = logging.getLogger("bridge")

CLOUD_URL = os.getenv("CLOUD_URL", "").rstrip("/")
BRIDGE_TOKEN = os.getenv("BRIDGE_TOKEN", "")
SYMBOL = os.getenv("SYMBOL", TRADING_SETTINGS.get("symbol", "XAUUSD"))
TIMEFRAME = os.getenv("TIMEFRAME", TRADING_SETTINGS.get("timeframe", "M5"))
LOOP_SECONDS = float(os.getenv("LOOP_SECONDS", "10"))
DRY_RUN = os.getenv("BRIDGE_DRY_RUN", "0") in ("1", "true", "yes")
BARS = int(os.getenv("BRIDGE_BARS", "400"))


class Bridge:
    def __init__(self):
        if not CLOUD_URL:
            raise RuntimeError("CLOUD_URL is not set")
        self.headers = {"x-bridge-token": BRIDGE_TOKEN} if BRIDGE_TOKEN else {}
        self.client = httpx.Client(base_url=CLOUD_URL, headers=self.headers, timeout=30)
        self.known_tickets: Dict[int, Dict[str, Any]] = {}
        # ticket -> strategies that voted for that order (used when it closes)
        self.ticket_strategies: Dict[int, List[str]] = {}

    # ------------------------------------------------------------------ helpers
    def bars_payload(self, connector) -> Optional[List[Dict[str, Any]]]:
        frame = connector.get_market_data(SYMBOL, TIMEFRAME, BARS)
        if frame is None or len(frame) < 60:
            logger.warning("Not enough bars from MetaTrader for %s %s", SYMBOL, TIMEFRAME)
            return None
        rows = []
        for stamp, row in frame.iterrows():
            rows.append({
                "time": int(stamp.timestamp()),
                "open": float(row["open"]),
                "high": float(row["high"]),
                "low": float(row["low"]),
                "close": float(row["close"]),
                "volume": float(row.get("volume", 0) or 0),
            })
        return rows

    def account_payload(self, connector, risk: RiskManager) -> Dict[str, Any]:
        info = connector.get_account_info() or {}
        realized = 0.0
        try:
            realized = connector.get_daily_realized_pnl(risk.daily_loss_tracker.day_start_utc()) or 0.0
        except Exception as exc:
            logger.warning("Could not read daily P/L: %s", exc)
        price = connector.get_current_price(SYMBOL) or {}
        return {
            "balance": info.get("balance", 0.0),
            "equity": info.get("equity", 0.0),
            "free_margin": info.get("free_margin", 0.0),
            "leverage": info.get("leverage", 1),
            "currency": info.get("currency", "USD"),
            "daily_realized": realized,
            "spread": price.get("spread", 0.0),
            "symbol": SYMBOL,
        }

    # ------------------------------------------------------------------ trades
    def execute(self, connector, risk: RiskManager, trade_manager: TradeManager,
                decision: Dict[str, Any]) -> None:
        action = decision.get("action")
        if action not in ("BUY", "SELL"):
            return

        volume = float(decision.get("lots") or 0)
        if volume <= 0:
            logger.info("Decision has no size; skip")
            return

        validation = risk.validate_trade(SYMBOL, action, volume,
                                         stop_loss=decision.get("sl"),
                                         take_profit=decision.get("tp"))
        if not validation["valid"]:
            logger.warning("Risk layer rejected the trade: %s", validation["errors"])
            return
        volume = validation["adjusted_volume"]

        if DRY_RUN:
            logger.info("DRY RUN: would send %s %s %s SL %s TP %s",
                        action, volume, SYMBOL, decision.get("sl"), decision.get("tp"))
            return

        result = trade_manager.place_market_order(
            SYMBOL, action, volume, stop_loss=decision.get("sl"),
            take_profit=decision.get("tp"), comment="cloud")
        if not result:
            return

        ticket = int(result["ticket"])
        strategies = [str(s) for s in (decision.get("strategies") or []) if s]
        self.ticket_strategies[ticket] = strategies
        logger.info("Order placed: %s for %s", ticket, strategies or "no strategy")
        self._report_opened(ticket, action, volume, strategies)

    def _report_opened(self, ticket: int, side: str, lots: float,
                       strategies: List[str]) -> None:
        """Tell the cloud which strategies voted for the new ticket."""
        try:
            self.client.post("/api/v1/opened",
                             json={"ticket": ticket, "symbol": SYMBOL, "side": side,
                                   "lots": lots, "strategies": strategies})
        except Exception as exc:
            logger.warning("Could not report opened ticket %s: %s", ticket, exc)

    def report_closed(self, connector, trade_manager: TradeManager, positions) -> None:
        """Send trades that disappeared from the position list."""
        current = {int(p["ticket"]): p for p in positions}
        for ticket, snapshot in list(self.known_tickets.items()):
            if ticket in current:
                continue
            profit = self._closed_profit(connector, ticket)
            strategies = self.ticket_strategies.pop(ticket, [])
            trade = {"ticket": ticket, "symbol": snapshot.get("symbol", SYMBOL),
                     "strategy": " + ".join(strategies) if strategies else None,
                     "strategies": strategies, "side": snapshot.get("type"),
                     "lots": snapshot.get("volume"), "profit": profit,
                     "reason": "closed"}
            self.client.post("/api/v1/closed", json=trade)
            logger.info("Reported closed trade %s P/L %.2f strategies %s",
                        ticket, profit, strategies or "none")
            del self.known_tickets[ticket]

        for ticket, position in current.items():
            self.known_tickets.setdefault(ticket, position)

    def _closed_profit(self, connector, ticket: int) -> float:
        try:
            import MetaTrader5 as mt5
            deals = mt5.history_deals_get(position=ticket)
            if not deals:
                return 0.0
            return round(sum(float(d.profit) + float(d.swap) + float(d.commission) for d in deals), 2)
        except Exception as exc:
            logger.warning("Could not read closed P/L for %s: %s", ticket, exc)
            return 0.0

    # ------------------------------------------------------------------ loop
    def run(self) -> None:
        from mt5bot.core.mt5_connector import MT5Connector

        connector = MT5Connector()
        if not connector.connect():
            raise SystemExit("Could not connect to MetaTrader 5. Is the terminal open?")

        trade_manager = TradeManager(connector)
        risk = RiskManager(connector, trade_manager)

        logger.info("Bridge started: %s %s -> %s (dry run: %s)",
                    SYMBOL, TIMEFRAME, CLOUD_URL, DRY_RUN)

        while True:
            try:
                bars = self.bars_payload(connector)
                positions = connector.get_positions() or []
                if not bars:
                    time.sleep(LOOP_SECONDS)
                    continue

                body = {"symbol": SYMBOL, "timeframe": TIMEFRAME, "bars": bars,
                        "account": self.account_payload(connector, risk),
                        "positions": positions}
                response = self.client.post("/api/v1/decide", json=body)
                response.raise_for_status()
                decision = response.json()
                logger.info("Decision: %s confidence %.2f %s",
                            decision.get("action"), decision.get("confidence", 0),
                            decision.get("reasons", []))

                self.execute(connector, risk, trade_manager, decision)
                self.report_closed(connector, trade_manager, positions)

            except KeyboardInterrupt:
                logger.info("Stopped by user")
                break
            except Exception as exc:
                logger.error("Loop error: %s", exc)

            time.sleep(LOOP_SECONDS)

        connector.disconnect()


def main():
    try:
        Bridge().run()
    except Exception as exc:
        logger.error("Bridge failed: %s", exc)
        sys.exit(1)


if __name__ == "__main__":
    main()
