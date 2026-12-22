import time

from shark_market import SharkMarketClient


def _make_mock_client(live_price: float = 100.1) -> SharkMarketClient:
    cli = SharkMarketClient(ttl_s=3600.0)
    cli._loaded_ts = time.time()
    cli.conversion_rates = {"INR_MARGIN_USDT": 106.0}
    cli._contracts = {
        "SOLUSDT": {
            "name": "SOLUSDT",
            "quoteAsset": "USDT",
            "marginAssetsSupported": ["USDT", "INR"],
            "orderTypes": ["LIMIT", "MARKET"],
            "pricePrecision": 2,
            "quantityPrecision": 2,
            "maxLeverage": 20,
            "limitPriceVarAllowed": 0.15,
            "makerFee": 0.02,
            "takerFee": 0.06,
            "filters": [
                {"filterType": "LIMIT_QTY_SIZE", "minQty": "0.01", "maxQty": "10000"},
                {"filterType": "MIN_NOTIONAL", "notional": "5"},
            ],
        },
        "BTCUSDT": {
            "name": "BTCUSDT",
            "quoteAsset": "USDT",
            "marginAssetsSupported": ["USDT", "INR"],
            "orderTypes": ["LIMIT", "MARKET"],
            "pricePrecision": 1,
            "quantityPrecision": 3,
            "maxLeverage": 50,
            "limitPriceVarAllowed": 0.15,
            "filters": [
                {"filterType": "LIMIT_QTY_SIZE", "minQty": "0.002", "maxQty": "100"},
                {"filterType": "MIN_NOTIONAL", "notional": "115"},
            ],
        },
        "TESTINR": {
            "name": "TESTINR",
            "quoteAsset": "INR",
            "marginAssetsSupported": ["INR"],
            "orderTypes": ["LIMIT"],
            "pricePrecision": 2,
            "quantityPrecision": 2,
            "filters": [],
        },
    }
    cli.get_live_price = lambda sym, timeout_s=8.0: (live_price, 1700000000000)
    return cli


def test_build_precise_order_rounding_and_sizing():
    cli = _make_mock_client(live_price=100.1)
    ok, reasons, payload, meta = cli.build_precise_order(
        symbol="SOL-USDT",
        side="BUY",
        order_type="LIMIT",
        margin_asset="INR",
        entry=100.004,
        stop_loss=98.996,
        take_profit=101.604,
        risk_usdt=0.5,
        max_notional_usdt=50.0,
        price_basis="LAST",
        max_live_drift_pct=0.50,
        max_live_drift_r=0.45,
        check_live=True,
    )
    assert ok is True
    assert reasons == []
    assert payload["symbol"] == "SOLUSDT"
    assert payload["price"] == 100.0
    assert payload["stopLossPrice"] == 99.0
    assert payload["takeProfitPrice"] == 101.6
    # risk=0.5 / dist=1.0 -> 0.50 qty -> $50.0 notional (at cap)
    assert payload["quantity"] == 0.5
    assert meta["notional_usdt"] == 50.0
    assert meta["live_drift_pct"] == 0.1


def test_build_precise_order_caps_notional():
    cli = _make_mock_client(live_price=100.0)
    # Tight SL (0.50) with risk=0.5 would want 1.0 qty ($100), capped to $50 -> 0.50 qty
    ok, _, payload, meta = cli.build_precise_order(
        symbol="SOLUSDT",
        side="BUY",
        order_type="LIMIT",
        margin_asset="INR",
        entry=100.0,
        stop_loss=99.5,
        take_profit=101.0,
        risk_usdt=0.5,
        max_notional_usdt=50.0,
        check_live=False,
    )
    assert ok is True
    assert meta["capped_by_max_notional"] is True
    assert payload["quantity"] == 0.5


def test_build_precise_order_blocks_non_usdt_quote_and_min_notional():
    cli = _make_mock_client()
    ok, reasons, payload, _ = cli.build_precise_order(
        symbol="TESTINR",
        side="BUY",
        order_type="LIMIT",
        margin_asset="INR",
        entry=100.0,
        stop_loss=99.0,
        take_profit=102.0,
        risk_usdt=0.5,
        max_notional_usdt=50.0,
        check_live=False,
    )
    assert ok is False
    assert payload is None
    assert reasons == ["unsupported_quote_asset(INR)"]

    ok_btc, reasons_btc, _, _ = cli.build_precise_order(
        symbol="BTCUSDT",
        side="BUY",
        order_type="LIMIT",
        margin_asset="INR",
        entry=50000.0,
        stop_loss=49500.0,
        take_profit=51000.0,
        risk_usdt=0.5,
        max_notional_usdt=50.0,
        check_live=False,
    )
    assert ok_btc is False
    assert any("below_min_notional" in r for r in reasons_btc)


def test_build_precise_order_live_drift_and_mark_allowance():
    # Drift is 0.60% (0.60% > 0.50% for LAST, but <= 0.65% for MARK; R=0.60/2.0=0.30R <= 0.45R)
    cli = _make_mock_client(live_price=100.6)
    ok_last, reasons_last, _, _ = cli.build_precise_order(
        symbol="SOLUSDT",
        side="BUY",
        order_type="LIMIT",
        margin_asset="INR",
        entry=100.0,
        stop_loss=98.0,
        take_profit=103.5,
        risk_usdt=0.5,
        max_notional_usdt=50.0,
        price_basis="LAST",
        max_live_drift_pct=0.50,
        max_live_drift_r=0.45,
        check_live=True,
    )
    assert ok_last is False
    assert any("live_drift_high" in r for r in reasons_last)

    ok_mark, reasons_mark, _, _ = cli.build_precise_order(
        symbol="SOLUSDT",
        side="BUY",
        order_type="LIMIT",
        margin_asset="INR",
        entry=100.0,
        stop_loss=98.0,
        take_profit=103.5,
        risk_usdt=0.5,
        max_notional_usdt=50.0,
        price_basis="MARK",
        max_live_drift_pct=0.50,
        max_live_drift_r=0.45,
        check_live=True,
    )
    assert ok_mark is True
    assert reasons_mark == []
