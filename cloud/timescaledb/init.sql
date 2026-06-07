-- Quantar Fleet — TimescaleDB schema.
--
-- Runs ONCE on first container init (empty data volume), as the POSTGRES_USER
-- superuser, against POSTGRES_DB. Creates:
--   * the timescaledb extension
--   * a flattened `telemetry` hypertable (SPEC §3.1)
--   * `events` (SPEC §3.2) + `alerts` (SPEC §3.3) tables
--   * an APPEND-ONLY `audit` table (docs/security_model.md §"Audit log")
--   * retention + compression policies on telemetry
--   * two least-privilege roles:
--       - APP_DB_USER:     the backend. INSERT+SELECT only on audit (NO
--                          UPDATE/DELETE — append-only invariant enforced by
--                          GRANT, not just convention). Full CRUD it needs on
--                          the live tables (INSERT/SELECT/UPDATE on telemetry/
--                          events/alerts — alerts get UPDATEd as latches clear).
--       - GRAFANA_DB_USER: read-only SELECT for dashboards.
--
-- Secrets (passwords) are injected via the docker-entrypoint environment and
-- read here with current_setting() fallbacks; see docker-compose.yml.

\set ON_ERROR_STOP on

-- ---------------------------------------------------------------------------
-- Pull role names/passwords from the container environment. PG's initdb entry
-- point exports these; we read them via the shell-substituted psql variables.
-- We use COALESCE on current_setting to allow defaults if unset.
-- ---------------------------------------------------------------------------
-- NOTE: the entrypoint exports env vars to psql only when referenced via
-- :'VAR'. We instead create roles with a DO block reading from a settings GUC
-- we set from the environment through a wrapper is not available, so we read
-- the env using the `\getenv` meta-command (psql >= 16, which pg16 ships).

\getenv app_db_user APP_DB_USER
\getenv app_db_password APP_DB_PASSWORD
\getenv grafana_db_user GRAFANA_DB_USER
\getenv grafana_db_password GRAFANA_DB_PASSWORD

-- Sensible defaults if an env var was not provided.
SELECT COALESCE(NULLIF(:'app_db_user', ''), 'quantar_app')         AS app_db_user \gset
SELECT COALESCE(NULLIF(:'grafana_db_user', ''), 'quantar_grafana') AS grafana_db_user \gset

CREATE EXTENSION IF NOT EXISTS timescaledb;

-- ===========================================================================
-- TELEMETRY (SPEC §3.1) — flattened numeric/boolean columns + raw blobs.
-- Hypertable on ts. Idempotent on (site, ts, seq) per docs/mqtt_topics.md.
-- ===========================================================================
CREATE TABLE IF NOT EXISTS telemetry (
    site          text        NOT NULL,
    ts            timestamptz NOT NULL,
    seq           bigint,
    uptime_s      bigint,

    -- station {} -----------------------------------------------------------
    enabled       boolean,                 -- station.enabled (char[17] 89AB)
    repeater      boolean,                 -- station.repeater (char[18] 0x1)
    pa_on         boolean,                 -- station.pa_on  (GET PA ON)
    status_raw    text,                    -- station.status_raw

    -- rf {} ----------------------------------------------------------------
    rssi_dbm      double precision,        -- rf.rssi_dbm
    ber           double precision,        -- rf.ber
    tx_freq_hz    bigint,                  -- rf.tx_freq_hz
    rx_freq_hz    bigint,                  -- rf.rx_freq_hz
    tx_power_w    double precision,        -- rf.tx_power_w (nullable)
    tx_power_pct  integer,                 -- rf.tx_power_pct

    -- power {} -------------------------------------------------------------
    v28           double precision,        -- power.v28
    v14           double precision,        -- power.v14
    v5            double precision,        -- power.v5
    batt_v        double precision,        -- power.batt_v
    charger_v     double precision,        -- power.charger_v

    -- temp {} --------------------------------------------------------------
    heatsink_c    double precision,        -- temp.heatsink_c
    battery_c     double precision,        -- temp.battery_c

    -- alarms {} ------------------------------------------------------------
    alarm_count   integer,                 -- alarms.count
    alarms_active text[],                  -- alarms.active
    alarms_raw    text,                    -- alarms.raw

    -- derived --------------------------------------------------------------
    in_use        boolean,                 -- in_use

    PRIMARY KEY (site, ts, seq)
);

