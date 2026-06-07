"""Tests for the commander: audit-before-publish, fail-closed, timeout path."""

from __future__ import annotations

import pytest

from app.commander import Commander
from tests.conftest import FakeDB, FakeTransport, ok_result


def _allowed_decision(engine):
    d = engine.authorize("slack:oper", "oviedo", "repeater_off", confirm=True)
    assert d.allowed
    return d


async def test_audit_written_before_publish(engine):
    db = FakeDB()
    tx = FakeTransport(reply=ok_result("repeater_off"))
    cmdr = Commander(tx, db, verbs_version=3, timeout_s=5)
    d = _allowed_decision(engine)

    result = await cmdr.execute(d, origin="slack")
    assert result.status == "ok"
    # exactly one pre (decision) row, written before publish
    assert len(db.pre_rows) == 1
    assert db.pre_rows[0].decision.value == "authorized"
    assert db.pre_rows[0].verbs_version == 3
    # one cmd published, correlation id matches the audit + result
    assert len(tx.published) == 1
    cmd = tx.published[0]
    assert cmd.id == db.pre_rows[0].cmd_id == result.id
    assert cmd.nonce and cmd.nonce != cmd.id  # fresh nonce
    # exactly one result row, same cmd_id (append-only two-row model)
    assert len(db.result_rows) == 1
    assert db.result_rows[0].cmd_id == cmd.id
    assert db.result_rows[0].result_status == "ok"


async def test_audit_write_failure_refuses_command(engine):
    db = FakeDB(fail_pre=True)
    tx = FakeTransport(reply=ok_result("repeater_off"))
    cmdr = Commander(tx, db, verbs_version=3)
    d = _allowed_decision(engine)

    result = await cmdr.execute(d, origin="slack")
    # fail-closed: error result, NOTHING published
    assert result.status == "error"
    assert "audit" in (result.detail or "").lower()
    assert tx.published == []


async def test_commander_timeout_path(engine):
    db = FakeDB()
    tx = FakeTransport(reply=None)  # never resolves -> timeout
    cmdr = Commander(tx, db, verbs_version=3, timeout_s=0.01)
    d = _allowed_decision(engine)

    result = await cmdr.execute(d, origin="slack")
    assert result.status == "timeout"
    # the command WAS published (audit + publish happened); only the result timed out
    assert len(tx.published) == 1
    # a result row recording the timeout is appended
    assert len(db.result_rows) == 1
    assert db.result_rows[0].result_status == "timeout"


async def test_publish_failure_yields_error(engine):
    db = FakeDB()
    tx = FakeTransport(reply=ok_result("repeater_off"), publish_raises=True)
    cmdr = Commander(tx, db, verbs_version=3)
    d = _allowed_decision(engine)

    result = await cmdr.execute(d)
    assert result.status == "error"
    assert "publish" in (result.detail or "").lower()
    # audit decision row still written (before the publish attempt)
    assert len(db.pre_rows) == 1


async def test_execute_rejects_non_allowed_decision(engine):
    db = FakeDB()
    tx = FakeTransport()
    cmdr = Commander(tx, db, verbs_version=3)
    denied = engine.authorize("slack:viewer", "oviedo", "reset")
    with pytest.raises(ValueError):
        await cmdr.execute(denied)


async def test_result_row_carries_decision_result(engine):
    """FIX 5: the appended result row sets decision='result' so the NOT NULL
    `decision` column in the prod schema is satisfied."""
    db = FakeDB()
    tx = FakeTransport(reply=ok_result("repeater_off"))
    cmdr = Commander(tx, db, verbs_version=3, timeout_s=5)
    d = _allowed_decision(engine)
    await cmdr.execute(d, origin="slack")
    assert len(db.result_rows) == 1
    assert db.result_rows[0].decision is not None
    assert db.result_rows[0].decision.value == "result"


def test_insert_audit_result_includes_decision_column():
    """FIX 5: the result INSERT column list must include `decision` (capture the
    SQL the Database would run against a fake pool)."""
    import asyncio

    from app.db import Database, build_audit_result_row
    from app.models import CmdResult
    from tests.conftest import now

    captured: dict[str, str] = {}

    class _FakePool:
        async def fetchrow(self, sql, *args):
            captured["sql"] = sql
            captured["args"] = args
            return {"id": 1}

    db = Database("postgresql://x")
    db._pool = _FakePool()  # type: ignore[attr-defined]
    row = build_audit_result_row(
        cmd_id="c1", actor="slack:admin", actor_role="admin", origin="api",
        site="oviedo", verb="reset", args={},
        result=CmdResult(id="c1", ts=now(), site="oviedo", verb="reset", status="ok"),
        result_status="ok", result_detail="done", latency_ms=10, verbs_version=3,
    )
    asyncio.run(db.insert_audit_result(row))
    # the INSERT column list names `decision`, and a value was bound for it.
    insert_cols = captured["sql"].split("VALUES")[0]
    assert "decision" in insert_cols
    assert "result" in captured["args"]  # AuditDecision.result enum value bound


async def test_waiter_not_leaked_on_timeout():
    """FIX 12: after a wait_for timeout the registry no longer holds cmd_id and
    the orphaned future is cancelled (shield previously kept it pending)."""
    from app.commander import ResultWaiterRegistry

    reg = ResultWaiterRegistry()
    reg.register_waiter("cmd-1")
    fut = reg._waiters["cmd-1"]  # type: ignore[attr-defined]
    with pytest.raises(TimeoutError):
        await reg.await_result("cmd-1", 0.01)
    assert "cmd-1" not in reg._waiters  # type: ignore[attr-defined]
    assert fut.cancelled()


async def test_record_denial_writes_denied_row(engine):
    db = FakeDB()
    tx = FakeTransport()
    cmdr = Commander(tx, db, verbs_version=3)
    denied = engine.authorize("slack:viewer", "oviedo", "reset")
    assert denied.denied
    await cmdr.record_denial(denied, origin="api")
    assert len(db.pre_rows) == 1
    assert db.pre_rows[0].decision.value == "denied"
    assert db.pre_rows[0].deny_reason == "role_denied"
    assert tx.published == []
