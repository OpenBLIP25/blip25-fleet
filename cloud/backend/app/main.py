"""FastAPI application — lifespan wiring + HTTP routes.

Routes:
  GET  /healthz                       liveness + db/mqtt/verbs_version
  GET  /sites                         last-known status per site
  GET  /sites/{site}/telemetry        recent telemetry (flattened)
  GET  /audit                         filtered audit trail (append-only view)
  POST /command                       programmatic authorized command (service token)
  POST /slack/command                 Slack slash-command webhook (HMAC verified)

Lifespan starts the DB pool, the MQTT bridge (subscribe + ingest + rules), and
nothing else with side effects at import time. CORS is OFF by default.
"""

from __future__ import annotations

import hmac
import logging
from contextlib import asynccontextmanager
from dataclasses import dataclass
from typing import Annotated, Any

from fastapi import Depends, FastAPI, Header, HTTPException, Query, Request, status
from fastapi.middleware.cors import CORSMiddleware
from fastapi.responses import JSONResponse

from . import __version__
from .actors import load_actor_store
from .authz import AuthzEngine
from .catalog import load_catalog
from .commander import Commander, ResultWaiterRegistry
from .config import Settings, get_settings
from .db import Database
from .models import (
    CommandRequest,
    CommandResponse,
    HealthResponse,
)
from .mqtt import AlertSinkMqtt, MqttBridge, PublishAdapter
from .rules import RulesEngine
from .slack_handler import SlackCommandService, verify_slack_signature

log = logging.getLogger("quantar.backend")


class AppState:
    """Container for the live singletons (attached to ``app.state.qf``)."""

    settings: Settings
    db: Database
    authz: AuthzEngine
    rules: RulesEngine
    waiters: ResultWaiterRegistry
    bridge: MqttBridge | None
    verbs_version: int

    def commander_for(self, site: str) -> Commander:
        if self.bridge is None:
            raise RuntimeError("MQTT bridge not started")
        transport = PublishAdapter(self.bridge, site)
        return Commander(
            transport,
            self.db,
            verbs_version=self.verbs_version,
            timeout_s=self.settings.cmd_result_timeout_s,
        )


async def _slack_notify_stub(alert: Any) -> None:
    """Default Slack notifier for alerts (no-op placeholder).

    The separate Bolt app subscribes to the alert topic directly, or this can be
    wired to an incoming-webhook httpx call. Kept as a hook so the rules engine
    always has a sink; safe no-op when unconfigured.
    """
    log.info("alert edge: site=%s kind=%s active=%s", alert.site, alert.kind, alert.active)


def build_app(settings: Settings | None = None) -> FastAPI:
    """Construct the FastAPI app. Does NOT connect anything (that's lifespan)."""
    settings = settings or get_settings()

    @asynccontextmanager
    async def lifespan(app: FastAPI):
        st = AppState()
        st.settings = settings
        # Load the safety contract + authz store (fail-closed on malformed file).
        catalog = load_catalog(settings.verbs_path)
        actors = load_actor_store(settings.actors_path)
        st.verbs_version = catalog.version

        st.db = Database(
            settings.db_dsn, min_size=settings.db_pool_min, max_size=settings.db_pool_max
        )
        await st.db.connect()

        st.authz = AuthzEngine(
            catalog=catalog,
            actors=actors,
            reset_cooldown_s=settings.reset_cooldown_s,
        )
        st.waiters = ResultWaiterRegistry()
        st.rules = RulesEngine(
            thresholds=settings.load_thresholds(),
            sink=_PlaceholderSink(),  # replaced with MQTT sink once bridge is up
        )

        st.bridge = MqttBridge(settings, st.db, st.rules, st.waiters)
        # now that the bridge exists, give rules a real MQTT-backed sink
        st.rules.sink = AlertSinkMqtt(st.bridge, st.db, _slack_notify_stub)
        await st.bridge.start()

        app.state.qf = st
        log.info("backend started (verbs_version=%s)", st.verbs_version)
        try:
            yield
        finally:
            if st.bridge is not None:
                await st.bridge.stop()
            await st.db.close()

    app = FastAPI(title="Quantar Fleet backend", version=__version__, lifespan=lifespan)

    if settings.cors_enable:
        app.add_middleware(
            CORSMiddleware,
            allow_origins=["*"],
            allow_methods=["*"],
            allow_headers=["*"],
        )

    _register_routes(app)
    return app


class _PlaceholderSink:
    """Sink used only during the brief window before the MQTT sink is attached."""

    async def publish_alert(self, alert: Any) -> None:  # pragma: no cover
        log.warning("alert before MQTT sink ready: %s", alert)

    async def store_alert(self, alert: Any) -> None:  # pragma: no cover
        pass

    async def notify_slack(self, alert: Any) -> None:  # pragma: no cover
        pass


