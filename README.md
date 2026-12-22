# tg-shark-bot

Automated Telegram-to-Shark-Exchange trading daemon. It monitors a Telegram signal channel, extracts TradingView chart setups with **Gemini 3.5 Flash-Lite** (`google-genai`), validates every setup with deterministic geometric, risk, and live-price drift guardrails, executes `LIMIT` (or `MARKET`) OCO bracket orders (`TP/SL`) on **Shark Exchange**, tracks trade lifecycles in a WAL-mode SQLite analytics database, auto-cancels stale unfilled `LIMIT` orders after 30 minutes, and moves Stop Loss to breakeven via Shark's authenticated REST API when the channel posts `"Move SL to cost"`.

---

## End-to-End Pipeline

```text
Telegram Channel (NewMessage + MessageEdited + 4s Poll Backup)
  │
  ├─► Text-only / Photo Reply?
  │     ├─► Resolve parent signal (bot_state.db + up to 4 Telethon reply hops)
  │     ├─► Classify update: SL_TO_COST | PARTIAL_PROFIT | TARGET_DONE | SL_HIT
  │     ├─► Record event & estimated P/L in `trades` / `trade_events`
  │     ├─► Clear pending 30m cancel if TARGET_DONE or SL_HIT
  │     └─► If SL_TO_COST on EXECUTED trade ─► Shark REST API PATCH /v1/order/edit-order
  │
  └─► New Photo Signal
        1. Wait up to 20s if caption is initially empty (handles delayed admin edits)
        2. Drop stale posts older than MAX_SIGNAL_AGE_SECONDS (default 300s)
        3. Deterministic caption pre-filter (prefilter_caption) — 0 Gemini calls on skips
        4. Gemini 3.5 Flash-Lite structured vision extraction (minimal ─► medium retry)
        5. Deterministic validator (badge colors, geometry, SL% band, R:R, chart drift)
        6. Allowlist, daily cap, and per-symbol cooldown checks
        7. Shark contract precision sizing (Decimal) + live ticker24Hr drift check
        8. Webhook NEW_ORDER dispatch (or Telegram Approve/Reject if APPROVAL_MODE=true)
        9. Schedule 30m CANCEL_ORDER check (for LIMIT) & write normalized `trades` row
```

---

## Repository Structure

| File / Directory | Purpose |
| :--- | :--- |
| `bot.py` | Main async daemon: Telethon listener (`push` + `edit` + polling backup), delayed-caption wait, `--replay` mode, Telegram Bot API `/status` & alerts, 30m stale-`LIMIT` cancel loop, and Shark execution orchestration. |
| `extractor.py` | Structured Pydantic vision extractor (`gemini-3.5-flash-lite`) via `client.interactions.create`. Extracts right Y-axis colored price badges first, then maps `entry`, `stop_loss`, `take_profit`, `live_price`, and `price_basis`. |
| `validator.py` | Deterministic guardrails: `prefilter_caption`, `classify_reply_update`, `validate_signal` (color/timer cross-checks, geometry, SL%, R:R, chart drift, confidence), and dry-run payload helper. |
| `shark_market.py` | Public Shark market client (`exchangeInfo` cached 1h + `ticker24Hr`). Enforces `quoteAsset == "USDT"`, `Decimal` price/qty precision snapping, `MIN_NOTIONAL` / `LIMIT_QTY_SIZE` filters, `limitPriceVarAllowed`, and live drift checks. |
| `shark_client.py` | Shark execution & REST client: HTTPS webhook transport (`NEW_ORDER` and `CANCEL_ORDER`) plus HMAC-SHA256 authenticated REST client (`GET /v1/positions/OPEN`, `GET /v1/order/open-orders`, `PATCH /v1/order/edit-order`) for `move_sl_to_cost`. |
| `state.py` | WAL-mode SQLite persistence (`bot_state.db` / `replay_state.db`) managing `signals`, `limit_cancels`, `trades`, and `trade_events`. |
| `fetch_history.py` | Utility to list joined Telegram channels/groups and download historical image posts + `dataset/manifest.json` for offline evaluation and `--replay`. |
| `tests/` | Offline `pytest` suite (`test_validator.py`, `test_shark_market.py`, `test_shark_client.py`, `test_bot_replies.py`, `test_analytics_db.py`) with zero network/API calls. |
| `agents.md` | Project operational notes, exchange findings, and conventions for AI coding agents. |

