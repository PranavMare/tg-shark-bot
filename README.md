# tg-shark-bot

Automated Telegram-to-Shark-Exchange trading agent. It listens to a Telegram signal channel, extracts TradingView chart setups using **Gemini 3.5 Flash-Lite** (`google-genai`), enforces local deterministic risk and live-price drift guardrails, and dispatches `LIMIT` OCO bracket orders (`TP/SL`) via Shark Exchange webhooks.

## Architecture

| File | Purpose |
| :--- | :--- |
| `bot.py` | Main async daemon: Telethon listener (`NewMessage` + `MessageEdited` + polling backup), reply-context `[UPDATE]` alerts, 30m stale `LIMIT` auto-cancel loop, Telegram Bot API `/status`, and Shark order dispatch. |
| `extractor.py` | Structured Pydantic vision extractor (`gemini-3.5-flash-lite`) using Stage-1 `minimal` thinking with automatic Stage-2 `medium` retry on validation failure. |
| `validator.py` | Deterministic caption pre-filter (`prefilter_caption`), reply-update classifier (`classify_reply_update`), Y-axis badge/color verification, trade geometry, SL% / R:R bounds, and chart drift checks. |
| `shark_market.py` | Fetches Shark Exchange `/v1/exchange/exchangeInfo` and `/v1/market/ticker24Hr`, snaps prices/quantities with `Decimal`, enforces `quoteAsset == "USDT"`, and checks live-price drift. |
| `shark_client.py` | HTTPS webhook client (`NEW_ORDER` and `CANCEL_ORDER` `POST` to `SHARK_WEBHOOK_URL`) with `DRY_RUN` and `ALLOWED_SYMBOLS` enforcement. |
| `state.py` | SQLite persistence (`bot_state.db` / `replay_state.db`) for message idempotency, order status tracking, per-symbol cooldowns, and `limit_cancels` scheduling. |
| `fetch_history.py` | Utility to list joined Telegram channels and download historical chart posts to `dataset/` for offline evaluation and `--replay`. |
| `tests/` | Offline `pytest` suite covering `validator.py`, `shark_market.py`, `shark_client.py`, `state.py`, and reply-context resolution (zero API calls). |

## Setup

1. **Create and activate a virtual environment:**
   ```bash
   python -m venv .venv
   # Windows (Git Bash)
   source .venv/Scripts/activate
   # Windows (PowerShell)
   .venv\Scripts\Activate.ps1
   ```
   Install dependencies (`telethon`, `google-genai`, `pydantic`, `python-dotenv`).

2. **Configure `.env`** (never commit `.env` or `*.session` files):
   ```env
   # Telegram Userbot (Telethon)
   TG_API_ID=
   TG_API_HASH=
   TG_CHANNEL_ID=

   # Telegram Control Bot
   TG_BOT_TOKEN=
   ADMIN_CHAT_ID=

   # Gemini
   GEMINI_API_KEY=

   # Shark Exchange Webhook (must be https://)
   SHARK_WEBHOOK_URL=
   SHARK_WEBHOOK_UUID=

   # Runtime & Risk Controls
   DRY_RUN=true
   APPROVAL_MODE=true
   SHARK_ORDER_TYPE=LIMIT
   SHARK_MARGIN_ASSET=INR
   RISK_PER_TRADE_USDT=0.5
   MAX_NOTIONAL_USDT=50
   MAX_TRADES_PER_DAY=5
   SYMBOL_COOLDOWN_HOURS=4
   MAX_LIVE_DRIFT_PCT=0.50
   MAX_LIVE_DRIFT_R=0.45
   ALLOWED_SYMBOLS=
   NOTIFY_SKIPPED=true
   CHANNEL_POLL_SECONDS=4
   MAX_SIGNAL_AGE_SECONDS=300
   STALE_LIMIT_CANCEL_SECONDS=1800
   ```

## Usage

- **Run live bot (unbuffered logs):**
  ```bash
  python -u bot.py
  ```
- **Replay a historical post from `dataset/manifest.json` (requires `DRY_RUN=true`):**
  ```bash
  python bot.py --replay <message_id> [--no-drift]
  ```
- **Audit Shark Exchange contract precisions & min-notional:**
  ```bash
  python shark_market.py --audit
  ```
- **Syntax check:**
  ```bash
  python -m py_compile shark_market.py shark_client.py bot.py extractor.py validator.py state.py
  ```
- **Run offline unit tests:**
  ```bash
  pytest -v
  ```

## Safety Notes

- **Secrets & state:** `.gitignore` excludes `.env`, `*.session*`, `*.db`, `dataset/`, `.venv/`, and `__pycache__/`.
- **Single-instance lock:** Do not run two Telethon scripts against `tg_reader.session` simultaneously.
- **Leverage & margin mode:** Shark webhooks use the pair's current terminal settings; configure **Isolated** margin and your target leverage in the Shark Exchange UI before trading new pairs.
