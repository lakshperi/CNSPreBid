"""SQLite persistence with transactional helpers for concurrent bidding."""

from __future__ import annotations

import sqlite3
import threading
from contextlib import contextmanager
from pathlib import Path
from typing import Any, Iterator

DATA_DIR = Path(__file__).resolve().parents[1] / "data"
DB_PATH = DATA_DIR / "prebidding.db"
_DB_LOCK = threading.RLock()


def ensure_data_dir() -> None:
    DATA_DIR.mkdir(parents=True, exist_ok=True)
    (DATA_DIR / "photos").mkdir(parents=True, exist_ok=True)


class LockedConnection:
    """Serialize all SQLite use — Streamlit shares one connection across sessions."""

    def __init__(self, conn: sqlite3.Connection) -> None:
        self._conn = conn

    def execute(self, *args: Any, **kwargs: Any) -> sqlite3.Cursor:
        with _DB_LOCK:
            return self._conn.execute(*args, **kwargs)

    def executescript(self, *args: Any, **kwargs: Any) -> sqlite3.Cursor:
        with _DB_LOCK:
            return self._conn.executescript(*args, **kwargs)

    def close(self) -> None:
        with _DB_LOCK:
            self._conn.close()

    def __getattr__(self, name: str) -> Any:
        return getattr(self._conn, name)


def connect(db_path: Path | None = None) -> LockedConnection:
    ensure_data_dir()
    path = db_path or DB_PATH
    conn = sqlite3.connect(str(path), check_same_thread=False, isolation_level=None)
    conn.row_factory = sqlite3.Row
    conn.execute("PRAGMA foreign_keys = ON")
    conn.execute("PRAGMA journal_mode = WAL")
    return LockedConnection(conn)


@contextmanager
def transaction(conn: LockedConnection | sqlite3.Connection) -> Iterator[LockedConnection | sqlite3.Connection]:
    with _DB_LOCK:
        conn.execute("BEGIN IMMEDIATE")
        try:
            yield conn
            conn.execute("COMMIT")
        except Exception:
            try:
                conn.execute("ROLLBACK")
            except sqlite3.Error:
                pass
            raise


SCHEMA = """
CREATE TABLE IF NOT EXISTS users (
    google_sub TEXT PRIMARY KEY,
    email TEXT NOT NULL UNIQUE,
    display_name TEXT NOT NULL,
    role TEXT NOT NULL CHECK (role IN ('Bidder', 'Administrator'))
);

CREATE TABLE IF NOT EXISTS bid_items (
    item_id TEXT PRIMARY KEY,
    name TEXT NOT NULL,
    description TEXT,
    photograph_ref TEXT NOT NULL,
    initial_bid_amount REAL NOT NULL CHECK (initial_bid_amount >= 0),
    status TEXT NOT NULL CHECK (status IN ('Upcoming', 'Open', 'Closed')),
    opening_at TEXT,
    closing_at TEXT,
    event_timezone TEXT NOT NULL DEFAULT 'America/Chicago',
    published INTEGER NOT NULL DEFAULT 0,
    fulfillment_mode TEXT NOT NULL DEFAULT 'Bid'
        CHECK (fulfillment_mode IN ('Bid', 'Reserve'))
);

CREATE TABLE IF NOT EXISTS reservations (
    reservation_id TEXT PRIMARY KEY,
    item_id TEXT NOT NULL REFERENCES bid_items(item_id),
    user_id TEXT NOT NULL REFERENCES users(google_sub),
    reserved_at TEXT NOT NULL,
    status TEXT NOT NULL CHECK (status IN ('Active', 'Cancelled'))
);

CREATE INDEX IF NOT EXISTS idx_reservations_item ON reservations(item_id);
CREATE INDEX IF NOT EXISTS idx_reservations_user ON reservations(user_id);

CREATE TABLE IF NOT EXISTS bids (
    bid_id TEXT PRIMARY KEY,
    item_id TEXT NOT NULL REFERENCES bid_items(item_id),
    user_id TEXT NOT NULL REFERENCES users(google_sub),
    amount REAL NOT NULL CHECK (amount >= 0),
    recorded_sequence INTEGER NOT NULL,
    recorded_at TEXT NOT NULL,
    status TEXT NOT NULL CHECK (status IN ('Accepted', 'Corrected', 'Cancelled'))
);

CREATE INDEX IF NOT EXISTS idx_bids_item ON bids(item_id);
CREATE INDEX IF NOT EXISTS idx_bids_item_user ON bids(item_id, user_id);

CREATE TABLE IF NOT EXISTS bid_audits (
    audit_id TEXT PRIMARY KEY,
    bid_id TEXT NOT NULL,
    item_id TEXT,
    action TEXT NOT NULL CHECK (action IN ('Correct', 'Cancel')),
    original_amount REAL,
    revised_amount REAL,
    reason TEXT NOT NULL,
    administrator_id TEXT NOT NULL REFERENCES users(google_sub),
    action_at TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS item_schedules (
    item_id TEXT PRIMARY KEY REFERENCES bid_items(item_id),
    opening_at TEXT,
    closing_at TEXT,
    closure_type TEXT,
    closed_by_user_id TEXT,
    closed_at TEXT,
    timezone TEXT NOT NULL DEFAULT 'America/Chicago'
);

CREATE TABLE IF NOT EXISTS item_synchronizations (
    sync_id TEXT PRIMARY KEY,
    source TEXT NOT NULL,
    started_at TEXT NOT NULL,
    finished_at TEXT,
    status TEXT NOT NULL,
    error_detail TEXT,
    items_imported INTEGER DEFAULT 0,
    items_rejected INTEGER DEFAULT 0
);

CREATE TABLE IF NOT EXISTS sequence_counters (
    name TEXT PRIMARY KEY,
    value INTEGER NOT NULL
);

CREATE TABLE IF NOT EXISTS app_settings (
    key TEXT PRIMARY KEY,
    value TEXT NOT NULL
);
"""