**Local / Gitignored Runtime Files** (excluded via `.gitignore`):
- `.env` — API keys, tokens, webhook secrets, and risk configuration.
- `tg_reader.session` / `tg_reader.session-journal` — Authenticated Telethon user session.
- `bot_state.db*` / `replay_state.db*` — SQLite databases (including `-wal` and `-shm` files).
- `dataset/` — Downloaded historical posts (`dataset/manifest.json`) and live chart screenshots (`dataset/live/msg_<id>.jpg`).

---

## Configuration (`.env`)

Create a `.env` file in the project root (never commit it).

### Credentials & Endpoints

| Variable | Required | Description |
| :--- | :--- | :--- |
| `TG_API_ID` | Yes | Telegram API ID from `my.telegram.org`. |
| `TG_API_HASH` | Yes | Telegram API Hash from `my.telegram.org`. |
| `TG_CHANNEL_ID` | Yes | Numeric Telegram channel ID to monitor (leave blank when running `fetch_history.py` to list joined channels). |
| `TG_BOT_TOKEN` | Yes* | Telegram Bot API token for alerts and `/status` (`TELEGRAM_BOT_TOKEN` is also accepted as a fallback). |
| `ADMIN_CHAT_ID` | Yes | Your Telegram user/chat ID for receiving alerts and issuing `/status`. |
| `GEMINI_API_KEY` | Yes | Google Gemini API key used by `google-genai`. |
| `SHARK_WEBHOOK_URL` | Live | HTTPS webhook URL from Shark Exchange (non-`https://` URLs are rejected). |
| `SHARK_WEBHOOK_UUID` | Live | Webhook UUID token injected into `NEW_ORDER` and `CANCEL_ORDER` payloads. |
| `SHARK_API_KEY` | SL-to-cost | Shark Exchange REST API key (required for automatic `Move SL to cost`). |
| `SHARK_API_SECRET` | SL-to-cost | Shark Exchange REST API secret for HMAC-SHA256 signing. |

### Runtime & Risk Flags

| Variable | Code Default | Description |
| :--- | :--- | :--- |
| `DRY_RUN` | `true` | When not `false`, simulates orders, cancels, and SL edits without sending requests to Shark. |
| `APPROVAL_MODE` | `true` | `false` enables automatic execution; `true` sends inline Telegram `Approve` / `Reject` buttons. |
| `SHARK_ORDER_TYPE` | `LIMIT` | Order type dispatched (`LIMIT` or `MARKET`). `LIMIT` sets `price` to the chart entry and attaches OCO TP/SL. |
| `SHARK_MARGIN_ASSET` | `USDT` | Margin asset sent in webhook payloads (e.g., `INR` or `USDT`). |
| `RISK_PER_TRADE_USDT` | `5` | Target loss at stop-loss per trade in USDT (e.g., `0.5`). |
| `MAX_NOTIONAL_USDT` | `500` | Hard maximum notional cap per order in USDT (e.g., `50`). |
| `MAX_TRADES_PER_DAY` | `5` | Daily UTC order limit (`0` = unlimited). |
| `SYMBOL_COOLDOWN_HOURS` | `4` | Per-symbol cooldown between orders (`DRY_RUN_SENT`, `EXECUTED`, `PENDING_APPROVAL`). |
| `MAX_LIVE_DRIFT_PCT` | `0.50` | Max allowed % drift between chart entry and live Shark ticker (`+0.15%` extra tolerance when `price_basis == "MARK"`). |
| `MAX_LIVE_DRIFT_R` | `0.45` | Max allowed drift measured in `R` (fraction of stop distance). |
| `ALLOWED_SYMBOLS` | *(blank)* | Comma-separated symbol allowlist (e.g., `SOLUSDT,ETHUSDT`). Blank = unrestricted across eligible USDT pairs. |
| `NOTIFY_SKIPPED` | `true` | Send 1-line Telegram pings for skipped captions, old posts, and non-reply text messages. |
| `CHANNEL_POLL_SECONDS` | `4` | Backup `get_messages(limit=8)` polling interval alongside Telethon push/edit handlers. |
| `MAX_SIGNAL_AGE_SECONDS` | `300` | Ignores channel posts older than this (prevents stale trades after PC sleep/reconnect). |
| `STALE_LIMIT_CANCEL_SECONDS` | `1800` | Auto-cancel timeout (in seconds) for `LIMIT` orders (`1800` = 30m; `0` disables auto-cancel). |
| `PENDING_TTL_SECONDS` | `600` | Expiration window (seconds) for manual approvals when `APPROVAL_MODE=true`. |
| `GEMINI_TIMEOUT_S` | `60` | Timeout (seconds) per Gemini vision call. |

