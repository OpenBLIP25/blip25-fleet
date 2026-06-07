"""Async database layer (asyncpg) over TimescaleDB.

Responsibilities:

* idempotent telemetry/event/alert/status ingest (upsert on natural keys);
* append-only **audit** writes.

Audit design — append-only, no UPDATE (honors the security_model.md DB grant of
INSERT + SELECT only for the app role):

    We model the audit trail as **two append rows keyed by ``cmd_id``** rather
    than one row that is later updated:

      * ``insert_audit_pre``  -> appends a *decision* row (decision set,
        result_status NULL) and returns its row id. This is the durable record
        that MUST exist before a state-changing cmd is published.
      * ``insert_audit_result`` -> appends a *separate* result row (decision
        NULL, result_status set), keyed by the same ``cmd_id``.

    Reading an audit trail therefore folds the rows for a ``cmd_id`` together.
    Because we never UPDATE, the table can be granted INSERT+SELECT only, which
    makes tampering by the app role impossible by construction.

The :class:`Database` type is a thin protocol-friendly wrapper so tests can
substitute an in-memory fake (see ``tests/conftest.py``). Nothing connects at
import time; call :meth:`Database.connect`.
"""

from __future__ import annotations

from datetime import UTC, datetime
from typing import Any, Protocol

from .models import (
    Alert,
    AuditDecision,
    AuditRow,
    CmdResult,
    Event,
    SiteRow,
    Status,
    Telemetry,
    TelemetryQueryRow,
)

# ---------------------------------------------------------------------------
# DDL — applied by init or migration tooling; kept here as the source of truth.
# ---------------------------------------------------------------------------

SCHEMA_SQL = """
CREATE EXTENSION IF NOT EXISTS timescaledb;

CREATE TABLE IF NOT EXISTS telemetry (
    site         TEXT        NOT NULL,
    ts           TIMESTAMPTZ NOT NULL,
    seq          BIGINT      NOT NULL,
    uptime_s     BIGINT,
    enabled      BOOLEAN,
    repeater     BOOLEAN,
    pa_on        BOOLEAN,
    status_raw   TEXT,
    rssi_dbm     DOUBLE PRECISION,
    ber          DOUBLE PRECISION,
    tx_freq_hz   BIGINT,
    rx_freq_hz   BIGINT,
    tx_power_w   DOUBLE PRECISION,
    tx_power_pct INTEGER,
    v28          DOUBLE PRECISION,
    v14          DOUBLE PRECISION,
    v5           DOUBLE PRECISION,
    batt_v       DOUBLE PRECISION,
    charger_v    DOUBLE PRECISION,
    heatsink_c   DOUBLE PRECISION,
    battery_c    DOUBLE PRECISION,
    alarms       JSONB,
    in_use       BOOLEAN,
    PRIMARY KEY (site, ts, seq)
);
-- idempotent on (site, ts, seq); telescoped by Timescale hypertable
SELECT create_hypertable('telemetry', 'ts', if_not_exists => TRUE);

CREATE TABLE IF NOT EXISTS events (
    site   TEXT        NOT NULL,
    ts     TIMESTAMPTZ NOT NULL,
    kind   TEXT        NOT NULL,
    detail JSONB,
    PRIMARY KEY (site, ts, kind)
);
SELECT create_hypertable('events', 'ts', if_not_exists => TRUE);

CREATE TABLE IF NOT EXISTS alerts (
    site      TEXT        NOT NULL,
    ts        TIMESTAMPTZ NOT NULL,
    kind      TEXT        NOT NULL,
    severity  TEXT        NOT NULL,
    active    BOOLEAN     NOT NULL,
    value     DOUBLE PRECISION,
    threshold DOUBLE PRECISION,
    message   TEXT        NOT NULL,
    PRIMARY KEY (site, ts, kind)
);
SELECT create_hypertable('alerts', 'ts', if_not_exists => TRUE);

CREATE TABLE IF NOT EXISTS station_status (
    site          TEXT PRIMARY KEY,
    state         TEXT,
    last_status_ts    TIMESTAMPTZ,
    last_telemetry_ts TIMESTAMPTZ,
    agent_version TEXT,
    verbs_version INTEGER,
    fw_ver        TEXT,
    station_name  TEXT
);

-- APPEND-ONLY. Grant the app role INSERT + SELECT only (no UPDATE/DELETE).
CREATE TABLE IF NOT EXISTS audit (
    id            BIGGENERATED_PLACEHOLDER,
    ts            TIMESTAMPTZ NOT NULL,
    cmd_id        TEXT        NOT NULL,
    actor         TEXT        NOT NULL,
    actor_role    TEXT,
    origin        TEXT        NOT NULL,
    site          TEXT        NOT NULL,
    verb          TEXT        NOT NULL,
    args_json     JSONB       NOT NULL DEFAULT '{}'::jsonb,
    decision      TEXT        NOT NULL,
    deny_reason   TEXT,
    confirm_level TEXT,
    token_id      TEXT,
    result_status TEXT,
    result_detail TEXT,
    latency_ms    INTEGER,
    verbs_version INTEGER,
    source_ip     TEXT
);
CREATE INDEX IF NOT EXISTS audit_cmd_id_idx ON audit (cmd_id);
CREATE INDEX IF NOT EXISTS audit_ts_idx ON audit (ts DESC);
""".replace(
    "BIGGENERATED_PLACEHOLDER", "BIGINT GENERATED ALWAYS AS IDENTITY PRIMARY KEY"
)


