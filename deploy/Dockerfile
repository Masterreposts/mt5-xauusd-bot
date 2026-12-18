FROM python:3.11-slim

ENV PYTHONUNBUFFERED=1 \
    PYTHONDONTWRITEBYTECODE=1 \
    STATE_DB=/data/state.db

WORKDIR /app

COPY requirements-cloud.txt .
RUN pip install --no-cache-dir -r requirements-cloud.txt

COPY mt5bot ./mt5bot

# The bridge and trade_manager import MetaTrader5, which is Windows only.
# The cloud service never imports them.
RUN python -c "import mt5bot.cloud.app" || true

EXPOSE 8080

CMD ["uvicorn", "mt5bot.cloud.app:app", "--host", "0.0.0.0", "--port", "8080", "--proxy-headers"]
