"""Streamlit UI for the Pre-Bidding Application."""

from __future__ import annotations

import base64
import io
from datetime import datetime, timedelta, timezone
from pathlib import Path

import pandas as pd
import streamlit as st
from PIL import Image

from prebidding.db import connect, init_db
from prebidding.seed import seed
from prebidding.services import admin, auth, bidding
from prebidding.services.auth import User
from prebidding.services.bidding import BidError

st.set_page_config(
    page_title="CNS Pre-Bidding",
    page_icon="🏷️",
    layout="wide",
    initial_sidebar_state="expanded",
)

GRID_PHOTO_SIZE = (900, 675)  # +50% from 600×450 catalog thumbnails
PLACEHOLDER_DESCRIPTIONS = {"Imported from Google Drive"}


def _public_description(raw: str | None) -> str:
    text = (raw or "").strip()
    if not text or text in PLACEHOLDER_DESCRIPTIONS:
        return ""
    return text


def _grid_photo(path: Path, size: tuple[int, int] = GRID_PHOTO_SIZE) -> Image.Image | None:
    """Return a fixed-size thumbnail with the full object centered (letterboxed)."""
    try:
        img = Image.open(path).convert("RGB")
    except OSError:
        return None
    target_w, target_h = size
    src_w, src_h = img.size
    if src_w <= 0 or src_h <= 0:
        return None
    # Fit entire photo inside the frame, then center it on a neutral background.
    scale = min(target_w / src_w, target_h / src_h)
    new_w = max(1, int(src_w * scale))
    new_h = max(1, int(src_h * scale))
    resized = img.resize((new_w, new_h), Image.Resampling.LANCZOS)
    canvas = Image.new("RGB", (target_w, target_h), (245, 245, 245))
    left = (target_w - new_w) // 2
    top = (target_h - new_h) // 2
    canvas.paste(resized, (left, top))
    return canvas


def _thumb_data_uri(img: Image.Image) -> str:
    buf = io.BytesIO()
    img.save(buf, format="JPEG", quality=82)
    encoded = base64.b64encode(buf.getvalue()).decode("ascii")
    return f"data:image/jpeg;base64,{encoded}"


@st.dialog("Full size photo", width="large")
def _full_size_photo_dialog(title: str, photo_path: str) -> None:
    st.caption(title)
    path = Path(photo_path)
    if path.exists():
        st.image(str(path), use_container_width=True)
    else:
        st.warning("Photo file missing on disk")
    if st.button("Close", use_container_width=True, key="lightbox-close"):
        st.session_state.pop("lightbox", None)
        st.rerun()


def _open_lightbox_if_requested(items: list[dict]) -> None:
    """Open full-size dialog when a catalog thumbnail was clicked."""
    requested = st.query_params.get("fullphoto")
    if requested:
        match = next((i for i in items if i["item_id"] == str(requested)), None)
        if match is not None:
            st.session_state["lightbox"] = {
                "title": match["name"],
                "path": str(match.get("photograph_ref") or ""),
            }
        try:
            del st.query_params["fullphoto"]
        except Exception:
            pass

    lightbox = st.session_state.get("lightbox")
    if not isinstance(lightbox, dict) or not lightbox.get("path"):
        return
    _full_size_photo_dialog(str(lightbox.get("title") or ""), str(lightbox["path"]))


def _clickable_grid_photo(item_id: str, thumb: Image.Image) -> None:
    """Render a catalog thumbnail that opens the original photo when clicked."""
    uri = _thumb_data_uri(thumb)
    st.markdown(
        f"""
        <a href="?fullphoto={item_id}" title="Click for full size" style="display:block;">
          <img
            src="{uri}"
            alt="Item photo"
            style="width:100%;height:auto;cursor:zoom-in;border-radius:8px;display:block;"
          />
        </a>
        """,
        unsafe_allow_html=True,
    )
    st.caption("Click photo for full size")


@st.cache_resource
def get_connection():
    conn = connect()
    init_db(conn)
    auth.ensure_demo_users(conn)
    # No sample catalog — items come from Google Drive sync only.
    seed(force=False)
    from prebidding.seed import remove_legacy_seed_items
    from prebidding.db import (
        _migrate_bid_audits_preserve_history,
        ensure_default_initial_bids,
    )

    remove_legacy_seed_items(conn)
    ensure_default_initial_bids(conn)
    # Re-run on every boot path so Cloud DBs created before this change catch up.
    _migrate_bid_audits_preserve_history(conn)
    return conn


def _healthy_connection():
    """Return a working DB connection, replacing a corrupted cached one if needed."""
    import sqlite3

    conn = get_connection()
    try:
        conn.execute("SELECT 1")
        return conn
    except sqlite3.Error:
        try:
            conn.close()
        except Exception:
            pass
        get_connection.clear()
        return get_connection()