def _migrate_bids_allow_rebids(conn: sqlite3.Connection) -> None:
    """Drop legacy UNIQUE(item_id, user_id) so outbid users can place another bid."""
    row = conn.execute(
        "SELECT sql FROM sqlite_master WHERE type='table' AND name='bids'"
    ).fetchone()
    if row is None:
        return
    table_sql = row["sql"] if isinstance(row, sqlite3.Row) else row[0]
    if not table_sql or "UNIQUE (item_id, user_id)" not in table_sql:
        return

    conn.execute("PRAGMA foreign_keys = OFF")
    try:
        conn.executescript(
            """
            CREATE TABLE bids_rebids_mig (
                bid_id TEXT PRIMARY KEY,
                item_id TEXT NOT NULL REFERENCES bid_items(item_id),
                user_id TEXT NOT NULL REFERENCES users(google_sub),
                amount REAL NOT NULL CHECK (amount >= 0),
                recorded_sequence INTEGER NOT NULL,
                recorded_at TEXT NOT NULL,
                status TEXT NOT NULL CHECK (status IN ('Accepted', 'Corrected', 'Cancelled'))
            );
            INSERT INTO bids_rebids_mig (
                bid_id, item_id, user_id, amount, recorded_sequence, recorded_at, status
            )
            SELECT bid_id, item_id, user_id, amount, recorded_sequence, recorded_at, status
            FROM bids;
            DROP TABLE bids;
            ALTER TABLE bids_rebids_mig RENAME TO bids;
            CREATE INDEX IF NOT EXISTS idx_bids_item ON bids(item_id);
            CREATE INDEX IF NOT EXISTS idx_bids_item_user ON bids(item_id, user_id);
            """
        )
    finally:
        conn.execute("PRAGMA foreign_keys = ON")


def ensure_default_initial_bids(conn: sqlite3.Connection) -> None:
    """One-shot: set every catalog item's opening price to the standard CAD default."""
    from prebidding.constants import DEFAULT_INITIAL_BID_CAD

    # Apply once so later admin edits are preserved across reboots.
    flag = conn.execute(
        "SELECT value FROM app_settings WHERE key = 'default_initial_bid_cad_applied'"
    ).fetchone()
    if flag and str(flag["value"]) == str(DEFAULT_INITIAL_BID_CAD):
        return
    conn.execute(
        "UPDATE bid_items SET initial_bid_amount = ?",
        (float(DEFAULT_INITIAL_BID_CAD),),
    )
    conn.execute(
        """
        INSERT INTO app_settings(key, value) VALUES ('default_initial_bid_cad_applied', ?)
        ON CONFLICT(key) DO UPDATE SET value = excluded.value
        """,
        (str(DEFAULT_INITIAL_BID_CAD),),
    )


