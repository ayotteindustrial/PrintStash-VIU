"""VIU procedural door interlock shared between the API and dispatch workers.

A separate local SQLite database serializes clearance consumption across processes.
Controller loss, startup, non-ready printer state and unobserved door transitions
invalidate clearance. No physical safety certification is implied.
"""
from __future__ import annotations

import math
import os
import sqlite3
import time
from contextlib import contextmanager
from pathlib import Path

HEARTBEAT_SECONDS = 5.0
BLOCKED = "viu_door_interlock_required"
UNAVAILABLE = "viu_door_controller_unavailable"


class InterlockBlocked(Exception):
    def __init__(self, code: str = BLOCKED):
        self.code = code
        super().__init__(code)


def enabled() -> bool:
    return os.environ.get("VIU_INTERLOCK_ENABLED") == "1"


@contextmanager
def _db():
    path = Path(os.environ.get("VIU_INTERLOCK_DB", "/data/viu-interlock.sqlite3"))
    connection = sqlite3.connect(path, timeout=2, isolation_level=None)
    connection.row_factory = sqlite3.Row
    try:
        connection.execute("BEGIN IMMEDIATE")
        connection.execute("""
            CREATE TABLE IF NOT EXISTS bay (
                printer_id INTEGER PRIMARY KEY,
                epoch TEXT NOT NULL,
                seq INTEGER NOT NULL,
                updated REAL NOT NULL,
                door_open INTEGER NOT NULL,
                open_cycle TEXT,
                cleared INTEGER NOT NULL,
                unlock_id TEXT,
                start_pending INTEGER NOT NULL DEFAULT 0
            )
        """)
        yield connection
        connection.commit()
    except BaseException:
        connection.rollback()
        raise
    finally:
        connection.close()


def _row(db, printer_id):
    return db.execute(
        "SELECT * FROM bay WHERE printer_id = ?", (printer_id,)
    ).fetchone()


def _fresh(row, now):
    return row is not None and 0 <= now - row["updated"] < HEARTBEAT_SECONDS


def reset_all() -> None:
    if enabled():
        with _db() as db:
            db.execute("DELETE FROM bay")


def invalidate(printer_id: int, *, observed_active: bool = False) -> None:
    if enabled():
        with _db() as db:
            db.execute(
                "UPDATE bay SET cleared=0, open_cycle=NULL, unlock_id=NULL, "
                "start_pending=CASE WHEN ? THEN 0 ELSE start_pending END WHERE printer_id=?",
                (int(observed_active), printer_id),
            )


def report(
    printer_id: int,
    *,
    epoch: str,
    seq: int,
    door_open: bool,
    access_id: str | None,
    ready: bool,
    unlock_requested: bool = False,
) -> bool:
    """Accept a sequenced door report; return true on newly issued clearance.

    A closed, authorized unlock reservation excludes print starts. Only the
    matching subsequent open/close cycle can grant a single-use clearance.
    A consumed start remains reserved until observed active printer state.
    """
    if not enabled():
        raise InterlockBlocked(UNAVAILABLE)
    with _db() as db:
        now = time.monotonic()
        old = _row(db, printer_id)
        same = old is not None and old["epoch"] == epoch
        if same and seq <= old["seq"]:
            raise InterlockBlocked("viu_controller_sequence_invalid")
        if not same and seq != 0:
            raise InterlockBlocked("viu_controller_baseline_required")
        fresh = same and _fresh(old, now) and seq == old["seq"] + 1
        pending = bool(old is not None and old["start_pending"])
        cleared = False
        cycle = None
        unlock_id = None
        if fresh and ready and not pending:
            if door_open:
                if not old["door_open"] and access_id == old["unlock_id"]:
                    cycle = access_id
                elif old["door_open"] and old["open_cycle"] == access_id:
                    cycle = old["open_cycle"]
            elif unlock_requested and access_id and not old["door_open"]:
                if old["unlock_id"] in (None, access_id):
                    unlock_id = access_id
            elif old["door_open"]:
                cleared = bool(access_id and old["open_cycle"] == access_id)
            else:
                cleared = bool(old["cleared"])
        db.execute("""
            INSERT INTO bay VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)
            ON CONFLICT(printer_id) DO UPDATE SET
                epoch=excluded.epoch, seq=excluded.seq,
                updated=excluded.updated, door_open=excluded.door_open,
                open_cycle=excluded.open_cycle, cleared=excluded.cleared,
                unlock_id=excluded.unlock_id, start_pending=excluded.start_pending
        """, (
            printer_id, epoch, seq, now, int(door_open), cycle, int(cleared),
            unlock_id, int(pending),
        ))
        return cleared and not (fresh and old["cleared"])


