import hashlib
import hmac
import json
import os
import time
import urllib.error
import urllib.parse
import urllib.request
from decimal import Decimal, ROUND_HALF_UP

from dotenv import load_dotenv

load_dotenv()

SHARK_API_BASE = "https://api.sharkexchange.in"


def is_dry_run() -> bool:
    return os.getenv("DRY_RUN", "true").strip().lower() != "false"


def get_allowed_symbols() -> set[str]:
    raw = os.getenv("ALLOWED_SYMBOLS", "").strip()
    if not raw:
        return set()
    return {s.strip().upper().replace("-", "") for s in raw.split(",") if s.strip()}


def build_live_payload(dry_payload: dict) -> dict:
    uuid = os.getenv("SHARK_WEBHOOK_UUID", "").strip()
    if not uuid:
        raise ValueError("SHARK_WEBHOOK_UUID is missing in .env")
    payload = dict(dry_payload)
    payload["uuid"] = uuid
    return payload


def build_cancel_payload(symbol: str) -> dict:
    uuid = os.getenv("SHARK_WEBHOOK_UUID", "").strip()
    if not uuid:
        raise ValueError("SHARK_WEBHOOK_UUID is missing in .env")
    return {
        "uuid": uuid,
        "action": "CANCEL_ORDER",
        "symbol": symbol.strip().upper().replace("-", ""),
    }


def _post_webhook(symbol: str, payload_fn, timeout_s: float = 10.0) -> dict:
    allowed = get_allowed_symbols()
    if allowed and symbol not in allowed:
        return {
            "ok": False,
            "mode": "BLOCKED",
            "status_code": None,
            "response_text": "",
            "error": f"symbol_not_in_allowlist({symbol})",
        }

    if is_dry_run():
        return {
            "ok": True,
            "mode": "DRY_RUN",
            "status_code": None,
            "response_text": "Simulated send (DRY_RUN=true); no HTTP request made.",
            "error": "",
        }

    url = os.getenv("SHARK_WEBHOOK_URL", "").strip()
    if not url or not url.startswith("https://"):
        return {
            "ok": False,
            "mode": "LIVE",
            "status_code": None,
            "response_text": "",
            "error": "SHARK_WEBHOOK_URL missing or not https://",
        }

    payload = payload_fn()
    body = json.dumps(payload, separators=(",", ":")).encode("utf-8")
    req = urllib.request.Request(
        url=url,
        data=body,
        headers={"Content-Type": "application/json", "User-Agent": "Mozilla/5.0"},
        method="POST",
    )

    try:
        with urllib.request.urlopen(req, timeout=timeout_s) as resp:
            text = resp.read().decode("utf-8", errors="replace")[:4000]
            return {
                "ok": 200 <= resp.status < 300,
                "mode": "LIVE",
                "status_code": resp.status,
                "response_text": text,
                "error": "",
            }
    except urllib.error.HTTPError as exc:
        err_text = exc.read().decode("utf-8", errors="replace")[:500]
        return {
            "ok": False,
            "mode": "LIVE",
            "status_code": exc.code,
            "response_text": err_text.replace(url, "<REDACTED_WEBHOOK_URL>"),
            "error": f"http_{exc.code}",
        }
    except Exception as exc:
        msg = str(exc).replace(url, "<REDACTED_WEBHOOK_URL>")
        return {
            "ok": False,
            "mode": "LIVE",
            "status_code": None,
            "response_text": "",
            "error": f"{type(exc).__name__}: {msg}",
        }


def send_webhook_order(dry_payload: dict, timeout_s: float = 10.0) -> dict:
    symbol = str(dry_payload.get("symbol", "")).upper().replace("-", "")
    return _post_webhook(symbol, lambda: build_live_payload(dry_payload), timeout_s=timeout_s)


def send_cancel_order(symbol: str, timeout_s: float = 10.0) -> dict:
    sym = symbol.strip().upper().replace("-", "")
    return _post_webhook(sym, lambda: build_cancel_payload(sym), timeout_s=timeout_s)


def _get_api_creds() -> tuple[str, str]:
    key = os.getenv("SHARK_API_KEY", "").strip()
    secret = os.getenv("SHARK_API_SECRET", "").strip()
    return key, secret


def _sign_hmac(secret: str, data: str) -> str:
    return hmac.new(
        secret.encode("utf-8"),
        data.encode("utf-8"),
        hashlib.sha256,
    ).hexdigest()


