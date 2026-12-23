import asyncio
import json
import os
import re
import sys
import time
import urllib.error
import urllib.request
import uuid
from pathlib import Path

from dotenv import load_dotenv
from google import genai
from telethon import TelegramClient, events
from telethon.sessions import StringSession

from extractor import TradeSignal, analyze_post
from shark_client import (
    cancel_unfilled_limit_order,
    get_allowed_symbols,
    is_dry_run,
    move_sl_to_cost,
    send_webhook_order,
)
from shark_market import SharkMarketClient
from state import BotState
from validator import (
    MARGIN_ASSET,
    MAX_NOTIONAL_USDT,
    ORDER_TYPE,
    RISK_PER_TRADE_USDT,
    classify_reply_update,
    prefilter_caption,
    validate_signal,
)

load_dotenv()

BOT_TOKEN = (os.getenv("TG_BOT_TOKEN") or os.getenv("TELEGRAM_BOT_TOKEN") or "").strip()
ADMIN_CHAT_ID = os.getenv("ADMIN_CHAT_ID", "").strip()
APPROVAL_MODE = os.getenv("APPROVAL_MODE", "true").strip().lower() != "false"
MAX_TRADES_PER_DAY = int(os.getenv("MAX_TRADES_PER_DAY", "5"))
SYMBOL_COOLDOWN_HOURS = float(os.getenv("SYMBOL_COOLDOWN_HOURS", "4"))
PENDING_TTL_SECONDS = int(os.getenv("PENDING_TTL_SECONDS", "600"))
GEMINI_TIMEOUT_S = float(os.getenv("GEMINI_TIMEOUT_S", "60"))
LIVE_IMG_DIR = Path("dataset/live")
NOTIFY_SKIPPED = os.getenv("NOTIFY_SKIPPED", "true").strip().lower() in ("1", "true", "yes", "on")
CHANNEL_POLL_SECONDS = float(os.getenv("CHANNEL_POLL_SECONDS", "4"))
MAX_SIGNAL_AGE_SECONDS = float(os.getenv("MAX_SIGNAL_AGE_SECONDS", "300"))
MAX_LIVE_DRIFT_PCT = float(os.getenv("MAX_LIVE_DRIFT_PCT", "0.50"))
MAX_LIVE_DRIFT_R = float(os.getenv("MAX_LIVE_DRIFT_R", "0.45"))
STALE_LIMIT_CANCEL_SECONDS = int(os.getenv("STALE_LIMIT_CANCEL_SECONDS", "1800"))
MARKET_CLIENT = SharkMarketClient()


def redact(text: str) -> str:
    out = str(text)
    if BOT_TOKEN:
        out = out.replace(BOT_TOKEN, "<REDACTED_BOT_TOKEN>")
    hook = os.getenv("SHARK_WEBHOOK_URL", "").strip()
    if hook:
        out = out.replace(hook, "<REDACTED_WEBHOOK_URL>")
    hook_uuid = os.getenv("SHARK_WEBHOOK_UUID", "").strip()
    if hook_uuid:
        out = out.replace(hook_uuid, "<REDACTED_WEBHOOK_UUID>")
    api_key = os.getenv("SHARK_API_KEY", "").strip()
    if api_key:
        out = out.replace(api_key, "<REDACTED_SHARK_API_KEY>")
    api_sec = os.getenv("SHARK_API_SECRET", "").strip()
    if api_sec:
        out = out.replace(api_sec, "<REDACTED_SHARK_API_SECRET>")
    tg_sess = os.getenv("TG_SESSION_STRING", "").strip()
    if tg_sess:
        out = out.replace(tg_sess, "<REDACTED_TG_SESSION>")
    return out


def tg_api_post_json(method: str, payload: dict, timeout_s: float = 35.0) -> dict:
    body = json.dumps(payload).encode("utf-8")
    req = urllib.request.Request(
        url=f"https://api.telegram.org/bot{BOT_TOKEN}/{method}",
        data=body,
        headers={"Content-Type": "application/json"},
        method="POST",
    )
    try:
        with urllib.request.urlopen(req, timeout=timeout_s) as resp:
            return json.loads(resp.read().decode("utf-8"))
    except urllib.error.HTTPError as exc:
        err_body = exc.read().decode("utf-8", errors="replace")[:400]
        raise RuntimeError(redact(f"Telegram HTTP {exc.code} on {method}: {err_body}")) from None
    except Exception as exc:
        raise RuntimeError(redact(f"Telegram error on {method}: {type(exc).__name__}: {exc}")) from None


def tg_api_post_multipart(
    method: str,
    fields: dict[str, str],
    file_field: str,
    file_path: Path,
    timeout_s: float = 25.0,
) -> dict:
    boundary = uuid.uuid4().hex
    chunks: list[bytes] = []
    for key, val in fields.items():
        chunks.append(
            f"--{boundary}\r\n"
            f'Content-Disposition: form-data; name="{key}"\r\n\r\n'
            f"{val}\r\n".encode("utf-8")
        )
    mime = "image/png" if file_path.suffix.lower() == ".png" else "image/jpeg"
    chunks.append(
        f"--{boundary}\r\n"
        f'Content-Disposition: form-data; name="{file_field}"; filename="{file_path.name}"\r\n'
        f"Content-Type: {mime}\r\n\r\n".encode("utf-8")
    )
    chunks.append(file_path.read_bytes())
    chunks.append(f"\r\n--{boundary}--\r\n".encode("utf-8"))
    body = b"".join(chunks)

    req = urllib.request.Request(
        url=f"https://api.telegram.org/bot{BOT_TOKEN}/{method}",
        data=body,
        headers={"Content-Type": f"multipart/form-data; boundary={boundary}"},
        method="POST",
    )
    try:
        with urllib.request.urlopen(req, timeout=timeout_s) as resp:
            return json.loads(resp.read().decode("utf-8"))
    except urllib.error.HTTPError as exc:
        err_body = exc.read().decode("utf-8", errors="replace")[:400]
        raise RuntimeError(redact(f"Telegram HTTP {exc.code} on {method}: {err_body}")) from None
    except Exception as exc:
        raise RuntimeError(redact(f"Telegram error on {method}: {type(exc).__name__}: {exc}")) from None


