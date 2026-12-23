import time

import shark_client
from state import BotState


def test_build_cancel_payload(monkeypatch):
    monkeypatch.setenv("SHARK_WEBHOOK_UUID", "test-uuid-123")
    payload = shark_client.build_cancel_payload("SOL-USDT")
    assert payload == {
        "uuid": "test-uuid-123",
        "action": "CANCEL_ORDER",
        "symbol": "SOLUSDT",
    }


def test_send_cancel_order_dry_run_and_allowlist(monkeypatch):
    monkeypatch.setenv("DRY_RUN", "true")
    monkeypatch.setenv("ALLOWED_SYMBOLS", "SOLUSDT,ETHUSDT")

    ok_res = shark_client.send_cancel_order("SOL-USDT")
    assert ok_res["ok"] is True
    assert ok_res["mode"] == "DRY_RUN"

    blocked_res = shark_client.send_cancel_order("BTCUSDT")
    assert blocked_res["ok"] is False
    assert blocked_res["mode"] == "BLOCKED"
    assert "symbol_not_in_allowlist" in blocked_res["error"]


def test_state_limit_cancels_lifecycle(tmp_path):
    state = BotState(tmp_path / "test.db")
    now = time.time()
    state.schedule_limit_cancel(101, "SOLUSDT", now - 10)
    state.schedule_limit_cancel(102, "ETHUSDT", now + 1800)

    due = state.due_limit_cancels(now_ts=now)
    assert [int(r["message_id"]) for r in due] == [101]

    state.mark_limit_cancel(101, "CANCELLED", "ok")
    assert state.due_limit_cancels(now_ts=now) == []

    # Trade closed early (e.g. TARGET_DONE) clears PENDING cancel
    assert state.cancel_pending_limit(102, "SKIPPED_TRADE_CLOSED", "TARGET_DONE") is True
    assert state.cancel_pending_limit(102, "SKIPPED_TRADE_CLOSED", "TARGET_DONE") is False
    assert state.due_limit_cancels(now_ts=now + 3600) == []
    state.close()


def test_move_sl_to_cost_short_updates_order(monkeypatch):
    monkeypatch.setenv("DRY_RUN", "false")
    monkeypatch.setenv("ALLOWED_SYMBOLS", "")
    monkeypatch.setenv("SHARK_API_KEY", "k")
    monkeypatch.setenv("SHARK_API_SECRET", "s")

    calls = []

    def fake_signed(method, endpoint, payload=None, timeout_s=10.0):
        calls.append((method, endpoint, payload))
        if endpoint == "/v1/positions/OPEN":
            return [{"contractPair": "XAUUSDT", "positionType": "SHORT", "entryPrice": 3600.0}]
        if endpoint == "/v1/order/open-orders":
            return [
                {
                    "symbol": "XAUUSDT",
                    "subType": "STOP_LOSS",
                    "clientOrderId": "sl-cid-1",
                    "stopPrice": 3620.0,
                    "curMarketPrice": 3585.0,
                }
            ]
        if endpoint == "/v1/order/edit-order":
            return {"status": "ok", **payload}
        return {}

    monkeypatch.setattr(shark_client, "_signed_request", fake_signed)
    res = shark_client.move_sl_to_cost("XAUUSDT", "SELL", price_precision=2)
    assert res["ok"] is True
    assert res["skipped"] is False
    assert res["old_sl"] == 3620.0
    assert res["new_sl"] == 3600.0
    assert calls[-1][0] == "PATCH"
    assert calls[-1][2]["clientOrderId"] == "sl-cid-1"
    assert calls[-1][2]["stopPrice"] == 3600.0


def test_move_sl_to_cost_skips_when_already_at_cost(monkeypatch):
    monkeypatch.setenv("DRY_RUN", "false")
    monkeypatch.setenv("SHARK_API_KEY", "k")
    monkeypatch.setenv("SHARK_API_SECRET", "s")

    def fake_signed(method, endpoint, payload=None, timeout_s=10.0):
        if endpoint == "/v1/positions/OPEN":
            return [{"contractPair": "XAGUSDT", "positionType": "SHORT", "entryPrice": 41.32}]
        if endpoint == "/v1/order/open-orders":
            return [
                {
                    "symbol": "XAGUSDT",
                    "subType": "STOP_LOSS",
                    "clientOrderId": "sl-cid-2",
                    "stopPrice": 41.32,
                    "curMarketPrice": 41.0,
                }
            ]
        raise AssertionError(f"Unexpected call: {endpoint}")

    monkeypatch.setattr(shark_client, "_signed_request", fake_signed)
    res = shark_client.move_sl_to_cost("XAGUSDT", "SELL", price_precision=2)
    assert res["ok"] is True
    assert res["skipped"] is True


