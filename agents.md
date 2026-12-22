# AGENTS.md — `tg-shark-bot`

Automated AI trading agent that listens to the **Premium Crypto Club 🚀** Telegram signal channel, extracts TradingView chart setups using **Gemini 3.5 Flash-Lite**, enforces strict local risk and live-price drift guardrails, and auto-executes `LIMIT` OCO bracket orders (`TP/SL`) on **Shark Exchange** using an INR-margined futures wallet.

---

## 1. Environment & Quick Start

- **OS / Shell:** Windows (Git Bash / `MINGW64`), project root `tg-shark-bot`.
- **Virtual Environment:** `.venv` (`source .venv/Scripts/activate`).
- **Start Live Bot (always use `-u` for unbuffered logs):**
  ```bash
  python -u bot.py
  ```
- **Syntax Check & Unit Tests:**
  ```bash
  python -m py_compile shark_market.py shark_client.py bot.py extractor.py validator.py state.py
  pytest -v
  ```
- **Check Bot Status (Telegram):** Send `/status` to the configured Telegram bot to verify `DRY_RUN`, `ALLOWED_SYMBOLS`, risk/notional caps, daily limit, and cooldown.
- **Session & State Locks:** **NEVER** run two instances of `bot.py` or a separate Telethon script against `tg_reader.session` simultaneously—it causes SQLite `database is locked` errors.

---

## 2. Repository Architecture

| File | Role |
| :--- | :--- |
| `bot.py` | Main daemon. Runs Telethon listener (`push` + `edit` + 4s `poll` backup), reply-context `[UPDATE]` alerts, 30m stale `LIMIT` auto-cancel loop, caption pre-filter, Gemini extraction orchestration, Telegram bot polling (`/status`, alerts), and Shark order dispatch. |
| `extractor.py` | Google GenAI SDK (`gemini-3.5-flash-lite`) structured Pydantic vision extractor. Uses Stage-1 `minimal` reasoning with automatic Stage-2 `medium` fallback on failed validation. Handles Y-axis countdown badges (`MM:SS`), two-line live boxes, and solid trade badges vs. EMA/High/Low lines. |
| `validator.py` | Deterministic guardrails: caption pre-filter (`prefilter_caption`), reply-update classifier (`classify_reply_update`), geometry validation, R:R bounds, and live-price drift checks. |
| `shark_market.py` | Loads all 223 Shark Exchange contracts from `/v1/exchange/exchangeInfo`, fetches live prices via public `ticker24Hr`, computes precision/step rounding and sizing, enforces `quoteAsset == "USDT"`, and exposes `meta_maker_fee` / `meta_taker_fee`. |
| `shark_client.py` | Webhook HTTP transport client (`NEW_ORDER` and `CANCEL_ORDER` `POST` to `SHARK_WEBHOOK_URL` with `User-Agent: Mozilla/5.0`, `4000`-char response read). Rejects non-HTTPS URLs. |
| `state.py` | SQLite persistence (`bot_state.db` for live, `replay_state.db` for replays). Tracks processed `message_id`s, order statuses, per-symbol cooldown timestamps, and `limit_cancels` deadlines. |
| `tests/` | Offline `pytest` suite (`test_validator.py`, `test_shark_market.py`, `test_shark_client.py`, `test_bot_replies.py`) with zero API calls. |
| `.env` | Runtime config & secrets (never commit or print secret values). |
| `tg_reader.session` | Authenticated Telethon session file. |
| `dataset/` | Historical downloaded posts (`dataset/manifest.json`) and live downloaded chart images (`dataset/live/msg_<id>.jpg`). |

---

## 3. Current Live Configuration (`.env`)

### Runtime Flags
| Key | Current Value | Behavior |
| :--- | :--- | :--- |
| `DRY_RUN` | `false` | Live execution enabled. Set to `true` to simulate without HTTP POST. |
| `APPROVAL_MODE` | `false` | Auto-execute mode (no inline approve/reject buttons). |
| `SHARK_ORDER_TYPE` | `LIMIT` | Places resting `LIMIT` entries with OCO `TP/SL` (`linkType: "ORDER_TP_SL"`). |
| `SHARK_MARGIN_ASSET` | `INR` | INR-margined futures wallet (~₹5,800 INR / ~$54.72 USDT at `INR_MARGIN_USDT=106`). |
| `RISK_PER_TRADE_USDT` | `0.5` | Target SL loss per trade (~₹53). |
| `MAX_NOTIONAL_USDT` | `50` | Hard notional cap per order (~₹5,300). |
| `MAX_TRADES_PER_DAY` | `0` | `0` = **unlimited** (patched in `bot.py`: `MAX_TRADES_PER_DAY > 0 and ...`). |
| `SYMBOL_COOLDOWN_HOURS` | `4` | Anti-duplicate cooldown per symbol (other symbols still fire). |
| `MAX_LIVE_DRIFT_PCT` | `0.50` | Rejects entry if live price drifted > 0.50% from chart entry. |
| `MAX_LIVE_DRIFT_R` | `0.45` | Rejects entry if live price drifted > 0.45R from chart entry. |
| `ALLOWED_SYMBOLS` | *(blank)* | Unrestricted — all **213 eligible USDT pairs** on Shark Exchange. |
| `NOTIFY_SKIPPED` | `true` | Sends 1-line Telegram pings for `[SKIPPED]` / `[IGNORED: NO PHOTO]`. |
| `CHANNEL_POLL_SECONDS` | `4` | Backup `get_messages` poll interval alongside `NewMessage` / `MessageEdited`. |
| `MAX_SIGNAL_AGE_SECONDS` | `300` | Ignores stale posts older than 5 minutes (prevents delayed fires after PC sleep). |
| `STALE_LIMIT_CANCEL_SECONDS` | `1800` | Auto-cancels `LIMIT` orders after 30 minutes via `CANCEL_ORDER` webhook (`0` to disable). |