async def send_text(text: str) -> None:
    try:
        await asyncio.to_thread(
            tg_api_post_json,
            "sendMessage",
            {"chat_id": ADMIN_CHAT_ID, "text": text[:4000]},
            15.0,
        )
    except Exception as exc:
        print(f"[tg_send_text_err] {redact(str(exc))}")


async def send_photo_or_text(img_path: Path, caption: str, reply_markup: dict | None = None) -> tuple[bool, int | None]:
    fields = {"chat_id": ADMIN_CHAT_ID, "caption": caption[:1020]}
    if reply_markup:
        fields["reply_markup"] = json.dumps(reply_markup)
    try:
        res = await asyncio.to_thread(
            tg_api_post_multipart, "sendPhoto", fields, "photo", img_path, 25.0
        )
        return True, res.get("result", {}).get("message_id")
    except Exception as exc:
        print(f"[tg_send_photo_err] {redact(str(exc))} -> falling back to text")
        payload: dict = {"chat_id": ADMIN_CHAT_ID, "text": caption[:4000]}
        if reply_markup:
            payload["reply_markup"] = reply_markup
        res = await asyncio.to_thread(tg_api_post_json, "sendMessage", payload, 15.0)
        return True, res.get("result", {}).get("message_id")


async def answer_callback(cb_id: str, text: str) -> None:
    try:
        await asyncio.to_thread(
            tg_api_post_json,
            "answerCallbackQuery",
            {"callback_query_id": cb_id, "text": text[:190]},
            10.0,
        )
    except Exception as exc:
        print(f"[tg_answer_cb_err] {redact(str(exc))}")


async def update_card(chat_id: str, tg_msg_id: int, new_text: str, is_photo: bool) -> None:
    method = "editMessageCaption" if is_photo else "editMessageText"
    key = "caption" if is_photo else "text"
    limit = 1020 if is_photo else 4000
    try:
        await asyncio.to_thread(
            tg_api_post_json,
            method,
            {
                "chat_id": chat_id,
                "message_id": tg_msg_id,
                key: new_text[:limit],
                "reply_markup": {"inline_keyboard": []},
            },
            15.0,
        )
    except Exception as exc:
        print(f"[tg_update_card_err] {redact(str(exc))}")
        await send_text(new_text)


def format_order_summary(msg_id: int, sig: TradeSignal, metrics: dict, payload: dict, sizing: dict) -> str:
    mode_tag = "DRY RUN" if is_dry_run() else "LIVE"
    cap_flag = " (capped)" if sizing.get("capped_by_max_notional") else ""
    mk = float(sizing.get("meta_maker_fee") or 0)
    tk = float(sizing.get("meta_taker_fee") or 0)
    fee_flag = f" | FeeMeta:{mk:g}/{tk:g}%" if (mk > 0.02 or tk > 0.06) else ""
    if ORDER_TYPE == "LIMIT":
        price_line = f"Entry: {payload['price']}"
    else:
        price_line = f"Ref Entry: {sig.entry} (MARKET)"
    inr_not = (
        f" (~₹{sizing['notional_inr_est']:.0f})"
        if sizing.get("notional_inr_est") is not None
        else ""
    )
    inr_loss = (
        f" (~₹{sizing['est_loss_at_sl_inr_est']:.1f})"
        if sizing.get("est_loss_at_sl_inr_est") is not None
        else ""
    )
    if sizing.get("shark_live_price") is not None:
        live_line = (
            f"Shark Live: {sizing['shark_live_price']} | "
            f"Live Drift: {sizing['live_drift_pct']}% ({sizing['live_drift_r']}R)"
        )
    else:
        live_line = "Shark Live: skipped (--no-drift)"
    mode_note = f"expires in {PENDING_TTL_SECONDS // 60}m" if APPROVAL_MODE else "AUTO_EXEC"
    return (
        f"[{mode_tag}] Msg #{msg_id} | {payload['symbol']} {payload['side']} ({payload['type']})\n"
        f"{price_line} | SL: {payload['stopLossPrice']} ({metrics['sl_pct']}%) | "
        f"TP: {payload['takeProfitPrice']} ({metrics['rr']}R)\n"
        f"Chart Live: {sig.live_price} ({sig.price_basis}) | {live_line}\n"
        f"Qty: {payload['quantity']} | Notional: ${sizing['notional_usdt']}{inr_not} | Margin: {MARGIN_ASSET}\n"
        f"Est SL Loss: ${sizing['est_loss_at_sl_usdt']}{inr_loss}{cap_flag} | {mode_note}{fee_flag}"
    )


def build_status_text(state: BotState) -> str:
    pending_cnt = state.conn.execute(
        "SELECT COUNT(*) AS cnt FROM signals WHERE status = 'PENDING_APPROVAL'"
    ).fetchone()["cnt"]
    allowed = sorted(get_allowed_symbols())
    allowed_str = ",".join(allowed) if allowed else "(unrestricted)"
    return (
        f"Bot Status\n"
        f"DRY_RUN: {is_dry_run()}\n"
        f"APPROVAL_MODE: {APPROVAL_MODE}\n"
        f"Order: {ORDER_TYPE} | Margin: {MARGIN_ASSET}\n"
        f"Risk: ${RISK_PER_TRADE_USDT} | Max Notional: ${MAX_NOTIONAL_USDT}\n"
        f"Orders today (UTC): {state.orders_sent_today_utc()} / {MAX_TRADES_PER_DAY}\n"
        f"Pending approvals: {pending_cnt}\n"
        f"Cooldown: {SYMBOL_COOLDOWN_HOURS}h\n"
        f"Drift limit: {MAX_LIVE_DRIFT_PCT}% / {MAX_LIVE_DRIFT_R}R\n"
        f"ALLOWED_SYMBOLS: {allowed_str}"
    )


SYMBOL_MENTION_RE = re.compile(r"\b([A-Z0-9]{2,12})[-/]?USDT\b")


def _extract_symbol_from_text(text: str) -> str | None:
    m = SYMBOL_MENTION_RE.search((text or "").upper())
    return f"{m.group(1)}USDT" if m else None


