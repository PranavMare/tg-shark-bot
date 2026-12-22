from state import BotState


def test_analytics_trade_win_and_events(tmp_path):
    state = BotState(tmp_path / "analytics.db")
    state.record_trade(
        message_id=200,
        symbol="SOLUSDT",
        side="BUY",
        order_type="LIMIT",
        margin_asset="INR",
        dry_run=False,
        entry_price=100.0,
        stop_loss=99.0,
        take_profit=101.6,
        quantity=0.5,
        notional_usdt=50.0,
        notional_inr=5300.0,
        est_risk_usdt=0.5,
        sl_pct=1.0,
        rr_target=1.6,
        chart_live_price=100.1,
        shark_live_price=100.1,
        live_drift_pct=0.1,
        live_drift_r=0.1,
        price_basis="LAST",
        confidence="high",
        leverage=20.0,
        shark_order_id="ord-123",
    )
    state.record_trade_event(200, "ORDER_PLACED", tags="EXECUTED", detail="SOLUSDT BUY")
    state.apply_trade_outcome(200, ["PARTIAL_PROFIT"])
    row = state.conn.execute("SELECT * FROM trades WHERE message_id = 200").fetchone()
    assert row["outcome"] == "PARTIAL_PROFIT"
    assert row["order_status"] == "OPEN"

    state.apply_trade_outcome(200, ["TARGET_DONE"])
    row = state.conn.execute("SELECT * FROM trades WHERE message_id = 200").fetchone()
    assert row["outcome"] == "TARGET_DONE"
    assert row["order_status"] == "CLOSED"
    assert row["est_pnl_usdt"] == 0.8
    assert row["est_pnl_r"] == 1.6
    state.close()


def test_analytics_sl_to_cost_then_breakeven(tmp_path):
    state = BotState(tmp_path / "analytics.db")
    state.record_trade(
        message_id=201,
        symbol="ETHUSDT",
        side="SELL",
        order_type="LIMIT",
        margin_asset="INR",
        dry_run=True,
        entry_price=2000.0,
        stop_loss=2020.0,
        take_profit=1968.0,
        quantity=0.025,
        est_risk_usdt=0.5,
        rr_target=1.6,
    )
    state.apply_trade_outcome(201, ["SL_TO_COST"])
    state.apply_trade_outcome(201, ["SL_HIT"])
    row = state.conn.execute("SELECT * FROM trades WHERE message_id = 201").fetchone()
    assert row["outcome"] == "BREAKEVEN"
    assert row["est_pnl_usdt"] == 0.0
    assert row["est_pnl_r"] == 0.0
    state.close()


def test_analytics_auto_cancel_30m(tmp_path):
    state = BotState(tmp_path / "analytics.db")
    state.record_trade(
        message_id=202,
        symbol="AAVEUSDT",
        side="BUY",
        order_type="LIMIT",
        margin_asset="INR",
        dry_run=False,
        entry_price=150.0,
        stop_loss=148.0,
        take_profit=153.2,
        quantity=0.25,
        est_risk_usdt=0.5,
        rr_target=1.6,
    )
    state.apply_trade_outcome(202, ["AUTO_CANCEL_30M"])
    row = state.conn.execute("SELECT * FROM trades WHERE message_id = 202").fetchone()
    assert row["order_status"] == "CANCELLED_30M"
    assert row["outcome"] == "CANCELLED_30M"
    assert row["est_pnl_usdt"] == 0.0
    assert row["est_pnl_r"] == 0.0
    state.close()