def _state(request: Request) -> AppState:
    st = getattr(request.app.state, "qf", None)
    if st is None:  # pragma: no cover - only before lifespan
        raise HTTPException(status_code=503, detail="service starting")
    return st


# Module-level so FastAPI can resolve the forward-ref under
# ``from __future__ import annotations`` (string annotations are resolved
# against module globals; a function-local alias is invisible to it).
StateDep = Annotated[AppState, Depends(_state)]


def _register_routes(app: FastAPI) -> None:
    @app.get("/healthz", response_model=HealthResponse)
    async def healthz(st: StateDep) -> HealthResponse:
        return HealthResponse(
            ok=True,
            service=st.settings.service_name,
            version=__version__,
            db=await st.db.healthcheck(),
            mqtt=st.bridge.connected if st.bridge else False,
            verbs_version=st.verbs_version,
        )

    @app.get("/sites")
    async def list_sites(st: StateDep) -> list[dict[str, Any]]:
        rows = await st.db.list_sites()
        return [r.model_dump(mode="json") for r in rows]

    @app.get("/sites/{site}/telemetry")
    async def site_telemetry(
        st: StateDep,
        site: str,
        limit: Annotated[int, Query(ge=1, le=1000)] = 100,
    ) -> list[dict[str, Any]]:
        rows = await st.db.recent_telemetry(site, limit)
        return [r.model_dump(mode="json") for r in rows]

    @app.get("/audit")
    async def audit_query(
        st: StateDep,
        site: str | None = None,
        actor: str | None = None,
        verb: str | None = None,
        limit: Annotated[int, Query(ge=1, le=1000)] = 200,
    ) -> list[dict[str, Any]]:
        rows = await st.db.query_audit(site=site, actor=actor, verb=verb, limit=limit)
        return [r.model_dump(mode="json") for r in rows]

    @app.post("/command", response_model=CommandResponse)
    async def post_command(
        st: StateDep,
        body: CommandRequest,
        request: Request,
        authorization: Annotated[str | None, Header()] = None,
    ) -> CommandResponse:
        caller = _authenticate_caller(st.settings, authorization)
        source_ip = request.client.host if request.client else None

        # Bind the asserted identity to the credential. The generic API token is
        # pinned to a fixed actor and CANNOT impersonate; only the trusted relay
        # may assert (already-verified) slack:<user> actors.
        if caller.may_assert_actors:
            actor = body.actor or ""
            if not actor.startswith("slack:"):
                raise HTTPException(
                    status_code=status.HTTP_400_BAD_REQUEST,
                    detail="relay may only assert slack:<user> actors",
                )
        else:
            actor = caller.fixed_actor or ""

        # Origin is server-derived from the credential; body.origin is ignored.
        origin = caller.origin

        decision = st.authz.authorize(
            actor=actor,
            site=body.site,
            verb=body.verb,
            args=body.args,
            confirm=body.confirm,
            token=body.token,
        )
        commander = st.commander_for(body.site)

        if decision.needs_confirm:
            return CommandResponse(
                ok=False,
                status="pending_confirm",
                confirm_required=True,
                confirm_token=decision.confirm_token,
                confirm_expires_in_s=decision.confirm_expires_in_s,
                detail=decision.message,
            )
        if decision.denied:
            await commander.record_denial(decision, origin=origin, source_ip=source_ip)
            return CommandResponse(
                ok=False,
                status="denied",
                detail=decision.message,
                deny_reason=decision.reason,
            )

        result = await commander.execute(
            decision,
            origin=origin,
            reason=body.reason,
            source_ip=source_ip,
            timeout_s=command_timeout_for(st, body.verb),
        )
        return CommandResponse(
            ok=result.status == "ok",
            status=result.status,
            cmd_id=result.id,
            detail=result.detail,
            result=result,
        )

    @app.post("/slack/command")
    async def slack_command(st: StateDep, request: Request) -> JSONResponse:
        # Off by default; the Socket-Mode Bolt app uses /command instead.
        if not st.settings.slack_http_endpoint_enable:
            raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="endpoint disabled")
        raw = await request.body()
        ok = verify_slack_signature(
            signing_secret=st.settings.slack_signing_secret,
            timestamp=request.headers.get("X-Slack-Request-Timestamp"),
            signature=request.headers.get("X-Slack-Signature"),
            raw_body=raw,
            window_s=st.settings.slack_timestamp_window_s,
        )
        if not ok:
            raise HTTPException(status_code=status.HTTP_401_UNAUTHORIZED, detail="bad signature")

        form = await request.form()
        # Workspace + channel allowlist (fail-closed: empty allowlist denies all).
        team_id = str(form.get("team_id", ""))
        channel_id = str(form.get("channel_id", ""))
        if st.settings.slack_team_id and not hmac.compare_digest(
            team_id, st.settings.slack_team_id
        ):
            raise HTTPException(status_code=status.HTTP_403_FORBIDDEN, detail="workspace not allowed")
        if channel_id not in st.settings.allowed_slack_channels():
            raise HTTPException(status_code=status.HTTP_403_FORBIDDEN, detail="channel not allowed")

        command = str(form.get("command", ""))
        text = str(form.get("text", ""))
        user_id = str(form.get("user_id", ""))
        # site comes from a channel->site map in production; here, accept the
        # first token of text as "site" only if explicitly prefixed, else use a
        # configured default channel mapping. We require an explicit "@site" arg
        # is out of scope; default to the text-leading token convention used by
        # the Bolt app, which passes site via a hidden field.
        site = str(form.get("site") or _site_from_text(text))
        if not site:
            return JSONResponse(
                {"response_type": "ephemeral", "text": ":warning: no site (use `site:<slug>`)"}
            )
        text = _strip_site_token(text)

        service = SlackCommandService(
            st.authz,
            st.commander_for,
            origin="slack",
            timeout_for=lambda verb: command_timeout_for(st, verb),
        )
        source_ip = request.client.host if request.client else None
        resp = await service.run(
            slack_user_id=user_id,
            site=site,
            command=command,
            text=text,
            source_ip=source_ip,
        )
        return JSONResponse(resp)


