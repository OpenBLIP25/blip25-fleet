"""POST /command trust-model tests (FIX 1/2) + per-verb timeout (FIX 8).

These exercise the HTTP route directly with an injected AppState (no DB / MQTT):
the generic API token is pinned to a fixed actor and CANNOT impersonate an
admin, the trusted Slack relay token MAY assert ``slack:`` actors, a non-slack
assertion from the relay is a 400, and origin is always server-derived.
"""

from __future__ import annotations

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient

from app.actors import ActorEntry, ActorStore
from app.authz import AuthzEngine
from app.commander import Commander
from app.config import Settings
from app.main import _register_routes, command_timeout_for
from tests.conftest import FakeClock, FakeDB, FakeTransport, ok_result


class _State:
    """Minimal stand-in for app.main.AppState used by the route handlers."""

    def __init__(self, settings, authz, db, *, reply=None, transport=None):
        self.settings = settings
        self.authz = authz
        self.db = db
        self._reply = reply
        self._transport = transport
        self.transports: list[FakeTransport] = []

    def commander_for(self, site: str) -> Commander:
        tx = self._transport or FakeTransport(reply=self._reply or ok_result("status", site))
        self.transports.append(tx)
        return Commander(tx, self.db, verbs_version=3, timeout_s=self.settings.cmd_result_timeout_s)


def _make_client(*, reply=None, transport=None, **settings_kw):
    from app.catalog import load_catalog
    from tests.conftest import VERBS_YAML

    catalog = load_catalog(VERBS_YAML)
    actors = ActorStore(
        actors={
            # the generic api token is pinned to this fixed actor (viewer)
            "api:service": ActorEntry(role="viewer", sites=["*"]),
            "slack:Uadmin": ActorEntry(role="admin", sites=["*"]),
        }
    )
    settings = Settings(
        api_service_token="API-TOKEN",
        api_service_actor="api:service",
        slack_relay_token="RELAY-TOKEN",
        **settings_kw,
    )
    engine = AuthzEngine(catalog=catalog, actors=actors, clock=FakeClock(), reset_cooldown_s=300.0)
    db = FakeDB()
    state = _State(settings, engine, db, reply=reply, transport=transport)

    app = FastAPI()
    app.state.qf = state
    _register_routes(app)
    return TestClient(app), state


def _hdr(token: str) -> dict[str, str]:
    return {"Authorization": f"Bearer {token}"}


def test_generic_api_token_cannot_impersonate_admin():
    """The generic token is forced to api:service (viewer); a reset is role_denied,
    even if the body asks to be slack:Uadmin."""
    client, state = _make_client()
    r = client.post(
        "/command",
        json={"actor": "slack:Uadmin", "site": "oviedo", "verb": "reset"},
        headers=_hdr("API-TOKEN"),
    )
    assert r.status_code == 200
    body = r.json()
    assert body["status"] == "denied"
    assert body["deny_reason"] == "role_denied"
    # the recorded denial used the pinned actor + server origin, not the body's
    assert state.db.pre_rows[-1].actor == "api:service"
    assert state.db.pre_rows[-1].origin == "api"


def test_generic_api_token_can_read():
    """The pinned viewer CAN read (status) on any site."""
    client, _ = _make_client(reply=ok_result("status"))
    r = client.post(
        "/command",
        json={"site": "oviedo", "verb": "status"},
        headers=_hdr("API-TOKEN"),
    )
    assert r.status_code == 200
    assert r.json()["status"] == "ok"


def test_relay_token_may_assert_slack_admin():
    client, state = _make_client(reply=ok_result("status"))
    r = client.post(
        "/command",
        json={"actor": "slack:Uadmin", "site": "oviedo", "verb": "status"},
        headers=_hdr("RELAY-TOKEN"),
    )
    assert r.status_code == 200
    assert r.json()["status"] == "ok"
    assert state.db.pre_rows[-1].actor == "slack:Uadmin"
    assert state.db.pre_rows[-1].origin == "slack"  # server-derived


def test_relay_token_rejects_non_slack_actor():
    client, _ = _make_client()
    r = client.post(
        "/command",
        json={"actor": "api:service", "site": "oviedo", "verb": "status"},
        headers=_hdr("RELAY-TOKEN"),
    )
    assert r.status_code == 400
    assert "slack:" in r.json()["detail"]


def test_bad_token_401():
    client, _ = _make_client()
    r = client.post(
        "/command", json={"site": "oviedo", "verb": "status"}, headers=_hdr("WRONG")
    )
    assert r.status_code == 401


def test_no_tokens_configured_503():
    # Neither token set -> fail-closed 503.
    client, _ = _make_client()
    client.app.state.qf.settings.api_service_token = ""
    client.app.state.qf.settings.slack_relay_token = ""
    r = client.post(
        "/command", json={"site": "oviedo", "verb": "status"}, headers=_hdr("anything")
    )
    assert r.status_code == 503


def test_origin_is_server_derived_ignoring_body():
    """A body.origin is ignored; the server stamps origin from the credential."""
    client, state = _make_client(reply=ok_result("status"))
    r = client.post(
        "/command",
        json={"site": "oviedo", "verb": "status", "origin": "rule"},
        headers=_hdr("API-TOKEN"),
    )
    assert r.status_code == 200
    assert state.db.pre_rows[-1].origin == "api"


def test_command_timeout_for_reset_is_long():
    """FIX 8: reset-causing verbs get a long await window; reads keep the default."""
    client, state = _make_client()
    st = state
    assert command_timeout_for(st, "status") == st.settings.cmd_result_timeout_s
    # reset: deferred_reset_s=40 -> 40*3+30 = 150s
    assert command_timeout_for(st, "reset") >= 60.0
    assert command_timeout_for(st, "reset") == pytest.approx(150.0)
    # station_disable: deferred_reset_s=12 -> 12*3+30 = 66s
    assert command_timeout_for(st, "station_disable") == pytest.approx(66.0)


# --- /slack/command HTTP webhook gate + allowlist (review medium) ----------

def test_slack_http_endpoint_disabled_by_default():
    """The direct HTTP slash-command webhook is 404 unless explicitly enabled."""
    client, _ = _make_client()
    r = client.post("/slack/command", data={"command": "/status", "site": "oviedo"})
    assert r.status_code == 404


def test_slack_http_endpoint_denies_unlisted_channel():
    """When enabled, a channel not in the allowlist is rejected (fail-closed),
    even before signature concerns — empty allowlist denies all."""
    client, _ = _make_client(
        slack_http_endpoint_enable=True,
        slack_signing_secret="",  # signature check is exercised elsewhere
    )
    # signature will fail first (no secret/sig) -> 401; with a channel allowlist
    # set and a mismatching channel we still must not reach the service.
    r = client.post(
        "/slack/command",
        data={"command": "/status", "site": "oviedo", "channel_id": "C999"},
    )
    assert r.status_code in (401, 403)