def test_move_sl_to_cost_rejects_no_position_and_past_market(monkeypatch):
    monkeypatch.setenv("DRY_RUN", "false")
    monkeypatch.setenv("SHARK_API_KEY", "k")
    monkeypatch.setenv("SHARK_API_SECRET", "s")

    monkeypatch.setattr(shark_client, "_signed_request", lambda *a, **kw: [])
    res_no_pos = shark_client.move_sl_to_cost("SOLUSDT", "BUY")
    assert res_no_pos["ok"] is False
    assert res_no_pos["reason"] == "no_open_position"

    def fake_past(method, endpoint, payload=None, timeout_s=10.0):
        if endpoint == "/v1/positions/OPEN":
            return [{"contractPair": "SOLUSDT", "positionType": "LONG", "entryPrice": 100.0}]
        if endpoint == "/v1/order/open-orders":
            return [
                {
                    "symbol": "SOLUSDT",
                    "subType": "STOP_LOSS",
                    "clientOrderId": "sl-cid-3",
                    "stopPrice": 98.0,
                    "curMarketPrice": 99.5,
                }
            ]
        raise AssertionError("Should not edit when market already below entry")

    monkeypatch.setattr(shark_client, "_signed_request", fake_past)
    res_past = shark_client.move_sl_to_cost("SOLUSDT", "BUY")
    assert res_past["ok"] is False
    assert "market_below_entry" in res_past["reason"]


def test_cancel_unfilled_limit_skips_when_position_open(monkeypatch):
    monkeypatch.setenv("DRY_RUN", "false")
    monkeypatch.setenv("ALLOWED_SYMBOLS", "")
    monkeypatch.setenv("SHARK_API_KEY", "k")
    monkeypatch.setenv("SHARK_API_SECRET", "s")

    def fake_signed(method, endpoint, payload=None, timeout_s=10.0):
        if endpoint == "/v1/positions/OPEN":
            return [{"contractPair": "NVDAUSDT", "positionType": "SHORT", "entryPrice": 140.0}]
        raise AssertionError(f"Should not cancel when open position exists: {endpoint}")

    monkeypatch.setattr(shark_client, "_signed_request", fake_signed)
    res = shark_client.cancel_unfilled_limit_order("NVDAUSDT", "cid-1")
    assert res["ok"] is True
    assert res["skipped"] is True
    assert res["skip_status"] == "SKIPPED_POSITION_OPEN"


def test_cancel_unfilled_limit_deletes_only_unfilled_entry(monkeypatch):
    monkeypatch.setenv("DRY_RUN", "false")
    monkeypatch.setenv("ALLOWED_SYMBOLS", "")
    monkeypatch.setenv("SHARK_API_KEY", "k")
    monkeypatch.setenv("SHARK_API_SECRET", "s")

    calls = []

    def fake_signed(method, endpoint, payload=None, timeout_s=10.0):
        calls.append((method, endpoint, payload))
        if endpoint == "/v1/positions/OPEN":
            return []
        if endpoint == "/v1/order/open-orders":
            return [
                {
                    "symbol": "ZECUSDT",
                    "type": "LIMIT",
                    "placeType": "ORDER_FORM",
                    "subType": None,
                    "clientOrderId": "zec-entry-cid",
                },
                {
                    "symbol": "ZECUSDT",
                    "type": "STOP_MARKET",
                    "placeType": "POSITION",
                    "subType": "STOP_LOSS",
                    "clientOrderId": "zec-sl-cid",
                },
            ]
        if endpoint == "/v1/order/delete-order":
            return {"deleted": payload["clientOrderId"]}
        return {}

    monkeypatch.setattr(shark_client, "_signed_request", fake_signed)
    res = shark_client.cancel_unfilled_limit_order("ZECUSDT", "zec-entry-cid")
    assert res["ok"] is True
    assert res["skipped"] is False
    assert res["clientOrderId"] == "zec-entry-cid"
    assert calls[-1] == ("DELETE", "/v1/order/delete-order", {"clientOrderId": "zec-entry-cid"})


def test_cancel_unfilled_limit_fails_safe_without_api_creds(monkeypatch):
    monkeypatch.setenv("DRY_RUN", "false")
    monkeypatch.delenv("SHARK_API_KEY", raising=False)
    monkeypatch.delenv("SHARK_API_SECRET", raising=False)

    res = shark_client.cancel_unfilled_limit_order("XRPUSDT", "cid-2")
    assert res["ok"] is False
    assert res["error"] == "missing_shark_api_credentials"
