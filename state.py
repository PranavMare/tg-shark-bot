import sqlite3
import time
from datetime import datetime, timezone
from pathlib import Path

DB_PATH = Path("bot_state.db")


class BotState:
    def __init__(self, db_path: Path = DB_PATH):
        self.db_path = db_path
        self.conn = sqlite3.connect(str(db_path))
        self.conn.row_factory = sqlite3.Row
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
                note TEXT
            );
            CREATE INDEX IF NOT EXISTS idx_limit_cancels_due
                ON limit_cancels(status, cancel_after_ts);
            """
        )
        self.conn.commit()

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
        self, message_id: int, symbol: str, cancel_after_ts: float
    ) -> None:
        self.conn.execute(
            """
            INSERT OR REPLACE INTO limit_cancels
                (message_id, symbol, cancel_after_ts, status, note)
            VALUES (?, ?, ?, 'PENDING', '')
            """,
            (message_id, symbol, cancel_after_ts),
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

    def close(self):
        self.conn.close()