async def _resolve_reply(state: BotState, msg, max_hops: int = 4) -> tuple[str | None, int | None]:
    if not getattr(msg, "reply_to_msg_id", None):
        return None, None

    cur_msg = msg
    parent_id = msg.reply_to_msg_id
    fallback_info: str | None = None
    fallback_id: int | None = parent_id

    for _ in range(max_hops):
        if not parent_id:
            break

        row = state.get_signal(parent_id)
        if row is not None:
            symbol = row["symbol"]
            status = row["status"]
            side = (row["side"] or "").strip()
            if symbol:
                entry_str = ""
                if row["payload_json"]:
                    try:
                        p = json.loads(row["payload_json"])
                        if p.get("price") is not None:
                            entry_str = f", Entry {p['price']}"
                    except ValueError:
                        pass
                head = f"{symbol} {side}".strip()
                return f"{head} (reply to #{parent_id} | {status}{entry_str})", parent_id
            if row["reasons"] != "is_reply":
                fallback_info = f"(reply to #{parent_id} | {status})"
                fallback_id = parent_id
                break

        try:
            parent = await cur_msg.get_reply_message()
        except Exception:
            parent = None
        if parent is None:
            break

        parent_text = (parent.text or "").strip()
        sym = _extract_symbol_from_text(parent_text)
        if sym and not getattr(parent, "reply_to_msg_id", None):
            return f"{sym} (reply to #{parent.id} | pre-bot)", parent.id
        if sym and fallback_info is None:
            fallback_info = f"{sym} (reply to #{parent.id} | pre-bot)"
            fallback_id = parent.id

        if not getattr(parent, "reply_to_msg_id", None):
            if fallback_info is None:
                prev = parent_text.replace("\n", " ")[:50]
                fallback_info = f"(reply to #{parent.id} | {prev!r})"
                fallback_id = parent.id
            break

        cur_msg = parent
        parent_id = parent.reply_to_msg_id

    return fallback_info or f"(reply to #{msg.reply_to_msg_id})", fallback_id


async def resolve_reply_context(state: BotState, msg, max_hops: int = 4) -> str | None:
    ctx, _ = await _resolve_reply(state, msg, max_hops=max_hops)
    return ctx