def _signed_request(
    method: str,
    endpoint: str,
    payload: dict | None = None,
    timeout_s: float = 10.0,
):
    key, secret = _get_api_creds()
    if not key or not secret:
        raise ValueError("SHARK_API_KEY or SHARK_API_SECRET is missing in .env")

    data = dict(payload or {})
    data["timestamp"] = int(time.time() * 1000)

    m = method.upper()
    headers = {"api-key": key, "User-Agent": "Mozilla/5.0"}
    if m == "GET":
        qs = urllib.parse.urlencode(data)
        headers["signature"] = _sign_hmac(secret, qs)
        url = f"{SHARK_API_BASE}{endpoint}?{qs}"
        body = None
    else:
        body_str = json.dumps(data, separators=(",", ":"))
        headers["signature"] = _sign_hmac(secret, body_str)
        headers["Content-Type"] = "application/json"
        url = f"{SHARK_API_BASE}{endpoint}"
        body = body_str.encode("utf-8")

    req = urllib.request.Request(url=url, data=body, headers=headers, method=m)
    try:
        with urllib.request.urlopen(req, timeout=timeout_s) as resp:
            raw = resp.read().decode("utf-8", errors="replace")
            return json.loads(raw) if raw else {}
    except urllib.error.HTTPError as exc:
        err_text = exc.read().decode("utf-8", errors="replace")[:400]
        raise RuntimeError(f"Shark REST HTTP {exc.code} on {endpoint}: {err_text}") from None
    except Exception as exc:
        raise RuntimeError(f"Shark REST error on {endpoint}: {type(exc).__name__}: {exc}") from None


def get_open_positions(timeout_s: float = 10.0) -> list[dict]:
    res = _signed_request("GET", "/v1/positions/OPEN", timeout_s=timeout_s)
    return res if isinstance(res, list) else []


def get_open_orders(timeout_s: float = 10.0) -> list[dict]:
    res = _signed_request("GET", "/v1/order/open-orders", timeout_s=timeout_s)
    return res if isinstance(res, list) else []


def edit_order_stop_price(
    client_order_id: str,
    stop_price: float,
    timeout_s: float = 10.0,
) -> dict:
    res = _signed_request(
        "PATCH",
        "/v1/order/edit-order",
        {"clientOrderId": client_order_id, "stopPrice": stop_price},
        timeout_s=timeout_s,
    )
    return res if isinstance(res, dict) else {"raw": res}


def delete_order_by_client_id(
    client_order_id: str,
    timeout_s: float = 10.0,
) -> dict:
    res = _signed_request(
        "DELETE",
        "/v1/order/delete-order",
        {"clientOrderId": client_order_id},
        timeout_s=timeout_s,
    )
    return res if isinstance(res, dict) else {"raw": res}


def cancel_unfilled_limit_order(
    symbol: str,
    client_order_id: str | None = None,
    timeout_s: float = 10.0,
) -> dict:
    """Safely cancel ONLY an unfilled LIMIT entry order via REST API.

    Never falls back to the symbol-wide CANCEL_ORDER webhook because that webhook
    also cancels active TP/SL bracket orders on filled positions.
    """
    sym = symbol.strip().upper().replace("-", "")
    allowed = get_allowed_symbols()
    if allowed and sym not in allowed:
        return {
            "ok": False,
            "mode": "BLOCKED",
            "skipped": False,
            "status_code": None,
            "response_text": "",
            "error": f"symbol_not_in_allowlist({sym})",
        }

    if is_dry_run():
        return {
            "ok": True,
            "mode": "DRY_RUN",
            "skipped": False,
            "status_code": None,
            "response_text": "Simulated cancel (DRY_RUN=true); no HTTP request made.",
            "error": "",
        }

    key, secret = _get_api_creds()
    if not key or not secret:
        return {
            "ok": False,
            "mode": "LIVE",
            "skipped": False,
            "status_code": None,
            "response_text": "",
            "error": "missing_shark_api_credentials",
        }

    try:
        positions = get_open_positions(timeout_s=timeout_s)
        has_open_pos = any(
            str(p.get("contractPair", "")).upper().replace("-", "") == sym
            for p in positions
        )
        if has_open_pos:
            return {
                "ok": True,
                "mode": "LIVE",
                "skipped": True,
                "skip_status": "SKIPPED_POSITION_OPEN",
                "status_code": 200,
                "response_text": "Open position exists; TP/SL left untouched.",
                "error": "",
            }

        orders = get_open_orders(timeout_s=timeout_s)
        candidates = [
            o
            for o in orders
            if str(o.get("symbol", "")).upper().replace("-", "") == sym
            and str(o.get("type", "")).upper() == "LIMIT"
            and str(o.get("placeType", "")).upper() != "POSITION"
            and str(o.get("subType", "")).upper() not in ("STOP_LOSS", "TAKE_PROFIT")
            and o.get("clientOrderId")
        ]
        target = None
        if client_order_id:
            target = next(
                (o for o in candidates if str(o.get("clientOrderId")) == str(client_order_id)),
                None,
            )
        elif candidates:
            target = candidates[0]

        if target is None:
            return {
                "ok": True,
                "mode": "LIVE",
                "skipped": True,
                "skip_status": "SKIPPED_NO_OPEN_LIMIT",
                "status_code": 200,
                "response_text": "No unfilled LIMIT entry order found.",
                "error": "",
            }

        target_cid = str(target["clientOrderId"])
        resp = delete_order_by_client_id(target_cid, timeout_s=timeout_s)
        return {
            "ok": True,
            "mode": "LIVE",
            "skipped": False,
            "clientOrderId": target_cid,
            "status_code": 200,
            "response_text": json.dumps(resp)[:1000],
            "error": "",
        }
    except Exception as exc:
        return {
            "ok": False,
            "mode": "LIVE",
            "skipped": False,
            "status_code": None,
            "response_text": "",
            "error": str(exc),
        }


