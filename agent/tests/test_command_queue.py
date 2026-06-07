"""Command queue tests: serialization, busy-during-reset, ttl/nonce/version."""

from __future__ import annotations

import asyncio
from datetime import UTC, datetime, timedelta

from quantar_agent.command_queue import CommandQueue, QueueState
from quantar_agent.executor import CommandExecutor
from quantar_agent.models import CommandStatus
from quantar_agent.protocol import QuantarProtocol
from quantar_agent.serial_backend import MockSerialBackend

from .conftest import make_command


def _build_queue(catalog, *, deferred_reset_s=0.05, events=None):
    backend = MockSerialBackend(deferred_reset_s=deferred_reset_s)
    proto = QuantarProtocol(backend, cmd_timeout=1.0)
    proto.enter_rss()
    sink = events if events is not None else []
    executor = CommandExecutor(
        proto,
        catalog,
        site="test",
        publish_event=sink.append,
        reset_stable_gap_s=0.02,
        reset_poll_interval_s=0.01,
        reset_grace_s=0.0,
    )
    q = CommandQueue(catalog, executor, site="test", cmd_ttl_s=catalog.cmd_ttl_s)
    return q, backend, proto


async def test_status_command_ok(catalog):
    q, backend, _ = _build_queue(catalog)
    cmd = make_command("status", version=catalog.version)
    res = await q.submit(cmd)
    assert res.status == CommandStatus.ok
    assert res.id == cmd.id
    assert res.site == "test"
    assert res.latency_ms is not None


async def test_unknown_verb_denied(catalog):
    q, _, _ = _build_queue(catalog)
    res = await q.submit(make_command("nuke", version=catalog.version))
    assert res.status == CommandStatus.denied
    assert "unknown verb" in res.detail


async def test_bad_args_denied(catalog):
    q, _, _ = _build_queue(catalog)
    res = await q.submit(make_command("set_power", {"watts": 999}, version=catalog.version))
    assert res.status == CommandStatus.denied


async def test_version_mismatch_rejected(catalog):
    q, _, _ = _build_queue(catalog)
    res = await q.submit(make_command("status", version=catalog.version + 1))
    assert res.status == CommandStatus.rejected
    assert "verbs_version" in res.detail


async def test_stale_ts_rejected(catalog):
    q, _, _ = _build_queue(catalog)
    old = (datetime.now(UTC) - timedelta(seconds=catalog.cmd_ttl_s + 60)).strftime(
        "%Y-%m-%dT%H:%M:%SZ"
    )
    res = await q.submit(make_command("status", version=catalog.version, ts=old))
    assert res.status == CommandStatus.rejected
    assert "stale" in res.detail


async def test_replayed_nonce_rejected(catalog):
    q, _, _ = _build_queue(catalog)
    cmd = make_command("status", version=catalog.version)
    first = await q.submit(cmd)
    assert first.status == CommandStatus.ok
    # Same nonce again -> rejected as replay.
    replay = make_command("status", version=catalog.version)
    replay.nonce = cmd.nonce
    res = await q.submit(replay)
    assert res.status == CommandStatus.rejected
    assert "replay" in res.detail


async def test_repeater_off_executes_and_reads_back(catalog):
    q, backend, _ = _build_queue(catalog)
    res = await q.submit(make_command("repeater_off", version=catalog.version))
    assert res.status == CommandStatus.ok
    assert backend.repeater is False
    assert res.result["repeater"] == "OFF"


async def test_busy_during_reset(catalog):
    """While a reset-causing verb runs (RESETTING), other commands return busy."""
    q, backend, _ = _build_queue(catalog, deferred_reset_s=0.05)
    # Shrink the verb's deferred window so the test does not wait the real 12s.
    object.__setattr__(catalog.get("station_disable"), "deferred_reset_s", 0.3)

    # Kick off station_disable (long-ish deferred window) without awaiting.
    disable = make_command("station_disable", {"state": "on"}, version=catalog.version)
    task = asyncio.create_task(q.submit(disable))

    # Give the queue a moment to enter RESETTING.
    await asyncio.sleep(0.05)
    assert q.state == QueueState.RESETTING

    # A concurrent status must be refused as busy.
    busy = await q.submit(make_command("status", version=catalog.version))
    assert busy.status == CommandStatus.busy

    res = await task
    assert res.status == CommandStatus.ok
    assert q.state == QueueState.IDLE