async def process_signal_post(
    state: BotState,
    client: genai.Client | None,
    msg_id: int,
    caption: str,
    reply_to_msg_id: int | None,
    img_path: Path,
    cached_sig: TradeSignal | None = None,
    check_live: bool = True,
) -> str:
    if state.is_processed(msg_id):
        print(f"[skip] msg={msg_id} already processed")
        return "ALREADY_PROCESSED"

    cap_ok, cap_res = prefilter_caption(caption, reply_to_msg_id)
    if not cap_ok:
        state.record(msg_id, "SKIPPED_CAPTION", reasons=cap_res)
        print(f"[skip] msg={msg_id} caption_prefilter={cap_res}", flush=True)
        if NOTIFY_SKIPPED:
            cap_preview = (caption or "").replace("\n", " ")[:80]
            await send_text(f"[SKIPPED] Msg #{msg_id} | {cap_res} | {cap_preview!r}")
        return "SKIPPED_CAPTION"

    if cached_sig is not None:
        sig, elapsed = cached_sig, 0.0
    else:
        assert client is not None
        post = {
            "message_id": msg_id,
            "reply_to_msg_id": reply_to_msg_id,
            "caption": caption,
            "image_path": str(img_path),
        }
        try:
            sig, elapsed = await asyncio.wait_for(
                asyncio.to_thread(analyze_post, client, post),
                timeout=GEMINI_TIMEOUT_S,
            )
        except Exception as exc:
            err = redact(f"{type(exc).__name__}: {exc}")
            state.record(msg_id, "EXTRACT_ERROR", reasons=err[:300])
            print(f"[err] msg={msg_id} extract_error={err}")
            await send_text(f"[ERROR] Msg #{msg_id} Gemini extraction failed:\n{err[:300]}")
            return "EXTRACT_ERROR"

    ok, reasons, metrics = validate_signal(sig, caption, reply_to_msg_id)
    used_level = "cached" if cached_sig is not None else "minimal"
    if not ok and cached_sig is None and client is not None:
        print(f"[stage2] msg={msg_id} minimal failed ({', '.join(reasons)}) -> retrying thinking_level=medium")
        try:
            sig2, elapsed2 = await asyncio.wait_for(
                asyncio.to_thread(analyze_post, client, post, thinking_level="medium"),
                timeout=GEMINI_TIMEOUT_S,
            )
            ok2, reasons2, metrics2 = validate_signal(sig2, caption, reply_to_msg_id)
            elapsed += elapsed2
            used_level = "minimal->medium"
            sig, ok, reasons, metrics = sig2, ok2, reasons2, metrics2
            if ok2:
                print(f"[stage2] msg={msg_id} RESCUED by medium ({elapsed2:.2f}s)")
            else:
                print(f"[stage2] msg={msg_id} still rejected at medium: {', '.join(reasons2)} ({elapsed2:.2f}s)")
        except Exception as exc:
            print(f"[stage2] msg={msg_id} medium retry failed: {redact(f'{type(exc).__name__}: {exc}')}")

    if not ok:
        reason_str = ", ".join(reasons)
        state.record(
            msg_id,
            "REJECTED_VALIDATION",
            symbol=metrics.get("shark_symbol"),
            side=sig.side,
            reasons=reason_str,
        )
        print(f"[review] msg={msg_id} pass={used_level} rejected={reason_str} ({elapsed:.2f}s)")
        await send_photo_or_text(
            img_path,
            f"[MANUAL REVIEW / SKIPPED] Msg #{msg_id}\n"
            f"Symbol: {sig.symbol} | Side: {sig.side} | Conf: {sig.confidence}\n"
            f"E={sig.entry} SL={sig.stop_loss} TP={sig.take_profit} Live={sig.live_price}\n"
            f"Reasons: {reason_str}\nPass: {used_level}",
        )
        return "REJECTED_VALIDATION"

    symbol = metrics["shark_symbol"]
    allowed = get_allowed_symbols()
    if allowed and symbol not in allowed:
        reason = f"symbol_not_in_allowlist({symbol})"
        state.record(msg_id, "BLOCKED_SYMBOL", symbol=symbol, side=sig.side, reasons=reason)
        print(f"[blocked] msg={msg_id} {reason}")
        await send_text(f"[BLOCKED: ALLOWLIST] Msg #{msg_id} {symbol} {sig.side} skipped.")
        return "BLOCKED_SYMBOL"

    if MAX_TRADES_PER_DAY > 0 and state.orders_sent_today_utc() >= MAX_TRADES_PER_DAY:
        state.record(msg_id, "BLOCKED_DAILY_CAP", symbol=symbol, side=sig.side, reasons="daily_cap")
        await send_text(f"[BLOCKED: DAILY CAP] Msg #{msg_id} {symbol} {sig.side} skipped.")
        return "BLOCKED_DAILY_CAP"

    if state.has_recent_symbol_order(symbol, SYMBOL_COOLDOWN_HOURS):
        state.record(msg_id, "BLOCKED_COOLDOWN", symbol=symbol, side=sig.side, reasons="symbol_cooldown")
        await send_text(
            f"[BLOCKED: COOLDOWN {SYMBOL_COOLDOWN_HOURS}h] Msg #{msg_id} {symbol} {sig.side} skipped."
        )
        return "BLOCKED_COOLDOWN"

    try:
        m_ok, m_reasons, payload, sizing = await asyncio.to_thread(
            MARKET_CLIENT.build_precise_order,
            symbol=symbol,
            side=sig.side,
            order_type=ORDER_TYPE,
            margin_asset=MARGIN_ASSET,
            entry=sig.entry,
            stop_loss=sig.stop_loss,
            take_profit=sig.take_profit,
            risk_usdt=RISK_PER_TRADE_USDT,
            max_notional_usdt=MAX_NOTIONAL_USDT,
            price_basis=sig.price_basis,
            max_live_drift_pct=MAX_LIVE_DRIFT_PCT,
            max_live_drift_r=MAX_LIVE_DRIFT_R,
            check_live=check_live,
        )
    except Exception as exc:
        err = redact(f"{type(exc).__name__}: {exc}")
        state.record(msg_id, "MARKET_ERROR", symbol=symbol, side=sig.side, reasons=err[:300])
        print(f"[err] msg={msg_id} market_error={err}")
        await send_text(f"[ERROR] Msg #{msg_id} {symbol} Shark market check failed:\n{err[:300]}")
        return "MARKET_ERROR"

    if not m_ok or payload is None:
        reason_str = ", ".join(m_reasons)
        state.record(msg_id, "REJECTED_MARKET", symbol=symbol, side=sig.side, reasons=reason_str)
        print(f"[market_reject] msg={msg_id} {symbol} rejected={reason_str}")
        live_info = (
            f"\nShark Live: {sizing['shark_live_price']} (drift {sizing['live_drift_pct']}% / {sizing['live_drift_r']}R)"
            if sizing.get("shark_live_price") is not None
            else ""
        )
        await send_photo_or_text(
            img_path,
            f"[SKIPPED: MARKET/DRIFT CHECK] Msg #{msg_id}\n"
            f"Symbol: {symbol} | Side: {sig.side} | Chart Entry: {sig.entry}\n"
            f"Reasons: {reason_str}{live_info}",
        )
        return "REJECTED_MARKET"

    summary = format_order_summary(msg_id, sig, metrics, payload, sizing)
    payload_json = json.dumps(payload)

    if APPROVAL_MODE:
        state.record(
            msg_id,
            "PENDING_APPROVAL",
            symbol=symbol,
            side=payload["side"],
            payload_json=payload_json,
        )
        markup = {
            "inline_keyboard": [
                [
                    {"text": "Approve", "callback_data": f"approve:{msg_id}"},
                    {"text": "Reject", "callback_data": f"reject:{msg_id}"},
                ]
            ]
        }
        await send_photo_or_text(img_path, summary, reply_markup=markup)
        print(f"[pending] msg={msg_id} {symbol} {payload['side']} awaiting Telegram approval ({elapsed:.2f}s)")
        return "PENDING_APPROVAL"

    # Auto-execute path (locked to DRY_RUN unless DRY_RUN=false in .env)
    state.record(msg_id, "EXECUTING", symbol=symbol, side=payload["side"], payload_json=payload_json)
    res = await asyncio.to_thread(send_webhook_order, payload)
    if res["ok"] and res["mode"] == "DRY_RUN":
        status = "DRY_RUN_SENT"
        headline = "SIMULATED (DRY_RUN) — no order sent to Shark"
    elif res["ok"]:
        status = "EXECUTED"
        headline = f"WEBHOOK ACCEPTED (HTTP {res['status_code']}) — verify fill in Shark webhooks tab"
    else:
        status = "EXEC_FAILED"
        headline = f"NOT PLACED ({res['mode']}) — {res['error'] or 'unknown error'}"
    resp_preview = redact(res["response_text"][:200]).strip()
    note = redact(f"{res['mode']} code={res['status_code']} err={res['error']} {res['response_text']}")
    state.record(msg_id, status, symbol=symbol, side=payload["side"], payload_json=payload_json, execution_note=note[:300])
    detail_line = f"\nShark response: {resp_preview}" if resp_preview else ""
    shark_order_id = None
    shark_client_order_id = None
    shark_lev = None
    locked_margin = None
    if res["ok"] and res["mode"] == "LIVE":
        try:
            rd = json.loads(res["response_text"])
            if isinstance(rd, dict) and rd.get("id") is not None:
                shark_order_id = str(rd.get("id"))
                if rd.get("clientOrderId"):
                    shark_client_order_id = str(rd["clientOrderId"])
                lev = rd.get("leverage")
                if isinstance(lev, (int, float)):
                    shark_lev = float(lev)
                if isinstance(rd.get("lockedMarginInMarginAsset"), (int, float)):
                    locked_margin = float(rd["lockedMarginInMarginAsset"])
                lev_warn = " [HIGH LEV!]" if isinstance(lev, (int, float)) and lev > 25 else ""
                detail_line = (
                    f"\nOrder ID: {rd.get('id')} | Link: {rd.get('linkType')}\n"
                    f"Lev: {lev}x{lev_warn} | Locked: {rd.get('lockedMarginInMarginAsset')} | "
                    f"Avail: {rd.get('availableBalance')}"
                )
        except ValueError:
            pass
    if ORDER_TYPE == "LIMIT" and STALE_LIMIT_CANCEL_SECONDS > 0 and status in ("EXECUTED", "DRY_RUN_SENT"):
        state.schedule_limit_cancel(
            msg_id,
            symbol,
            time.time() + STALE_LIMIT_CANCEL_SECONDS,
            client_order_id=shark_client_order_id,
        )
    if status in ("EXECUTED", "DRY_RUN_SENT"):
        state.record_trade(
            message_id=msg_id,
            symbol=symbol,
            side=payload["side"],
            order_type=payload["type"],
            margin_asset=payload["marginAsset"],
            dry_run=(status == "DRY_RUN_SENT"),
            entry_price=float(payload.get("price") or sig.entry),
            stop_loss=float(payload["stopLossPrice"]),
            take_profit=float(payload["takeProfitPrice"]),
            quantity=float(payload["quantity"]),
            notional_usdt=sizing.get("notional_usdt"),
            notional_inr=sizing.get("notional_inr_est"),
            est_risk_usdt=sizing.get("est_loss_at_sl_usdt"),
            sl_pct=metrics.get("sl_pct"),
            rr_target=metrics.get("rr"),
            chart_live_price=sig.live_price,
            shark_live_price=sizing.get("shark_live_price"),
            live_drift_pct=sizing.get("live_drift_pct"),
            live_drift_r=sizing.get("live_drift_r"),
            price_basis=sig.price_basis,
            confidence=sig.confidence,
            leverage=shark_lev,
            shark_order_id=shark_order_id,
            locked_margin=locked_margin,
            maker_fee_meta=float(sizing["meta_maker_fee"]) if sizing.get("meta_maker_fee") is not None else None,
            taker_fee_meta=float(sizing["meta_taker_fee"]) if sizing.get("meta_taker_fee") is not None else None,
            capped_by_max_notional=bool(sizing.get("capped_by_max_notional")),
        )
        state.record_trade_event(
            root_msg_id=msg_id,
            event_type="ORDER_PLACED",
            tags=status,
            detail=f"{symbol} {payload['side']} qty={payload['quantity']} entry={payload.get('price') or sig.entry}",
        )
    await send_photo_or_text(img_path, f"{summary}\n\n{headline}{detail_line}")
    print(f"[auto] msg={msg_id} {symbol} -> {status} ({note[:140]})")
    return status