@st.cache_resource
def boot_sync_drive_photos() -> dict:
    """Pull Drive folder once per server boot when secrets include a refresh token."""
    from prebidding.services import drive_oauth, drive_sync

    conn = _healthy_connection()
    try:
        if not drive_oauth.drive_connected(st.secrets):
            return {"ok": False, "error": "No [drive] refresh_token in secrets"}
        folder = ""
        try:
            folder = str(st.secrets["prebidding"].get("drive_folder_id", "") or "")
        except Exception:
            folder = ""
        folder = folder or drive_sync.get_setting(conn, "drive_folder_id") or ""
        if not folder:
            return {"ok": False, "error": "drive_folder_id missing in secrets/settings"}
        token = drive_oauth.get_valid_access_token(st.secrets)
        folder_id = drive_sync.extract_folder_id(folder)
        drive_sync.set_setting(conn, "drive_folder_id", folder_id)
        result = drive_sync.sync_photos_from_drive(
            conn,
            access_token=token,
            folder_id=folder_id,
            auto_publish=True,
        )
        return {
            "ok": True,
            "folder_id": folder_id,
            "imported": result.imported,
            "updated": result.updated,
            "removed": result.removed,
            "rejected": result.rejected,
            "errors": result.errors[:5],
        }
    except Exception as exc:  # noqa: BLE001
        return {"ok": False, "error": str(exc)}


def _sso_enabled() -> bool:
    return auth.google_sso_configured(st.secrets)


def _demo_enabled() -> bool:
    if not _sso_enabled():
        return True
    return auth.allow_demo_login(st.secrets)


def _set_session_user(user: User) -> None:
    st.session_state["user"] = {
        "google_sub": user.google_sub,
        "email": user.email,
        "display_name": user.display_name,
        "role": user.role,
    }


def sync_google_session(conn) -> User | None:
    """If Streamlit Google OIDC session is active, provision/upsert the domain user."""
    if not _sso_enabled():
        return None
    if not getattr(st.user, "is_logged_in", False):
        return None
    try:
        user = auth.provision_google_user(
            conn,
            st.user,
            admin_emails=auth.admin_emails_from_secrets(st.secrets),
        )
    except ValueError as exc:
        st.error(f"Google sign-in succeeded but profile mapping failed: {exc}")
        st.button("Sign out of Google", on_click=st.logout)
        st.stop()
    _set_session_user(user)
    st.session_state["auth_provider"] = "google"
    return user


def require_login(conn) -> User | None:
    google_user = sync_google_session(conn)
    if google_user is not None:
        return google_user
    user_data = st.session_state.get("user")
    if not user_data:
        return None
    return User(**user_data)


def _demo_login_form(conn) -> None:
    users = auth.list_demo_users()
    labels = {f"{u.display_name} ({u.role}) — {u.email}": u for u in users}
    choice = st.selectbox("Demo identity", list(labels.keys()))
    if st.button("Continue with demo identity", use_container_width=True):
        user = labels[choice]
        auth.upsert_user(conn, user)
        _set_session_user(user)
        st.session_state["auth_provider"] = "demo"
        st.rerun()


def sign_in_panel(conn, *, heading: str, detail: str, key: str = "sign-in-google") -> None:
    """Prompt Google SSO (or demo login) without blocking catalog browsing."""
    st.subheader(heading)
    st.write(detail)
    if _sso_enabled():
        st.button(
            "Log in with Google",
            type="primary",
            use_container_width=True,
            on_click=st.login,
            key=key,
        )
        if _demo_enabled():
            with st.expander("Demo login (local testing)"):
                _demo_login_form(conn)
        return

    missing = auth.missing_google_sso_keys(st.secrets)
    st.warning(
        "Google SSO is not configured for this deployment. "
        "On Streamlit Cloud: App menu (⋮) → Settings → Secrets → paste TOML → Save → Reboot."
    )
    if missing:
        st.error(f"Missing or placeholder secret keys: {', '.join(missing)}")
    st.subheader("Demo login (until Google SSO is configured)")
    _demo_login_form(conn)


def sidebar(user: User | None) -> str:
    with st.sidebar:
        if user is None:
            st.markdown("**Guest**")
            st.caption("Browse items freely. Sign in only to bid.")
            pages = ["Available Items", "Sign in"]
            page = st.radio("Navigate", pages, key="nav-guest")
            st.divider()
            st.caption("Auth: Google OIDC · Store: SQLite")
            return page

        st.markdown(f"**{user.display_name}**")
        provider = st.session_state.get("auth_provider", "demo")
        st.caption(f"{user.email} · {user.role} · via {provider}")
        pages = ["Available Items", "My Bids"]
        if user.is_admin:
            pages.append("Administrator")
        page = st.radio("Navigate", pages, key="nav-user")
        if st.button("Sign out"):
            st.session_state.pop("user", None)
            st.session_state.pop("auth_provider", None)
            if provider == "google" and getattr(st.user, "is_logged_in", False):
                st.logout()
            else:
                st.rerun()
        st.divider()
        st.caption("Auth: Google OIDC · Store: SQLite")
    return page


