"""Single-consumer command queue + serial lock + reset state machine.

The Quantar serial port has exactly one owner. Every command — whether it comes
from MQTT ``cmd`` or the local debug API — flows through this queue so serial
access is *strictly serialized*. The queue is the agent's enforcement of:

  * **allowlist + arg schema** (defense in depth, via :mod:`catalog`),
  * **freshness** (``cmd_ttl_s``), **replay** (nonce LRU), **version**
    (``verbs_version``) — SPEC §3.4,
  * the **RESETTING** state during deferred-reset recovery (SPEC §5): while
    RESETTING, any other command returns ``status=busy``.

State machine: ``IDLE -> BUSY -> IDLE`` for normal commands; ``IDLE -> RESETTING
-> IDLE`` for reset-causing verbs. A reentrant guard ensures only one command
executes at a time even though submission is async.
"""

from __future__ import annotations

import asyncio
import logging
import time
from collections import OrderedDict
from collections.abc import Awaitable, Callable
from dataclasses import dataclass
from datetime import UTC, datetime
from enum import Enum

from .catalog import ArgError, Catalog
from .models import Command, CommandResult, CommandStatus, utc_now

log = logging.getLogger(__name__)


class QueueState(str, Enum):
    IDLE = "IDLE"
    BUSY = "BUSY"
    RESETTING = "RESETTING"


class _NonceLRU:
    """Time-bounded set of recently seen nonces (replay guard).

    Each nonce records its first-seen timestamp. On every check we purge entries
    older than ``ttl_s`` (the command TTL) BEFORE testing membership, so a nonce
    is remembered for at least as long as a command bearing it could still pass
    the freshness check — a still-fresh command can therefore never be replayed,
    regardless of how many other nonces were seen in between. A large ``maxsize``
    backstop bounds memory if an attacker floods unique fresh nonces.
    """

    def __init__(
        self,
        maxsize: int = 4096,
        *,
        ttl_s: float = 30.0,
        clock: Callable[[], float] = time.monotonic,
    ) -> None:
        self._maxsize = maxsize
        self._ttl_s = ttl_s
        self._clock = clock
        # nonce -> first_seen timestamp; insertion-ordered for the LRU backstop.
        self._d: OrderedDict[str, float] = OrderedDict()

    def _purge_expired(self, now: float) -> None:
        # Entries are inserted in time order, so the oldest are at the front.
        cutoff = now - self._ttl_s
        while self._d:
            oldest_nonce, first_seen = next(iter(self._d.items()))
            if first_seen <= cutoff:
                self._d.popitem(last=False)
            else:
                break

    def seen_before(self, nonce: str) -> bool:
        """Return True if ``nonce`` was already used (and still fresh); else record + False."""
        now = self._clock()
        self._purge_expired(now)
        if nonce in self._d:
            return True
        self._d[nonce] = now
        # Memory backstop: drop the oldest if we somehow exceed the cap.
        if len(self._d) > self._maxsize:
            self._d.popitem(last=False)
        return False


def _parse_rfc3339(ts: str) -> datetime | None:
    try:
        return datetime.fromisoformat(ts.replace("Z", "+00:00"))
    except (ValueError, AttributeError):
        return None


# Executor signature: given (verb_name, resolved_args, command_string) it does
# the serial work + recovery and returns (status, detail, result_dict).
Executor = Callable[
    [str, dict, str, "CommandContext"], Awaitable[tuple[CommandStatus, str | None, dict]]
]


@dataclass
class CommandContext:
    """Carries the originating Command + the verb's resolved info to the executor."""

    command: Command
    resolved_args: dict
    command_string: str


