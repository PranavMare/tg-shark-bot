import base64
import json
import os
import re
import sys
import time
from pathlib import Path
from typing import Literal

from dotenv import load_dotenv
from google import genai
from pydantic import BaseModel, Field

load_dotenv()

MODEL_ID = "gemini-3.5-flash-lite"

SYSTEM_PROMPT = """You extract structured trade setups from a Telegram trading channel's caption and TradingView chart screenshot.

Channel format cues:
- New setups typically have captions like "ETH-USDT ~SHORT TRADE ~following 9-45EMA breakout" (or LONG TRADE / crossover).
- Outcome updates are typically replies with captions like "Target done" or profit screenshots.

Step 1 — List ONLY solid colored/boxed price badges on the right Y-axis from top to bottom inside y_axis_badges.
- Skip plain unboxed grid numbers.
- One taller two-line rectangle containing a price on the top line and an MM:SS candle countdown timer on the bottom line represents ONE badge: put the top-line price in `price` and the bottom-line MM:SS text verbatim in `extra_text`. Keep the timer digits strictly inside `extra_text`, separate from `price`.
- Verify that the live price matches the readout shown in the chart header and that badges stay ordered from highest price at the top to lowest at the bottom.
- Having two green_or_teal badges (or two red badges) is normal when the live candle shares the TP (or SL) color—include the outermost top and bottom badges too.
- Classify each solid badge by its background color:
  red, green_or_teal, grey, orange, blue, black, light_grey_high_low, or other.

Step 2 — Map the trade fields strictly using those colored badges:
- is_trade_call=true only for a new LONG or SHORT trade entry setup with the TradingView Long/Short position tool box drawn on the chart.
- is_trade_call=false for target-hit updates, recaps, SL-hit posts, or general commentary.
- is_fresh_entry=true only if live price is near the entry border and has not already hit or moved deep toward take-profit or stop-loss.
- stop_loss = red badge without a countdown timer, aligned to the red/pink zone outer edge.
- entry = grey badge aligned to the border between the red and teal zones (may touch the live-price badge and omit decimals).
- take_profit = green_or_teal badge without a countdown timer, aligned to the teal zone outer edge.
- live_price = the badge carrying the MM:SS countdown timer (regardless of whether its background is green_or_teal, orange, or red).
- Do not assign blue badges (9 EMA), black badges (45 EMA), or light_grey_high_low labels to entry, stop_loss, or take_profit.
- Return null and lower confidence if a price is occluded or missing.
- If the caption and chart disagree, set confidence="low" and explain why in notes."""


class Badge(BaseModel):
    price: float
    bg_color: Literal[
        "red",
        "green_or_teal",
        "grey",
        "orange",
        "blue",
        "black",
        "light_grey_high_low",
        "other",
    ]
    extra_text: str = Field(
        description="Extra label inside the badge such as High, Low, or countdown timer; empty if none."
    )


class TradeSignal(BaseModel):
    is_trade_call: bool = Field(
        description="True only for a new LONG or SHORT trade setup post with position tool box."
    )
    is_fresh_entry: bool = Field(
        description="True only if live price is near entry and has not already run into TP/SL."
    )
    y_axis_badges: list[Badge] = Field(
        description="ONLY solid colored/boxed price badges on the right Y-axis, ordered top to bottom. Omit plain grid ticks."
    )
    symbol: str | None = Field(
        description="Ticker pair from caption/chart, e.g. ETH-USDT or NVDA-USDT. Null if not a trade."
    )
    side: Literal["BUY", "SELL", "NONE"] = Field(
        description="BUY for LONG TRADE, SELL for SHORT TRADE, NONE otherwise."
    )
    entry: float | None = Field(
        description="Grey Y-axis badge at border between red and teal zones. Null if missing/occluded."
    )
    stop_loss: float | None = Field(
        description="Red Y-axis badge WITHOUT countdown timer at outer edge of red zone. Null if missing/occluded."
    )
    take_profit: float | None = Field(
        description="Green/teal Y-axis badge WITHOUT countdown timer at outer edge of teal zone. Null if missing/occluded."
    )
    live_price: float | None = Field(
        description="Y-axis badge WITH the MM:SS candle countdown timer (may be green_or_teal, orange, or red). Null if unreadable."
    )
    price_basis: Literal["MARK", "LAST", "UNKNOWN"] = Field(
        description="Price basis shown on chart header: Mark Price or Last Price."
    )
    confidence: Literal["high", "medium", "low"] = Field(
        description="high only if caption and chart match and all 3 trade badges are clearly readable."
    )
    notes: str = Field(
        description="Short note explaining occlusions, recaps, disagreements, or warnings."
    )


TIMER_RE = re.compile(r"\b\d{1,2}:\d{2}(?::\d{2})?\b")


def is_timer_badge(badge: Badge) -> bool:
    return bool(TIMER_RE.search(badge.extra_text or ""))


def has_color(badges: list[Badge], value: float, color: str) -> bool:
    return any(b.bg_color == color and abs(b.price - value) < 1e-6 for b in badges)