def money(value: float | None) -> str:
    if value is None:
        return "—"
    return f"CA${value:,.2f}"


def available_items(conn, user: User | None) -> None:
    st.title("Available Items")
    if user is None:
        st.caption(
            "You can browse all items as a guest. "
            "Sign in with Google only when you bid or reserve."
        )
    bidding.apply_due_closures(conn)
    # Admins also see unpublished Drive imports so photos are visible immediately.
    is_admin = bool(user and user.is_admin)
    items = admin.list_items(conn, published_only=not is_admin)
    if is_admin:
        unpublished = [i for i in items if not i["published"]]
        if unpublished:
            st.info(
                f"{len(unpublished)} unpublished item(s) from Drive are shown only to administrators. "
                "Use Administrator → Items to set Initial $ and check Published, then Save."
            )
    if not items:
        st.warning("No items yet. Admins can sync photos from Google Drive.")
        return

    _open_lightbox_if_requested(items)

    # Render in fixed rows of 3 so card heights stay aligned as a grid.
    for row_start in range(0, len(items), 3):
        row_items = items[row_start : row_start + 3]
        cols = st.columns(3, gap="medium")
        for col_idx in range(3):
            with cols[col_idx]:
                if col_idx >= len(row_items):
                    st.empty()
                    continue
                item = row_items[col_idx]
                summary = bidding.item_summary(conn, item["item_id"])
                photo = Path(item["photograph_ref"])
                thumb = _grid_photo(photo) if photo.exists() else None
                if thumb is not None:
                    _clickable_grid_photo(item["item_id"], thumb)
                else:
                    st.warning("Photo file missing on disk")
                st.subheader(item["name"])
                st.caption(item["item_id"])
                if not item["published"]:
                    st.caption("Unpublished")
                description = _public_description(item.get("description"))
                if description:
                    st.write(description)
                mode = bidding.item_mode(item)
                if mode == "Reserve":
                    reserved = "Claimed" if summary.get("is_reserved") else "Available"
                    st.markdown(
                        f"**Type:** First-come reserve  \n"
                        f"**Status:** {item['status']}  \n"
                        f"**Listed price:** {money(item['initial_bid_amount'])}  \n"
                        f"**Reservation:** {reserved}"
                    )
                else:
                    st.markdown(
                        f"**Type:** Bid  \n"
                        f"**Status:** {item['status']}  \n"
                        f"**Initial:** {money(item['initial_bid_amount'])}  \n"
                        f"**Highest:** {money(summary['highest_bid'] or item['initial_bid_amount'])}  \n"
                        f"**Bids:** {summary['bid_count']}"
                    )
                is_reserved = bool(summary.get("is_reserved"))
                if st.button(
                    "Reserved" if is_reserved else "Open",
                    key=f"open-{item['item_id']}",
                    use_container_width=True,
                    disabled=is_reserved,
                    help="This item is already reserved." if is_reserved else None,
                ):
                    st.session_state["selected_item"] = item["item_id"]
                    st.session_state["view"] = "item_detail"
                    st.rerun()


