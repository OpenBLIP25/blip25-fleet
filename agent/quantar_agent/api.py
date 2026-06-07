"""Localhost-only FastAPI debug API.

Endpoints (bound to 127.0.0.1 only — never exposed off-box):
  * ``GET  /healthz`` — liveness.
  * ``GET  /status``  — last telemetry + queue state.
  * ``GET  /verbs``   — the loaded allowlist (version + verbs).
  * ``POST /cmd``     — enqueue a verb for *local* debugging; goes through the
    SAME validation + serial-lock path as an MQTT command (allowlist enforced).

The POST path mints a Command with ``origin=api`` and a fresh id/nonce/ts so the
queue's freshness/replay/version checks all apply identically.
"""

from __future__ import annotations

import uuid

from fastapi import FastAPI, HTTPException
from pydantic import BaseModel

from .catalog import Catalog
from .command_queue import CommandQueue
from .models import Command, CommandOrigin, CommandResult, Telemetry, utc_now


class LocalCmdRequest(BaseModel):
    """Body for ``POST /cmd`` (local debug)."""

    verb: str
    args: dict = {}
    actor: str = "local:debug"
    reason: str | None = "local-debug"


class AppState:
    """Holds references the API reads; populated by :func:`create_app`."""

    def __init__(self, catalog: Catalog, queue: CommandQueue, site: str) -> None:
        self.catalog = catalog
        self.queue = queue
        self.site = site
        self.last_telemetry: Telemetry | None = None


def create_app(state: AppState) -> FastAPI:
    """Build the FastAPI app bound to a shared :class:`AppState`."""
    app = FastAPI(title="quantar-agent debug API", version="0.1.0")

    @app.get("/healthz")
    async def healthz() -> dict:
        return {"ok": True, "site": state.site, "ts": utc_now()}

    @app.get("/status")
    async def status() -> dict:
        tel = state.last_telemetry
        return {
            "site": state.site,
            "queue_state": state.queue.state.value,
            "last_result": (
                state.queue.last_result.model_dump()
                if state.queue.last_result
                else None
            ),
            "telemetry": tel.model_dump() if tel else None,
        }

    @app.get("/verbs")
    async def verbs() -> dict:
        return {
            "version": state.catalog.version,
            "verbs": {
                name: {
                    "klass": v.klass,
                    "summary": v.summary,
                    "command": v.command,
                    "min_role": v.min_role,
                    "danger": v.danger,
                    "args": {
                        an: {
                            "type": a.type,
                            "min": a.min,
                            "max": a.max,
                            "values": list(a.values) if a.values else None,
                            "default": a.default,
                        }
                        for an, a in v.args.items()
                    },
                }
                for name, v in state.catalog.verbs.items()
            },
        }

    @app.post("/cmd")
    async def post_cmd(req: LocalCmdRequest) -> dict:
        # The debug API is localhost-only and unauthenticated, so it must NEVER
        # run a state-changing verb. Permit only read-only verbs (status / rssi
        # / alarms); reject unknown or rf-affecting/reset-causing verbs with 403
        # BEFORE they ever reach the queue.
        verb = state.catalog.verbs.get(req.verb)
        if verb is None or verb.klass != "read-only":
            raise HTTPException(
                status_code=403, detail="debug API permits read-only verbs only"
            )
        cmd = Command(
            id=str(uuid.uuid4()),
            ts=utc_now(),
            verb=req.verb,
            args=req.args,
            actor=req.actor,
            origin=CommandOrigin.api,
            reason=req.reason,
            verbs_version=state.catalog.version,
            nonce=str(uuid.uuid4()),
        )
        result: CommandResult = await state.queue.submit(cmd)
        return result.model_dump()

    return app