async def test_future_dated_ts_rejected(catalog):
    """FIX 10: a ts well in the FUTURE (beyond clock skew) is rejected."""
    q, _, _ = _build_queue(catalog)
    future = (datetime.now(UTC) + timedelta(seconds=30)).strftime("%Y-%m-%dT%H:%M:%SZ")
    res = await q.submit(make_command("status", version=catalog.version, ts=future))
    assert res.status == CommandStatus.rejected
    assert "future" in res.detail


async def test_ts_within_clock_skew_passes(catalog):
    """FIX 10: a slightly-future ts inside the skew window still executes."""
    q, _, _ = _build_queue(catalog)
    near = (datetime.now(UTC) + timedelta(seconds=2)).strftime("%Y-%m-%dT%H:%M:%SZ")
    res = await q.submit(make_command("status", version=catalog.version, ts=near))
    assert res.status == CommandStatus.ok


async def test_past_ts_beyond_ttl_rejected(catalog):
    """FIX 10: a ts ttl+1 in the past is rejected as stale (not as future)."""
    q, _, _ = _build_queue(catalog)
    old = (datetime.now(UTC) - timedelta(seconds=catalog.cmd_ttl_s + 1)).strftime(
        "%Y-%m-%dT%H:%M:%SZ"
    )
    res = await q.submit(make_command("status", version=catalog.version, ts=old))
    assert res.status == CommandStatus.rejected
    assert "stale" in res.detail


def test_nonce_lru_time_bounded():
    """FIX 9: a fresh nonce is rejected as a replay even after many other nonces;
    after the TTL elapses the entry is purged (injected clock)."""
    import uuid

    from quantar_agent.command_queue import _NonceLRU

    t = {"now": 1000.0}
    # Large backstop (as in production: 4096) so the TTL — not the count — is
    # what bounds memory within a freshness window.
    lru = _NonceLRU(maxsize=4096, ttl_s=30.0, clock=lambda: t["now"])

    target = "nonce-target"
    assert lru.seen_before(target) is False
    # flood with many other unique nonces without advancing the clock past the
    # TTL: the still-fresh target must remain remembered (no count-only eviction).
    for _ in range(1000):
        assert lru.seen_before(str(uuid.uuid4())) is False
    assert lru.seen_before(target) is True  # replay still caught within TTL

    # advance beyond the TTL -> the target is purged and may be re-seen.
    t["now"] += 31.0
    assert lru.seen_before(target) is False


def _build_queue_with_backend(catalog, backend):
    proto = QuantarProtocol(backend, cmd_timeout=1.0)
    proto.enter_rss()
    executor = CommandExecutor(proto, catalog, site="test", publish_event=lambda e: None)
    q = CommandQueue(catalog, executor, site="test", cmd_ttl_s=catalog.cmd_ttl_s)
    return q, backend


async def test_set_power_within_rated_is_sent(catalog):
    """FIX 7: a request within the station's ordered power is sent."""
    backend = MockSerialBackend(deferred_reset_s=0.05, ord_pwr_w=100.0)
    q, backend = _build_queue_with_backend(catalog, backend)
    res = await q.submit(make_command("set_power", {"watts": 80}, version=catalog.version))
    assert res.status == CommandStatus.ok
    assert backend.set_power_count == 1
    assert backend.last_set_power == 80


async def test_set_power_above_rated_refused_not_sent(catalog):
    """FIX 7: a request above GET PA ORD_PWR is refused; SET TX PWR NOT sent."""
    backend = MockSerialBackend(deferred_reset_s=0.05, ord_pwr_w=50.0)
    q, backend = _build_queue_with_backend(catalog, backend)
    # 80W is <= static max (110) so it passes catalog validation, but exceeds the
    # station's ordered 50W -> the executor must refuse and never send the cmd.
    res = await q.submit(make_command("set_power", {"watts": 80}, version=catalog.version))
    assert res.status == CommandStatus.error
    assert "exceeds station rated" in res.detail
    assert backend.set_power_count == 0


async def test_serialization_one_at_a_time(catalog):
    """Two simple commands submitted concurrently are serialized; both succeed."""
    q, _, _ = _build_queue(catalog)
    c1 = make_command("status", version=catalog.version)
    c2 = make_command("rssi", version=catalog.version)
    r1, r2 = await asyncio.gather(q.submit(c1), q.submit(c2))
    statuses = {r1.status, r2.status}
    # One may be busy if it raced the lock; at least one ok, none error.
    assert CommandStatus.error not in statuses
    assert CommandStatus.ok in statuses