---

## Guardrails & Execution Details

### 1. Caption Pre-Filter (`validator.py`)
Runs before any Gemini API call to save latency and quota:
- Rejects replies (`reply_to_msg_id is not None`), empty captions, outcome/report posts (`TARGET DONE`, `TARGET HIT`, `SL HIT`, `PARTIAL PROFIT`, `PERFORMANCE REPORT`), missing direction, or ambiguous captions mentioning both `LONG` and `SHORT`.

### 2. Two-Stage Vision Extraction (`extractor.py` + `bot.py`)
- Calls `gemini-3.5-flash-lite` with `resolution="high"` and structured JSON output (`TradeSignal`).
- Prompt enforces a two-step extraction:
  1. Inventory solid right Y-axis price badges top-to-bottom (`y_axis_badges`), separating two-line `MM:SS` countdown live badges from static trade badges.
  2. Map `stop_loss` (`red`), `entry` (`grey`), `take_profit` (`green_or_teal`), and `live_price` (timer badge), while ignoring EMA/High/Low badges (`blue`, `black`, `light_grey_high_low`).
- If Stage-1 (`thinking_level="minimal"`) fails `validate_signal()`, `bot.py` automatically retries once at `thinking_level="medium"`.

### 3. Deterministic Validation (`validator.py`)
A setup is rejected to manual review unless **all** checks pass:
- `is_trade_call == true`, `is_fresh_entry == true`, `confidence == "high"`.
- Extracted `side` and normalized `symbol` match the Telegram caption.
- Exactly 1 timer badge (`orange`/`red`/`green_or_teal`), 1 `red` SL badge, 1 `grey` entry badge, and 1 `green_or_teal` TP badge; none match ignored indicator colors.
- Strict geometry (`SL < Entry < TP` for `BUY`, `SL > Entry > TP` for `SELL`).
- Bounds: `0.25% <= SL% <= 3.50%`, `1.10 <= R:R <= 2.50`, and chart drift `<= 0.35%` and `<= 0.25R`.

### 4. Exchange Sizing & Drift (`shark_market.py`)
- Blocks contracts where `quoteAsset != "USDT"` (`unsupported_quote_asset`) to avoid unit mismatches on INR-quoted pairs.
- Quantizes prices (`ROUND_HALF_UP`) to `pricePrecision` and quantity (`ROUND_DOWN`) to `quantityPrecision`.
- Sizes quantity as `min(RISK_PER_TRADE_USDT / |entry - sl|, MAX_NOTIONAL_USDT / entry)` and verifies `MIN_QTY`, `MAX_QTY`, `MIN_NOTIONAL`, and `limitPriceVarAllowed`.
- Queries `/v1/market/ticker24Hr/<SYMBOL>` for live price drift before dispatching.

---

## Automated Trade Management

### Stale `LIMIT` Auto-Cancel (30 Minutes)
- When a `LIMIT` order succeeds (`EXECUTED` or `DRY_RUN_SENT`), `bot.py` records a `PENDING` deadline in `limit_cancels` (`now + STALE_LIMIT_CANCEL_SECONDS`).
- A background task (`stale_limit_cancel_loop`, running every 30s) dispatches `{"uuid": ..., "action": "CANCEL_ORDER", "symbol": "<SYMBOL>"}` once due and sends an `[AUTO-CANCEL 30m]` Telegram ping.
- If a `TARGET_DONE` or `SL_HIT` reply arrives before the deadline, `cancel_pending_limit()` marks the row `SKIPPED_TRADE_CLOSED` so no redundant cancel fires.

### Reply Resolution & Automatic `Move SL to cost`
- When a reply arrives (text-only or screenshot reply), `_resolve_reply()` looks up `reply_to_msg_id` in `bot_state.db` and walks up to 4 Telethon reply hops (`get_reply_message()`) if needed to link it to the root trade.
- `classify_reply_update()` tags updates as `SL_TO_COST`, `PARTIAL_PROFIT`, `TARGET_DONE`, and/or `SL_HIT`.
- When `SL_TO_COST` is detected for an `EXECUTED` trade, `move_sl_to_cost()` in `shark_client.py`:
  1. Verifies an open `LONG`/`SHORT` position exists via `GET /v1/positions/OPEN`.
  2. Uses the exchange's actual `entryPrice` (snapped to `pricePrecision`).
  3. Finds the active `STOP_LOSS` order (`subType == "STOP_LOSS"`) via `GET /v1/order/open-orders`.
  4. Skips if SL is already at or tighter than cost, and aborts if current market price is already past entry.
  5. Updates `stopPrice` via `PATCH /v1/order/edit-order` and appends the result to the `[UPDATE: SL_TO_COST]` Telegram alert.

