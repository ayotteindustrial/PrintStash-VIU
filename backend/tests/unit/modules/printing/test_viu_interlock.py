"""Defend one-use bay clearance and fail-closed controller leases.

A regression here can permit a physical print without an observed door cycle
or allow a door to unlock while a start command is being issued.
"""

import asyncio
import concurrent.futures
from unittest.mock import AsyncMock

import pytest

from app.modules.printing import viu_interlock as interlock


@pytest.fixture
def enabled(tmp_path, monkeypatch):
    monkeypatch.setenv("VIU_INTERLOCK_ENABLED", "1")
    monkeypatch.setenv("VIU_INTERLOCK_DB", str(tmp_path / "interlock.sqlite3"))
    interlock.reset_all()


def send(seq, open_, access=None, epoch="controller-a", ready=True, unlock=False):
    return interlock.report(
        1, epoch=epoch, seq=seq, door_open=open_, access_id=access, ready=ready,
        unlock_requested=unlock,
    )


def clear():
    send(0, False)
    send(1, False, "cycle-one", unlock=True)
    send(2, True, "cycle-one")
    assert send(3, False, "cycle-one")


class TestViUInterlock:
    def test_disabled(self, monkeypatch):
        monkeypatch.delenv("VIU_INTERLOCK_ENABLED", raising=False)
        interlock.consume(1)
        assert interlock.status(1)["print_enabled"]

    def test_single_use_survives_heartbeat(self, enabled):
        clear()
        assert interlock.status(1)["print_enabled"]
        interlock.consume(1)
        send(4, False, "cycle-one")
        with pytest.raises(interlock.InterlockBlocked):
            interlock.consume(1)
        assert interlock.status(1)["start_pending"]

    def test_unreserved_open_cannot_clear(self, enabled):
        send(0, False)
        send(1, True, "cycle-one")
        send(2, False, "cycle-one")
        assert not interlock.status(1)["print_enabled"]

    def test_stale_heartbeat_requires_new_baseline(self, enabled, monkeypatch):
        clear()
        now = interlock.time.monotonic()
        monkeypatch.setattr(interlock.time, "monotonic", lambda: now + 6)
        assert not interlock.status(1)["print_enabled"]
        send(4, False, "cycle-one")
        assert not interlock.status(1)["print_enabled"]
        send(0, False, epoch="controller-b")
        assert not interlock.status(1)["print_enabled"]
        with pytest.raises(interlock.InterlockBlocked):
            send(0, False, epoch="controller-b")

    def test_nonready_invalidates_clearance(self, enabled):
        clear()
        interlock.invalidate(1)
        send(4, False, "cycle-one")
        assert not interlock.status(1)["print_enabled"]
        send(5, False, "cycle-two", ready=False, unlock=True)
        send(6, True, "cycle-two")
        send(7, False, "cycle-two")
        assert not interlock.status(1)["print_enabled"]

    def test_startup_reset_invalidates_clearance(self, enabled):
        clear()
        interlock.reset_all()
        assert not interlock.status(1)["print_enabled"]

    def test_concurrent_consumption(self, enabled):
        clear()

        def consume():
            try:
                interlock.consume(1)
                return True
            except interlock.InterlockBlocked:
                return False

        with concurrent.futures.ThreadPoolExecutor(max_workers=2) as pool:
            assert sum(pool.map(lambda _: consume(), range(2))) == 1

    def test_unlock_reservation_excludes_start(self, enabled):
        clear()
        send(4, False, "cycle-two", unlock=True)
        assert interlock.status(1)["unlock_allowed"]
        with pytest.raises(interlock.InterlockBlocked):
            interlock.consume(1)

    def test_start_reservation_excludes_unlock(self, enabled):
        clear()
        interlock.consume(1)
        send(4, False, "cycle-two", unlock=True)
        assert not interlock.status(1)["unlock_allowed"]
        interlock.invalidate(1, observed_active=True)
        send(5, False, "cycle-three", unlock=True)
        assert interlock.status(1)["unlock_allowed"]

    def test_lost_sequence_requires_new_cycle(self, enabled):
        clear()
        send(5, False, "cycle-one")
        assert not interlock.status(1)["print_enabled"]
        send(6, False, "cycle-two", unlock=True)
        send(7, True, "cycle-two")
        assert send(8, False, "cycle-two")

    def test_live_status_required_before_start(self, enabled):
        clear()
        provider = AsyncMock()
        provider.query_status.return_value = {
            "result": {"status": {"print_stats": {"state": "printing"}}}
        }
        with pytest.raises(interlock.InterlockBlocked, match="printer_not_ready"):
            asyncio.run(interlock.consume_before_start(1, provider))
        assert not interlock.status(1)["print_enabled"]


class TestNormalizedProgress:
    def test_progress(self):
        assert interlock.normalized_progress(None) is None
        assert interlock.normalized_progress({"virtual_sdcard": {"progress": 0.45}}) == 0.45
        assert interlock.normalized_progress({"virtual_sdcard": {"progress": float("nan")}}) is None
