"""Market data for the offline backtest.

Two sources:

* ``load_csv`` reads a file with a time column and open/high/low/close columns.
* ``fetch_yahoo`` downloads gold history from the public Yahoo chart feed.
  ``GC=F`` is COMEX gold futures and tracks XAUUSD closely; it is not a tick
  copy of a broker feed.

Everything is cached under ``data/backtest`` so a run can be repeated offline.
"""
import json
import logging
import urllib.parse
import urllib.request
from pathlib import Path
from typing import Optional

import pandas as pd

from mt5bot.paths import BACKTEST_DIR, ensure_dir

logger = logging.getLogger(__name__)

YAHOO_URL = "https://query1.finance.yahoo.com/v8/finance/chart/{symbol}?interval={interval}&range={range_}"


def _guess_date_format(values) -> str:
    """Yahoo gives epoch seconds; broker CSV exports give text dates."""
    try:
        first = float(values[0])
        return "epoch"
    except (TypeError, ValueError):
        return "text"


def frame_from_yahoo(payload: dict) -> pd.DataFrame:
    result = payload["chart"]["result"][0]
    stamps = result["timestamp"]
    quote = result["indicators"]["quote"][0]
    df = pd.DataFrame({
        "open": quote["open"],
        "high": quote["high"],
        "low": quote["low"],
        "close": quote["close"],
        "volume": quote.get("volume") or [0] * len(stamps),
    })
    df.index = pd.to_datetime(stamps, unit="s", utc=True)
    df = df.dropna(subset=["open", "high", "low", "close"])
    df = df[~df.index.duplicated(keep="first")].sort_index()
    return df


def fetch_yahoo(symbol: str = "GC=F", interval: str = "5m", range_: str = "60d",
                use_cache: bool = True) -> pd.DataFrame:
    """Download bars and cache them as CSV."""
    ensure_dir(BACKTEST_DIR)
    safe = symbol.replace("=", "_").replace("/", "_")
    cache = BACKTEST_DIR / f"{safe}_{interval}_{range_}.csv"
    if use_cache and cache.exists() and cache.stat().st_size > 1000:
        return load_csv(cache)

    url = YAHOO_URL.format(symbol=urllib.parse.quote(symbol), interval=interval, range_=range_)
    request = urllib.request.Request(url, headers={"User-Agent": "Mozilla/5.0"})
    with urllib.request.urlopen(request, timeout=60) as response:
        payload = json.loads(response.read().decode("utf-8"))

    if not payload.get("chart", {}).get("result"):
        raise RuntimeError(f"No data for {symbol} {interval} {range_}: {payload.get('chart', {}).get('error')}")

    df = frame_from_yahoo(payload)
    if len(df) == 0:
        raise RuntimeError(f"Empty history for {symbol} {interval} {range_}")
    df.to_csv(cache, index_label="time")
    logger.info("Saved %s bars to %s", len(df), cache)
    return df


def load_csv(path) -> pd.DataFrame:
    """Read bars from a CSV with a time column (epoch or ISO) and OHLC columns."""
    path = Path(path)
    df = pd.read_csv(path)
    lower = {c.lower().strip(): c for c in df.columns}
    time_col = None
    for name in ("time", "date", "datetime", "timestamp", "<date>"):
        if name in lower:
            time_col = lower[name]
            break
    if time_col is None:
        time_col = df.columns[0]

    fmt = _guess_date_format(df[time_col].tolist())
    if fmt == "epoch":
        raw = df[time_col].astype(float)
        # MetaTrader exports seconds; some exports use milliseconds.
        if raw.max() > 1e11:
            raw = raw / 1000.0
        df.index = pd.to_datetime(raw, unit="s", utc=True)
    else:
        df.index = pd.to_datetime(df[time_col], utc=True, errors="coerce")

    rename = {}
    for key in ("open", "high", "low", "close", "volume", "tick_volume"):
        if key in lower:
            rename[lower[key]] = "volume" if key == "tick_volume" else key
    df = df.rename(columns=rename)

    missing = [c for c in ("open", "high", "low", "close") if c not in df.columns]
    if missing:
        raise ValueError(f"{path} is missing columns: {missing}")
    if "volume" not in df.columns:
        df["volume"] = 0

    df = df[["open", "high", "low", "close", "volume"]].apply(pd.to_numeric, errors="coerce")
    df = df.dropna().sort_index()
    df = df[~df.index.duplicated(keep="first")]
    return df
