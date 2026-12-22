import json
import os
import re
from pathlib import Path

from dotenv import load_dotenv
from extractor import Badge, TradeSignal, is_timer_badge

load_dotenv()

# Temporary dry-run defaults (override later in .env)
RISK_PER_TRADE_USDT = float(os.getenv("RISK_PER_TRADE_USDT", "5"))
MAX_NOTIONAL_USDT = float(os.getenv("MAX_NOTIONAL_USDT", "500"))
MARGIN_ASSET = os.getenv("SHARK_MARGIN_ASSET", "USDT").strip().upper()
ORDER_TYPE = os.getenv("SHARK_ORDER_TYPE", "LIMIT").strip().upper()

# Guardrail bounds calibrated against the 15 passing setups (SL 0.63%-1.80%, R:R 1.53-1.72)
MIN_SL_PCT = 0.25
MAX_SL_PCT = 3.50
MIN_RR = 1.10
MAX_RR = 2.50
MAX_CHART_DRIFT_PCT = 0.35   # orange live vs grey entry
MAX_CHART_DRIFT_R = 0.25     # drift as fraction of stop distance

OUTCOME_RE = re.compile(
    r"TARGET\W*DONE|TARGET\W*HIT|SL\W*HIT|PARTIAL\s+PROFIT|PERFORMANCE\s+REPORT",
    re.IGNORECASE,
)
REPLY_SL_TO_COST_RE = re.compile(
    r"(?:MOVE[D]?|SHIFT(?:ED)?|TRAIL(?:ED)?|PUT)?\s*\bSL\b[^.\n]{0,20}\b(?:COST|ENTRY|BE|BREAKEVEN|BREAK\s*EVEN)\b"
    r"|\bCOST\s+TO\s+COST\b",
    re.IGNORECASE,
)
REPLY_PARTIAL_RE = re.compile(
    r"\b(?:PARTIAL\s+PROFIT|BOOK(?:ED)?\s+(?:PARTIAL|HALF|\d+\s*%)|PARTIAL\s+BOOK(?:ED)?|HALF\s+BOOK(?:ED)?)",
    re.IGNORECASE,
)
REPLY_SL_HIT_RE = re.compile(
    r"\b(?:SL\s*HIT|STOP\s*LOSS\s*HIT|STOPPED\s*OUT|SL\s*TRIGGERED)\b",
    re.IGNORECASE,
)
REPLY_TARGET_DONE_RE = re.compile(
    r"\b(?:TARGET\s*(?:DONE|HIT|ACHIEVED|COMPLETED)|TP\s*\d*\s*(?:DONE|HIT)|ALL\s+TARGETS?\s*(?:DONE|HIT))\b",
    re.IGNORECASE,
)
LONG_RE = re.compile(r"\bLONG\b", re.IGNORECASE)
SHORT_RE = re.compile(r"\bSHORT\b", re.IGNORECASE)


def classify_reply_update(text: str) -> list[str]:
    """Classify trade-management reply captions into canonical action tags."""
    msg = (text or "").strip()
    if not msg:
        return []
    tags: list[str] = []
    if REPLY_SL_TO_COST_RE.search(msg):
        tags.append("SL_TO_COST")
    if REPLY_PARTIAL_RE.search(msg):
        tags.append("PARTIAL_PROFIT")
    if REPLY_TARGET_DONE_RE.search(msg):
        tags.append("TARGET_DONE")
    if REPLY_SL_HIT_RE.search(msg):
        tags.append("SL_HIT")
    return tags


def prefilter_caption(caption: str, reply_to_msg_id: int | None = None) -> tuple[bool, str]:
    if reply_to_msg_id is not None:
        return False, "is_reply"
    text = (caption or "").strip()
    if not text:
        return False, "empty_caption"
    if OUTCOME_RE.search(text):
        return False, "outcome_or_report_keyword"
    has_long = bool(LONG_RE.search(text))
    has_short = bool(SHORT_RE.search(text))
    if has_long and has_short:
        return False, "ambiguous_long_and_short"
    if not (has_long or has_short):
        return False, "missing_long_or_short"
    return True, "BUY" if has_long else "SELL"