def _now() -> datetime:
    return datetime.now(tz=UTC)


class DatabaseError(RuntimeError):
    """Raised when a required DB write fails (used to fail closed)."""


class AuditStore(Protocol):
    """The subset of DB used by the audit/commander path (injectable in tests)."""

    async def insert_audit_pre(self, row: AuditRow) -> int: ...
    async def insert_audit_result(self, row: AuditRow) -> int: ...


class Database:
    """Async TimescaleDB access via an asyncpg pool.

    The pool is created lazily by :meth:`connect`. ``asyncpg`` is imported
    inside :meth:`connect` so that merely importing this module (e.g. in tests
    that use the in-memory fake) does not require the driver to be installed.
    """

    def __init__(self, dsn: str, *, min_size: int = 1, max_size: int = 8) -> None:
        self._dsn = dsn
        self._min = min_size
        self._max = max_size
        self._pool: Any = None

    @property
    def connected(self) -> bool:
        return self._pool is not None

    async def connect(self) -> None:
        import asyncpg  # local import: optional at module import time

        if self._pool is None:
            self._pool = await asyncpg.create_pool(
                self._dsn, min_size=self._min, max_size=self._max
            )

    async def close(self) -> None:
        if self._pool is not None:
            await self._pool.close()
            self._pool = None

    async def healthcheck(self) -> bool:
        if self._pool is None:
            return False
        try:
            async with self._pool.acquire() as con:
                await con.execute("SELECT 1")
            return True
        except Exception:  # noqa: BLE001 - health probe must never raise
            return False

    # -- ingest ----------------------------------------------------------

    async def insert_telemetry(self, t: Telemetry) -> None:
        """Idempotent upsert keyed on (site, ts, seq) (SPEC §3.1, mqtt_topics §rate)."""
        assert self._pool is not None, "db not connected"
        import json

        await self._pool.execute(
            """
            INSERT INTO telemetry (
                site, ts, seq, uptime_s, enabled, repeater, pa_on, status_raw,
                rssi_dbm, ber, tx_freq_hz, rx_freq_hz, tx_power_w, tx_power_pct,
                v28, v14, v5, batt_v, charger_v, heatsink_c, battery_c,
                alarms, in_use
            ) VALUES (
                $1,$2,$3,$4,$5,$6,$7,$8,$9,$10,$11,$12,$13,$14,$15,$16,$17,$18,
                $19,$20,$21,$22,$23
            )
            ON CONFLICT (site, ts, seq) DO NOTHING
            """,
            t.site, t.ts, t.seq, t.uptime_s,
            t.station.enabled, t.station.repeater, t.station.pa_on, t.station.status_raw,
            t.rf.rssi_dbm, t.rf.ber, t.rf.tx_freq_hz, t.rf.rx_freq_hz,
            t.rf.tx_power_w, t.rf.tx_power_pct,
            t.power.v28, t.power.v14, t.power.v5, t.power.batt_v, t.power.charger_v,
            t.temp.heatsink_c, t.temp.battery_c,
            json.dumps(t.alarms.model_dump()), t.in_use,
        )
        await self._touch_site_telemetry(t.site, t.ts)

    async def insert_event(self, e: Event) -> None:
        assert self._pool is not None, "db not connected"
        import json

        await self._pool.execute(
            """
            INSERT INTO events (site, ts, kind, detail)
            VALUES ($1,$2,$3,$4)
            ON CONFLICT (site, ts, kind) DO NOTHING
            """,
            e.site, e.ts, e.kind, json.dumps(e.detail),
        )

    async def insert_alert(self, a: Alert) -> None:
        assert self._pool is not None, "db not connected"
        await self._pool.execute(
            """
            INSERT INTO alerts (site, ts, kind, severity, active, value, threshold, message)
            VALUES ($1,$2,$3,$4,$5,$6,$7,$8)
            ON CONFLICT (site, ts, kind) DO NOTHING
            """,
            a.site, a.ts, a.kind, a.severity, a.active, a.value, a.threshold, a.message,
        )

    async def upsert_status(self, s: Status) -> None:
        assert self._pool is not None, "db not connected"
        await self._pool.execute(
            """
            INSERT INTO station_status (
                site, state, last_status_ts, agent_version, verbs_version, fw_ver, station_name
            ) VALUES ($1,$2,$3,$4,$5,$6,$7)
            ON CONFLICT (site) DO UPDATE SET
                state = EXCLUDED.state,
                last_status_ts = EXCLUDED.last_status_ts,
                agent_version = COALESCE(EXCLUDED.agent_version, station_status.agent_version),
                verbs_version = COALESCE(EXCLUDED.verbs_version, station_status.verbs_version),
                fw_ver = COALESCE(EXCLUDED.fw_ver, station_status.fw_ver),
                station_name = COALESCE(EXCLUDED.station_name, station_status.station_name)
            """,
            s.site, s.state, s.ts, s.agent_version, s.verbs_version, s.fw_ver, s.station_name,
        )

    async def _touch_site_telemetry(self, site: str, ts: datetime) -> None:
        await self._pool.execute(
            """
            INSERT INTO station_status (site, last_telemetry_ts)
            VALUES ($1,$2)
            ON CONFLICT (site) DO UPDATE SET
                last_telemetry_ts = GREATEST(
                    COALESCE(station_status.last_telemetry_ts, EXCLUDED.last_telemetry_ts),
                    EXCLUDED.last_telemetry_ts)
            """,
            site, ts,
        )

    # -- audit (append-only, two rows per cmd_id) -----------------------

    async def insert_audit_pre(self, row: AuditRow) -> int:
        """Append the decision row. Returns the new row id. Raises on failure.

        This MUST succeed before a state-changing cmd is published; the caller
        treats a raised exception as fail-closed (refuse the command).
        """
        assert self._pool is not None, "db not connected"
        import json

        try:
            rec = await self._pool.fetchrow(
                """
                INSERT INTO audit (
                    ts, cmd_id, actor, actor_role, origin, site, verb, args_json,
                    decision, deny_reason, confirm_level, token_id, verbs_version, source_ip
                ) VALUES ($1,$2,$3,$4,$5,$6,$7,$8,$9,$10,$11,$12,$13,$14)
                RETURNING id
                """,
                row.ts, row.cmd_id, row.actor, row.actor_role, row.origin, row.site,
                row.verb, json.dumps(row.args_json),
                row.decision.value if row.decision else None,
                row.deny_reason,
                row.confirm_level.value if row.confirm_level else None,
                row.token_id, row.verbs_version, row.source_ip,
            )
        except Exception as exc:  # noqa: BLE001
            raise DatabaseError(f"audit pre-write failed: {exc}") from exc
        if rec is None:  # pragma: no cover - RETURNING always yields a row
            raise DatabaseError("audit pre-write returned no row")
        return int(rec["id"])

    async def insert_audit_result(self, row: AuditRow) -> int:
        """Append the result row (separate append; never an UPDATE)."""
        assert self._pool is not None, "db not connected"
        import json

        try:
            rec = await self._pool.fetchrow(
                """
                INSERT INTO audit (
                    ts, cmd_id, actor, actor_role, origin, site, verb, args_json,
                    decision, result_status, result_detail, latency_ms, verbs_version
                ) VALUES ($1,$2,$3,$4,$5,$6,$7,$8,$9,$10,$11,$12,$13)
                RETURNING id
                """,
                row.ts, row.cmd_id, row.actor, row.actor_role, row.origin, row.site,
                row.verb, json.dumps(row.args_json),
                row.decision.value if row.decision else None,
                row.result_status, row.result_detail, row.latency_ms, row.verbs_version,
            )
        except Exception as exc:  # noqa: BLE001
            raise DatabaseError(f"audit result-write failed: {exc}") from exc
        if rec is None:  # pragma: no cover
            raise DatabaseError("audit result-write returned no row")
        return int(rec["id"])

    # -- queries ---------------------------------------------------------

    async def recent_telemetry(self, site: str, limit: int = 100) -> list[TelemetryQueryRow]:
        assert self._pool is not None, "db not connected"
        rows = await self._pool.fetch(
            """
            SELECT site, ts, seq, heatsink_c, v28, batt_v, rssi_dbm,
                   enabled, repeater, in_use, alarms
            FROM telemetry WHERE site = $1 ORDER BY ts DESC LIMIT $2
            """,
            site, limit,
        )
        out: list[TelemetryQueryRow] = []
        for r in rows:
            alarms = r["alarms"] or {}
            if isinstance(alarms, str):
                import json

                alarms = json.loads(alarms)
            out.append(
                TelemetryQueryRow(
                    site=r["site"], ts=r["ts"], seq=r["seq"],
                    heatsink_c=r["heatsink_c"], v28=r["v28"], batt_v=r["batt_v"],
                    rssi_dbm=r["rssi_dbm"], enabled=r["enabled"], repeater=r["repeater"],
                    in_use=r["in_use"], alarms_count=alarms.get("count"),
                )
            )
        return out

    async def list_sites(self) -> list[SiteRow]:
        assert self._pool is not None, "db not connected"
        rows = await self._pool.fetch(
            """
            SELECT site, state, last_status_ts, last_telemetry_ts,
                   agent_version, verbs_version, fw_ver, station_name
            FROM station_status ORDER BY site
            """
        )
        return [SiteRow(**dict(r)) for r in rows]

    async def query_audit(
        self,
        *,
        site: str | None = None,
        actor: str | None = None,
        verb: str | None = None,
        limit: int = 200,
    ) -> list[AuditRow]:
        assert self._pool is not None, "db not connected"
        clauses: list[str] = []
        params: list[Any] = []
        if site is not None:
            params.append(site)
            clauses.append(f"site = ${len(params)}")
        if actor is not None:
            params.append(actor)
            clauses.append(f"actor = ${len(params)}")
        if verb is not None:
            params.append(verb)
            clauses.append(f"verb = ${len(params)}")
        where = (" WHERE " + " AND ".join(clauses)) if clauses else ""
        params.append(limit)
        rows = await self._pool.fetch(
            f"SELECT * FROM audit{where} ORDER BY ts DESC, id DESC LIMIT ${len(params)}",
            *params,
        )
        out: list[AuditRow] = []
        for r in rows:
            d = dict(r)
            args = d.get("args_json") or {}
            if isinstance(args, str):
                import json

                args = json.loads(args)
            d["args_json"] = args
            out.append(AuditRow.model_validate(d))
        return out

    async def site_freshness(self, site: str) -> tuple[str | None, datetime | None, datetime | None]:
        """Return (state, last_status_ts, last_telemetry_ts) for offline detection."""
        assert self._pool is not None, "db not connected"
        r = await self._pool.fetchrow(
            "SELECT state, last_status_ts, last_telemetry_ts FROM station_status WHERE site=$1",
            site,
        )
        if r is None:
            return None, None, None
        return r["state"], r["last_status_ts"], r["last_telemetry_ts"]