def item_detail(conn, user: User | None) -> None:
    item_id = st.session_state.get("selected_item")
    if not item_id:
        st.session_state["view"] = "list"
        st.rerun()

    if st.button("← Back to items"):
        st.session_state["view"] = "list"
        st.rerun()

    try:
        summary = bidding.item_summary(conn, item_id)
    except BidError as exc:
        st.error(str(exc))
        return

    mode = summary.get("fulfillment_mode") or bidding.item_mode(summary)
    reservation = summary.get("reservation")

    left, right = st.columns([1, 1])
    with left:
        photo = Path(summary["photograph_ref"])
        if photo.exists():
            st.image(str(photo), use_container_width=True)
            if st.button(
                "View full size",
                key=f"detail-full-{item_id}",
                use_container_width=True,
            ):
                st.session_state["lightbox"] = {
                    "title": summary["name"],
                    "path": str(photo),
                }
        else:
            st.warning("Photo file missing on disk")
        lightbox = st.session_state.get("lightbox")
        if isinstance(lightbox, dict) and lightbox.get("path"):
            _full_size_photo_dialog(str(lightbox.get("title") or ""), str(lightbox["path"]))
        st.header(summary["name"])
        description = _public_description(summary.get("description"))
        if description:
            st.write(description)
        if mode == "Reserve":
            st.markdown(
                f"**Type:** First-come reserve (no bidding)  \n"
                f"**Status:** {summary['status']}  \n"
                f"**Listed price:** {money(summary['initial_bid_amount'])}"
            )
            if reservation and user and user.is_admin:
                st.success(
                    f"Reserved by {reservation['display_name']} ({reservation['email']}) "
                    f"at {reservation['reserved_at']}"
                )
            elif reservation:
                st.success("This item is already reserved. Others cannot claim it.")
            if summary["status"] == "Closed":
                st.info("This item is closed.")
        else:
            st.markdown(
                f"**Type:** Bid (highest amount wins)  \n"
                f"**Status:** {summary['status']}  \n"
                f"**Initial bid:** {money(summary['initial_bid_amount'])}  \n"
                f"**Current highest:** {money(summary['highest_bid'] or summary['initial_bid_amount'])}  \n"
                f"**Minimum acceptable:** {money(summary['minimum_acceptable'])}  \n"
                f"**Bid count:** {summary['bid_count']}"
            )
            if summary["status"] == "Closed" and summary.get("winner") and user and user.is_admin:
                w = summary["winner"]
                st.success(
                    f"Winner: {w['display_name']} ({w['email']}) at {money(w['amount'])}"
                )
            elif summary["status"] == "Closed":
                st.success("Bidding closed. Winner finalized.")

    with right:
        if mode == "Reserve":
            st.subheader("Claim / reserve (first come, first served)")
            if user is None:
                if summary["status"] != "Open":
                    st.info(f"Item is {summary['status']}; reservation is disabled.")
                elif reservation:
                    st.info("This item is already reserved. Others cannot claim it.")
                else:
                    st.info("Sign in with Google to reserve this item.")
                    sign_in_panel(
                        conn,
                        heading="Sign in to reserve",
                        detail="Sign in to claim this first-come reserve item.",
                        key="sign-in-to-reserve",
                    )
            elif user.is_admin:
                st.warning("Administrators cannot reserve items.")
                if reservation and st.button("Clear reservation", key="admin-clear-res"):
                    try:
                        bidding.cancel_reservation(
                            conn,
                            item_id=item_id,
                            user_id=user.google_sub,
                            as_admin=True,
                        )
                        st.success("Reservation cleared.")
                        st.rerun()
                    except BidError as exc:
                        st.error(str(exc))
            elif summary["status"] != "Open":
                st.info(f"Item is {summary['status']}; reservation is disabled.")
            elif reservation and reservation["user_id"] == user.google_sub:
                st.success("You reserved this item. Others cannot claim it.")
                if st.button("Cancel my reservation"):
                    try:
                        bidding.cancel_reservation(
                            conn, item_id=item_id, user_id=user.google_sub
                        )
                        st.success("Reservation cancelled.")
                        st.rerun()
                    except BidError as exc:
                        st.error(str(exc))
            elif reservation:
                st.info("This item is already reserved by someone else. You cannot claim it.")
            else:
                st.caption("First user to reserve gets it. Bidding is not allowed on this item.")
                if st.button("Reserve item", type="primary"):
                    try:
                        bidding.reserve_item(
                            conn, item_id=item_id, user_id=user.google_sub
                        )
                        st.success("Item reserved for you. Others can no longer claim it.")
                        st.rerun()
                    except BidError as exc:
                        st.error(str(exc))
        else:
            st.subheader("Place a bid")
            if user is None:
                if summary["status"] != "Open":
                    st.info(f"Item is {summary['status']}; bidding is disabled.")
                else:
                    st.info("Sign in with Google to place a bid on this item.")
                    sign_in_panel(
                        conn,
                        heading="Sign in to bid",
                        detail="Your Google account is only required when submitting a bid.",
                        key="sign-in-to-bid",
                    )
            elif user.is_admin:
                st.warning("Administrators cannot place bids in this release.")
            elif summary["status"] != "Open":
                st.info(f"Item is {summary['status']}; bidding is disabled.")
            elif summary.get("leader_user_id") == user.google_sub:
                st.success(
                    "You hold the highest bid. "
                    "If someone outbids you, you can place a higher bid here."
                )
            else:
                if summary.get("leader_user_id"):
                    st.caption(
                        "You can place another bid if you were outbid — "
                        "enter an amount at or above the minimum."
                    )
                amount = st.number_input(
                    "Your bid amount",
                    min_value=float(summary["minimum_acceptable"]),
                    value=float(summary["minimum_acceptable"]),
                    step=5.0,
                    format="%.2f",
                )
                if st.button("Submit bid", type="primary"):
                    try:
                        result = bidding.submit_bid(
                            conn,
                            item_id=item_id,
                            user_id=user.google_sub,
                            amount=float(amount),
                        )
                        st.success(
                            f"Bid accepted: {money(result['amount'])} "
                            f"(sequence #{result['recorded_sequence']})"
                        )
                        st.rerun()
                    except BidError as exc:
                        st.error(str(exc))

            st.subheader("Bid history")
            st.caption("Bidder identities are hidden from non-administrators.")
            if user and user.is_admin:
                rows = bidding.list_admin_bids(conn, item_id)
                df = pd.DataFrame(rows)
                if not df.empty:
                    df = df.rename(
                        columns={
                            "recorded_sequence": "Seq",
                            "amount": "Amount",
                            "recorded_at": "Timestamp",
                            "status": "Status",
                            "display_name": "Bidder",
                            "email": "Email",
                        }
                    )
                    st.dataframe(
                        df[["Seq", "Amount", "Timestamp", "Status", "Bidder", "Email"]],
                        use_container_width=True,
                        hide_index=True,
                    )
                else:
                    st.write("No bids yet.")
            else:
                rows = bidding.list_public_bids(conn, item_id)
                df = pd.DataFrame(rows)
                if not df.empty:
                    df = df.rename(
                        columns={
                            "recorded_sequence": "Seq",
                            "amount": "Amount",
                            "recorded_at": "Timestamp",
                            "status": "Status",
                        }
                    )
                    st.dataframe(df, use_container_width=True, hide_index=True)
                else:
                    st.write("No bids yet.")