async def handle_callback(state: BotState, cb: dict) -> None:
    cb_id = cb.get("id", "")
    from_id = str(cb.get("from", {}).get("id", ""))
    cb_msg = cb.get("message") or {}
    chat_id = str(cb_msg.get("chat", {}).get("id", ""))
    tg_msg_id = cb_msg.get("message_id")
    is_photo = bool(cb_msg.get("photo"))
    orig_text = cb_msg.get("caption") if is_photo else cb_msg.get("text")
    orig_text = orig_text or ""

    if from_id != ADMIN_CHAT_ID or chat_id != ADMIN_CHAT_ID:
        return

    data = cb.get("data", "")
    if ":" not in data:
        await answer_callback(cb_id, "Unknown action")
        return
    action, raw_id = data.split(":", 1)
    if action not in ("approve", "reject") or not raw_id.isdigit():
        await answer_callback(cb_id, "Invalid action")
        return

    msg_id = int(raw_id)
    row = state.conn.execute("SELECT * FROM signals WHERE message_id = ?", (msg_id,)).fetchone()
    if not row:
        await answer_callback(cb_id, "Signal not found in state DB")
        return
    if row["status"] != "PENDING_APPROVAL":
        await answer_callback(cb_id, f"Already {row['status']}")
        if tg_msg_id:
            await update_card(chat_id, tg_msg_id, f"{orig_text}\n\nStatus: {row['status']}", is_photo)
        return

    created_ts = float(row["created_ts"])
    if action == "reject":
        state.record(
            msg_id,
            "REJECTED_BY_USER",
            symbol=row["symbol"],
            side=row["side"],
            payload_json=row["payload_json"] or "",
            execution_note="rejected via Telegram button",
            ts=created_ts,
        )
        await answer_callback(cb_id, "Rejected")
        print(f"[user_reject] msg={msg_id} {row['symbol']}")
        if tg_msg_id:
            await update_card(chat_id, tg_msg_id, f"{orig_text}\n\nStatus: REJECTED_BY_USER", is_photo)
        return

    # Approve path
    if time.time() - created_ts > PENDING_TTL_SECONDS:
        state.record(
            msg_id,
            "EXPIRED",
            symbol=row["symbol"],
            side=row["side"],
            payload_json=row["payload_json"] or "",
            execution_note="approval window expired",
            ts=created_ts,
        )
        await answer_callback(cb_id, "Expired")
        print(f"[expired] msg={msg_id} {row['symbol']}")
        if tg_msg_id:
            await update_card(chat_id, tg_msg_id, f"{orig_text}\n\nStatus: EXPIRED", is_photo)
        return

    if state.orders_sent_today_utc() >= MAX_TRADES_PER_DAY:
        state.record(
            msg_id,
            "BLOCKED_DAILY_CAP",
            symbol=row["symbol"],
            side=row["side"],
            payload_json=row["payload_json"] or "",
            ts=created_ts,
        )
        await answer_callback(cb_id, "Daily cap reached")
        if tg_msg_id:
            await update_card(chat_id, tg_msg_id, f"{orig_text}\n\nStatus: BLOCKED_DAILY_CAP", is_photo)
        return

    payload = json.loads(row["payload_json"])
    state.record(
        msg_id,
        "EXECUTING",
        symbol=row["symbol"],
        side=row["side"],
        payload_json=row["payload_json"],
        ts=created_ts,
    )
    res = await asyncio.to_thread(send_webhook_order, payload)
    if res["ok"]:
        status = "DRY_RUN_SENT" if res["mode"] == "DRY_RUN" else "EXECUTED"
    else:
        status = "EXEC_FAILED"
    note = redact(f"{res['mode']} code={res['status_code']} err={res['error']} {res['response_text']}")
    state.record(
        msg_id,
        status,
        symbol=row["symbol"],
        side=row["side"],
        payload_json=row["payload_json"],
        execution_note=note[:300],
        ts=created_ts,
    )
    await answer_callback(cb_id, f"{status} ({res['mode']})")
    print(f"[exec] msg={msg_id} {row['symbol']} -> {status} ({note[:120]})")
    if tg_msg_id:
        await update_card(
            chat_id,
            tg_msg_id,
            f"{orig_text}\n\nStatus: {status}\nDetail: {res['mode']} {res['error'] or 'OK'}",
            is_photo,
        )