---

## Analytics SQLite Database (`bot_state.db`)

`BotState` runs SQLite in **`WAL` mode** (`PRAGMA journal_mode=WAL;`) so an external analytics website or API server can read `bot_state.db` concurrently while `bot.py` is running.

| Table | Purpose | Key Columns |
| :--- | :--- | :--- |
| `signals` | Idempotency, funnel tracking, cooldowns, and daily cap counts | `message_id`, `created_ts`, `symbol`, `side`, `status`, `reasons`, `payload_json`, `execution_note` |
| `limit_cancels` | 30-minute `LIMIT` auto-cancel queue | `message_id`, `symbol`, `cancel_after_ts`, `status`, `note` |
| `trades` | Normalized trade ledger for analytics & P/L dashboards | `message_id`, `symbol`, `side`, `order_type`, `margin_asset`, `dry_run`, `entry_price`, `stop_loss`, `take_profit`, `quantity`, `notional_usdt`, `notional_inr`, `est_risk_usdt`, `sl_pct`, `rr_target`, `chart_live_price`, `shark_live_price`, `live_drift_pct`, `live_drift_r`, `price_basis`, `confidence`, `leverage`, `shark_order_id`, `locked_margin`, `maker_fee_meta`, `taker_fee_meta`, `capped_by_max_notional`, `order_status`, `outcome`, `est_pnl_usdt`, `est_pnl_r`, `realized_pnl_usdt`, `actual_entry_price`, `actual_exit_price`, `opened_ts`, `closed_ts`, `updated_ts` |
| `trade_events` | Append-only lifecycle timeline per trade | `id`, `root_msg_id`, `reply_msg_id`, `event_ts`, `event_type` (`ORDER_PLACED`, `REPLY_UPDATE`, `SL_TO_COST_API`, `AUTO_CANCEL_30M`), `tags`, `detail`, `raw_text` |

---

## Setup & Usage

1. **Create and activate a virtual environment:**
   ```bash
   python -m venv .venv
   # Windows (Git Bash)
   source .venv/Scripts/activate
   # Windows (PowerShell)
   .venv\Scripts\Activate.ps1
   ```
   Install packages:
   ```bash
   pip install telethon google-genai pydantic python-dotenv pytest
   ```

2. **Find your Telegram channel ID & fetch sample history (optional):**
   ```bash
   # With TG_CHANNEL_ID blank in .env, lists joined channels/groups:
   python fetch_history.py
   # Once TG_CHANNEL_ID is set, downloads up to 100 image posts into dataset/:
   python fetch_history.py
   ```

3. **Run the live bot (use `-u` for unbuffered logs):**
   ```bash
   python -u bot.py
   ```
   Send `/status` to your Telegram bot at any time to view live limits, `DRY_RUN`, `APPROVAL_MODE`, daily count, and allowlist.

4. **Replay a historical post (`DRY_RUN=true` required):**
   ```bash
   python bot.py --replay <message_id> [--no-drift]
   ```

5. **Audit Shark Exchange contract precisions & min-notional:**
   ```bash
   python shark_market.py --audit
   ```

6. **Verify syntax & run offline unit tests (zero API/network calls):**
   ```bash
   python -m py_compile shark_market.py shark_client.py bot.py extractor.py validator.py state.py
   pytest -v
   ```

---

## Safety & Operational Notes

- **Never run two Telethon processes concurrently** against `tg_reader.session` (causes SQLite `database is locked` errors).
- **Secret redaction:** `bot.py` and `shark_client.py` scrub `TG_BOT_TOKEN`, `SHARK_WEBHOOK_URL`, `SHARK_WEBHOOK_UUID`, `SHARK_API_KEY`, and `SHARK_API_SECRET` from error logs and Telegram alerts.
- **Leverage & Margin Mode:** Shark webhooks execute using whatever leverage and margin mode are configured in Shark's Trade Terminal for each pair. Configure **Isolated** margin and moderate leverage (`10x–20x`) manually in Shark; `bot.py` flags `[HIGH LEV!]` in Telegram alerts whenever a filled/accepted response reports leverage `> 25x`.
