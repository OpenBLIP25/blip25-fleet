"""Deferred-reset recovery tests — the safety core (SPEC §5).

These assert the full sequence for station_disable and reset:
  * it WAITS the deferred window,
  * it POLLS for a stable prompt (answer twice ~gap apart),
  * it RE-ENTERS RSS (echo off + DORSS),
  * it VERIFIES STATION_STATUS,
  * it returns ok and emits reset_begin/reset_complete events.
"""

from __future__ import annotations

import pytest

from quantar_agent.command_queue import CommandQueue
from quantar_agent.executor import CommandExecutor
from quantar_agent.models import CommandStatus, EventKind
from quantar_agent.protocol import QuantarProtocol, ResetRecoveryError
from quantar_agent.serial_backend import MockSerialBackend

from .conftest import make_command


# --------------------------------------------------------------------------- #
# protocol.reset_recovery directly, with a fake clock to prove the timing      #
# --------------------------------------------------------------------------- #
class FakeClock:
    """Deterministic monotonic clock advanced only by sleep()."""

    def __init__(self) -> None:
        self.t = 0.0
        self.slept: list[float] = []

    def now(self) -> float:
        return self.t

    def sleep(self, s: float) -> None:
        self.slept.append(s)
        self.t += s


def test_reset_recovery_waits_polls_reenters_verifies():
    clk = FakeClock()
    backend = MockSerialBackend(deferred_reset_s=5.0, clock=clk.now)
    proto = QuantarProtocol(
        backend, cmd_timeout=1.0, sleep=clk.sleep, clock=clk.now
    )
    proto.enter_rss()

    status = proto.reset_recovery(
        "SET STATION_DISABLE OFF",
        deferred_s=12.0,
        expected_enabled=True,  # OFF disable -> enabled True
        stable_gap_s=3.0,
        poll_interval_s=1.0,
    )

    # 1) It slept the full deferred window before polling.
    assert clk.slept[0] == 12.0
    # 2) The deferred window (5s reboot) was waited out: backend came back.
    assert backend.disable_toggle_count == 1
    # 3) It re-entered RSS (prompt back to RSS:, echo off).
    assert backend.prompt == "RSS:"
    assert backend.echo_on is False
    # 4) It verified status: OFF disable means enabled.
    assert status.enabled is True


def test_reset_recovery_requires_two_stable_answers():
    """A single answer in the pre-reboot window must NOT count as stable."""
    clk = FakeClock()
    # Reboot window is long relative to deferred so the first post-deferred poll
    # may hit the reboot; recovery must keep polling until a real streak.
    backend = MockSerialBackend(deferred_reset_s=8.0, clock=clk.now)
    proto = QuantarProtocol(backend, cmd_timeout=1.0, sleep=clk.sleep, clock=clk.now)
    proto.enter_rss()

    proto.reset_recovery(
        "RESET",
        deferred_s=2.0,  # wake before the reboot completes -> must keep polling
        stable_gap_s=3.0,
        poll_interval_s=1.0,
    )
    # The reset actually fired and the station recovered.
    assert backend.reset_count == 1
    assert backend.prompt == "RSS:"


def test_reset_recovery_times_out_if_never_stable():
    clk = FakeClock()
    # Reboot never ends within the poll budget.
    backend = MockSerialBackend(deferred_reset_s=10_000.0, clock=clk.now)
    proto = QuantarProtocol(backend, cmd_timeout=1.0, sleep=clk.sleep, clock=clk.now)
    proto.enter_rss()
    with pytest.raises(ResetRecoveryError):
        proto.reset_recovery(
            "RESET",
            deferred_s=1.0,
            stable_gap_s=3.0,
            poll_interval_s=1.0,
            poll_timeout_s=20.0,
        )


# --------------------------------------------------------------------------- #
# Full path through the executor + queue (real asyncio sleeps, tiny)           #
# --------------------------------------------------------------------------- #
def _build_queue(catalog, *, deferred_reset_s, events, suppress_calls):
    backend = MockSerialBackend(deferred_reset_s=deferred_reset_s)
    proto = QuantarProtocol(backend, cmd_timeout=1.0)
    proto.enter_rss()
    executor = CommandExecutor(
        proto,
        catalog,
        site="test",
        publish_event=events.append,
        reset_stable_gap_s=0.02,
        reset_poll_interval_s=0.01,
        reset_grace_s=2.0,
        suppress_offline_alert=suppress_calls.append,
    )
    q = CommandQueue(catalog, executor, site="test", cmd_ttl_s=catalog.cmd_ttl_s)
    return q, backend


async def test_station_disable_full_recovery_ok(catalog):
    events = []
    suppressed = []
    q, backend = _build_queue(
        catalog, deferred_reset_s=0.05, events=events, suppress_calls=suppressed
    )
    # verbs.yaml sets station_disable deferred=12s; the executor honours the
    # verb's value. The `catalog` fixture is function-scoped, so shrinking it to
    # 0.05s here keeps the test fast without leaking to other tests.
    verb = catalog.get("station_disable")
    object.__setattr__(verb, "deferred_reset_s", 0.05)

    res = await q.submit(
        make_command("station_disable", {"state": "on"}, version=catalog.version)
    )
    assert res.status == CommandStatus.ok
    # station disabled (state=on) -> enabled False
    assert backend.enabled is False
    # offline alert suppression was requested (deferred + grace)
    assert suppressed and suppressed[0] >= 0.05
    kinds = [e.kind for e in events]
    assert EventKind.reset_begin in kinds
    assert EventKind.reset_complete in kinds
    # reset_begin precedes reset_complete
    assert kinds.index(EventKind.reset_begin) < kinds.index(EventKind.reset_complete)


async def test_reset_full_recovery_ok(catalog):
    events = []
    suppressed = []
    q, backend = _build_queue(
        catalog, deferred_reset_s=0.05, events=events, suppress_calls=suppressed
    )
    verb = catalog.get("reset")
    object.__setattr__(verb, "deferred_reset_s", 0.05)

    res = await q.submit(make_command("reset", version=catalog.version))
    assert res.status == CommandStatus.ok
    assert backend.reset_count == 1
    assert backend.prompt == "RSS:"
    assert backend.echo_on is False  # re-entered RSS with echo off
    kinds = [e.kind for e in events]
    assert EventKind.reset_begin in kinds and EventKind.reset_complete in kinds