async def flush_updates_offset() -> int:
    try:
        res = await asyncio.to_thread(
            tg_api_post_json, "getUpdates", {"offset": -1, "timeout": 0}, 10.0
        )
        items = res.get("result", [])
        if items:
            return int(items[-1]["update_id"]) + 1
    except Exception as exc:
        print(f"[tg_flush_err] {redact(str(exc))}")
    return 0


async def poll_bot_updates(state: BotState, stop_event: asyncio.Event, stop_on_msg_id: int | None = None) -> None:
    offset = await flush_updates_offset()
    while not stop_event.is_set():
        try:
            res = await asyncio.to_thread(
                tg_api_post_json,
                "getUpdates",
                {
                    "offset": offset,
                    "timeout": 20,
                    "allowed_updates": ["callback_query", "message"],
                },
                30.0,
            )
            for upd in res.get("result", []):
                offset = int(upd["update_id"]) + 1
                if "callback_query" in upd:
                    await handle_callback(state, upd["callback_query"])
                elif "message" in upd:
                    msg = upd["message"]
                    if str(msg.get("chat", {}).get("id", "")) == ADMIN_CHAT_ID:
                        txt = (msg.get("text") or "").strip()
                        if txt.lower().startswith("/status"):
                            await send_text(build_status_text(state))

            if stop_on_msg_id is not None:
                row = state.conn.execute(
                    "SELECT status FROM signals WHERE message_id = ?", (stop_on_msg_id,)
                ).fetchone()
                if row and row["status"] != "PENDING_APPROVAL":
                    stop_event.set()
        except Exception as exc:
            print(f"[tg_poll_err] {redact(str(exc))}")
            await asyncio.sleep(3)


async def run_replay(target_id: int, check_live: bool = True) -> None:
    if not is_dry_run():
        sys.exit("Refusing --replay while DRY_RUN=false in .env.")
    if not BOT_TOKEN or not ADMIN_CHAT_ID:
        sys.exit("TG_BOT_TOKEN and ADMIN_CHAT_ID are required in .env.")

    manifest = json.loads(Path("dataset/manifest.json").read_text(encoding="utf-8"))
    post = next((p for p in manifest if int(p["message_id"]) == target_id), None)
    if not post:
        sys.exit(f"Message {target_id} not found in dataset/manifest.json")

    cached_sig: TradeSignal | None = None
    eval_path = Path("dataset/eval_sample.json")
    if eval_path.exists():
        rows = json.loads(eval_path.read_text(encoding="utf-8"))
        match = next((r for r in rows if int(r["message_id"]) == target_id and "signal" in r), None)
        if match:
            cached_sig = TradeSignal.model_validate(match["signal"])
            print(f"[replay] using cached signal for msg={target_id} (0 Gemini calls)")

    client = None if cached_sig is not None else genai.Client()
    state = BotState(Path("replay_state.db"))
    state.conn.execute("DELETE FROM signals WHERE message_id = ?", (target_id,))
    state.conn.commit()

    stop_event = asyncio.Event()
    try:
        poll_task = asyncio.create_task(poll_bot_updates(state, stop_event, stop_on_msg_id=target_id))
        await asyncio.sleep(0.5)
        status = await process_signal_post(
            state=state,
            client=client,
            msg_id=target_id,
            caption=post.get("caption", ""),
            reply_to_msg_id=post.get("reply_to_msg_id"),
            img_path=Path(post["image_path"]),
            cached_sig=cached_sig,
            check_live=check_live,
        )
        print(f"[replay] msg={target_id} status={status} (check_live={check_live})")
        if status == "PENDING_APPROVAL":
            print("Tap Approve or Reject on your phone (Ctrl+C to exit)...")
            await stop_event.wait()
        poll_task.cancel()
    finally:
        state.close()