### Required Secret Keys (do NOT modify names or expose values)
`TG_API_ID`, `TG_API_HASH`, `TG_CHANNEL_ID`, `TELEGRAM_BOT_TOKEN` (fallback for `TG_BOT_TOKEN`), `ADMIN_CHAT_ID`, `GEMINI_API_KEY`, `SHARK_WEBHOOK_URL` (must be `https://`), `SHARK_WEBHOOK_UUID`.

---

## 4. Key Exchange & Channel Findings

### Telegram Channel (`Premium Crypto Club 🚀`, `id=2873053541`)
- Broadcast channels can silently drop Telethon `events.NewMessage` push updates. `bot.py` mitigates this by calling `get_dialogs(limit=100)` on startup, listening to both `NewMessage` and `MessageEdited`, and running a **4-second `get_messages` polling backup**.
- Admins frequently edit captions **6–15+ seconds** after posting. If a photo arrives with an empty caption, `bot.py` waits up to `20s` for the edit before running `prefilter_caption()`.
- ~47% of posts are non-entry updates (e.g., `"Target done 🚀"`, `"Move SL to cost"`) and are filtered locally before calling Gemini.
- Typical live volume: 5–6 trades/day average, 10–15 max (~10–40 Gemini calls/day vs. **500 RPD** free-tier limit on `gemini-3.5-flash-lite`).

### Shark Exchange Specifics (223 Total Contracts)
- **213 eligible `USDT` pairs** (all support `INR` margin + `LIMIT` + explicit precision).
- **Blocked automatically:** `BTCUSDT` (`MIN_NOTIONAL = $115 > $50`), and the 9 `INR`-quoted pairs (blocked by `unsupported_quote_asset` guard to prevent 106x sizing mismatch).
- **Webhook `NEW_ORDER` schema:**
  ```json
  {
    "side": "BUY",
    "type": "LIMIT",
    "uuid": "<REDACTED>",
    "action": "NEW_ORDER",
    "symbol": "SOLUSDT",
    "quantity": 0.13,
    "marginAsset": "INR",
    "stopLossPrice": 51.02,
    "takeProfitPrice": 55.23,
    "price": 52.6
  }
  ```
- **No `leverage` or `marginMode` parameter in webhooks:** Orders execute at whatever leverage is currently set in Shark's Trade Terminal for that pair. 35 of 213 eligible pairs allow `>25x` (e.g., `SOLUSDT` defaulted to `100X`). `bot.py` flags **`[HIGH LEV!]`** in Telegram alerts whenever `leverage > 25`.
- **Recommended Manual Setting:** **Isolated** margin, **`10x–20x`** leverage (`Auto Margin Top-Up` OFF). Higher leverage tiers carry higher Maintenance Margin % and can liquidate before `0.63%–1.80%` stop-losses trigger.
- **TP/SL Execution:** Both `Order B` (Take Profit) and `Order C` (Stop Loss) are **Stop Market** orders (taker fees on both exits).
- **Fees:** Published rate card is `0.016%` maker / `0.040%` taker (+ `18%` GST). However, `exchangeInfo` lists `0.05/0.1` metadata on 118 pairs and `0.02/0.06` on 95 pairs. `bot.py` appends `FeeMeta:<maker>/<taker>%` when metadata exceeds `0.02/0.06`.

---

## 5. Rules for AI Agents Editing This Repo

1. **Protect Secrets:** Never print, log, hardcode, or commit `.env` values, `SHARK_WEBHOOK_URL`, `SHARK_WEBHOOK_UUID`, or API keys. Always redact them in logs and scripts.
2. **Keep Idempotency & SQLite Guards:** Never bypass `state.record()`, `handled_photo_ids`, or `process_lock` in `bot.py`.
3. **Preserve Risk Guardrails:** Do not weaken `validator.py`, `unsupported_quote_asset`, live drift checks, or `MAX_NOTIONAL_USDT` / `RISK_PER_TRADE_USDT` sizing without explicit user approval.
4. **Always Include `User-Agent`:** Keep `"User-Agent": "Mozilla/5.0"` on Shark webhook requests in `shark_client.py` to avoid WAF rejections.
5. **Verify Changes Locally:** Run `python -m py_compile` on any edited `.py` file before instructing the user to restart `python -u bot.py`.
6. **Avoid Multi-Line Bash Pitfalls:** On Windows Git Bash, prefer Python scripts or single-line commands to avoid bracketed-paste / trailing-`~` issues.

---

## 6. Roadmap / Optional Next Upgrades

- [ ] **Auto Leverage & Margin Mode Setter:** Add HMAC-SHA256 authenticated call to Shark's `POST /v1/exchange/update/preference` before webhook dispatch so unseen symbols automatically switch to `ISOLATED` + `15x–20x`.
- [x] **Stale `LIMIT` Order Auto-Cancel:** Implemented via `CANCEL_ORDER` webhook (`STALE_LIMIT_CANCEL_SECONDS=1800`, 30m default) + `limit_cancels` table in `state.py`.
- [ ] **Fee Verification:** Confirm real charged fees from Shark's **Order History** vs. `FeeMeta` metadata (`0.016/0.040 + 18% GST` vs. `0.02/0.06` vs. `0.05/0.1`).
- [ ] **VPS Deployment:** Move `bot.py` off the local Windows PC so sleep/restarts never interrupt 24/7 listening.