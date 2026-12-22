import json
import sys
import time
import urllib.error
import urllib.request
from decimal import Decimal, ROUND_DOWN, ROUND_HALF_UP

SHARK_API_BASE = "https://api.sharkexchange.in"
EXCHANGE_INFO_TTL_S = 3600.0
DEFAULT_TARGETS = [
    "AAVEUSDT",
    "BTCUSDT",
    "ETHUSDT",
    "MUUSDT",
    "NVDAUSDT",
    "SKHYNIXUSDT",
    "SNDKUSDT",
    "SOLUSDT",
    "XRPUSDT",
    "ZECUSDT",
]


def _get_json(path: str, timeout_s: float = 10.0) -> dict:
    req = urllib.request.Request(
        url=SHARK_API_BASE + path,
        headers={"User-Agent": "Mozilla/5.0", "Accept": "application/json"},
        method="GET",
    )
    try:
        with urllib.request.urlopen(req, timeout=timeout_s) as resp:
            return json.loads(resp.read().decode("utf-8"))
    except urllib.error.HTTPError as exc:
        body = exc.read().decode("utf-8", errors="replace")[:300]
        raise RuntimeError(f"Shark HTTP {exc.code} on {path}: {body}") from None
    except Exception as exc:
        raise RuntimeError(f"Shark error on {path}: {type(exc).__name__}: {exc}") from None


def _get_filter(contract: dict, filter_type: str) -> dict:
    for f in contract.get("filters", []):
        if f.get("filterType") == filter_type:
            return f
    return {}


class SharkMarketClient:
    def __init__(self, ttl_s: float = EXCHANGE_INFO_TTL_S):
        self.ttl_s = ttl_s
        self._loaded_ts = 0.0
        self._contracts: dict[str, dict] = {}
        self.conversion_rates: dict = {}

    def refresh_if_needed(self, force: bool = False) -> None:
        if not force and self._contracts and (time.time() - self._loaded_ts) < self.ttl_s:
            return
        info = _get_json("/v1/exchange/exchangeInfo")
        contracts = info.get("contracts") or []
        self._contracts = {
            str(c["name"]).upper().replace("-", ""): c
            for c in contracts
            if isinstance(c, dict) and c.get("name")
        }
        self.conversion_rates = info.get("conversionRates") or {}
        self._loaded_ts = time.time()

    def get_contract(self, symbol: str) -> dict | None:
        self.refresh_if_needed()
        return self._contracts.get(symbol.upper().replace("-", ""))

    def get_live_price(self, symbol: str, timeout_s: float = 8.0) -> tuple[float, int | None]:
        sym = symbol.upper().replace("-", "")
        res = _get_json(f"/v1/market/ticker24Hr/{sym}", timeout_s=timeout_s)
        data = res.get("data") or {}
        price_str = data.get("c")
        if price_str is None:
            raise RuntimeError(f"Missing 'c' field in ticker24Hr for {sym}")
        return float(price_str), data.get("E")

    def build_precise_order(
        self,
        symbol: str,
        side: str,
        order_type: str,
        margin_asset: str,
        entry: float,
        stop_loss: float,
        take_profit: float,
        risk_usdt: float,
        max_notional_usdt: float,
        price_basis: str = "LAST",
        max_live_drift_pct: float = 0.50,
        max_live_drift_r: float = 0.45,
        check_live: bool = True,
    ) -> tuple[bool, list[str], dict | None, dict]:
        sym = symbol.upper().replace("-", "")
        ot = order_type.upper()
        ma = margin_asset.upper()
        reasons: list[str] = []

        contract = self.get_contract(sym)
        if not contract:
            return False, [f"contract_not_found({sym})"], None, {}

        quote_asset = str(contract.get("quoteAsset") or contract.get("market") or "").upper()
        if quote_asset and quote_asset != "USDT":
            return False, [f"unsupported_quote_asset({quote_asset})"], None, {}

        if ma not in [str(x).upper() for x in contract.get("marginAssetsSupported", [])]:
            reasons.append(f"margin_asset_unsupported({ma})")
        if ot not in [str(x).upper() for x in contract.get("orderTypes", [])]:
            reasons.append(f"order_type_unsupported({ot})")

        price_prec = int(contract.get("pricePrecision", 2))
        qty_prec = int(contract.get("quantityPrecision", 3))
        p_step = Decimal("10") ** (-price_prec)
        q_step = Decimal("10") ** (-qty_prec)

        r_entry = Decimal(str(entry)).quantize(p_step, rounding=ROUND_HALF_UP)
        r_sl = Decimal(str(stop_loss)).quantize(p_step, rounding=ROUND_HALF_UP)
        r_tp = Decimal(str(take_profit)).quantize(p_step, rounding=ROUND_HALF_UP)

        if side == "BUY" and not (r_sl < r_entry < r_tp):
            reasons.append("rounded_bad_long_geometry")
        elif side == "SELL" and not (r_sl > r_entry > r_tp):
            reasons.append("rounded_bad_short_geometry")

        risk_dist = abs(r_entry - r_sl)
        if risk_dist <= 0 or r_entry <= 0:
            return False, reasons + ["zero_rounded_risk_distance"], None, {}

        raw_qty = Decimal(str(risk_usdt)) / risk_dist
        capped = False
        max_notional_dec = Decimal(str(max_notional_usdt))
        if raw_qty * r_entry > max_notional_dec:
            raw_qty = max_notional_dec / r_entry
            capped = True

        qty = raw_qty.quantize(q_step, rounding=ROUND_DOWN)
        notional = qty * r_entry

        qty_filter_name = "LIMIT_QTY_SIZE" if ot == "LIMIT" else "MARKET_QTY_SIZE"
        qty_filter = _get_filter(contract, qty_filter_name)
        min_qty = Decimal(str(qty_filter.get("minQty", "0")))
        max_qty = Decimal(str(qty_filter.get("maxQty", "999999999")))
        min_notional = Decimal(str(_get_filter(contract, "MIN_NOTIONAL").get("notional", "0")))

        if qty <= 0 or qty < min_qty:
            reasons.append(f"below_min_qty(qty={qty}<min={min_qty})")
        if qty > max_qty:
            reasons.append(f"above_max_qty(qty={qty}>max={max_qty})")
        if notional < min_notional:
            reasons.append(f"below_min_notional(notional={notional:.2f}<min={min_notional})")

        inr_rate = float(self.conversion_rates.get("INR_MARGIN_USDT", 0) or 0)
        max_lev = float(contract.get("maxLeverage", 0) or 0)
        min_margin_usdt = float(notional) / max_lev if max_lev > 0 else None

        meta = {
            "price_precision": price_prec,
            "qty_precision": qty_prec,
            "min_qty": float(min_qty),
            "min_notional_usdt": float(min_notional),
            "max_leverage": max_lev,
            "notional_usdt": round(float(notional), 2),
            "notional_inr_est": round(float(notional) * inr_rate, 0) if inr_rate else None,
            "min_margin_usdt_at_max_lev": round(min_margin_usdt, 2) if min_margin_usdt else None,
            "est_loss_at_sl_usdt": round(float(qty * risk_dist), 2),
            "est_loss_at_sl_inr_est": round(float(qty * risk_dist) * inr_rate, 1) if inr_rate else None,
            "capped_by_max_notional": capped,
            "meta_maker_fee": contract.get("makerFee"),
            "meta_taker_fee": contract.get("takerFee"),
            "shark_live_price": None,
            "live_drift_pct": None,
            "live_drift_r": None,
        }

        if check_live:
            try:
                live_px, _ = self.get_live_price(sym)
                drift_abs = abs(live_px - float(r_entry))
                drift_pct = (drift_abs / float(r_entry)) * 100.0
                drift_r = drift_abs / float(risk_dist)
                allowed_pct = max_live_drift_pct + (0.15 if price_basis == "MARK" else 0.0)
                meta["shark_live_price"] = live_px
                meta["live_drift_pct"] = round(drift_pct, 4)
                meta["live_drift_r"] = round(drift_r, 3)

                var_allowed = float(contract.get("limitPriceVarAllowed", 0.15))
                if live_px > 0 and (drift_abs / live_px) > var_allowed:
                    reasons.append(f"exceeds_limit_price_var({var_allowed * 100:.1f}%)")
                if drift_pct > allowed_pct or drift_r > max_live_drift_r:
                    reasons.append(f"live_drift_high(live={live_px},{drift_pct:.3f}%,{drift_r:.2f}R)")
            except Exception as exc:
                reasons.append(f"live_price_check_failed({exc})")

        if reasons:
            return False, reasons, None, meta

        payload = {
            "side": side,
            "type": ot,
            "uuid": "<REDACTED_WEBHOOK_UUID>",
            "action": "NEW_ORDER",
            "symbol": sym,
            "quantity": float(qty),
            "marginAsset": ma,
            "stopLossPrice": float(r_sl),
            "takeProfitPrice": float(r_tp),
        }
        if ot == "LIMIT":
            payload["price"] = float(r_entry)

        return True, [], payload, meta


