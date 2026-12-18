"""Track realized profit and loss for the current trading day.

The tracker keeps the running realized P/L for one trading day and writes it to
disk, so a restart does not forget a loss. The day rolls over at
``DAILY_RESET_HOUR_UTC`` (default 00:00 UTC).

Two sources feed the number:

* ``sync_from_broker`` reads closed deals from MetaTrader 5 history.
* ``record_close`` adds a single closed trade, for brokers or tests where the
  history call is not available.

The tracker never thinks an open position is a loss. Only closed deals count.
"""
import json
import logging
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Dict, Any, Optional

from mt5bot.paths import STATE_DIR, ensure_dir


class DailyLossTracker:
    def __init__(self, state_file: Optional[Path] = None, reset_hour_utc: int = 0):
        self.logger = logging.getLogger(__name__)
        ensure_dir(STATE_DIR)
        self.state_file = Path(state_file) if state_file else STATE_DIR / "daily_loss.json"
        self.reset_hour_utc = int(reset_hour_utc)
        self._state = self._load()
        self._roll_if_new_day()

    # ------------------------------------------------------------------ day key
    def day_key(self, now: Optional[datetime] = None) -> str:
        """Return the trading-day label, shifted by the reset hour."""
        now = now or datetime.now(timezone.utc)
        start = now - timedelta(hours=self.reset_hour_utc)
        return start.strftime("%Y-%m-%d")

    def day_start_utc(self, now: Optional[datetime] = None) -> datetime:
        """Return the UTC datetime when the current trading day started."""
        now = now or datetime.now(timezone.utc)
        start = (now - timedelta(hours=self.reset_hour_utc)).replace(
            hour=0, minute=0, second=0, microsecond=0
        )
        return start + timedelta(hours=self.reset_hour_utc)

    # ------------------------------------------------------------------ storage
    def _load(self) -> Dict[str, Any]:
        try:
            if self.state_file.exists():
                return json.loads(self.state_file.read_text())
        except Exception as exc:  # pragma: no cover - corrupt file guard
            self.logger.error("Could not read daily loss state: %s", exc)
        return {"day": None, "realized": 0.0, "trades": 0, "wins": 0, "losses": 0,
                "start_balance": None, "closed": []}

    def _save(self) -> None:
        try:
            self.state_file.write_text(json.dumps(self._state, indent=2))
        except Exception as exc:  # pragma: no cover
            self.logger.error("Could not write daily loss state: %s", exc)

    def _roll_if_new_day(self) -> bool:
        today = self.day_key()
        if self._state.get("day") != today:
            self._state = {"day": today, "realized": 0.0, "trades": 0, "wins": 0,
                           "losses": 0, "start_balance": self._state.get("start_balance"),
                           "closed": []}
            self._save()
            return True
        return False

    # ------------------------------------------------------------------ updates
    def set_start_balance(self, balance: float) -> None:
        if not self._state.get("start_balance"):
            self._state["start_balance"] = float(balance)
            self._save()

    def record_close(self, profit: float, ticket: Optional[int] = None,
                     symbol: str = "", note: str = "") -> float:
        """Add one closed trade and return the new daily realized total."""
        self._roll_if_new_day()
        profit = float(profit)
        self._state["realized"] = round(self._state["realized"] + profit, 2)
        self._state["trades"] += 1
        if profit > 0:
            self._state["wins"] += 1
        elif profit < 0:
            self._state["losses"] += 1
        self._state["closed"].append({
            "ticket": ticket,
            "symbol": symbol,
            "profit": round(profit, 2),
            "note": note,
            "time": datetime.now(timezone.utc).isoformat(),
        })
        self._state["closed"] = self._state["closed"][-200:]
        self._save()
        return self._state["realized"]

    def sync_from_broker(self, realized_from_broker: float) -> float:
        """Take the broker total when it is more complete than the local total.

        The broker number is authoritative, but a bridge that already recorded
        a close may be ahead for a few seconds. We keep the worse (lower) of the
        two so the limit trips early, not late.
        """
        self._roll_if_new_day()
        broker = float(realized_from_broker)
        if broker < self._state["realized"]:
            self._state["realized"] = round(broker, 2)
            self._save()
        return self._state["realized"]

    # ------------------------------------------------------------------ reads
    @property
    def realized(self) -> float:
        return float(self._state.get("realized", 0.0))

    @property
    def loss(self) -> float:
        """Positive number for a losing day, zero for a winning day."""
        return max(0.0, -self.realized)

    def loss_pct(self, balance: float) -> float:
        if not balance:
            return 0.0
        return self.loss / float(balance)

    def limit_breached(self, balance: float, max_daily_loss: float) -> bool:
        return self.loss_pct(balance) >= max_daily_loss

    def snapshot(self) -> Dict[str, Any]:
        state = dict(self._state)
        state["loss"] = round(self.loss, 2)
        return state

    def reset(self) -> None:
        self._state = {"day": self.day_key(), "realized": 0.0, "trades": 0, "wins": 0,
                       "losses": 0, "start_balance": self._state.get("start_balance"),
                       "closed": []}
        self._save()