SELECT create_hypertable('telemetry', 'ts', if_not_exists => TRUE);

CREATE INDEX IF NOT EXISTS telemetry_site_ts_idx ON telemetry (site, ts DESC);

-- Compression: compress chunks older than 7d, segment by site, order by ts.
ALTER TABLE telemetry SET (
    timescaledb.compress,
    timescaledb.compress_segmentby = 'site',
    timescaledb.compress_orderby   = 'ts DESC'
);
SELECT add_compression_policy('telemetry', INTERVAL '7 days', if_not_exists => TRUE);

-- Retention: drop raw telemetry chunks older than 90d (Grafana keeps the view;
-- long-term trends should come from a continuous aggregate if needed later).
SELECT add_retention_policy('telemetry', INTERVAL '90 days', if_not_exists => TRUE);

-- ===========================================================================
-- EVENTS (SPEC §3.2) — discrete edges. Hypertable.
-- kind ∈ in_use_start|in_use_stop|alarm_set|alarm_clear|reset_begin|
--        reset_complete|reconnect|config_change
-- ===========================================================================
CREATE TABLE IF NOT EXISTS events (
    site   text        NOT NULL,
    ts     timestamptz NOT NULL,
    kind   text        NOT NULL,
    detail jsonb       NOT NULL DEFAULT '{}'::jsonb
);

SELECT create_hypertable('events', 'ts', if_not_exists => TRUE);
CREATE INDEX IF NOT EXISTS events_site_ts_idx  ON events (site, ts DESC);
CREATE INDEX IF NOT EXISTS events_kind_ts_idx  ON events (kind, ts DESC);

-- ===========================================================================
-- ALERTS (SPEC §3.3) — critical/warning latches. Backend is primary writer.
-- One logical latch per (site, kind); rows are UPDATEd as state.active flips.
-- We keep this a plain table (not a hypertable) so the backend can upsert the
-- current latch per (site,kind) and Grafana can read "current online/offline"
-- and "active criticals" directly. History of edges lives in `events`.
-- kind ∈ offline|over_temp|under_voltage|alarm_active|station_disabled
-- severity ∈ critical|warning
-- ===========================================================================
CREATE TABLE IF NOT EXISTS alerts (
    site       text        NOT NULL,
    kind       text        NOT NULL,
    severity   text        NOT NULL,
    active     boolean     NOT NULL,
    value      double precision,
    threshold  double precision,
    message    text,
    ts         timestamptz NOT NULL,        -- last transition time
    updated_at timestamptz NOT NULL DEFAULT now(),
    PRIMARY KEY (site, kind)
);

CREATE INDEX IF NOT EXISTS alerts_active_idx ON alerts (active, severity);

-- ===========================================================================
-- AUDIT (docs/security_model.md) — APPEND-ONLY.
-- Every authorization decision (allow/deny) and every cmd/result is written
-- here, stitched by cmd_id. The app role gets INSERT+SELECT ONLY (the GRANTs
-- at the bottom intentionally omit UPDATE/DELETE), so the append-only
-- invariant is enforced by the database, not just by application discipline.
-- ===========================================================================
CREATE TABLE IF NOT EXISTS audit (
    id             bigint GENERATED ALWAYS AS IDENTITY,
    ts             timestamptz NOT NULL DEFAULT now(),
    cmd_id         uuid        NOT NULL,    -- SPEC cmd.id correlation
    actor          text        NOT NULL,   -- e.g. slack:U0123
    actor_role     text,                   -- viewer|operator|admin (null if unknown→denied)
    origin         text,                   -- slack|api|rule
    site           text        NOT NULL,
    verb           text        NOT NULL,
    args_json      jsonb       NOT NULL DEFAULT '{}'::jsonb,
    decision       text        NOT NULL,   -- authorized|denied|...
    deny_reason    text,
    confirm_level  text,                   -- none|confirm|double-confirm
    token_id       text,                   -- dangerous-action one-shot token id
    result_status  text,                   -- ok|denied|error|timeout|busy|rejected (stitched later)
    result_detail  text,
    latency_ms     integer,
    verbs_version  integer,
    source_ip      inet,
    PRIMARY KEY (id, ts)
);