def _migrate_fulfillment_mode(conn: sqlite3.Connection) -> None:
    cols = {
        row["name"] if isinstance(row, sqlite3.Row) else row[1]
        for row in conn.execute("PRAGMA table_info(bid_items)").fetchall()
    }
    if "fulfillment_mode" not in cols:
        conn.execute(
            "ALTER TABLE bid_items ADD COLUMN fulfillment_mode TEXT NOT NULL DEFAULT 'Bid'"
        )
    conn.execute(
        """
        CREATE TABLE IF NOT EXISTS reservations (
            reservation_id TEXT PRIMARY KEY,
            item_id TEXT NOT NULL REFERENCES bid_items(item_id),
            user_id TEXT NOT NULL REFERENCES users(google_sub),
            reserved_at TEXT NOT NULL,
            status TEXT NOT NULL CHECK (status IN ('Active', 'Cancelled'))
        )
        """
    )
    conn.execute(
        "CREATE INDEX IF NOT EXISTS idx_reservations_item ON reservations(item_id)"
    )
    conn.execute(
        "CREATE INDEX IF NOT EXISTS idx_reservations_user ON reservations(user_id)"
    )


def _clear_drive_import_descriptions(conn: sqlite3.Connection) -> None:
    """Remove the old placeholder description from Drive-synced items."""
    conn.execute(
        """
        UPDATE bid_items
        SET description = ''
        WHERE description = 'Imported from Google Drive'
        """
    )


def _migrate_bid_audits_preserve_history(conn: sqlite3.Connection) -> None:
    """Allow audits to outlive deleted bids (no FK on bid_id; keep item_id snapshot)."""
    row = conn.execute(
        "SELECT sql FROM sqlite_master WHERE type='table' AND name='bid_audits'"
    ).fetchone()
    if row is None:
        return
    table_sql = row["sql"] if isinstance(row, sqlite3.Row) else row[0]
    cols = {
        (c["name"] if isinstance(c, sqlite3.Row) else c[1])
        for c in conn.execute("PRAGMA table_info(bid_audits)").fetchall()
    }
    has_item_id = "item_id" in cols
    needs_rebuild = bool(table_sql and "REFERENCES bids" in table_sql) or not has_item_id
    if not needs_rebuild:
        conn.execute(
            """
            UPDATE bid_audits
            SET item_id = (
                SELECT b.item_id FROM bids b WHERE b.bid_id = bid_audits.bid_id
            )
            WHERE item_id IS NULL
            """
        )
        return

    if not has_item_id:
        conn.execute("ALTER TABLE bid_audits ADD COLUMN item_id TEXT")
        conn.execute(
            """
            UPDATE bid_audits
            SET item_id = (
                SELECT b.item_id FROM bids b WHERE b.bid_id = bid_audits.bid_id
            )
            WHERE item_id IS NULL
            """
        )

    if table_sql and "REFERENCES bids" in table_sql:
        conn.execute("PRAGMA foreign_keys = OFF")
        try:
            conn.executescript(
                """
                CREATE TABLE bid_audits_hist_mig (
                    audit_id TEXT PRIMARY KEY,
                    bid_id TEXT NOT NULL,
                    item_id TEXT,
                    action TEXT NOT NULL CHECK (action IN ('Correct', 'Cancel')),
                    original_amount REAL,
                    revised_amount REAL,
                    reason TEXT NOT NULL,
                    administrator_id TEXT NOT NULL REFERENCES users(google_sub),
                    action_at TEXT NOT NULL
                );
                INSERT INTO bid_audits_hist_mig (
                    audit_id, bid_id, item_id, action, original_amount, revised_amount,
                    reason, administrator_id, action_at
                )
                SELECT
                    audit_id, bid_id, item_id, action, original_amount, revised_amount,
                    reason, administrator_id, action_at
                FROM bid_audits;
                DROP TABLE bid_audits;
                ALTER TABLE bid_audits_hist_mig RENAME TO bid_audits;
                """
            )
        finally:
            conn.execute("PRAGMA foreign_keys = ON")


def init_db(conn: sqlite3.Connection) -> None:
    conn.executescript(SCHEMA)
    conn.execute(
        "INSERT OR IGNORE INTO sequence_counters(name, value) VALUES ('bid_sequence', 0)"
    )
    _migrate_bids_allow_rebids(conn)
    _migrate_fulfillment_mode(conn)
    _clear_drive_import_descriptions(conn)
    _migrate_bid_audits_preserve_history(conn)