def normalize_symbol(symbol: str) -> str:
    return re.sub(r"[^A-Z0-9]", "", symbol.upper())


def badge_matches(badges: list[Badge], value: float, color: str) -> bool:
    return any(b.bg_color == color and abs(b.price - value) < 1e-6 for b in badges)


def validate_signal(
    sig: TradeSignal,
    caption: str,
    reply_to_msg_id: int | None = None,
) -> tuple[bool, list[str], dict]:
    reasons: list[str] = []
    metrics: dict = {}

    cap_ok, cap_res = prefilter_caption(caption, reply_to_msg_id)
    if not cap_ok:
        reasons.append(f"caption_skip({cap_res})")
        return False, reasons, metrics

    if not sig.is_trade_call:
        reasons.append("not_trade_call")
        return False, reasons, metrics
    if not sig.is_fresh_entry:
        reasons.append("stale_entry")
    if sig.side != cap_res:
        reasons.append(f"side_mismatch(cap={cap_res},sig={sig.side})")

    if not sig.symbol:
        reasons.append("missing_symbol")
        return False, reasons, metrics
    norm_sym = normalize_symbol(sig.symbol)
    norm_cap = normalize_symbol(caption)
    if len(norm_sym) < 5 or norm_sym not in norm_cap:
        reasons.append(f"symbol_caption_mismatch({sig.symbol})")

    if None in (sig.entry, sig.stop_loss, sig.take_profit, sig.live_price):
        reasons.append("missing_price_field")
        return False, reasons, metrics

    badges = sig.y_axis_badges
    live_badges = [b for b in badges if is_timer_badge(b)]
    trade_badges = [b for b in badges if not is_timer_badge(b)]

    if len(live_badges) != 1:
        reasons.append(f"ambiguous_live_badge_count({len(live_badges)})")
    if not any(
        b.bg_color in ("orange", "red", "green_or_teal") and abs(b.price - sig.live_price) < 1e-6
        for b in live_badges
    ):
        reasons.append(f"live_not_timer_badge({sig.live_price})")

    for color, label in [("red", "sl"), ("grey", "entry"), ("green_or_teal", "tp")]:
        count = sum(1 for b in trade_badges if b.bg_color == color)
        if count != 1:
            reasons.append(f"ambiguous_{label}_badge_count({count})")

    if not badge_matches(trade_badges, sig.stop_loss, "red"):
        reasons.append(f"sl_not_red({sig.stop_loss})")
    if not badge_matches(trade_badges, sig.entry, "grey"):
        reasons.append(f"entry_not_grey({sig.entry})")
    if not badge_matches(trade_badges, sig.take_profit, "green_or_teal"):
        reasons.append(f"tp_not_green({sig.take_profit})")

    ignored_colors = ("blue", "black", "light_grey_high_low")
    for label, val in [("entry", sig.entry), ("sl", sig.stop_loss), ("tp", sig.take_profit)]:
        if any(badge_matches(badges, val, c) for c in ignored_colors):
            reasons.append(f"{label}_uses_ignored_badge({val})")

    if sig.side == "BUY" and not (sig.stop_loss < sig.entry < sig.take_profit):
        reasons.append("bad_long_geometry")
    elif sig.side == "SELL" and not (sig.stop_loss > sig.entry > sig.take_profit):
        reasons.append("bad_short_geometry")

    risk_dist = abs(sig.entry - sig.stop_loss)
    reward_dist = abs(sig.take_profit - sig.entry)
    if sig.entry <= 0 or risk_dist <= 0:
        reasons.append("zero_risk_distance")
        return False, reasons, metrics

    sl_pct = (risk_dist / sig.entry) * 100.0
    rr = reward_dist / risk_dist
    drift_pct = (abs(sig.live_price - sig.entry) / sig.entry) * 100.0
    drift_r = abs(sig.live_price - sig.entry) / risk_dist

    metrics = {
        "shark_symbol": norm_sym,
        "sl_pct": round(sl_pct, 3),
        "rr": round(rr, 2),
        "drift_pct": round(drift_pct, 4),
        "drift_r": round(drift_r, 3),
    }

    if not (MIN_SL_PCT <= sl_pct <= MAX_SL_PCT):
        reasons.append(f"sl_pct_out_of_band({sl_pct:.2f}%)")
    if not (MIN_RR <= rr <= MAX_RR):
        reasons.append(f"rr_out_of_band({rr:.2f}R)")
    if drift_pct > MAX_CHART_DRIFT_PCT or drift_r > MAX_CHART_DRIFT_R:
        reasons.append(f"chart_drift_high({drift_pct:.3f}%,{drift_r:.2f}R)")
    if sig.confidence != "high":
        reasons.append(f"confidence_not_high({sig.confidence})")

    return len(reasons) == 0, reasons, metrics


