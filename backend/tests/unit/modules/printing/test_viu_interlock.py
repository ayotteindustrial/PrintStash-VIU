import concurrent.futures

import pytest

from app.modules.printing import viu_interlock as interlock


@pytest.fixture
def enabled(tmp_path, monkeypatch):
    monkeypatch.setenv("VIU_INTERLOCK_ENABLED", "1")
    monkeypatch.setenv("VIU_INTERLOCK_DB", str(tmp_path / "interlock.sqlite3"))
    interlock.reset_all()


def send(seq, open_, access=None, epoch="controller-a", ready=True):
    return interlock.report(
        1, epoch=epoch, seq=seq, door_open=open_, access_id=access, ready=ready
    )


def clear():
    send(0, False)
    send(1, True, "cycle-one")
    assert send(2, False, "cycle-one")


def test_disabled(monkeypatch):
    monkeypatch.delenv("VIU_INTERLOCK_ENABLED", raising=False)
    interlock.consume(1)
    assert interlock.status(1)["print_enabled"]


def test_single_use_and_heartbeat(enabled):
    clear()
    assert interlock.status(1)["print_enabled"]
    interlock.consume(1)
    send(3, False, "cycle-one")
    with pytest.raises(interlock.InterlockBlocked):
        interlock.consume(1)
    send(4, True, "cycle-two")
    assert send(5, False, "cycle-two")
    interlock.consume(1)


def test_no_authorized_open_no_clearance(enabled):
    send(0, False)
    send(1, True)
    send(2, False, "cycle-one")
    assert not interlock.status(1)["print_enabled"]


def test_stale_heartbeat_and_new_epoch(enabled, monkeypatch):
    clear()
    now = interlock.time.monotonic()
    monkeypatch.setattr(interlock.time, "monotonic", lambda: now + 6)
    assert not interlock.status(1)["print_enabled"]
    send(3, False, "cycle-one")
    assert not interlock.status(1)["print_enabled"]
    send(0, False, epoch="controller-b")
    assert not interlock.status(1)["print_enabled"]
    with pytest.raises(interlock.InterlockBlocked):
        send(0, False, epoch="controller-b")


def test_nonready_and_restart(enabled):
    clear()
    interlock.invalidate(1)
    send(3, False, "cycle-one")
    assert not interlock.status(1)["print_enabled"]
    send(4, True, "cycle-two", ready=False)
    send(5, False, "cycle-two")
    assert not interlock.status(1)["print_enabled"]
    interlock.reset_all()
    assert not interlock.status(1)["print_enabled"]


def test_concurrent_consumption(enabled):
    clear()

    def consume():
        try:
            interlock.consume(1)
            return True
        except interlock.InterlockBlocked:
            return False

    with concurrent.futures.ThreadPoolExecutor(max_workers=2) as pool:
        assert sum(pool.map(lambda _: consume(), range(2))) == 1


def test_progress():
    assert interlock.normalized_progress(None) is None
    assert interlock.normalized_progress({"virtual_sdcard": {"progress": 0.45}}) == 0.45
    assert interlock.normalized_progress({"virtual_sdcard": {"progress": float("nan")}}) is None


def test_lost_sequence_requires_new_cycle(enabled):
    clear()
    send(4, False, "cycle-one")
    assert not interlock.status(1)["print_enabled"]
    send(5, True, "cycle-two")
    assert send(6, False, "cycle-two")


def test_live_status_required_before_start(enabled):
    import asyncio
    from unittest.mock import AsyncMock

    clear()
    provider = AsyncMock()
    provider.query_status.return_value = {
        "result": {"status": {"print_stats": {"state": "printing"}}}
    }
    with pytest.raises(interlock.InterlockBlocked, match="printer_not_ready"):
        asyncio.run(interlock.consume_before_start(1, provider))
    assert not interlock.status(1)["print_enabled"]