def my_bids_page(conn, user: User) -> None:
    st.title("My Bids & Reservations")
    rows = bidding.my_bids(conn, user.google_sub)
    if rows:
        st.subheader("Bids")
        df = pd.DataFrame(
            [
                {
                    "Item": r.item_id,
                    "Name": r.item_name,
                    "My bid": r.my_bid,
                    "Current highest": r.current_highest,
                    "My status": r.status_label,
                    "Item status": r.item_status,
                }
                for r in rows
            ]
        )
        st.dataframe(df, use_container_width=True, hide_index=True)
    else:
        st.info("You have not placed any bids yet.")

    reservations = bidding.my_reservations(conn, user.google_sub)
    st.subheader("Reservations")
    if reservations:
        st.dataframe(
            pd.DataFrame(
                [
                    {
                        "Item": r["item_id"],
                        "Name": r["item_name"],
                        "Listed price": r["initial_bid_amount"],
                        "Reserved at": r["reserved_at"],
                        "Item status": r["item_status"],
                    }
                    for r in reservations
                ]
            ),
            use_container_width=True,
            hide_index=True,
        )
    else:
        st.info("You have no active reservations.")


def _invalidate_admin_catalog_editor() -> None:
    """Force the Items tab data_editor to reload after Drive sync or bulk changes."""
    st.session_state["catalog_rev"] = int(st.session_state.get("catalog_rev", 0)) + 1
    for key in list(st.session_state.keys()):
        if str(key).startswith("admin-catalog-editor"):
            del st.session_state[key]


