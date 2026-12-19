"""Cloud service for Fly.io: orchestrator API, state, and Telegram dashboard.

The bridge on your Windows PC pushes bars and account state here. This service
answers with one decision. It never talks to MetaTrader itself, because the
MetaTrader5 Python package runs on Windows only.

Endpoints
---------
GET  /health
POST /api/v1/decide     bars + account -> decision
POST /api/v1/opened     one new order -> remember its voting strategies
POST /api/v1/closed     one closed trade -> weights update + alert
POST /api/v1/heartbeat  account + positions snapshot
GET  /api/v1/status     current state
POST /telegram/webhook  Telegram commands
"""
import logging
import os
from datetime import datetime, timezone
from typing import Any, Dict, List, Optional

import pandas as pd
from fastapi import FastAPI, Header, HTTPException, Request
from fastapi.responses import JSONResponse

from mt5bot.cloud.orchestrator import Settings, decide
from mt5bot.cloud.store import Store
from mt5bot.cloud.telegram import Telegram

from mt5bot.strategies.ema_crossover import EMACrossoverStrategy
from mt5bot.strategies.macd_signal_cross import MACDSignalCrossStrategy
from mt5bot.strategies.bollinger_scalp import BollingerScalpStrategy
from mt5bot.strategies.momentum_breakout import MomentumBreakoutStrategy
from mt5bot.strategies.mean_reversion import MeanReversionStrategy
from mt5bot.strategies.rsi_divergence import RSIDivergenceStrategy

logging.basicConfig(level=os.getenv("LOG_LEVEL", "INFO"),
                    format="%(asctime)s %(levelname)s %(name)s %(message)s")
logger = logging.getLogger("mt5bot.cloud")

app = FastAPI(title="Gold Scalper Cloud", version="1.0")
store = Store(os.getenv("STATE_DB"))
telegram = Telegram()

BRIDGE_TOKEN = os.getenv("BRIDGE_TOKEN", "")
TELEGRAM_WEBHOOK_SECRET = os.getenv("TELEGRAM_WEBHOOK_SECRET", "")
SYMBOL = os.getenv("TRADING_SYMBOL", "XAUUSD")

settings = Settings(
    risk_per_trade=float(os.getenv("RISK_PER_TRADE", "0.005")),
    max_daily_loss=float(os.getenv("MAX_DAILY_LOSS", "0.03")),
    max_positions=int(os.getenv("MAX_POSITIONS", "3")),
    max_total_lots=float(os.getenv("MAX_TOTAL_LOTS", "0.30")),
    min_confidence=float(os.getenv("MIN_CONFIDENCE", "0.55")),
    min_atr_pct=float(os.getenv("MIN_ATR_PCT", "0.0006")),
    max_spread=float(os.getenv("MAX_SPREAD", "0.60")),
    session_start_utc=int(os.getenv("SESSION_START_UTC", "6")),
    session_end_utc=int(os.getenv("SESSION_END_UTC", "20")),
)

# Six strategies. MACD and Bollinger were the only two with a positive result
# in the 60-day 5m backtest, so they carry the most votes at the start.
STRATEGIES = [
    EMACrossoverStrategy(),
    MACDSignalCrossStrategy(),
    BollingerScalpStrategy(),
    MomentumBreakoutStrategy(),
    MeanReversionStrategy(),
    RSIDivergenceStrategy(),
]


def _check_token(token: Optional[str]):
    if BRIDGE_TOKEN and token != BRIDGE_TOKEN:
        raise HTTPException(status_code=401, detail="bad bridge token")


def _bars_to_frame(rows: List[Dict[str, Any]]) -> pd.DataFrame:
    df = pd.DataFrame(rows)
    if "time" in df.columns:
        df.index = pd.to_datetime(df["time"], unit="s", utc=True, errors="coerce")
        if df.index.isna().all():
            df.index = pd.to_datetime(df["time"], utc=True, errors="coerce")
    if "volume" not in df.columns:
        df["volume"] = 0
    df = df[["open", "high", "low", "close", "volume"]]
    df = df.apply(pd.to_numeric, errors="coerce")
    return df.dropna(subset=["open", "high", "low", "close"]).sort_index()


@app.get("/health")
def health():
    return {"status": "ok", "symbol": SYMBOL, "strategies": [s.name for s in STRATEGIES],
            "time": datetime.now(timezone.utc).isoformat()}