def status(printer_id: int) -> dict:
    if not enabled():
        return {"enabled": False, "print_enabled": True, "reason": None}
    try:
        with _db() as db:
            row = _row(db, printer_id)
            fresh = _fresh(row, time.monotonic())
            clear = bool(
                fresh and not row["door_open"] and row["cleared"]
                and not row["unlock_id"] and not row["start_pending"]
            )
            return {
                "enabled": True,
                "controller_online": fresh,
                "door_open": bool(row["door_open"]) if fresh else None,
                "unlock_allowed": bool(fresh and row["unlock_id"] and not row["start_pending"]),
                "unlock_id": row["unlock_id"] if fresh else None,
                "start_pending": bool(row is not None and row["start_pending"]),
                "print_enabled": clear,
                "reason": None if clear else BLOCKED if fresh else UNAVAILABLE,
            }
    except (OSError, sqlite3.Error):
        return {"enabled": True, "controller_online": False, "door_open": None,
                "print_enabled": False, "reason": UNAVAILABLE}


def require_clearance(printer_id: int) -> None:
    state = status(printer_id)
    if not state["print_enabled"]:
        raise InterlockBlocked(state["reason"])


def consume(printer_id: int) -> None:
    """Atomically consume one clearance immediately before provider start."""
    if not enabled():
        return
    try:
        with _db() as db:
            row = _row(db, printer_id)
            if not _fresh(row, time.monotonic()):
                raise InterlockBlocked(UNAVAILABLE)
            if row["door_open"] or not row["cleared"] or row["unlock_id"] or row["start_pending"]:
                raise InterlockBlocked()
            db.execute(
                "UPDATE bay SET cleared=0, start_pending=1 WHERE printer_id=?",
                (printer_id,),
            )
    except (OSError, sqlite3.Error) as exc:
        raise InterlockBlocked(UNAVAILABLE) from exc


def normalized_progress(snapshot: dict | None) -> float | None:
    if not snapshot:
        return None
    try:
        value = float(snapshot.get("virtual_sdcard", {}).get("progress"))
    except (TypeError, ValueError):
        return None
    return min(1.0, max(0.0, value)) if math.isfinite(value) else None


async def consume_before_start(printer_id: int, provider) -> None:
    """Check the actual printer immediately before consuming door clearance."""
    if not enabled():
        return
    require_clearance(printer_id)
    try:
        reply = await provider.query_status()
        snapshot = reply.get("result", {}).get("status", {})
        state = str(snapshot.get("print_stats", {}).get("state") or "").lower()
        webhook = str(snapshot.get("webhooks", {}).get("state") or "").lower()
        ready = state in {"standby", "ready", "idle", "complete", "cancelled"}
        if not state:
            ready = webhook == "ready"
        if webhook and webhook != "ready":
            ready = False
    except Exception as exc:
        try:
            invalidate(printer_id)
        except (OSError, sqlite3.Error):
            pass
        raise InterlockBlocked(UNAVAILABLE) from exc
    if not ready:
        invalidate(printer_id)
        raise InterlockBlocked("printer_not_ready")
    consume(printer_id)