-- Hypertable so audit scales and shares retention tooling; chunk by ts.
SELECT create_hypertable('audit', 'ts', if_not_exists => TRUE);
CREATE INDEX IF NOT EXISTS audit_cmd_id_idx ON audit (cmd_id);
CREATE INDEX IF NOT EXISTS audit_site_ts_idx ON audit (site, ts DESC);
CREATE INDEX IF NOT EXISTS audit_actor_ts_idx ON audit (actor, ts DESC);

-- The pre-publish record and the stitched result are TWO rows correlated by
-- cmd_id (decision row at authorize time; a second row, or a result row, when
-- cmd/result arrives) — never an in-place UPDATE, preserving append-only.

-- ===========================================================================
-- LEAST-PRIVILEGE ROLES
-- ===========================================================================
-- Create roles using the psql variables captured from the environment (the
-- \getenv calls near the top). Each CREATE ROLE is wrapped in a guarded DO
-- block so a re-run (e.g. the data volume was wiped and re-initialized) is
-- safe and idempotent.
SELECT format(
    'DO $r$ BEGIN IF NOT EXISTS (SELECT FROM pg_roles WHERE rolname = %L) THEN '
    'CREATE ROLE %I LOGIN PASSWORD %L; END IF; END $r$;',
    :'app_db_user', :'app_db_user', :'app_db_password'
) AS app_role_sql \gset
:app_role_sql

SELECT format(
    'DO $r$ BEGIN IF NOT EXISTS (SELECT FROM pg_roles WHERE rolname = %L) THEN '
    'CREATE ROLE %I LOGIN PASSWORD %L; END IF; END $r$;',
    :'grafana_db_user', :'grafana_db_user', :'grafana_db_password'
) AS grafana_role_sql \gset
:grafana_role_sql

-- --- Grants: application role ----------------------------------------------
-- Live tables: the backend ingests telemetry/events and maintains alert
-- latches (UPSERT => INSERT + UPDATE on alerts).
SELECT format('GRANT INSERT, SELECT ON telemetry TO %I;', :'app_db_user') AS g \gset
:g
SELECT format('GRANT INSERT, SELECT ON events TO %I;', :'app_db_user') AS g \gset
:g
SELECT format('GRANT INSERT, SELECT, UPDATE, DELETE ON alerts TO %I;', :'app_db_user') AS g \gset
:g
-- AUDIT: INSERT + SELECT ONLY. No UPDATE/DELETE => append-only at the DB layer.
SELECT format('GRANT INSERT, SELECT ON audit TO %I;', :'app_db_user') AS g \gset
:g
-- IDENTITY sequence on audit must be usable by the app role.
SELECT format('GRANT USAGE ON ALL SEQUENCES IN SCHEMA public TO %I;', :'app_db_user') AS g \gset
:g
SELECT format('GRANT USAGE ON SCHEMA public TO %I;', :'app_db_user') AS g \gset
:g

-- --- Grants: grafana role (read-only) --------------------------------------
SELECT format('GRANT USAGE ON SCHEMA public TO %I;', :'grafana_db_user') AS g \gset
:g
SELECT format('GRANT SELECT ON telemetry, events, alerts, audit TO %I;', :'grafana_db_user') AS g \gset
:g
-- Future tables (e.g. continuous aggregates) auto-grant SELECT to grafana.
SELECT format(
    'ALTER DEFAULT PRIVILEGES IN SCHEMA public GRANT SELECT ON TABLES TO %I;',
    :'grafana_db_user'
) AS g \gset
:g

-- Explicitly ensure the app role can never escalate to audit mutation even if
-- a future migration adds default privileges: revoke is a no-op if absent.
SELECT format('REVOKE UPDATE, DELETE ON audit FROM %I;', :'app_db_user') AS g \gset
:g