def check_signal(sig: TradeSignal) -> list[str]:
    if not sig.is_trade_call:
        return []
    issues = []
    if sig.entry is None or sig.stop_loss is None or sig.take_profit is None:
        issues.append("missing_level")
        return issues

    b = sig.y_axis_badges
    trade_b = [x for x in b if not is_timer_badge(x)]
    if not has_color(trade_b, sig.stop_loss, "red"):
        issues.append(f"sl_not_red({sig.stop_loss})")
    if not has_color(trade_b, sig.entry, "grey"):
        issues.append(f"entry_not_grey({sig.entry})")
    if not has_color(trade_b, sig.take_profit, "green_or_teal"):
        issues.append(f"tp_not_green({sig.take_profit})")

    bad_colors = ("blue", "black", "light_grey_high_low")
    for label, val in [("entry", sig.entry), ("sl", sig.stop_loss), ("tp", sig.take_profit)]:
        if any(has_color(b, val, c) for c in bad_colors):
            issues.append(f"{label}_uses_ignored_badge({val})")

    if sig.side == "SELL" and not (sig.stop_loss > sig.entry > sig.take_profit):
        issues.append("bad_short_geometry")
    elif sig.side == "BUY" and not (sig.stop_loss < sig.entry < sig.take_profit):
        issues.append("bad_long_geometry")
    elif sig.side not in ("BUY", "SELL"):
        issues.append(f"invalid_side({sig.side})")

    return issues


def analyze_post(
    client: genai.Client,
    post: dict,
    model: str = MODEL_ID,
    thinking_level: str = "minimal",
) -> tuple[TradeSignal, float]:
    img_path = Path(post["image_path"])
    img_b64 = base64.b64encode(img_path.read_bytes()).decode("utf-8")
    mime_type = "image/png" if img_path.suffix.lower() == ".png" else "image/jpeg"

    is_reply = post.get("reply_to_msg_id") is not None
    user_text = (
        f"Message ID: {post['message_id']}\n"
        f"Is reply to earlier post: {is_reply}\n"
        f"Caption:\n{post.get('caption', '')}"
    )

    t0 = time.perf_counter()
    interaction = client.interactions.create(
        model=model,
        system_instruction=SYSTEM_PROMPT,
        input=[
            {"type": "text", "text": user_text},
            {
                "type": "image",
                "data": img_b64,
                "mime_type": mime_type,
                "resolution": "high",
            },
        ],
        generation_config={"thinking_level": thinking_level},
        response_format={
            "type": "text",
            "mime_type": "application/json",
            "schema": TradeSignal.model_json_schema(),
        },
    )
    elapsed = time.perf_counter() - t0
    signal = TradeSignal.model_validate_json(interaction.output_text)
    return signal, elapsed


def main():
    if not os.getenv("GEMINI_API_KEY"):
        sys.exit("GEMINI_API_KEY is missing in .env")

    manifest = json.loads(Path("dataset/manifest.json").read_text(encoding="utf-8"))
    by_id = {str(p["message_id"]): p for p in manifest}

    args = sys.argv[1:]
    thinking_level = "minimal"
    if "--level" in args:
        i = args.index("--level")
        if i + 1 >= len(args):
            sys.exit("Missing value after --level (minimal, low, or medium)")
        thinking_level = args[i + 1]
        del args[i : i + 2]

    if len(args) == 2 and args[0] == "--sample":
        n = int(args[1])
        posts = [p for p in manifest if p.get("reply_to_msg_id") is None][-n:]
        pause_s = 4.5
    elif len(args) >= 1:
        posts = [by_id[mid] for mid in args if mid in by_id]
        pause_s = 0.0
    else:
        sys.exit("Usage: python extractor.py [--level minimal|low|medium] (--sample 10 | <msg_id ...>)")

    client = genai.Client()
    results = []
    for idx, post in enumerate(posts):
        mid = post["message_id"]
        try:
            sig, elapsed = analyze_post(client, post, thinking_level=thinking_level)
            issues = check_signal(sig)
            status = "PASS" if not issues else "CHECK: " + ", ".join(issues)
            print(
                f"[{idx + 1}/{len(posts)}] msg={mid} | {sig.symbol or '-':<12} | {sig.side:<4} | "
                f"trade={str(sig.is_trade_call):<5} fresh={str(sig.is_fresh_entry):<5} | "
                f"E={sig.entry} SL={sig.stop_loss} TP={sig.take_profit} | "
                f"badges={len(sig.y_axis_badges)} | {elapsed:.2f}s | {status}"
            )
            results.append({
                "message_id": mid,
                "caption": post.get("caption", ""),
                "image_path": post["image_path"],
                "latency_s": round(elapsed, 2),
                "issues": issues,
                "signal": sig.model_dump(),
            })
        except Exception as exc:
            print(f"[{idx + 1}/{len(posts)}] msg={mid} | ERROR: {exc}")
            results.append({"message_id": mid, "error": str(exc)})

        if pause_s and idx < len(posts) - 1:
            time.sleep(pause_s)

    out_path = Path("dataset/eval_sample.json")
    out_path.write_text(json.dumps(results, indent=2, ensure_ascii=False), encoding="utf-8")
    print(f"\nSaved full output to {out_path}")


if __name__ == "__main__":
    main()
