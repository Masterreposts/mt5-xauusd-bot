"""Telegram dashboard: push alerts and reply to commands.

Commands
--------
/status    balance, equity, daily result, open positions
/positions open trades
/signals   last votes and confidence
/weights   learned strategy weights
/report    closed trades of the last 7 days
/pause     stop new orders
/resume    allow new orders again
/help      this list
"""
import logging
import os
from typing import Any, Dict

import httpx

logger = logging.getLogger(__name__)


class Telegram:
    def __init__(self, token: str = None, chat_id: str = None):
        self.token = token or os.getenv("TELEGRAM_TOKEN", "")
        self.chat_id = str(chat_id or os.getenv("TELEGRAM_CHAT_ID", ""))
        self.enabled = bool(self.token and self.chat_id)

    @property
    def api(self) -> str:
        return f"https://api.telegram.org/bot{self.token}"

    def send(self, text: str, chat_id: str = None) -> bool:
        target = str(chat_id or self.chat_id)
        if not (self.token and target):
            logger.info("Telegram not configured. Message: %s", text)
            return False
        try:
            response = httpx.post(f"{self.api}/sendMessage",
                                  json={"chat_id": target, "text": text,
                                        "parse_mode": "HTML", "disable_web_page_preview": True},
                                  timeout=15)
            if response.status_code != 200:
                logger.warning("Telegram send failed: %s %s", response.status_code, response.text[:200])
                return False
            return True
        except Exception as exc:
            logger.error("Telegram send error: %s", exc)
            return False

    # ------------------------------------------------------------------ commands
    def command(self, text: str, store, extra: Dict[str, Any] = None) -> str:
        """Return the reply text for one command. No network calls here."""
        parts = (text or "").strip().split()
        if not parts:
            return "Empty command."
        cmd = parts[0].split("@")[0].lower()
        extra = extra or {}

        if cmd in ("/start", "/help"):
            return ("<b>Gold scalper dashboard</b>\n"
                    "/status - account and daily result\n"
                    "/positions - open trades\n"
                    "/signals - last strategy votes\n"
                    "/weights - learned weights\n"
                    "/report - last 7 days\n"
                    "/pause - stop new orders\n"
                    "/resume - start new orders")

        if cmd == "/status":
            account = store.get("account", {}) or {}
            positions = store.get("positions", []) or []
            paused = store.get("paused", False)
            daily = account.get("daily_realized", 0)
            return (f"<b>Status</b>\n"
                    f"Mode: {'PAUSED' if paused else 'RUNNING'}\n"
                    f"Balance: {account.get('balance', 0):.2f} {account.get('currency', 'USD')}\n"
                    f"Equity: {account.get('equity', 0):.2f}\n"
                    f"Open positions: {len(positions)}\n"
                    f"Daily realized: {daily:+.2f}\n"
                    f"Bridge: {account.get('updated', 'never')}\n"
                    f"Symbol: {account.get('symbol', '-')}")

        if cmd == "/positions":
            positions = store.get("positions", []) or []
            if not positions:
                return "No open positions."
            lines = ["<b>Open positions</b>"]
            for p in positions[:15]:
                lines.append(f"{p.get('ticket')} {p.get('type')} {p.get('volume')} @ "
                             f"{p.get('price_open')} P/L {float(p.get('profit', 0)):+.2f}")
            return "\n".join(lines)

        if cmd == "/signals":
            last = store.last_signal()
            if not last:
                return "No decision yet."
            votes = {k: v for k, v in (last["payload"].get("votes") or {}).items()
                     if not k.startswith("_")}
            body = "\n".join(f"{k}: {v}" for k, v in votes.items()) or "no votes"
            return (f"<b>Last decision</b>\n"
                    f"{last['ts']}\n"
                    f"Action: {last['action']} (confidence {last['confidence']:.2f})\n"
                    f"{body}")

        if cmd == "/weights":
            rows = store.weight_rows()
            if not rows:
                return "No weights yet. They start at 0.50."
            return "<b>Strategy weights</b>\n" + "\n".join(
                f"{r['strategy']}: {r['weight']:.2f} ({r['wins']}W/{r['losses']}L, {r['net']:+.2f})"
                for r in rows)

        if cmd == "/report":
            from datetime import datetime, timedelta, timezone
            since = (datetime.now(timezone.utc) - timedelta(days=7)).isoformat()
            summary = store.trade_summary(since)
            return (f"<b>Last 7 days</b>\n"
                    f"Closed trades: {summary['trades']}\n"
                    f"Win rate: {summary['win_rate']}%\n"
                    f"Net: {summary['net']:+.2f}")

        if cmd in ("/pause", "/stop"):
            store.set("paused", True)
            return "Paused. No new orders."

        if cmd in ("/resume", "/start_trading"):
            store.set("paused", False)
            return "Resumed. New orders allowed."

        return f"Unknown command: {cmd}. Try /help"
