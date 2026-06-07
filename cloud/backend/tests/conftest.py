"""Shared test fixtures + offline fakes (no real DB, MQTT, or sockets)."""

from __future__ import annotations

from datetime import UTC, datetime
from pathlib import Path
from typing import Any

import pytest

from app.actors import ActorEntry, ActorStore
from app.authz import AuthzEngine
from app.catalog import load_catalog
from app.models import AuditRow, Cmd, CmdResult

# Repo root = the fleet/ tree (tests -> backend -> cloud -> root). Resolve the
# shared verb catalog from there, mirroring app.config (robust to repo name).
REPO = Path(__file__).resolve().parents[3]
VERBS_YAML = REPO / "catalog" / "verbs.yaml"


class FakeClock:
    """Manually-advanced monotonic clock for deterministic time-based tests."""

    def __init__(self, start: float = 1000.0) -> None:
        self.t = start

    def __call__(self) -> float:
        return self.t

    def advance(self, secs: float) -> None:
        self.t += secs


class FakeDB:
    """In-memory append-only audit store + ingest sink implementing the API used.

    ``fail_pre`` makes the pre-publish audit write raise (to test fail-closed).
    """

    def __init__(self, *, fail_pre: bool = False) -> None:
        self.pre_rows: list[AuditRow] = []
        self.result_rows: list[AuditRow] = []
        self.alerts: list[Any] = []
        self._next_id = 1
        self.fail_pre = fail_pre

    async def insert_audit_pre(self, row: AuditRow) -> int:
        if self.fail_pre:
            from app.db import DatabaseError

            raise DatabaseError("simulated audit failure")
        row.id = self._next_id
        self._next_id += 1
        self.pre_rows.append(row)
        return row.id

    async def insert_audit_result(self, row: AuditRow) -> int:
        row.id = self._next_id
        self._next_id += 1
        self.result_rows.append(row)
        return row.id

    async def insert_alert(self, alert: Any) -> None:
        self.alerts.append(alert)


class FakeTransport:
    """In-memory CommandTransport: records published cmds, replays a result.

    Set ``reply`` to a CmdResult to auto-resolve await_result; leave it None to
    force a timeout (await_result raises TimeoutError after the budget).
    """

    def __init__(self, reply: CmdResult | None = None, *, publish_raises: bool = False) -> None:
        self.published: list[Cmd] = []
        self.reply = reply
        self.publish_raises = publish_raises
        self.waiters: set[str] = set()

    def register_waiter(self, cmd_id: str) -> None:
        self.waiters.add(cmd_id)

    def cancel_waiter(self, cmd_id: str) -> None:
        self.waiters.discard(cmd_id)

    async def publish_cmd(self, cmd: Cmd) -> None:
        if self.publish_raises:
            raise RuntimeError("simulated publish failure")
        self.published.append(cmd)

    async def await_result(self, cmd_id: str, timeout_s: float) -> CmdResult:
        if self.reply is None:
            raise TimeoutError("no result")
        # echo back the correlation id so it matches the published cmd
        return self.reply.model_copy(update={"id": cmd_id})


@pytest.fixture
def catalog():
    return load_catalog(VERBS_YAML)


@pytest.fixture
def actors() -> ActorStore:
    return ActorStore(
        actors={
            "slack:viewer": ActorEntry(role="viewer", sites=["oviedo"]),
            "slack:oper": ActorEntry(role="operator", sites=["oviedo"]),
            "slack:admin": ActorEntry(role="admin", sites=["*"]),
            "slack:oper_other": ActorEntry(role="operator", sites=["winter-park"]),
        }
    )


@pytest.fixture
def clock() -> FakeClock:
    return FakeClock()


@pytest.fixture
def engine(catalog, actors, clock) -> AuthzEngine:
    return AuthzEngine(catalog=catalog, actors=actors, clock=clock, reset_cooldown_s=300.0)


def now() -> datetime:
    return datetime.now(tz=UTC)


def ok_result(verb: str, site: str = "oviedo") -> CmdResult:
    return CmdResult(
        id="placeholder", ts=now(), site=site, verb=verb, status="ok",
        detail="done", result={}, latency_ms=10,
    )
