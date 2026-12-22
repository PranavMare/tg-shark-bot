from extractor import Badge, TradeSignal
from validator import classify_reply_update, prefilter_caption, validate_signal


def _make_valid_buy_signal() -> TradeSignal:
    # Entry=100, SL=99 (1% SL), TP=101.6 (1.6R), Live=100.1 (0.1% / 0.1R drift)
    return TradeSignal(
        is_trade_call=True,
        is_fresh_entry=True,
        y_axis_badges=[
            Badge(price=101.6, bg_color="green_or_teal", extra_text=""),
            Badge(price=100.5, bg_color="blue", extra_text=""),
            Badge(price=100.1, bg_color="orange", extra_text="04:12"),
            Badge(price=100.0, bg_color="grey", extra_text=""),
            Badge(price=99.0, bg_color="red", extra_text=""),
        ],
        symbol="SOL-USDT",
        side="BUY",
        entry=100.0,
        stop_loss=99.0,
        take_profit=101.6,
        live_price=100.1,
        price_basis="LAST",
        confidence="high",
        notes="",
    )


def test_prefilter_caption():
    assert prefilter_caption("SOL-USDT ~LONG TRADE", None) == (True, "BUY")
    assert prefilter_caption("ETH-USDT ~SHORT TRADE", None) == (True, "SELL")
    assert prefilter_caption("SOL-USDT ~LONG TRADE", 123) == (False, "is_reply")
    assert prefilter_caption("", None) == (False, "empty_caption")
    assert prefilter_caption("Target done!", None) == (False, "outcome_or_report_keyword")
    assert prefilter_caption("LONG or SHORT?", None) == (False, "ambiguous_long_and_short")
    assert prefilter_caption("Market looks interesting", None) == (False, "missing_long_or_short")


def test_classify_reply_update():
    assert classify_reply_update("Moved SL to cost") == ["SL_TO_COST"]
    assert classify_reply_update("Trail SL to BE now") == ["SL_TO_COST"]
    assert classify_reply_update("Partial profit booked") == ["PARTIAL_PROFIT"]
    assert classify_reply_update("Book 50% here") == ["PARTIAL_PROFIT"]
    assert classify_reply_update("SL hit") == ["SL_HIT"]
    assert classify_reply_update("Target done!") == ["TARGET_DONE"]
    assert classify_reply_update("Book partial profit & move SL to cost") == [
        "SL_TO_COST",
        "PARTIAL_PROFIT",
    ]
    assert classify_reply_update("Nice candle") == []


def test_validate_signal_accepts_clean_buy():
    sig = _make_valid_buy_signal()
    ok, reasons, metrics = validate_signal(sig, "SOL-USDT ~LONG TRADE")
    assert ok is True
    assert reasons == []
    assert metrics["shark_symbol"] == "SOLUSDT"
    assert metrics["sl_pct"] == 1.0
    assert metrics["rr"] == 1.6


def test_validate_signal_rejects_bad_cases():
    # Side mismatch
    sig = _make_valid_buy_signal()
    ok, reasons, _ = validate_signal(sig, "SOL-USDT ~SHORT TRADE")
    assert ok is False
    assert any("side_mismatch" in r for r in reasons)

    # Symbol mismatch
    ok, reasons, _ = validate_signal(sig, "BTC-USDT ~LONG TRADE")
    assert ok is False
    assert any("symbol_caption_mismatch" in r for r in reasons)

    # Using ignored EMA badge for entry
    sig_bad_badge = _make_valid_buy_signal()
    sig_bad_badge.entry = 100.5
    ok, reasons, _ = validate_signal(sig_bad_badge, "SOL-USDT ~LONG TRADE")
    assert ok is False
    assert any("entry_uses_ignored_badge" in r for r in reasons)

    # Chart drift too high
    sig_drift = _make_valid_buy_signal()
    sig_drift.live_price = 100.5
    sig_drift.y_axis_badges[2] = Badge(price=100.5, bg_color="orange", extra_text="04:12")
    ok, reasons, _ = validate_signal(sig_drift, "SOL-USDT ~LONG TRADE")
    assert ok is False
    assert any("chart_drift_high" in r for r in reasons)

    # Low confidence
    sig_low = _make_valid_buy_signal()
    sig_low.confidence = "medium"
    ok, reasons, _ = validate_signal(sig_low, "SOL-USDT ~LONG TRADE")
    assert ok is False
    assert any("confidence_not_high" in r for r in reasons)