async def run_live() -> None:
    import datetime as _dt
    import time as _time
    import traceback as _tb

    if hasattr(sys.stdout, "reconfigure"):
        sys.stdout.reconfigure(line_buffering=True)

    required = ["TG_API_ID", "TG_API_HASH", "TG_CHANNEL_ID", "GEMINI_API_KEY", "ADMIN_CHAT_ID"]
    missing = [k for k in required if not os.getenv(k, "").strip()]
    if not BOT_TOKEN:
        missing.append("TG_BOT_TOKEN")
    if missing:
        sys.exit(f"Missing required .env keys: {', '.join(missing)}")

    api_id = int(os.environ["TG_API_ID"])
    api_hash = os.environ["TG_API_HASH"]
    channel_id = int(os.environ["TG_CHANNEL_ID"].strip())

    LIVE_IMG_DIR.mkdir(parents=True, exist_ok=True)
    db_path = Path(os.getenv("BOT_STATE_DB_PATH", "bot_state.db").strip() or "bot_state.db")
    state = BotState(db_path)
    gemini_client = genai.Client()
    process_lock = asyncio.Lock()
    stop_event = asyncio.Event()
    poll_task = asyncio.create_task(poll_bot_updates(state, stop_event))

    session_str = os.getenv("TG_SESSION_STRING", "").strip()
    tg_session = StringSession(session_str) if session_str else "tg_reader"

    async with TelegramClient(tg_session, api_id, api_hash) as tg_client:
        try:
            await tg_client.get_dialogs(limit=100)
        except Exception as exc:
            print(f"[warn] get_dialogs failed: {type(exc).__name__}: {exc}", flush=True)

        entity = await tg_client.get_entity(channel_id)
        baseline_msgs = await tg_client.get_messages(entity, limit=1)
        if baseline_msgs:
            b = baseline_msgs[0]
            baseline_id = b.id
            last_prev = (b.text or "").replace("\n", " ")[:60]
            last_line = f"#{b.id} (photo={bool(b.photo)}) {last_prev!r}"
        else:
            baseline_id = 0
            last_line = "(none)"

        handled_photo_ids: set[int] = set()
        notified_text_ids: set[int] = set()
        waiting_caption_since: dict[int, float] = {}

        async def handle_channel_message(msg, source: str) -> None:
            if msg is None or msg.id <= baseline_id or msg.id in handled_photo_ids:
                return

            now_ts = _time.time()
            msg_dt = msg.date
            if msg_dt.tzinfo is None:
                msg_dt = msg_dt.replace(tzinfo=_dt.timezone.utc)
            age_s = max(0.0, (_dt.datetime.now(_dt.timezone.utc) - msg_dt).total_seconds())
            caption = (msg.text or "").strip()

            if not msg.photo:
                if msg.id not in notified_text_ids and age_s <= MAX_SIGNAL_AGE_SECONDS:
                    notified_text_ids.add(msg.id)
                    txt_prev = caption.replace("\n", " ")[:80]
                    reply_ctx, root_msg_id = await _resolve_reply(state, msg)
                    if reply_ctx:
                        tags = classify_reply_update(caption)
                        tag_str = "+".join(tags) if tags else "UPDATE"
                        if root_msg_id is not None:
                            state.record_trade_event(
                                root_msg_id=root_msg_id,
                                reply_msg_id=msg.id,
                                event_type="REPLY_UPDATE",
                                tags=tag_str,
                                detail=reply_ctx,
                                raw_text=caption[:500],
                            )
                            if tags:
                                state.apply_trade_outcome(root_msg_id, tags)
                        sl_action_line = ""
                        if root_msg_id is not None and "SL_TO_COST" in tags:
                            parent_row = state.get_signal(root_msg_id)
                            if (
                                parent_row is not None
                                and parent_row["status"] == "EXECUTED"
                                and parent_row["symbol"]
                                and parent_row["side"] in ("BUY", "SELL")
                            ):
                                sym = str(parent_row["symbol"])
                                fallback_entry = None
                                if parent_row["payload_json"]:
                                    try:
                                        fallback_entry = json.loads(parent_row["payload_json"]).get("price")
                                    except ValueError:
                                        pass
                                try:
                                    contract = MARKET_CLIENT.get_contract(sym)
                                    p_prec = int(contract["pricePrecision"]) if contract and "pricePrecision" in contract else None
                                except Exception:
                                    p_prec = None
                                try:
                                    sl_res = await asyncio.to_thread(
                                        move_sl_to_cost,
                                        sym,
                                        str(parent_row["side"]),
                                        fallback_entry,
                                        p_prec,
                                    )
                                except Exception as exc:
                                    sl_res = {"ok": False, "mode": "LIVE", "reason": redact(str(exc))}
                                if sl_res.get("ok") and sl_res.get("skipped"):
                                    sl_action_line = f"\nShark SL: unchanged ({sl_res.get('reason')})"
                                elif sl_res.get("ok") and sl_res.get("mode") == "DRY_RUN":
                                    sl_action_line = "\nShark SL: simulated (DRY_RUN)"
                                elif sl_res.get("ok"):
                                    sl_action_line = (
                                        f"\nShark SL: moved {sl_res.get('old_sl')} -> {sl_res.get('new_sl')}"
                                    )
                                else:
                                    sl_action_line = f"\nShark SL: NOT moved ({sl_res.get('reason')})"
                                state.record_trade_event(
                                    root_msg_id=root_msg_id,
                                    reply_msg_id=msg.id,
                                    event_type="SL_TO_COST_API",
                                    tags="OK" if sl_res.get("ok") else "FAILED",
                                    detail=sl_action_line.strip()[:300],
                                )
                                print(
                                    f"[sl_to_cost] msg={msg.id} root=#{root_msg_id} {sym} -> {sl_action_line.strip()}",
                                    flush=True,
                                )
                        if root_msg_id is not None and any(t in ("TARGET_DONE", "SL_HIT") for t in tags):
                            if state.cancel_pending_limit(
                                root_msg_id,
                                "SKIPPED_TRADE_CLOSED",
                                f"reply #{msg.id}: {tag_str}",
                            ):
                                print(
                                    f"[auto_cancel_skip] cleared pending 30m cancel for #{root_msg_id} ({tag_str})",
                                    flush=True,
                                )
                        print(
                            f"[update:{source}] msg={msg.id} [{tag_str}] {reply_ctx} text={txt_prev!r}",
                            flush=True,
                        )
                        await send_text(
                            f"[UPDATE: {tag_str}] Msg #{msg.id} | {reply_ctx}\n{caption[:300]}{sl_action_line}"
                        )
                    else:
                        print(
                            f"[ignore:{source}] msg={msg.id} has no photo (age={age_s:.0f}s) text={txt_prev!r}",
                            flush=True,
                        )
                        if NOTIFY_SKIPPED:
                            await send_text(f"[IGNORED: NO PHOTO] Msg #{msg.id} | {txt_prev!r}")
                return

            if not caption and age_s < 20.0:
                first_wait = waiting_caption_since.setdefault(msg.id, now_ts)
                if now_ts - first_wait < 20.0:
                    print(f"[wait_caption:{source}] msg={msg.id} age={age_s:.0f}s", flush=True)
                    return

            if age_s > MAX_SIGNAL_AGE_SECONDS:
                handled_photo_ids.add(msg.id)
                print(
                    f"[skip_old:{source}] msg={msg.id} age={age_s:.0f}s > {MAX_SIGNAL_AGE_SECONDS:.0f}s",
                    flush=True,
                )
                if NOTIFY_SKIPPED:
                    await send_text(f"[SKIPPED: OLD POST] Msg #{msg.id} ({age_s:.0f}s old)")
                return

            handled_photo_ids.add(msg.id)
            waiting_caption_since.pop(msg.id, None)
            if msg.reply_to_msg_id and caption:
                tags = classify_reply_update(caption)
                if tags:
                    _, root_msg_id = await _resolve_reply(state, msg)
                    if root_msg_id is not None:
                        tag_str = "+".join(tags)
                        state.record_trade_event(
                            root_msg_id=root_msg_id,
                            reply_msg_id=msg.id,
                            event_type="REPLY_UPDATE",
                            tags=tag_str,
                            detail="photo_reply",
                            raw_text=caption[:500],
                        )
                        state.apply_trade_outcome(root_msg_id, tags)
                        if any(t in ("TARGET_DONE", "SL_HIT") for t in tags) and state.cancel_pending_limit(
                            root_msg_id,
                            "SKIPPED_TRADE_CLOSED",
                            f"photo reply #{msg.id}: {tag_str}",
                        ):
                            print(
                                f"[auto_cancel_skip] cleared pending 30m cancel for #{root_msg_id} ({tag_str})",
                                flush=True,
                            )
            cap_prev = caption.replace("\n", " ")[:80]
            print(
                f"[recv:{source}] msg={msg.id} age={age_s:.1f}s photo=True caption={cap_prev!r}",
                flush=True,
            )

            async with process_lock:
                img_path = LIVE_IMG_DIR / f"msg_{msg.id}.jpg"
                await msg.download_media(file=str(img_path))
                await process_signal_post(
                    state=state,
                    client=gemini_client,
                    msg_id=msg.id,
                    caption=caption,
                    reply_to_msg_id=msg.reply_to_msg_id,
                    img_path=img_path,
                )

        async def _safe_handle(msg, source: str) -> None:
            try:
                await handle_channel_message(msg, source)
            except Exception as exc:
                _tb.print_exc()
                err = redact(f"{type(exc).__name__}: {exc}")
                print(f"[listener_err:{source}] msg={getattr(msg, 'id', '?')} {err}", flush=True)
                try:
                    await send_text(f"[ERROR] Msg #{getattr(msg, 'id', '?')} ({source}):\n{err[:300]}")
                except Exception:
                    pass

        @tg_client.on(events.NewMessage(chats=entity))
        async def on_new_message(event):
            await _safe_handle(event.message, "push")

        @tg_client.on(events.MessageEdited(chats=entity))
        async def on_edited_message(event):
            await _safe_handle(event.message, "edit")

        async def channel_poll_loop() -> None:
            while not stop_event.is_set():
                try:
                    await asyncio.sleep(CHANNEL_POLL_SECONDS)
                    msgs = await tg_client.get_messages(entity, limit=8)
                    for m in sorted(msgs, key=lambda x: x.id):
                        if m.id > baseline_id and m.id not in handled_photo_ids:
                            await _safe_handle(m, "poll")
                except asyncio.CancelledError:
                    break
                except Exception as exc:
                    err = redact(f"{type(exc).__name__}: {exc}")
                    print(f"[channel_poll_err] {err}", flush=True)
                    await asyncio.sleep(2.0)

        async def stale_limit_cancel_loop() -> None:
            while not stop_event.is_set():
                try:
                    await asyncio.sleep(30.0)
                    due_rows = state.due_limit_cancels()
                    for row in due_rows:
                        mid = int(row["message_id"])
                        sym = str(row["symbol"])
                        cid = row["client_order_id"] if "client_order_id" in row.keys() else None
                        res = await asyncio.to_thread(cancel_unfilled_limit_order, sym, cid)
                        if res["ok"] and res.get("skipped"):
                            c_status = str(res.get("skip_status") or "SKIPPED_POSITION_OPEN")
                        elif res["ok"]:
                            c_status = "DRY_RUN_CANCELLED" if res["mode"] == "DRY_RUN" else "CANCELLED"
                        else:
                            c_status = "CANCEL_FAILED"
                        c_note = redact(
                            f"{res['mode']} code={res['status_code']} err={res['error']} {res['response_text']}"
                        )
                        state.mark_limit_cancel(mid, c_status, c_note[:300])
                        state.record_trade_event(
                            root_msg_id=mid,
                            event_type="AUTO_CANCEL_30M",
                            tags=c_status,
                            detail=c_note[:300],
                        )
                        if c_status in ("CANCELLED", "DRY_RUN_CANCELLED"):
                            state.apply_trade_outcome(mid, ["AUTO_CANCEL_30M"])
                        print(f"[auto_cancel] msg={mid} {sym} -> {c_status} ({c_note[:120]})", flush=True)
                        await send_text(
                            f"[AUTO-CANCEL {STALE_LIMIT_CANCEL_SECONDS // 60}m] Msg #{mid} | {sym} -> {c_status}"
                        )
                except asyncio.CancelledError:
                    break
                except Exception as exc:
                    err = redact(f"{type(exc).__name__}: {exc}")
                    print(f"[auto_cancel_err] {err}", flush=True)
                    await asyncio.sleep(5.0)

        banner = (
            f"Bot started | DRY_RUN={is_dry_run()} | APPROVAL_MODE={APPROVAL_MODE}\n"
            f"Listening on: {getattr(entity, 'title', channel_id)}\n"
            f"Baseline last msg: {last_line}\n"
            f"Mode: push + edit + {CHANNEL_POLL_SECONDS:g}s poll | NOTIFY_SKIPPED={NOTIFY_SKIPPED}\n"
            f"Send /status anytime to check limits."
        )
        print(banner, flush=True)
        await send_text(banner)

        channel_poll_task = asyncio.create_task(channel_poll_loop())
        cancel_poll_task = (
            asyncio.create_task(stale_limit_cancel_loop())
            if STALE_LIMIT_CANCEL_SECONDS > 0
            else None
        )
        try:
            await tg_client.run_until_disconnected()
        finally:
            stop_event.set()
            channel_poll_task.cancel()
            if cancel_poll_task is not None:
                cancel_poll_task.cancel()
            poll_task.cancel()
            state.close()


if __name__ == "__main__":
    args = sys.argv[1:]
    if len(args) in (2, 3) and args[0] == "--replay" and args[1].isdigit():
        no_drift = "--no-drift" in args[2:]
        if len(args) == 3 and not no_drift:
            sys.exit("Usage: python bot.py  OR  python bot.py --replay <message_id> [--no-drift]")
        asyncio.run(run_replay(int(args[1]), check_live=not no_drift))
    elif not args:
        asyncio.run(run_live())
    else:
        sys.exit("Usage: python bot.py  OR  python bot.py --replay <message_id> [--no-drift]")