class CommandQueue:
    """Async single-consumer queue serialising all serial access."""

    def __init__(
        self,
        catalog: Catalog,
        executor: Executor,
        *,
        site: str,
        cmd_ttl_s: int | None = None,
        clock_skew_s: float = 5.0,
        nonce_lru_size: int = 4096,
        clock: Callable[[], float] = time.time,
    ) -> None:
        self._catalog = catalog
        self._executor = executor
        self._site = site
        self._cmd_ttl_s = cmd_ttl_s if cmd_ttl_s is not None else catalog.cmd_ttl_s
        self._clock_skew_s = clock_skew_s
        self._clock = clock
        # Remember nonces for at least the freshness window so a still-fresh
        # command can never be replayed (FIX: nonce LRU decoupled from TTL).
        self._nonces = _NonceLRU(nonce_lru_size, ttl_s=self._cmd_ttl_s, clock=clock)
        self._lock = asyncio.Lock()
        self._state = QueueState.IDLE
        self._last_result: CommandResult | None = None

    # -- introspection ------------------------------------------------------- #
    @property
    def lock(self) -> asyncio.Lock:
        """The serial lock; telemetry polling must acquire it to read safely."""
        return self._lock

    @property
    def state(self) -> QueueState:
        return self._state

    @property
    def last_result(self) -> CommandResult | None:
        return self._last_result

    # -- validation (pure, no serial) ---------------------------------------- #
    def _precheck(self, cmd: Command) -> CommandResult | None:
        """Stateless rejects that happen *before* taking the lock.

        Returns a terminal CommandResult to short-circuit, or None if the command
        should proceed to execution.
        """
        # version mismatch -> rejected (SPEC §3.5: stale/replayed/version)
        if cmd.verbs_version != self._catalog.version:
            return self._result(
                cmd,
                CommandStatus.rejected,
                f"verbs_version {cmd.verbs_version} != {self._catalog.version}",
            )

        # unknown / not-allowed verb -> denied (allowlist enforcement)
        if not self._catalog.is_allowed(cmd.verb):
            return self._result(cmd, CommandStatus.denied, f"unknown verb {cmd.verb!r}")

        # ts freshness -> rejected (asymmetric: a stale PAST ts is replay-prone,
        # a FUTURE ts beyond clock skew is bogus/clock-tampered — reject both,
        # with distinct reasons).
        dt = _parse_rfc3339(cmd.ts)
        if dt is None:
            return self._result(cmd, CommandStatus.rejected, f"bad ts {cmd.ts!r}")
        age_s = (datetime.now(UTC) - dt).total_seconds()
        if age_s > self._cmd_ttl_s:
            return self._result(
                cmd,
                CommandStatus.rejected,
                f"stale ts (age {age_s:.0f}s > ttl {self._cmd_ttl_s}s)",
            )
        if age_s < -self._clock_skew_s:
            return self._result(
                cmd,
                CommandStatus.rejected,
                f"future ts ({-age_s:.0f}s ahead > skew {self._clock_skew_s:.0f}s)",
            )

        # replay -> rejected
        if self._nonces.seen_before(cmd.nonce):
            return self._result(cmd, CommandStatus.rejected, "replayed nonce")

        # arg schema -> denied (validate + render here; executor reuses)
        try:
            self._catalog.validate_args(cmd.verb, cmd.args)
        except ArgError as exc:
            return self._result(cmd, CommandStatus.denied, str(exc))
        return None

    def _result(
        self,
        cmd: Command,
        status: CommandStatus,
        detail: str | None,
        *,
        result: dict | None = None,
        latency_ms: int | None = None,
    ) -> CommandResult:
        cr = CommandResult(
            id=cmd.id,
            ts=utc_now(),
            site=self._site,
            verb=cmd.verb,
            status=status,
            detail=detail,
            result=result or {},
            latency_ms=latency_ms,
        )
        self._last_result = cr
        return cr

    # -- submission ---------------------------------------------------------- #
    async def submit(self, cmd: Command) -> CommandResult:
        """Validate then execute ``cmd`` under the serial lock.

        Ordering of terminal states:
          * version/ttl/nonce  -> ``rejected``
          * unknown/invalid     -> ``denied``
          * lock held / RESETTING -> ``busy`` (do NOT queue behind a reset)
          * otherwise executes and returns the executor's result.
        """
        pre = self._precheck(cmd)
        if pre is not None:
            log.info("cmd %s %s -> %s (%s)", cmd.id, cmd.verb, pre.status, pre.detail)
            return pre

        # While RESETTING, refuse fast rather than block (fail-closed, SPEC §5).
        if self._state == QueueState.RESETTING:
            return self._result(cmd, CommandStatus.busy, "station in reset-recovery")
        if self._lock.locked():
            return self._result(cmd, CommandStatus.busy, "serial busy")

        async with self._lock:
            # Re-check after acquiring (a reset may have started while we waited).
            if self._state == QueueState.RESETTING:
                return self._result(cmd, CommandStatus.busy, "station in reset-recovery")
            verb = self._catalog.get(cmd.verb)
            resolved = self._catalog.validate_args(cmd.verb, cmd.args)
            command_string = verb.command.format(**resolved)
            self._state = (
                QueueState.RESETTING if verb.is_reset_causing else QueueState.BUSY
            )
            t0 = self._clock()
            try:
                ctx = CommandContext(cmd, resolved, command_string)
                status, detail, result = await self._executor(
                    cmd.verb, resolved, command_string, ctx
                )
            except Exception as exc:  # noqa: BLE001 — executor failure -> error
                log.exception("executor failed for cmd %s %s", cmd.id, cmd.verb)
                latency = int((self._clock() - t0) * 1000)
                return self._result(
                    cmd, CommandStatus.error, f"{type(exc).__name__}: {exc}",
                    latency_ms=latency,
                )
            finally:
                self._state = QueueState.IDLE
            latency = int((self._clock() - t0) * 1000)
            return self._result(
                cmd, status, detail, result=result, latency_ms=latency
            )