def admin_page(conn, user: User) -> None:
    st.title("Administrator Dashboard")
    try:
        bidding.apply_due_closures(conn)
    except BidError as exc:
        st.warning(str(exc))
        get_connection.clear()
        st.rerun()

    tab_items, tab_bids, tab_audit, tab_sync, tab_report = st.tabs(
        ["Items", "Bid correction", "Audit", "Sync", "Winners"]
    )

    with tab_items:
        items = admin.list_items(conn, published_only=False)
        if not items:
            st.info("No items yet. Sync photos from Google Drive first.")
        else:
            st.info(
                "Two item types: **Bid** (users compete with higher amounts) and "
                "**First-come reserve** (check the box — first user claims it; no bidding; "
                "others cannot claim it after). "
                "**Already reserved** is status only. Initial $ locks after the first bid."
            )
            show = st.radio(
                "Show",
                ["All", "Unpublished only", "Published only"],
                horizontal=True,
                key="admin-item-filter",
            )
            visible = items
            if show == "Unpublished only":
                visible = [i for i in items if not i["published"]]
            elif show == "Published only":
                visible = [i for i in items if i["published"]]

            rows = []
            for item in visible:
                s = bidding.item_summary(conn, item["item_id"])
                bid_count = int(s["bid_count"] or 0)
                rows.append(
                    {
                        "Item": item["item_id"],
                        "First-come reserve": bidding.item_mode(item) == "Reserve",
                        "Initial $": float(item["initial_bid_amount"] or 0.0),
                        "Published": bool(item["published"]),
                        "Name": item["name"],
                        "Status": item["status"],
                        "Highest": float(s["highest_bid"]) if s["highest_bid"] is not None else None,
                        "Bids": bid_count,
                        "Already reserved": bool(s.get("is_reserved")),
                        "Amount editable": bid_count == 0,
                    }
                )
            catalog_df = pd.DataFrame(rows)
            editor_rev = int(st.session_state.get("catalog_rev", 0))
            edited_df = st.data_editor(
                catalog_df,
                use_container_width=True,
                hide_index=True,
                num_rows="fixed",
                disabled=[
                    "Item",
                    "Status",
                    "Highest",
                    "Bids",
                    "Already reserved",
                    "Amount editable",
                ],
                column_config={
                    "Item": st.column_config.TextColumn("Item", width="medium"),
                    "First-come reserve": st.column_config.CheckboxColumn(
                        "First-come reserve",
                        help=(
                            "Unchecked = Bid item (users bid higher). "
                            "Checked = Reserve item (first claim wins; no bidding; "
                            "others cannot reserve after it is claimed)."
                        ),
                        width="medium",
                        default=False,
                    ),
                    "Initial $": st.column_config.NumberColumn(
                        "Initial $",
                        help="Opening bid or listed reserve price. Locked when Bids > 0.",
                        min_value=0.0,
                        step=1.0,
                        format="%.2f",
                        width="small",
                        required=True,
                    ),
                    "Published": st.column_config.CheckboxColumn(
                        "Published",
                        help="Check to make visible to guests/bidders.",
                        width="small",
                    ),
                    "Name": st.column_config.TextColumn("Name", width="large"),
                    "Status": st.column_config.TextColumn("Status", width="small"),
                    "Highest": st.column_config.NumberColumn("Highest", format="%.2f", width="small"),
                    "Bids": st.column_config.NumberColumn("Bids", width="small"),
                    "Already reserved": st.column_config.CheckboxColumn(
                        "Already reserved",
                        help="Read-only: someone has already reserved this item.",
                        width="small",
                    ),
                    "Amount editable": st.column_config.CheckboxColumn(
                        "Amount editable",
                        help="Unchecked means Initial $ is locked (bids already exist).",
                        width="small",
                    ),
                },
                key=f"admin-catalog-editor-v3-{show}-{editor_rev}",
            )

            original = {r["Item"]: r for r in rows}
            saved = 0
            errors: list[str] = []
            for _, row in edited_df.iterrows():
                item_id = str(row["Item"])
                before = original.get(item_id)
                if before is None:
                    continue
                new_amount = float(row["Initial $"])
                new_published = bool(row["Published"])
                new_name = str(row["Name"])
                new_mode = "Reserve" if bool(row["First-come reserve"]) else "Bid"
                amount_changed = abs(new_amount - float(before["Initial $"])) > 1e-9
                pub_changed = new_published != bool(before["Published"])
                name_changed = new_name != str(before["Name"])
                mode_changed = bool(row["First-come reserve"]) != bool(
                    before["First-come reserve"]
                )
                if not (amount_changed or pub_changed or name_changed or mode_changed):
                    continue
                if amount_changed and not before["Amount editable"]:
                    errors.append(f"{item_id}: Initial $ locked after first bid.")
                    continue
                try:
                    admin.update_item_details(
                        conn,
                        item_id,
                        name=new_name,
                        initial_bid_amount=new_amount,
                        published=new_published,
                        fulfillment_mode=new_mode,
                    )
                    saved += 1
                except BidError as exc:
                    errors.append(f"{item_id}: {exc}")

            if errors:
                for msg in errors:
                    st.error(msg)
            if saved:
                st.session_state["catalog_rev"] = editor_rev + 1
                st.toast(f"Saved {saved} item(s)")
                st.rerun()

            st.divider()
            with st.expander("Photo preview & close schedule", expanded=False):
                labels = {
                    f"{i['name']}  ·  {i['item_id']}  ·  {bidding.item_mode(i)}  ·  "
                    f"{'Published' if i['published'] else 'Unpublished'}  ·  "
                    f"${float(i['initial_bid_amount'] or 0):.2f}": i["item_id"]
                    for i in items
                }
                picked = st.selectbox(
                    "Select item",
                    list(labels.keys()),
                    key="admin-item-actions",
                )
                item_id = labels[picked]
                selected = next(i for i in items if i["item_id"] == item_id)

                left, right = st.columns([1, 1], gap="large")
                with left:
                    photo = Path(selected["photograph_ref"]) if selected.get("photograph_ref") else None
                    if photo and photo.exists():
                        st.image(str(photo), use_container_width=True)
                    else:
                        st.info("No local photo preview.")
                    st.caption(selected.get("description") or "No description.")
                with right:
                    st.write(
                        f"**Status:** {selected['status']}  \n"
                        f"**Bids:** {bidding.bid_count(conn, item_id)}  \n"
                        f"**Closing:** {selected.get('closing_at') or 'Not scheduled'}"
                    )
                    if st.button("Close bidding now", type="primary", key="admin-close-now"):
                        admin.close_item(conn, item_id, administrator_id=user.google_sub)
                        st.success(f"Closed {item_id}")
                        st.rerun()
                    hours = st.number_input(
                        "Close in N hours", min_value=1, value=24, key="admin-close-hours"
                    )
                    if st.button("Set scheduled close", key="admin-schedule-close"):
                        closing = datetime.now(timezone.utc) + timedelta(hours=int(hours))
                        admin.set_schedule(conn, item_id, closing_at=closing.isoformat())
                        st.success(f"Scheduled {item_id} to close at {closing.isoformat()}")
                        st.rerun()

    with tab_bids:
        all_items = admin.list_items(conn, published_only=True)
        item_id = st.selectbox(
            "Select item", [i["item_id"] for i in all_items], key="corr-item"
        )
        bids = bidding.list_admin_bids(conn, item_id)
        st.dataframe(pd.DataFrame(bids), use_container_width=True, hide_index=True)
        if bids:
            bid_labels = {
                f"{b['recorded_sequence']}: {b['display_name']} @ {b['amount']} ({b['status']})": b
                for b in bids
            }
            selected = st.selectbox("Bid", list(bid_labels.keys()))
            bid = bid_labels[selected]
            reason = st.text_input("Mandatory reason")
            new_amount = st.number_input(
                "Corrected amount",
                min_value=0.0,
                value=float(bid["amount"]),
                step=5.0,
            )
            a, b = st.columns(2)
            with a:
                if st.button("Correct bid"):
                    try:
                        admin.correct_bid(
                            conn,
                            bid_id=bid["bid_id"],
                            revised_amount=float(new_amount),
                            reason=reason,
                            administrator_id=user.google_sub,
                        )
                        st.success("Bid corrected.")
                        st.rerun()
                    except BidError as exc:
                        st.error(str(exc))
            with b:
                if st.button("Cancel bid"):
                    try:
                        admin.cancel_bid(
                            conn,
                            bid_id=bid["bid_id"],
                            reason=reason,
                            administrator_id=user.google_sub,
                        )
                        st.success("Bid cancelled.")
                        st.rerun()
                    except BidError as exc:
                        st.error(str(exc))

        st.divider()
        st.subheader("Reset all bids")
        st.warning(
            "This permanently deletes every bid so a new round can start. "
            "Bid audit history is kept."
        )
        clear_reservations = st.checkbox(
            "Also clear all reservations",
            value=True,
            key="admin-reset-clear-reservations",
        )
        reopen_items = st.checkbox(
            "Re-open closed published items",
            value=True,
            key="admin-reset-reopen-items",
        )
        confirm = st.text_input(
            'Type RESET to confirm',
            key="admin-reset-confirm",
            placeholder="RESET",
        )
        if st.button(
            "Reset all bids now",
            type="primary",
            key="admin-reset-all-bids",
            disabled=confirm.strip() != "RESET",
        ):
            try:
                result = admin.reset_all_bids(
                    conn,
                    clear_reservations=clear_reservations,
                    reopen_closed_items=reopen_items,
                )
                st.success(
                    f"Reset complete — bids removed {result['bids']}, "
                    f"audits kept {result['audits_kept']}, "
                    f"reservations {result['reservations']}, "
                    f"items re-opened {result['reopened']}."
                )
                st.session_state.pop("admin-reset-confirm", None)
                st.rerun()
            except Exception as exc:  # noqa: BLE001
                st.error(f"Reset failed: {exc}")

    with tab_audit:
        audits = admin.list_audits(conn)
        st.dataframe(pd.DataFrame(audits), use_container_width=True, hide_index=True)

    with tab_sync:
        from prebidding.services import drive_oauth, drive_sync

        st.subheader("Google Drive photo folder")
        status = drive_oauth.drive_secrets_status(st.secrets)
        on_cloud = status["on_cloud"]
        connected = status["connected"]
        boot = boot_sync_drive_photos()
        st.markdown(
            f"**Drive connection:** {'Connected ✅' if connected else 'Not connected ❌'}"
        )
        st.caption(
            f"Secrets [drive] section: {'yes' if status['has_drive_section'] else 'NO'} · "
            f"refresh_token: {'yes' if status['has_refresh_token'] else 'NO'} · "
            f"folder secret: `{status['folder_id'] or 'missing'}`"
        )
        if boot.get("ok"):
            st.success(
                f"Boot sync: folder `{boot.get('folder_id')}` · "
                f"new {boot.get('imported', 0)}, updated {boot.get('updated', 0)}, "
                f"removed {boot.get('removed', 0)}, "
                f"rejected {boot.get('rejected', 0)}"
            )
            for err in boot.get("errors") or []:
                st.warning(err)
        else:
            st.warning(f"Boot sync did not run: {boot.get('error', 'unknown')}")
        if not connected:
            st.error(
                "Add a complete `[drive]` block (refresh_token + client_id + client_secret) "
                "in App ⋮ → Settings → Secrets, Save, then Reboot."
            )
        with st.expander("If photos are not syncing", expanded=not boot.get("ok")):
            st.markdown(
                """
1. `[auth].client_secret` and `[drive].client_secret` must be the **same NEW** secret.
2. If you rotated the client secret, mint a **new** Drive `refresh_token` on your laptop:
   `PYTHONPATH=. .venv/bin/python scripts/mint_drive_refresh_token.py`
3. Paste the printed `[drive]` values into Cloud Secrets → Save → **Reboot**.
4. Come back here and click **Sync now**.
5. Image filenames become item ids (e.g. `Baby Items - Silver - Feeding Bowl.jpg`).
                """
            )
        st.caption("Filename stem becomes the item id (e.g. `ITEM-101.jpg`).")

        current_folder = drive_sync.get_setting(conn, "drive_folder_id") or ""
        try:
            secret_folder = str(st.secrets["prebidding"].get("drive_folder_id", "") or "")
        except Exception:
            secret_folder = ""
        default_folder = current_folder or secret_folder or "15XIK7dkLBgYNNqRG0Wn7HYUU9Wc1Nes4"
        folder_input = st.text_input(
            "Drive folder ID or URL",
            value=default_folder,
            placeholder="https://drive.google.com/drive/folders/...",
        )

        c1, c2, c3 = st.columns(3)
        with c1:
            if st.button("Save folder", use_container_width=True):
                try:
                    folder_id = drive_sync.extract_folder_id(folder_input)
                    drive_sync.set_setting(conn, "drive_folder_id", folder_id)
                    st.success(f"Saved: {folder_id}")
                except drive_sync.DriveSyncError as exc:
                    st.error(str(exc))
        with c2:
            connect_and_sync = st.button(
                "Connect Google Drive & Sync",
                type="primary",
                use_container_width=True,
                disabled=on_cloud,
                help="Local only. On Cloud, put [drive] refresh_token in Secrets.",
            )
        with c3:
            sync_only = st.button(
                "Sync now",
                use_container_width=True,
                type="primary" if on_cloud else "secondary",
            )

        if connected and not on_cloud and st.button("Disconnect Drive"):
            drive_oauth.clear_credentials()
            st.rerun()

        def _run_sync(folder_value: str) -> None:
            folder_id = drive_sync.extract_folder_id(folder_value)
            drive_sync.set_setting(conn, "drive_folder_id", folder_id)
            token = drive_oauth.get_valid_access_token(st.secrets)
            meta = drive_oauth.probe_folder(token, folder_id)
            with st.spinner(f"Downloading photos from '{meta.get('name', folder_id)}'..."):
                result = drive_sync.sync_photos_from_drive(
                    conn, access_token=token, folder_id=folder_id
                )
            st.success(
                f"Synced folder **{meta.get('name', folder_id)}** — "
                f"new {result.imported}, updated {result.updated}, "
                f"removed {result.removed}, rejected {result.rejected}."
            )
            for err in result.errors[:10]:
                st.warning(err)
            if (
                result.imported + result.updated + result.removed == 0
                and result.rejected == 0
            ):
                st.info(
                    "No image files found in that folder. "
                    "Upload `.jpg/.png` files named like `ITEM-101.jpg`."
                )
            # Items tab uses st.data_editor session state; bust it so new Drive rows appear.
            _invalidate_admin_catalog_editor()
            boot_sync_drive_photos.clear()

        if connect_and_sync and not on_cloud:
            try:
                with st.spinner("Opening browser for Google Drive consent..."):
                    drive_oauth.connect_drive_interactive(st.secrets)
                _run_sync(folder_input)
                st.rerun()
            except (drive_sync.DriveSyncError, drive_oauth.DriveAuthError) as exc:
                st.error(str(exc))
            except Exception as exc:  # noqa: BLE001
                st.error(f"Unexpected failure: {exc}")

        if sync_only:
            try:
                _run_sync(folder_input)
                st.rerun()
            except (drive_sync.DriveSyncError, drive_oauth.DriveAuthError) as exc:
                st.error(str(exc))
            except Exception as exc:  # noqa: BLE001
                st.error(f"Unexpected sync failure: {exc}")

        st.divider()
        st.caption("Recent synchronization runs")
        st.dataframe(
            pd.DataFrame(admin.list_syncs(conn)),
            use_container_width=True,
            hide_index=True,
        )

    with tab_report:
        report = admin.winners_report(conn)
        st.dataframe(pd.DataFrame(report), use_container_width=True, hide_index=True)
        csv_data = admin.export_winners_csv(conn)
        st.download_button(
            "Export winners CSV",
            data=csv_data,
            file_name="winners.csv",
            mime="text/csv",
        )