def round_qty_placeholder(qty: float) -> float:
    # Placeholder display rounding; Phase 3 live code must snap to Shark contract step size.
    if qty < 1:
        return round(qty, 6)
    if qty < 10:
        return round(qty, 4)
    if qty < 1000:
        return round(qty, 3)
    return round(qty, 2)


def build_dry_run_payload(
    sig: TradeSignal,
    risk_usdt: float = RISK_PER_TRADE_USDT,
    max_notional_usdt: float = MAX_NOTIONAL_USDT,
) -> tuple[dict, dict]:
    risk_dist = abs(sig.entry - sig.stop_loss)
    raw_qty = risk_usdt / risk_dist
    capped = False
    if raw_qty * sig.entry > max_notional_usdt:
        raw_qty = max_notional_usdt / sig.entry
        capped = True
    qty = round_qty_placeholder(raw_qty)

    payload = {
        "side": sig.side,
        "type": ORDER_TYPE,
        "uuid": "<REDACTED_WEBHOOK_UUID>",
        "action": "NEW_ORDER",
        "symbol": normalize_symbol(sig.symbol),
        "quantity": qty,
        "marginAsset": MARGIN_ASSET,
        "stopLossPrice": sig.stop_loss,
        "takeProfitPrice": sig.take_profit,
    }
    if ORDER_TYPE == "LIMIT":
        payload["price"] = sig.entry

    sizing = {
        "notional_usdt": round(qty * sig.entry, 2),
        "est_loss_at_sl_usdt": round(qty * risk_dist, 2),
        "capped_by_max_notional": capped,
    }
    return payload, sizing


def main():
    manifest = json.loads(Path("dataset/manifest.json").read_text(encoding="utf-8"))
    by_id = {p["message_id"]: p for p in manifest}

    kept = []
    skipped = []
    for p in manifest:
        ok, res = prefilter_caption(p.get("caption", ""), p.get("reply_to_msg_id"))
        (kept if ok else skipped).append((p["message_id"], res, p.get("caption", "")[:60]))

    print(f"=== CAPTION PREFILTER AUDIT (n={len(manifest)}) ===")
    print(f"Kept (would call Gemini): {len(kept)} | Skipped (saved API calls): {len(skipped)}")
    weird_skips = [x for x in skipped if "LONG" in x[2].upper() or "SHORT" in x[2].upper()]
    if weird_skips:
        print("Skipped despite LONG/SHORT mention:", weird_skips)

    eval_path = Path("dataset/eval_sample.json")
    if not eval_path.exists():
        print("No dataset/eval_sample.json found.")
        return

    eval_rows = json.loads(eval_path.read_text(encoding="utf-8"))
    print(f"\n=== VALIDATOR DRY-RUN (risk=${RISK_PER_TRADE_USDT}, max_notional=${MAX_NOTIONAL_USDT}) ===")
    for row in eval_rows:
        if "signal" not in row:
            print(f"msg={row['message_id']} | ERROR_ROW")
            continue
        mid = row["message_id"]
        post = by_id.get(mid, {})
        sig = TradeSignal.model_validate(row["signal"])
        ok, reasons, metrics = validate_signal(
            sig,
            row.get("caption", ""),
            post.get("reply_to_msg_id"),
        )
        if ok:
            payload, sizing = build_dry_run_payload(sig)
            print(f"\nmsg={mid} | APPROVE | {metrics} | {sizing}")
            print(json.dumps(payload))
        else:
            print(f"\nmsg={mid} | REJECT/REVIEW | reasons={reasons} | {metrics}")


if __name__ == "__main__":
    main()