def main():
    cli = SharkMarketClient()
    cli.refresh_if_needed(force=True)
    inr_rate = cli.conversion_rates.get("INR_MARGIN_USDT")
    print(f"INR_MARGIN_USDT={inr_rate} | Total contracts={len(cli._contracts)}", flush=True)
    print(
        f"{'SYMBOL':<12} {'P_DEC':>5} {'Q_DEC':>5} {'MIN_QTY':>8} {'MIN_NOT':>8} "
        f"{'MAX_LEV':>7} {'MK/TK%':>10} {'LIVE_PX':>10} {'MIN_LOT$':>9}",
        flush=True,
    )
    for sym in DEFAULT_TARGETS:
        c = cli.get_contract(sym)
        if not c:
            print(f"{sym:<12} NOT FOUND", flush=True)
            continue
        qf = _get_filter(c, "LIMIT_QTY_SIZE")
        nf = _get_filter(c, "MIN_NOTIONAL")
        min_q = float(qf.get("minQty", 0))
        min_n = float(nf.get("notional", 0))
        live_px = 0.0
        try:
            live_px, _ = cli.get_live_price(sym)
        except Exception:
            pass
        min_lot_usd = min_q * live_px if live_px else 0.0
        fees = f"{c.get('makerFee')}/{c.get('takerFee')}"
        print(
            f"{sym:<12} {c.get('pricePrecision'):>5} {c.get('quantityPrecision'):>5} "
            f"{min_q:>8g} {min_n:>8g} {c.get('maxLeverage'):>7} {fees:>10} "
            f"{live_px:>10g} {min_lot_usd:>9.2f}",
            flush=True,
        )


if __name__ == "__main__":
    if len(sys.argv) == 2 and sys.argv[1] == "--audit":
        main()
    else:
        print("Usage: python shark_market.py --audit")