def main() -> None:
    conn = _healthy_connection()
    # Ensure Drive catalog is pulled once per server boot (Cloud + local).
    boot_sync_drive_photos()
    user = require_login(conn)

    if "view" not in st.session_state:
        st.session_state["view"] = "list"

    page = sidebar(user)
    if page == "Available Items":
        if st.session_state.get("view") == "item_detail":
            item_detail(conn, user)
        else:
            available_items(conn, user)
    elif page == "Sign in":
        st.title("CNS Pre-Bidding")
        sign_in_panel(
            conn,
            heading="Sign in with Google",
            detail="Browse items without an account. Sign in to place bids, view My Bids, or administer.",
        )
    elif page == "My Bids":
        if user is None:
            sign_in_panel(
                conn,
                heading="Sign in required",
                detail="Sign in with Google to view your bids.",
            )
        else:
            st.session_state["view"] = "list"
            my_bids_page(conn, user)
    elif page == "Administrator":
        if user is None:
            sign_in_panel(
                conn,
                heading="Sign in required",
                detail="Sign in with a Google admin account to open the Administrator dashboard.",
            )
        elif not user.is_admin:
            st.error("Administrator role required.")
        else:
            st.session_state["view"] = "list"
            admin_page(conn, user)


if __name__ == "__main__":
    main()
