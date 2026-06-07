"""Audit orchestration — append-only, fail-closed.

The single hard rule (security_model.md): *a state-changing cmd is published
ONLY AFTER the audit decision row is durably written.* If the audit write fails,
the command is refused (``error``, fail-closed).

This module is the thin policy layer over :mod:`app.db`'s append-only writers.
It does no publishing itself; :mod:`app.commander` calls
:func:`record_decision` (and gets a row id back as proof of durability) before
publishing, then :func:`record_result` when the cmd/result arrives.
"""

from __future__ import annotations

from typing import Any

from .db import (
    AuditStore,
    DatabaseError,
    build_audit_pre_row,
    build_audit_result_row,
)
from .models import AuditDecision, CmdResult, ConfirmLevel


class AuditWriteError(RuntimeError):
    """Raised when the pre-publish audit write fails -> command must be refused."""


def _confirm_level(value: str | None) -> ConfirmLevel | None:
    if value is None:
        return None
    try:
        return ConfirmLevel(value)
    except ValueError:  # pragma: no cover - defensive
        return None


async def record_decision(
    db: AuditStore,
    *,
    cmd_id: str,
    actor: str,
    actor_role: str | None,
    origin: str,
    site: str,
    verb: str,
    args: dict[str, Any],
    authorized: bool,
    deny_reason: str | None,
    confirm_level: str | None,
    token_id: str | None,
    verbs_version: int | None,
    source_ip: str | None,
) -> int:
    """Append the decision (pre) audit row durably.

    Returns the audit row id on success. Raises :class:`AuditWriteError` if the
    write fails so the caller can fail closed. Decision rows are written for
    *both* authorized and denied outcomes (the audit trail must record denials).
    """
    row = build_audit_pre_row(
        cmd_id=cmd_id,
        actor=actor,
        actor_role=actor_role,
        origin=origin,
        site=site,
        verb=verb,
        args=args,
        decision=AuditDecision.authorized if authorized else AuditDecision.denied,
        deny_reason=deny_reason,
        confirm_level=_confirm_level(confirm_level),
        token_id=token_id,
        verbs_version=verbs_version,
        source_ip=source_ip,
    )
    try:
        return await db.insert_audit_pre(row)
    except DatabaseError as exc:
        raise AuditWriteError(str(exc)) from exc


async def record_error_decision(
    db: AuditStore,
    *,
    cmd_id: str,
    actor: str,
    actor_role: str | None,
    origin: str,
    site: str,
    verb: str,
    args: dict[str, Any],
    deny_reason: str,
    verbs_version: int | None,
    source_ip: str | None,
) -> int | None:
    """Best-effort append of an ``error`` decision row.

    Used to record an internal failure (e.g. the pre-write itself failed and we
    want a breadcrumb). Never raises — returns ``None`` if even this fails.
    """
    row = build_audit_pre_row(
        cmd_id=cmd_id,
        actor=actor,
        actor_role=actor_role,
        origin=origin,
        site=site,
        verb=verb,
        args=args,
        decision=AuditDecision.error,
        deny_reason=deny_reason,
        confirm_level=None,
        token_id=None,
        verbs_version=verbs_version,
        source_ip=source_ip,
    )
    try:
        return await db.insert_audit_pre(row)
    except Exception:  # noqa: BLE001 - best effort, must not raise
        return None


async def record_result(
    db: AuditStore,
    *,
    cmd_id: str,
    actor: str,
    actor_role: str | None,
    origin: str,
    site: str,
    verb: str,
    args: dict[str, Any],
    result: CmdResult | None,
    result_status: str,
    result_detail: str | None,
    latency_ms: int | None,
    verbs_version: int | None,
) -> int | None:
    """Append the result audit row (separate append; never an UPDATE).

    A failed result-write does NOT fail the command (the command already ran);
    it is logged best-effort and returns ``None``.
    """
    row = build_audit_result_row(
        cmd_id=cmd_id,
        actor=actor,
        actor_role=actor_role,
        origin=origin,
        site=site,
        verb=verb,
        args=args,
        result=result,
        result_status=result_status,
        result_detail=result_detail,
        latency_ms=latency_ms,
        verbs_version=verbs_version,
    )
    try:
        return await db.insert_audit_result(row)
    except Exception:  # noqa: BLE001 - result row is best-effort
        return None
