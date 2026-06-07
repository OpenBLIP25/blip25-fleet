"""Commander — turn an authorized :class:`Decision` into a published ``cmd`` and
await its correlated ``cmd/result``.

Flow (the audit-before-publish invariant is enforced here):

1. Receive an authorized :class:`~app.authz.Decision`.
2. Mint a fresh ``cmd.id`` (uuid4) + ``nonce`` (uuid4), stamp ``verbs_version``.
3. **Write the decision audit row durably** (``record_decision``). If that fails
   -> refuse with ``error`` (fail-closed) and DO NOT publish.
4. Register a waiter for ``cmd.id``, publish ``quantar/<site>/cmd``.
5. Await the correlated ``cmd/result`` up to ``timeout_s``; on timeout return a
   synthetic ``timeout`` result.
6. Append the result audit row (best-effort) and return the result.

The MQTT transport is injected via the :class:`CommandTransport` protocol so the
commander is fully testable offline.
"""

from __future__ import annotations

import asyncio
import uuid
from datetime import UTC, datetime
from typing import Protocol

from . import audit
from .authz import Decision
from .db import AuditStore
from .models import Cmd, CmdResult


def _now() -> datetime:
    return datetime.now(tz=UTC)


class CommandTransport(Protocol):
    """What the commander needs from the MQTT layer.

    ``publish_cmd`` serialises + publishes the ``cmd`` at QoS1 (SPEC §2).
    ``await_result`` resolves when the correlated ``cmd/result`` arrives, or
    raises :class:`asyncio.TimeoutError` after ``timeout_s``.
    """

    async def publish_cmd(self, cmd: Cmd) -> None: ...

    async def await_result(self, cmd_id: str, timeout_s: float) -> CmdResult: ...

    def register_waiter(self, cmd_id: str) -> None: ...

    def cancel_waiter(self, cmd_id: str) -> None: ...


class ResultWaiterRegistry:
    """In-process registry correlating ``cmd.id`` -> a pending future.

    Used by the MQTT layer: it ``register_waiter`` before publish, resolves the
    future when the matching ``cmd/result`` lands, and the commander awaits it.
    Reusable as a standalone helper and unit-testable.
    """

    def __init__(self) -> None:
        self._waiters: dict[str, asyncio.Future[CmdResult]] = {}

    def register_waiter(self, cmd_id: str) -> None:
        if cmd_id not in self._waiters:
            self._waiters[cmd_id] = asyncio.get_event_loop().create_future()

    def cancel_waiter(self, cmd_id: str) -> None:
        fut = self._waiters.pop(cmd_id, None)
        if fut is not None and not fut.done():
            fut.cancel()

    def resolve(self, result: CmdResult) -> bool:
        """Deliver a result to its waiter. Returns True if a waiter consumed it."""
        fut = self._waiters.pop(result.id, None)
        if fut is None or fut.done():
            return False
        fut.set_result(result)
        return True

    async def await_result(self, cmd_id: str, timeout_s: float) -> CmdResult:
        fut = self._waiters.get(cmd_id)
        if fut is None:
            fut = asyncio.get_event_loop().create_future()
            self._waiters[cmd_id] = fut
        try:
            return await asyncio.wait_for(asyncio.shield(fut), timeout_s)
        finally:
            # Identity-safe cleanup. ``shield`` absorbs the cancel on a
            # wait_for timeout, so ``fut`` stays PENDING — the old
            # ``if fut.done()`` check never fired and the waiter (and its
            # future) leaked. Pop only if it is still *our* future, then cancel
            # the now-orphaned future so nothing dangles.
            if self._waiters.get(cmd_id) is fut:
                self._waiters.pop(cmd_id, None)
                if not fut.done():
                    fut.cancel()