def command_timeout_for(st: AppState, verb: str) -> float:
    """Per-verb backend await timeout.

    Reset-causing verbs need a long window matching the agent's deferred-reset
    recovery ceiling (the agent uses ``deferred_reset_s * 3 + 30``). Non-reset
    verbs keep the default ``cmd_result_timeout_s``. Shared by /command and the
    Slack path so both wait long enough for a deferred reset to complete.
    """
    base = st.settings.cmd_result_timeout_s
    vspec = st.authz.catalog.get_verb(verb)
    if vspec is None or not vspec.is_reset_causing:
        return base
    deferred = float(vspec.deferred_reset_s or 12.0)
    return max(base, deferred * 3 + 30.0)


def _site_from_text(text: str) -> str | None:
    for tok in text.split():
        if tok.startswith("site:"):
            return tok.split(":", 1)[1] or None
    return None


def _strip_site_token(text: str) -> str:
    return " ".join(tok for tok in text.split() if not tok.startswith("site:"))


@dataclass(slots=True)
class Caller:
    """The authenticated caller, derived from the bearer credential.

    ``may_assert_actors`` is True only for the trusted Slack relay, which may
    assert ``slack:<user>`` actors it has already verified. The generic API
    token is pinned to ``fixed_actor`` and can never impersonate another actor.
    """

    name: str
    may_assert_actors: bool
    fixed_actor: str | None
    origin: str


def _bearer(authorization: str | None) -> str:
    if authorization and authorization.lower().startswith("bearer "):
        return authorization[7:]
    return ""


def _authenticate_caller(settings: Settings, authorization: str | None) -> Caller:
    """Resolve the bearer credential to a :class:`Caller` (fail-closed).

    Resolution order:
      * matches ``slack_relay_token`` (if configured) -> trusted relay (may
        assert ``slack:`` actors; origin=slack);
      * else matches ``api_service_token`` (if configured) -> generic API caller
        pinned to ``api_service_actor`` (origin=api, body.actor ignored);
      * else 401. If NEITHER token is configured -> 503 (fail-closed).
    """
    relay = settings.slack_relay_token
    api = settings.api_service_token
    if not relay and not api:
        # No credential configured at all -> refuse the path (fail-closed).
        raise HTTPException(status_code=503, detail="command API disabled (no service token)")

    presented = _bearer(authorization)
    if relay and hmac.compare_digest(presented, relay):
        return Caller(name="slack-relay", may_assert_actors=True, fixed_actor=None, origin="slack")
    if api and hmac.compare_digest(presented, api):
        return Caller(
            name="api",
            may_assert_actors=False,
            fixed_actor=settings.api_service_actor,
            origin="api",
        )
    raise HTTPException(status_code=status.HTTP_401_UNAUTHORIZED, detail="bad service token")


# Module-level app for `uvicorn app.main:app`. build_app() does not connect; the
# lifespan does, only when the server actually starts.
app = build_app()
