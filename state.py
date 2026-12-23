import os
import sqlite3
import time
from datetime import datetime, timezone
from pathlib import Path

DB_PATH = Path(os.getenv("BOT_STATE_DB_PATH", "bot_state.db").strip() or "bot_state.db")


class BotState:
    def __init__(self, db_path: Path = DB_PATH):
        self.db_path = Path(db_path)
        self.db_path.parent.mkdir(parents=True, exist_ok=True)
        self.conn = sqlite3.connect(str(self.db_path))
        self.conn.row_factory = sqlite3.Row
        self.conn.execute("PRAGMA journal_mode=WAL;")
        self.conn.execute("PRAGMA synchronous=NORMAL;")
        self._init_schema()

    def _init_schema(self):
        self.conn.executescript(
            """
            CREATE TABLE IF NOT EXISTS signals (
                message_id INTEGER PRIMARY KEY,
                created_ts REAL NOT NULL,
                symbol TEXT,
                side TEXT,
                status TEXT NOT NULL,
                reasons TEXT,
                payload_json TEXT,
                execution_note TEXT
            );
            CREATE INDEX IF NOT EXISTS idx_signals_sym_ts
                ON signals(symbol, created_ts);
            CREATE TABLE IF NOT EXISTS limit_cancels (
                message_id INTEGER PRIMARY KEY,
                symbol TEXT NOT NULL,
                cancel_after_ts REAL NOT NULL,
                status TEXT NOT NULL,
                note TEXT,
                client_order_id TEXT
            );
            CREATE INDEX IF NOT EXISTS idx_limit_cancels_due
                ON limit_cancels(status, cancel_after_ts);
            CREATE TABLE IF NOT EXISTS trades (
                message_id INTEGER PRIMARY KEY,
                symbol TEXT NOT NULL,
                side TEXT NOT NULL,
                order_type TEXT NOT NULL,
                margin_asset TEXT NOT NULL,
                dry_run INTEGER NOT NULL,
                opened_ts REAL NOT NULL,
                entry_price REAL NOT NULL,
                stop_loss REAL NOT NULL,
                take_profit REAL NOT NULL,
                quantity REAL NOT NULL,
                notional_usdt REAL,
                notional_inr REAL,
                est_risk_usdt REAL,
                sl_pct REAL,
                rr_target REAL,
                chart_live_price REAL,
                shark_live_price REAL,
                live_drift_pct REAL,
                live_drift_r REAL,
                price_basis TEXT,
                confidence TEXT,
                leverage REAL,
                shark_order_id TEXT,
                locked_margin REAL,
                maker_fee_meta REAL,
                taker_fee_meta REAL,
                capped_by_max_notional INTEGER DEFAULT 0,
                order_status TEXT NOT NULL DEFAULT 'OPEN',
                outcome TEXT NOT NULL DEFAULT 'PENDING',
                est_pnl_usdt REAL,
                est_pnl_r REAL,
                realized_pnl_usdt REAL,
                actual_entry_price REAL,
                actual_exit_price REAL,
                closed_ts REAL,
                updated_ts REAL NOT NULL
            );
            CREATE INDEX IF NOT EXISTS idx_trades_sym_ts
                ON trades(symbol, opened_ts);
            CREATE INDEX IF NOT EXISTS idx_trades_outcome
                ON trades(outcome, order_status);
            CREATE TABLE IF NOT EXISTS trade_events (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                root_msg_id INTEGER NOT NULL,
                reply_msg_id INTEGER,
                event_ts REAL NOT NULL,
                event_type TEXT NOT NULL,
                tags TEXT,
                detail TEXT,
                raw_text TEXT
            );
            CREATE INDEX IF NOT EXISTS idx_trade_events_root
                ON trade_events(root_msg_id, event_ts);
            """
        )
        self.conn.commit()
        try:
            self.conn.execute("ALTER TABLE limit_cancels ADD COLUMN client_order_id TEXT")
            self.conn.commit()
        except sqlite3.OperationalError:
            pass

    def is_processed(self, message_id: int) -> bool:
        row = self.conn.execute(
            "SELECT 1 FROM signals WHERE message_id = ?", (message_id,)
        ).fetchone()
        return row is not None

    def get_signal(self, message_id: int) -> sqlite3.Row | None:
        return self.conn.execute(
            "SELECT * FROM signals WHERE message_id = ?", (message_id,)
        ).fetchone()

    def record(
        self,
        message_id: int,
        status: str,
        symbol: str | None = None,
        side: str | None = None,
        reasons: str = "",
        payload_json: str = "",
        execution_note: str = "",
        ts: float | None = None,
    ):
        self.conn.execute(
            """
            INSERT OR REPLACE INTO signals
                (message_id, created_ts, symbol, side, status, reasons, payload_json, execution_note)
            VALUES (?, ?, ?, ?, ?, ?, ?, ?)
            """,
            (
                message_id,
                time.time() if ts is None else ts,
                symbol,
                side,
                status,
                reasons,
                payload_json,
                execution_note,
            ),
        )
        self.conn.commit()

    def has_recent_symbol_order(self, symbol: str, cooldown_hours: float = 4.0) -> bool:
        cutoff = time.time() - (cooldown_hours * 3600.0)
        row = self.conn.execute(
            """
            SELECT 1 FROM signals
            WHERE symbol = ?
              AND status IN ('DRY_RUN_SENT', 'EXECUTED', 'PENDING_APPROVAL')
              AND created_ts >= ?
            LIMIT 1
            """,
            (symbol, cutoff),
        ).fetchone()
        return row is not None

    def orders_sent_today_utc(self) -> int:
        midnight_utc = (
            datetime.now(timezone.utc)
            .replace(hour=0, minute=0, second=0, microsecond=0)
            .timestamp()
        )
        row = self.conn.execute(
            """
            SELECT COUNT(*) AS cnt FROM signals
            WHERE status IN ('DRY_RUN_SENT', 'EXECUTED')
              AND created_ts >= ?
            """,
            (midnight_utc,),
        ).fetchone()
        return int(row["cnt"])

    def schedule_limit_cancel(
        self,
        message_id: int,
        symbol: str,
        cancel_after_ts: float,
        client_order_id: str | None = None,
    ) -> None:
        self.conn.execute(
            """
            INSERT OR REPLACE INTO limit_cancels
                (message_id, symbol, cancel_after_ts, status, note, client_order_id)
            VALUES (?, ?, ?, 'PENDING', '', ?)
            """,
            (message_id, symbol, cancel_after_ts, client_order_id),
        )
        self.conn.commit()

    def due_limit_cancels(self, now_ts: float | None = None) -> list[sqlite3.Row]:
        ts = time.time() if now_ts is None else now_ts
        return self.conn.execute(
            """
            SELECT * FROM limit_cancels
            WHERE status = 'PENDING' AND cancel_after_ts <= ?
            ORDER BY cancel_after_ts ASC
            """,
            (ts,),
        ).fetchall()

    def mark_limit_cancel(self, message_id: int, status: str, note: str = "") -> None:
        self.conn.execute(
            """
            UPDATE limit_cancels
            SET status = ?, note = ?
            WHERE message_id = ?
            """,
            (status, note, message_id),
        )
        self.conn.commit()

    def cancel_pending_limit(
        self, message_id: int, status: str = "SKIPPED_TRADE_CLOSED", note: str = ""
    ) -> bool:
        cur = self.conn.execute(
            """
            UPDATE limit_cancels
            SET status = ?, note = ?
            WHERE message_id = ? AND status = 'PENDING'
            """,
            (status, note, message_id),
        )
        self.conn.commit()
        return cur.rowcount > 0

    def record_trade(
        self,
        *,
        message_id: int,
        symbol: str,
        side: str,
        order_type: str,
        margin_asset: str,
        dry_run: bool,
        entry_price: float,
        stop_loss: float,
        take_profit: float,
        quantity: float,
        notional_usdt: float | None = None,
        notional_inr: float | None = None,
        est_risk_usdt: float | None = None,
        sl_pct: float | None = None,
        rr_target: float | None = None,
        chart_live_price: float | None = None,
        shark_live_price: float | None = None,
        live_drift_pct: float | None = None,
        live_drift_r: float | None = None,
        price_basis: str | None = None,
        confidence: str | None = None,
        leverage: float | None = None,
        shark_order_id: str | None = None,
        locked_margin: float | None = None,
        maker_fee_meta: float | None = None,
        taker_fee_meta: float | None = None,
        capped_by_max_notional: bool = False,
        ts: float | None = None,
    ) -> None:
        now = time.time() if ts is None else ts
        self.conn.execute(
            """
            INSERT OR REPLACE INTO trades (
                message_id, symbol, side, order_type, margin_asset, dry_run,
                opened_ts, entry_price, stop_loss, take_profit, quantity,
                notional_usdt, notional_inr, est_risk_usdt, sl_pct, rr_target,
                chart_live_price, shark_live_price, live_drift_pct, live_drift_r,
                price_basis, confidence, leverage, shark_order_id, locked_margin,
                maker_fee_meta, taker_fee_meta, capped_by_max_notional,
                order_status, outcome, updated_ts
            ) VALUES (
                ?, ?, ?, ?, ?, ?,
                ?, ?, ?, ?, ?,
                ?, ?, ?, ?, ?,
                ?, ?, ?, ?,
                ?, ?, ?, ?, ?,
                ?, ?, ?,
                'OPEN', 'PENDING', ?
            )
            """,
            (
                message_id, symbol, side, order_type, margin_asset, 1 if dry_run else 0,
                now, entry_price, stop_loss, take_profit, quantity,
                notional_usdt, notional_inr, est_risk_usdt, sl_pct, rr_target,
                chart_live_price, shark_live_price, live_drift_pct, live_drift_r,
                price_basis, confidence, leverage, shark_order_id, locked_margin,
                maker_fee_meta, taker_fee_meta, 1 if capped_by_max_notional else 0,
                now,
            ),
        )
        self.conn.commit()

    def record_trade_event(
        self,
        root_msg_id: int,
        event_type: str,
        tags: str = "",
        detail: str = "",
        raw_text: str = "",
        reply_msg_id: int | None = None,
        event_ts: float | None = None,
    ) -> None:
        now = time.time() if event_ts is None else event_ts
        self.conn.execute(
            """
            INSERT INTO trade_events
                (root_msg_id, reply_msg_id, event_ts, event_type, tags, detail, raw_text)
            VALUES (?, ?, ?, ?, ?, ?, ?)
            """,
            (root_msg_id, reply_msg_id, now, event_type, tags, detail, raw_text),
        )
        self.conn.commit()

    def apply_trade_outcome(
        self,
        root_msg_id: int,
        tags: list[str],
        event_ts: float | None = None,
    ) -> None:
        row = self.conn.execute(
            "SELECT * FROM trades WHERE message_id = ?", (root_msg_id,)
        ).fetchone()
        if row is None:
            return
        now = time.time() if event_ts is None else event_ts
        tag_set = set(tags)

        if "AUTO_CANCEL_30M" in tag_set and row["order_status"] == "OPEN":
            self.conn.execute(
                """
                UPDATE trades
                SET order_status = 'CANCELLED_30M', outcome = 'CANCELLED_30M',
                    est_pnl_usdt = 0.0, est_pnl_r = 0.0, closed_ts = ?, updated_ts = ?
                WHERE message_id = ?
                """,
                (now, now, root_msg_id),
            )
            self.conn.commit()
            return

        if "TARGET_DONE" in tag_set:
            pnl_usdt = round(
                float(row["quantity"]) * abs(float(row["take_profit"]) - float(row["entry_price"])),
                4,
            )
            pnl_r = row["rr_target"]
            self.conn.execute(
                """
                UPDATE trades
                SET order_status = 'CLOSED', outcome = 'TARGET_DONE',
                    est_pnl_usdt = ?, est_pnl_r = ?, closed_ts = ?, updated_ts = ?
                WHERE message_id = ?
                """,
                (pnl_usdt, pnl_r, now, now, root_msg_id),
            )
            self.conn.commit()
            return

        if "SL_HIT" in tag_set:
            if row["outcome"] == "SL_TO_COST":
                outcome, pnl_usdt, pnl_r = "BREAKEVEN", 0.0, 0.0
            else:
                outcome = "SL_HIT"
                pnl_usdt = -round(float(row["est_risk_usdt"] or 0.0), 4)
                pnl_r = -1.0
            self.conn.execute(
                """
                UPDATE trades
                SET order_status = 'CLOSED', outcome = ?,
                    est_pnl_usdt = ?, est_pnl_r = ?, closed_ts = ?, updated_ts = ?
                WHERE message_id = ?
                """,
                (outcome, pnl_usdt, pnl_r, now, now, root_msg_id),
            )
            self.conn.commit()
            return

        if "SL_TO_COST" in tag_set and row["order_status"] != "CLOSED":
            self.conn.execute(
                "UPDATE trades SET outcome = 'SL_TO_COST', updated_ts = ? WHERE message_id = ?",
                (now, root_msg_id),
            )
            self.conn.commit()
        elif "PARTIAL_PROFIT" in tag_set and row["order_status"] != "CLOSED" and row["outcome"] == "PENDING":
            self.conn.execute(
                "UPDATE trades SET outcome = 'PARTIAL_PROFIT', updated_ts = ? WHERE message_id = ?",
                (now, root_msg_id),
            )
            self.conn.commit()

    def close(self):
        self.conn.close()
