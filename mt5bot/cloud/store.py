"""Small SQLite store for the cloud orchestrator.

Tables:
    kv        key/value settings and runtime state
    signals   every decision the orchestrator made
    trades    closed trades reported by the bridge
    weights   learned strategy weight and score
    attribution  ticket -> the strategies that voted for that order
"""
import json
import os
import sqlite3
import threading
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Dict, List, Optional

DB_PATH = Path(os.getenv("STATE_DB", "/data/state.db"))


class Store:
    def __init__(self, path: Path = None):
        self.path = Path(path or DB_PATH)
        self.path.parent.mkdir(parents=True, exist_ok=True)
        self._lock = threading.Lock()
        self._init()

    def _connect(self):
        conn = sqlite3.connect(self.path, timeout=15)
        conn.row_factory = sqlite3.Row
        return conn

    def _init(self):
        with self._lock, self._connect() as conn:
            conn.executescript("""
            CREATE TABLE IF NOT EXISTS kv (key TEXT PRIMARY KEY, value TEXT);
            CREATE TABLE IF NOT EXISTS signals (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                ts TEXT, symbol TEXT, action TEXT, confidence REAL,
                lots REAL, sl REAL, tp REAL, payload TEXT);
            CREATE TABLE IF NOT EXISTS trades (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                ts TEXT, ticket INTEGER, symbol TEXT, strategy TEXT,
                side TEXT, lots REAL, profit REAL, reason TEXT);
            CREATE TABLE IF NOT EXISTS weights (
                strategy TEXT PRIMARY KEY, weight REAL, wins INTEGER, losses INTEGER,
                net REAL, updated TEXT);
            CREATE TABLE IF NOT EXISTS attribution (
                ticket INTEGER PRIMARY KEY, strategies TEXT, ts TEXT);
            """)

    # ------------------------------------------------------------------- kv
    def get(self, key: str, default: Any = None) -> Any:
        with self._lock, self._connect() as conn:
            row = conn.execute("SELECT value FROM kv WHERE key=?", (key,)).fetchone()
        if row is None:
            return default
        try:
            return json.loads(row["value"])
        except json.JSONDecodeError:
            return row["value"]

    def set(self, key: str, value: Any) -> None:
        with self._lock, self._connect() as conn:
            conn.execute("INSERT INTO kv(key, value) VALUES(?, ?) "
                         "ON CONFLICT(key) DO UPDATE SET value=excluded.value",
                         (key, json.dumps(value)))

    # ------------------------------------------------------------------- signals
    def add_signal(self, symbol: str, action: str, confidence: float,
                   lots: float, sl: Optional[float], tp: Optional[float],
                   payload: Dict[str, Any]) -> None:
        with self._lock, self._connect() as conn:
            conn.execute(
                "INSERT INTO signals(ts, symbol, action, confidence, lots, sl, tp, payload) "
                "VALUES(?,?,?,?,?,?,?,?)",
                (datetime.now(timezone.utc).isoformat(), symbol, action, confidence, lots,
                 sl, tp, json.dumps(payload)))
            conn.execute("DELETE FROM signals WHERE id NOT IN "
                         "(SELECT id FROM signals ORDER BY id DESC LIMIT 500)")

    def last_signal(self) -> Optional[Dict[str, Any]]:
        with self._lock, self._connect() as conn:
            row = conn.execute("SELECT * FROM signals ORDER BY id DESC LIMIT 1").fetchone()
        if not row:
            return None
        out = dict(row)
        out["payload"] = json.loads(out["payload"] or "{}")
        return out

    # ------------------------------------------------------------------- trades
    def add_trade(self, trade: Dict[str, Any]) -> None:
        with self._lock, self._connect() as conn:
            conn.execute(
                "INSERT INTO trades(ts, ticket, symbol, strategy, side, lots, profit, reason) "
                "VALUES(?,?,?,?,?,?,?,?)",
                (datetime.now(timezone.utc).isoformat(), trade.get("ticket"),
                 trade.get("symbol"), trade.get("strategy"), trade.get("side"),
                 trade.get("lots"), trade.get("profit"), trade.get("reason")))

    def trades(self, limit: int = 100) -> List[Dict[str, Any]]:
        with self._lock, self._connect() as conn:
            rows = conn.execute("SELECT * FROM trades ORDER BY id DESC LIMIT ?", (limit,)).fetchall()
        return [dict(r) for r in rows]

    def trade_summary(self, since_iso: str = None) -> Dict[str, Any]:
        query = "SELECT COUNT(*) n, COALESCE(SUM(profit),0) net, " \
                "COALESCE(SUM(CASE WHEN profit>0 THEN 1 ELSE 0 END),0) wins FROM trades"
        args: tuple = ()
        if since_iso:
            query += " WHERE ts >= ?"
            args = (since_iso,)
        with self._lock, self._connect() as conn:
            row = conn.execute(query, args).fetchone()
        n = row["n"] or 0
        return {"trades": n, "net": round(row["net"] or 0, 2), "wins": row["wins"] or 0,
                "win_rate": round(100.0 * (row["wins"] or 0) / n, 1) if n else 0.0}

    # --------------------------------------------------------------- attribution
    def set_attribution(self, ticket: int, strategies: List[str]) -> None:
        """Remember which strategies voted for the order with this ticket."""
        with self._lock, self._connect() as conn:
            conn.execute(
                "INSERT INTO attribution(ticket, strategies, ts) VALUES(?,?,?) "
                "ON CONFLICT(ticket) DO UPDATE SET strategies=excluded.strategies, "
                "ts=excluded.ts",
                (int(ticket), json.dumps(list(strategies)),
                 datetime.now(timezone.utc).isoformat()))

    def pop_attribution(self, ticket: int) -> List[str]:
        """Return and forget the strategies stored for this ticket."""
        with self._lock, self._connect() as conn:
            row = conn.execute("SELECT strategies FROM attribution WHERE ticket=?",
                               (int(ticket),)).fetchone()
            conn.execute("DELETE FROM attribution WHERE ticket=?", (int(ticket),))
        if not row:
            return []
        try:
            value = json.loads(row["strategies"] or "[]")
        except json.JSONDecodeError:
            return []
        return [str(v) for v in value if v] if isinstance(value, list) else []

    # ------------------------------------------------------------------- weights
    def weights(self) -> Dict[str, float]:
        with self._lock, self._connect() as conn:
            rows = conn.execute("SELECT * FROM weights").fetchall()
        return {r["strategy"]: float(r["weight"]) for r in rows}

    def weight_rows(self) -> List[Dict[str, Any]]:
        with self._lock, self._connect() as conn:
            rows = conn.execute("SELECT * FROM weights ORDER BY weight DESC").fetchall()
        return [dict(r) for r in rows]

    def update_weight(self, strategy: str, profit: float, learning_rate: float = 0.10) -> float:
        """Move the weight toward the result of one trade, within 0.2 .. 1.0.

        A win pushes the weight up, a loss pushes it down. The step is small so
        one lucky trade cannot take over the vote.
        """
        with self._lock, self._connect() as conn:
            row = conn.execute("SELECT * FROM weights WHERE strategy=?", (strategy,)).fetchone()
            weight = float(row["weight"]) if row else 0.5
            wins = int(row["wins"]) if row else 0
            losses = int(row["losses"]) if row else 0
            net = float(row["net"]) if row else 0.0

            if profit > 0:
                wins += 1
                weight += learning_rate * (1.0 - weight)
            elif profit < 0:
                losses += 1
                weight -= learning_rate * weight
            weight = max(0.2, min(1.0, round(weight, 4)))
            net += profit

            conn.execute(
                "INSERT INTO weights(strategy, weight, wins, losses, net, updated) "
                "VALUES(?,?,?,?,?,?) ON CONFLICT(strategy) DO UPDATE SET "
                "weight=excluded.weight, wins=excluded.wins, losses=excluded.losses, "
                "net=excluded.net, updated=excluded.updated",
                (strategy, weight, wins, losses, round(net, 2),
                 datetime.now(timezone.utc).isoformat()))
        return weight

    def apply_trade(self, strategies: List[str], profit: float,
                    learning_rate: float = 0.10) -> Dict[str, float]:
        """Split one closed trade across the strategies that voted for it.

        The profit is shared in proportion to the current weight of each
        strategy, so the strategy with the strongest vote learns the most.
        """
        names = [n for n in dict.fromkeys(strategies) if n]
        if not names:
            return {}
        current = self.weights()
        shares = {n: max(0.05, current.get(n, 0.5)) for n in names}
        total = sum(shares.values())
        updated: Dict[str, float] = {}
        for name in names:
            part = profit * shares[name] / total if total else profit / len(names)
            updated[name] = self.update_weight(name, part, learning_rate)
        return updated