def move_sl_to_cost(
    symbol: str,
    side: str,
    fallback_entry: float | None = None,
    price_precision: int | None = None,
    timeout_s: float = 10.0,
) -> dict:
    sym = symbol.strip().upper().replace("-", "")
    allowed = get_allowed_symbols()
    if allowed and sym not in allowed:
        return {"ok": False, "mode": "BLOCKED", "reason": f"symbol_not_in_allowlist({sym})"}

    if is_dry_run():
        return {"ok": True, "mode": "DRY_RUN", "reason": "simulated (DRY_RUN=true)"}

    key, secret = _get_api_creds()
    if not key or not secret:
        return {"ok": False, "mode": "LIVE", "reason": "missing_shark_api_credentials"}

    expected_pos_type = "LONG" if side.upper() == "BUY" else "SHORT"
    positions = get_open_positions(timeout_s=timeout_s)
    pos = next(
        (
            p
            for p in positions
            if str(p.get("contractPair", "")).upper().replace("-", "") == sym
            and str(p.get("positionType", "")).upper() == expected_pos_type
        ),
        None,
    )
    if pos is None:
        return {"ok": False, "mode": "LIVE", "reason": "no_open_position"}

    raw_entry = pos.get("entryPrice") or fallback_entry
    if raw_entry is None:
        return {"ok": False, "mode": "LIVE", "reason": "missing_entry_price"}

    target_sl = float(raw_entry)
    if price_precision is not None:
        p_step = Decimal("10") ** (-int(price_precision))
        target_sl = float(Decimal(str(target_sl)).quantize(p_step, rounding=ROUND_HALF_UP))

    orders = get_open_orders(timeout_s=timeout_s)
    sl_order = next(
        (
            o
            for o in orders
            if str(o.get("symbol", "")).upper().replace("-", "") == sym
            and str(o.get("subType", "")).upper() == "STOP_LOSS"
            and o.get("clientOrderId")
        ),
        None,
    )
    if sl_order is None:
        return {"ok": False, "mode": "LIVE", "reason": "no_open_sl_order"}

    current_sl = sl_order.get("stopPrice")
    if current_sl is not None:
        cur_sl_f = float(current_sl)
        if expected_pos_type == "LONG" and cur_sl_f >= target_sl:
            return {
                "ok": True,
                "mode": "LIVE",
                "skipped": True,
                "new_sl": cur_sl_f,
                "reason": f"sl_already_at_or_above_cost({cur_sl_f})",
            }
        if expected_pos_type == "SHORT" and cur_sl_f <= target_sl:
            return {
                "ok": True,
                "mode": "LIVE",
                "skipped": True,
                "new_sl": cur_sl_f,
                "reason": f"sl_already_at_or_below_cost({cur_sl_f})",
            }

    mkt = sl_order.get("curMarketPrice")
    if mkt is not None:
        mkt_f = float(mkt)
        if expected_pos_type == "LONG" and mkt_f <= target_sl:
            return {
                "ok": False,
                "mode": "LIVE",
                "reason": f"market_below_entry(mkt={mkt_f}<=entry={target_sl})",
            }
        if expected_pos_type == "SHORT" and mkt_f >= target_sl:
            return {
                "ok": False,
                "mode": "LIVE",
                "reason": f"market_above_entry(mkt={mkt_f}>=entry={target_sl})",
            }

    resp = edit_order_stop_price(
        str(sl_order["clientOrderId"]),
        target_sl,
        timeout_s=timeout_s,
    )
    return {
        "ok": True,
        "mode": "LIVE",
        "skipped": False,
        "old_sl": current_sl,
        "new_sl": target_sl,
        "clientOrderId": sl_order["clientOrderId"],
        "response": resp,
    }
