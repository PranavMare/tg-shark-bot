import asyncio
import json
from types import SimpleNamespace

from bot import resolve_reply_context
from state import BotState


def test_resolve_reply_context_direct_db_hit(tmp_path):
    state = BotState(tmp_path / "test.db")
    state.record(
        100,
        "EXECUTED",
        symbol="SOLUSDT",
        side="SELL",
        payload_json=json.dumps({"price": 52.6}),
    )
    msg = SimpleNamespace(id=110, reply_to_msg_id=100, text="Moved SL to cost")
    res = asyncio.run(resolve_reply_context(state, msg))
    state.close()
    assert res == "SOLUSDT SELL (reply to #100 | EXECUTED, Entry 52.6)"


def test_resolve_reply_context_walks_reply_chain(tmp_path):
    state = BotState(tmp_path / "test.db")
    state.record(
        100,
        "EXECUTED",
        symbol="SOLUSDT",
        side="SELL",
        payload_json=json.dumps({"price": 52.6}),
    )
    state.record(105, "SKIPPED_CAPTION", reasons="is_reply")

    parent_105 = SimpleNamespace(id=105, reply_to_msg_id=100, text="Partial profit")

    async def get_reply():
        return parent_105

    msg = SimpleNamespace(
        id=111,
        reply_to_msg_id=105,
        text="Target done",
        get_reply_message=get_reply,
    )
    res = asyncio.run(resolve_reply_context(state, msg))
    state.close()
    assert res == "SOLUSDT SELL (reply to #100 | EXECUTED, Entry 52.6)"


def test_resolve_reply_context_prebot_fallback(tmp_path):
    state = BotState(tmp_path / "test.db")
    parent_50 = SimpleNamespace(
        id=50,
        reply_to_msg_id=None,
        text="ETH-USDT ~SHORT TRADE ~9-45EMA",
    )

    async def get_reply():
        return parent_50

    msg = SimpleNamespace(
        id=112,
        reply_to_msg_id=50,
        text="Moved SL to cost",
        get_reply_message=get_reply,
    )
    res = asyncio.run(resolve_reply_context(state, msg))
    state.close()
    assert res == "ETHUSDT (reply to #50 | pre-bot)"


def test_resolve_reply_context_non_reply_returns_none(tmp_path):
    state = BotState(tmp_path / "test.db")
    msg = SimpleNamespace(id=113, reply_to_msg_id=None, text="Random message")
    res = asyncio.run(resolve_reply_context(state, msg))
    state.close()
    assert res is None