@app.post("/api/v1/decide")
async def api_decide(request: Request, token: Optional[str] = Header(None, alias="x-bridge-token")):
    _check_token(token)
    body = await request.json()
    rows = body.get("bars") or []
    if len(rows) < 60:
        raise HTTPException(status_code=400, detail="need at least 60 bars")

    bars = _bars_to_frame(rows)
    account = body.get("account") or {}
    account["symbol"] = body.get("symbol", SYMBOL)
    account["updated"] = datetime.now(timezone.utc).isoformat()
    positions = body.get("positions") or []

    store.set("account", account)
    store.set("positions", positions)

    decision = decide(bars, STRATEGIES, store.weights(), account, settings,
                      positions=positions, paused=bool(store.get("paused", False)))
    payload = decision.as_dict()
    store.add_signal(account["symbol"], decision.action, decision.confidence,
                     decision.lots, decision.sl, decision.tp, payload)

    if decision.action in ("BUY", "SELL"):
        telegram.send(f"<b>Order</b> {decision.action} {decision.lots} {account['symbol']} "
                      f"@ {decision.price}\nSL {decision.sl} TP {decision.tp}\n"
                      f"Confidence {decision.confidence:.2f}")
    return JSONResponse(payload)


@app.post("/api/v1/opened")
async def api_opened(request: Request, token: Optional[str] = Header(None, alias="x-bridge-token")):
    """The bridge placed an order. Remember which strategies voted for it."""
    _check_token(token)
    body = await request.json()
    ticket = body.get("ticket")
    if ticket is None:
        raise HTTPException(status_code=400, detail="ticket required")
    strategies = [str(s) for s in (body.get("strategies") or []) if s]
    store.set_attribution(int(ticket), strategies)
    logger.info("Ticket %s attributed to %s", ticket, strategies)
    return {"ok": True, "ticket": int(ticket), "strategies": strategies}


@app.post("/api/v1/closed")
async def api_closed(request: Request, token: Optional[str] = Header(None, alias="x-bridge-token")):
    _check_token(token)
    body = await request.json()
    profit = float(body.get("profit") or 0)
    ticket = body.get("ticket")

    # Strategies can come from the bridge, or from the order it reported at open.
    # Always pop the stored attribution so it does not linger. Never learn from a
    # generic label such as "orchestrator".
    raw = body.get("strategies") or []
    if isinstance(raw, str):
        raw = [raw]
    strategies = [str(s) for s in raw if s]
    stored = []
    if ticket is not None:
        try:
            stored = store.pop_attribution(int(ticket))
        except (TypeError, ValueError):
            stored = []
    if not strategies:
        strategies = stored
    if not strategies:
        single = body.get("strategy")
        if single and single not in ("orchestrator", "unknown"):
            strategies = [str(single)]

    body["strategy"] = " + ".join(strategies) if strategies else "unattributed"
    store.add_trade(body)
    weights = store.apply_trade(strategies, profit)

    lines = [f"<b>Closed</b> {body.get('side')} {body.get('symbol')} {profit:+.2f}",
             f"reason {body.get('reason', '-')}"]
    if weights:
        lines.append("strategy: " + ", ".join(weights))
        lines.extend(f"weight {name} -> {value:.2f}" for name, value in weights.items())
    else:
        lines.append("no strategy attributed, weights unchanged")
    telegram.send("\n".join(lines))
    return {"ok": True, "strategies": list(weights), "weights": weights}


@app.post("/api/v1/heartbeat")
async def api_heartbeat(request: Request, token: Optional[str] = Header(None, alias="x-bridge-token")):
    _check_token(token)
    body = await request.json()
    account = body.get("account") or {}
    account["updated"] = datetime.now(timezone.utc).isoformat()
    if body.get("symbol"):
        account["symbol"] = body["symbol"]
    store.set("account", account)
    store.set("positions", body.get("positions") or [])
    return {"ok": True}


@app.get("/api/v1/status")
def api_status(token: Optional[str] = Header(None, alias="x-bridge-token")):
    _check_token(token)
    return {"account": store.get("account", {}), "positions": store.get("positions", []),
            "paused": bool(store.get("paused", False)),
            "weights": store.weights(), "last_signal": store.last_signal(),
            "summary": store.trade_summary()}


@app.post("/telegram/webhook")
async def telegram_webhook(request: Request):
    if TELEGRAM_WEBHOOK_SECRET:
        if request.headers.get("x-telegram-bot-api-secret-token") != TELEGRAM_WEBHOOK_SECRET:
            raise HTTPException(status_code=401, detail="bad secret")
    update = await request.json()
    message = update.get("message") or update.get("edited_message") or {}
    text = message.get("text") or ""
    chat_id = str((message.get("chat") or {}).get("id") or "")
    if not text or not chat_id:
        return {"ok": True}
    reply = telegram.command(text, store)
    telegram.send(reply, chat_id=chat_id)
    return {"ok": True}