def build_audit_pre_row(
    *,
    cmd_id: str,
    actor: str,
    actor_role: str | None,
    origin: str,
    site: str,
    verb: str,
    args: dict[str, Any],
    decision: Any,
    deny_reason: str | None,
    confirm_level: Any | None,
    token_id: str | None,
    verbs_version: int | None,
    source_ip: str | None,
    ts: datetime | None = None,
) -> AuditRow:
    """Helper to construct a decision (pre) audit row."""
    return AuditRow(
        ts=ts or _now(),
        cmd_id=cmd_id,
        actor=actor,
        actor_role=actor_role,
        origin=origin,
        site=site,
        verb=verb,
        args_json=args,
        decision=decision,
        deny_reason=deny_reason,
        confirm_level=confirm_level,
        token_id=token_id,
        verbs_version=verbs_version,
        source_ip=source_ip,
    )


def build_audit_result_row(
    *,
    cmd_id: str,
    actor: str,
    actor_role: str | None,
    origin: str,
    site: str,
    verb: str,
    args: dict[str, Any],
    result: CmdResult | None,
    result_status: str | None,
    result_detail: str | None,
    latency_ms: int | None,
    verbs_version: int | None,
    ts: datetime | None = None,
) -> AuditRow:
    """Helper to construct a result audit row keyed by the same cmd_id.

    Sets ``decision = result`` so the row satisfies the NOT NULL ``decision``
    column in the production schema (init.sql); this marks it as the appended
    result row in the two-row-per-cmd_id model.
    """
    return AuditRow(
        ts=ts or _now(),
        cmd_id=cmd_id,
        actor=actor,
        actor_role=actor_role,
        origin=origin,
        site=site,
        verb=verb,
        args_json=args,
        decision=AuditDecision.result,
        result_status=result_status or (result.status if result else None),
        result_detail=result_detail or (result.detail if result else None),
        latency_ms=latency_ms if latency_ms is not None else (result.latency_ms if result else None),
        verbs_version=verbs_version,
    )
