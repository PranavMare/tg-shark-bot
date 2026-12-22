import json
import os
import urllib.error
import urllib.request

from dotenv import load_dotenv

load_dotenv()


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