class Commander:
    """Publishes authorized commands and stitches results into the audit trail."""

    def __init__(
        self,
        transport: CommandTransport,
        db: AuditStore,
        *,
        verbs_version: int,
        timeout_s: float = 15.0,
    ) -> None:
        self._tx = transport
        self._db = db
        self._verbs_version = verbs_version
        self._timeout_s = timeout_s

    async def execute(
        self,
        decision: Decision,
        *,
        origin: str = "api",
        reason: str = "manual",
        source_ip: str | None = None,
        timeout_s: float | None = None,
    ) -> CmdResult:
        """Execute an ALLOWED decision end-to-end. Returns the cmd/result.

        Precondition: ``decision.allowed`` is True. A denied/needs-confirm
        decision must be handled by the caller and is rejected here defensively.
        """
        if not decision.allowed:
            raise ValueError("Commander.execute requires an allowed Decision")

        cmd_id = str(uuid.uuid4())
        nonce = str(uuid.uuid4())
        timeout = timeout_s if timeout_s is not None else self._timeout_s

        # --- 3. audit BEFORE publish (fail-closed) ----------------------
        try:
            await audit.record_decision(
                self._db,
                cmd_id=cmd_id,
                actor=decision.actor,
                actor_role=decision.role,
                origin=origin,
                site=decision.site,
                verb=decision.verb,
                args=decision.norm_args,
                authorized=True,
                deny_reason=None,
                confirm_level=decision.confirm_level,
                token_id=decision.token_id,
                verbs_version=self._verbs_version,
                source_ip=source_ip,
            )
        except audit.AuditWriteError as exc:
            # Refuse: never publish a state-changing cmd without a durable record.
            return CmdResult(
                id=cmd_id,
                ts=_now(),
                site=decision.site,
                verb=decision.verb,
                status="error",
                detail=f"audit write failed; command refused: {exc}",
                result={},
                latency_ms=None,
            )

        # --- 4. register waiter + publish -------------------------------
        cmd = Cmd(
            id=cmd_id,
            ts=_now(),
            verb=decision.verb,
            args=decision.norm_args,
            actor=decision.actor,
            origin=origin,  # type: ignore[arg-type]
            reason=reason,
            verbs_version=self._verbs_version,
            nonce=nonce,
        )
        self._tx.register_waiter(cmd_id)
        started = _now()
        try:
            await self._tx.publish_cmd(cmd)
        except Exception as exc:  # noqa: BLE001 - publish failure -> error result
            self._tx.cancel_waiter(cmd_id)
            result = CmdResult(
                id=cmd_id, ts=_now(), site=decision.site, verb=decision.verb,
                status="error", detail=f"publish failed: {exc}", result={}, latency_ms=0,
            )
            await self._record_result(decision, cmd_id, origin, result)
            return result

        # --- 5. await correlated result (or timeout) --------------------
        try:
            result = await self._tx.await_result(cmd_id, timeout)
        except TimeoutError:
            self._tx.cancel_waiter(cmd_id)
            latency = int((_now() - started).total_seconds() * 1000)
            result = CmdResult(
                id=cmd_id, ts=_now(), site=decision.site, verb=decision.verb,
                status="timeout",
                detail=f"no cmd/result within {timeout:.0f}s",
                result={}, latency_ms=latency,
            )

        # --- 6. stitch result into audit (best-effort) ------------------
        await self._record_result(decision, cmd_id, origin, result)
        return result

    async def _record_result(
        self, decision: Decision, cmd_id: str, origin: str, result: CmdResult
    ) -> None:
        await audit.record_result(
            self._db,
            cmd_id=cmd_id,
            actor=decision.actor,
            actor_role=decision.role,
            origin=origin,
            site=decision.site,
            verb=decision.verb,
            args=decision.norm_args,
            result=result,
            result_status=result.status,
            result_detail=result.detail,
            latency_ms=result.latency_ms,
            verbs_version=self._verbs_version,
        )

    async def record_denial(
        self,
        decision: Decision,
        *,
        origin: str = "api",
        source_ip: str | None = None,
    ) -> None:
        """Audit a denied decision (best-effort; a denial is not state-changing).

        A failed audit write on a *denial* does not need to fail closed (nothing
        is published), but we still attempt to record it for the trail.
        """
        try:
            await audit.record_decision(
                self._db,
                cmd_id=str(uuid.uuid4()),
                actor=decision.actor,
                actor_role=decision.role,
                origin=origin,
                site=decision.site,
                verb=decision.verb,
                args=decision.norm_args,
                authorized=False,
                deny_reason=decision.reason,
                confirm_level=decision.confirm_level,
                token_id=decision.token_id,
                verbs_version=self._verbs_version,
                source_ip=source_ip,
            )
        except audit.AuditWriteError:
            # denial audit is best-effort; swallow (no command was published).
            pass
