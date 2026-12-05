"""Seed helpers. Demo catalog placeholders are intentionally not created."""

from __future__ import annotations

from pathlib import Path

from prebidding.db import DATA_DIR, connect, init_db
from prebidding.services.auth import ensure_demo_users

# Legacy demo catalog IDs removed from the product; purged once from existing DBs.
LEGACY_SEED_ITEM_IDS = (
    "ITEM-101",
    "ITEM-102",
    "ITEM-103",
    "ITEM-104",
    "ITEM-105",
)


def remove_legacy_seed_items(conn) -> int:
    """Delete the old five placeholder catalog items if they still exist."""
    flag = conn.execute(
        "SELECT value FROM app_settings WHERE key = 'legacy_seed_items_removed'"
    ).fetchone()
    if flag and str(flag["value"]) == "1":
        return 0

    placeholders = ",".join("?" for _ in LEGACY_SEED_ITEM_IDS)
    bid_ids = [
        row["bid_id"]
        for row in conn.execute(
            f"SELECT bid_id FROM bids WHERE item_id IN ({placeholders})",
            LEGACY_SEED_ITEM_IDS,
        ).fetchall()
    ]
    if bid_ids:
        bid_ph = ",".join("?" for _ in bid_ids)
        conn.execute(f"DELETE FROM bid_audits WHERE bid_id IN ({bid_ph})", bid_ids)
        conn.execute(f"DELETE FROM bids WHERE bid_id IN ({bid_ph})", bid_ids)
    conn.execute(
        f"DELETE FROM item_schedules WHERE item_id IN ({placeholders})",
        LEGACY_SEED_ITEM_IDS,
    )
    result = conn.execute(
        f"DELETE FROM bid_items WHERE item_id IN ({placeholders})",
        LEGACY_SEED_ITEM_IDS,
    )
    removed = int(result.rowcount or 0)

    photos = DATA_DIR / "photos"
    for item_id in LEGACY_SEED_ITEM_IDS:
        for path in photos.glob(f"{item_id}.*"):
            try:
                path.unlink()
            except OSError:
                pass

    conn.execute(
        """
        INSERT INTO app_settings(key, value) VALUES ('legacy_seed_items_removed', '1')
        ON CONFLICT(key) DO UPDATE SET value = excluded.value
        """
    )
    return removed


def seed(force: bool = False) -> Path:
    """Ensure schema/demo users only — no sample catalog items."""
    del force  # Kept for call-site compatibility; catalog seeding is disabled.
    conn = connect()
    init_db(conn)
    ensure_demo_users(conn)
    remove_legacy_seed_items(conn)
    conn.close()
    return DATA_DIR / "prebidding.db"


if __name__ == "__main__":
    path = seed()
    print(f"Database ready at {path} (no sample catalog items).")
