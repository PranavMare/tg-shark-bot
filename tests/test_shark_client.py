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
