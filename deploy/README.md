# Run the bot on Fly.io

## Why the MT5 terminal cannot live on Fly

The `MetaTrader5` Python package talks to a Windows desktop program. It does not
work on Linux. Exness also needs the terminal logged in with your account.
So the cloud cannot hold the MT5 connection.

The split that works:

| Where | What runs |
| --- | --- |
| Fly.io (Linux) | Orchestrator, learned weights, state, Telegram dashboard |
| Your Windows PC (or a Windows VPS) | MT5 terminal + Exness login + `mt5bot.bridge.mt5_bridge` |

The bridge reads bars from your terminal, sends them to the cloud, and places
the order that comes back. Your password stays on your PC.

## 1. Deploy the cloud part

```bash
cd repos/mt5-xauusd-bot
fly launch --no-deploy --copy-config --config deploy/fly.toml
fly volumes create gold_state --size 1 --region fra
fly secrets set BRIDGE_TOKEN=$(openssl rand -hex 24)
fly secrets set TELEGRAM_TOKEN=123456:ABC...
fly secrets set TELEGRAM_CHAT_ID=123456789
fly deploy
```

`deploy/Dockerfile` builds from the repository root, so run `fly` from there.
Change `app` and `primary_region` in `deploy/fly.toml` first.

Check it:

```bash
curl https://<your-app>.fly.dev/health
```

## 2. Create the Telegram bot

1. Talk to `@BotFather`, send `/newbot`, keep the token.
2. Send any message to your new bot.
3. Open `https://api.telegram.org/bot<TOKEN>/getUpdates` and copy
   `message.chat.id` into `TELEGRAM_CHAT_ID`.
4. Point Telegram at the app:

```bash
curl -F "url=https://<your-app>.fly.dev/telegram/webhook" \
  "https://api.telegram.org/bot<TOKEN>/setWebhook"
```

## 3. Run the bridge on Windows

```bat
py -3 -m venv venv
venv\Scripts\activate
pip install -r requirements.txt
set CLOUD_URL=https://<your-app>.fly.dev
set BRIDGE_TOKEN=<the same token>
set SYMBOL=XAUUSDm
set TIMEFRAME=M5
set BRIDGE_DRY_RUN=1
py -3 -m mt5bot.bridge.mt5_bridge
```

`BRIDGE_DRY_RUN=1` logs the decisions and sends no order. Run it that way for a
few days. Then remove the variable and start with the smallest lot on a demo
account.

`SYMBOL` must match the name in your Exness Market Watch. Some servers use
`XAUUSDm` or `XAUUSD.s`.

## 4. Telegram commands

`/status` `/positions` `/signals` `/weights` `/report` `/pause` `/resume`

## Secrets and cost

- Fly shared-cpu-1x with 512 MB is enough. The free allowance may cover it.
- Keep `min_machines_running = 1` if you want the Telegram webhook to answer
  at once; set it to `0` to save money and accept a cold start.
- `BRIDGE_TOKEN` must be identical on both sides. If it is empty on the cloud,
  the API is open to anyone.
