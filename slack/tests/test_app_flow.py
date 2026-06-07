"""End-to-end-ish flow tests for the dispatcher, with the backend HTTP mocked.

These exercise the gate/parse path, the single vs double confirm handshake, and
channel-allowlist enforcement, without a real Slack connection. We call the
internal handler helpers directly with fakes for ack/respond.
"""

from __future__ import annotations

import json

import httpx
import pytest

from quantar_slack import formatting
from quantar_slack.app import SlackContext, _gate_and_parse, _submit, actor_id
from quantar_slack.backend import BackendClient
from quantar_slack.ratelimit import SlidingWindowRateLimiter
from quantar_slack.verbs import load_catalog


class FakeRespond:
    """Captures respond() calls (Bolt AsyncRespond is just an async callable)."""

    def __init__(self) -> None:
        self.calls: list[dict] = []

    async def __call__(self, *args, **kwargs):
        if args and isinstance(args[0], dict):
            kwargs = {**args[0], **kwargs}
        self.calls.append(kwargs)

    @property
    def last(self) -> dict:
        return self.calls[-1]


def _block_text(blocks: list[dict]) -> str:
    parts = []
    for b in blocks:
        if isinstance(b.get("text"), dict):
            parts.append(b["text"].get("text", ""))
        for f in b.get("fields", []):
            parts.append(f.get("text", ""))
    return "\n".join(parts)


def make_ctx(settings, transport: httpx.MockTransport) -> SlackContext:
    catalog = load_catalog()
    client = httpx.AsyncClient(transport=transport, base_url=settings.backend_base_url)
    backend = BackendClient(
        base_url=settings.backend_base_url,
        service_token=settings.backend_service_token,
        http_client=client,
    )
    rl = SlidingWindowRateLimiter(settings.user_rate_limit_per_min, period_s=60.0)
    return SlackContext(settings, catalog, backend, rl)


def test_actor_id_prefix():
    assert actor_id("U0123") == "slack:U0123"


def test_channel_allowlist_blocks(settings):
    ctx = make_ctx(settings, httpx.MockTransport(lambda r: httpx.Response(200, json={})))
    result = _gate_and_parse(ctx, channel_id="C-NOPE", user_id="U1", slash="/status", text="oviedo")
    assert isinstance(result, list)
    assert "not allowed" in _block_text(result)


def test_channel_allowlist_allows_and_parses(settings):
    ctx = make_ctx(settings, httpx.MockTransport(lambda r: httpx.Response(200, json={})))
    result = _gate_and_parse(
        ctx, channel_id="C-ALLOWED", user_id="U1", slash="/status", text="oviedo"
    )
    assert not isinstance(result, list)
    verb, site, args = result
    assert verb.name == "status"
    assert site == "oviedo"


def test_rate_limit_hint_trips(settings):
    ctx = make_ctx(settings, httpx.MockTransport(lambda r: httpx.Response(200, json={})))
    # limit is 3/min from the fixture
    for _ in range(3):
        out = _gate_and_parse(
            ctx, channel_id="C-ALLOWED", user_id="U1", slash="/status", text="oviedo"
        )
        assert not isinstance(out, list)
    blocked = _gate_and_parse(
        ctx, channel_id="C-ALLOWED", user_id="U1", slash="/status", text="oviedo"
    )
    assert isinstance(blocked, list)
    assert "Rate limit" in _block_text(blocked)


@pytest.mark.asyncio
async def test_readonly_ok_renders_status_card(settings):
    def handler(req: httpx.Request) -> httpx.Response:
        body = json.loads(req.content)
        assert body["actor"] == "slack:U1"
        assert body["verb"] == "status"
        assert body["confirm"] is False
        return httpx.Response(
            200,
            json={
                "status": "ok",
                "detail": "STATION_STATUS",
                "result": {"station": {"enabled": True, "repeater": True, "pa_on": True}},
            },
        )

    ctx = make_ctx(settings, httpx.MockTransport(handler))
    respond = FakeRespond()
    verb = ctx.catalog.get("status")
    await _submit(
        ctx=ctx,
        respond=respond,
        user_id="U1",
        site="oviedo",
        verb=verb,
        args={},
        confirm=False,
        token=None,
    )
    assert "Station status" in _block_text(respond.last["blocks"])


@pytest.mark.asyncio
async def test_single_confirm_required_then_ok(settings):
    """rf-affecting: first call returns confirm_required (no token); confirm=true succeeds."""
    state = {"phase": 0}

    def handler(req: httpx.Request) -> httpx.Response:
        body = json.loads(req.content)
        if not body["confirm"]:
            state["phase"] = 1
            return httpx.Response(
                200, json={"status": "confirm_required", "detail": "confirm RF change"}
            )
        # confirm=true, no token expected for single confirm
        assert "token" not in body or body["token"] is None
        return httpx.Response(
            200, json={"status": "ok", "detail": "RPTR=ON", "result": {"repeater": "ON"}}
        )

    ctx = make_ctx(settings, httpx.MockTransport(handler))
    verb = ctx.catalog.get("repeater_on")

    # phase 1: initial submit -> confirm dialog (single, no token)
    r1 = FakeRespond()
    await _submit(
        ctx=ctx,
        respond=r1,
        user_id="U1",
        site="oviedo",
        verb=verb,
        args={},
        confirm=False,
        token=None,
    )
    blocks = r1.last["blocks"]
    actions = next(b for b in blocks if b["type"] == "actions")
    btn = next(e for e in actions["elements"] if e["action_id"] == formatting.ACTION_CONFIRM_SINGLE)
    payload = json.loads(btn["value"])
    assert payload["level"] == "single"
    assert "token" not in payload

    # phase 2: user clicks confirm -> resubmit confirm=true
    r2 = FakeRespond()
    await _submit(
        ctx=ctx,
        respond=r2,
        user_id="U1",
        site="oviedo",
        verb=verb,
        args={},
        confirm=True,
        token=None,
    )
    assert "ok" in _block_text(r2.last["blocks"])


@pytest.mark.asyncio
async def test_double_confirm_token_roundtrip(settings):
    """reset-causing: first call mints a one-shot token; confirm must echo it back."""
    seen_tokens: list[str | None] = []

    def handler(req: httpx.Request) -> httpx.Response:
        body = json.loads(req.content)
        if not body["confirm"]:
            return httpx.Response(
                200,
                json={
                    "status": "confirm_required",
                    "detail": "DANGER reset",
                    "token": "TOK-XYZ",
                    "expires_at": "2026-06-06T17:10:00Z",
                },
            )
        seen_tokens.append(body.get("token"))
        return httpx.Response(200, json={"status": "ok", "detail": "reset complete", "result": {}})

    ctx = make_ctx(settings, httpx.MockTransport(handler))
    verb = ctx.catalog.get("reset")

    # phase 1: initial -> double-confirm dialog with the token embedded
    r1 = FakeRespond()
    await _submit(
        ctx=ctx,
        respond=r1,
        user_id="U1",
        site="oviedo",
        verb=verb,
        args={},
        confirm=False,
        token=None,
    )
    actions = next(b for b in r1.last["blocks"] if b["type"] == "actions")
    btn = next(e for e in actions["elements"] if e["action_id"] == formatting.ACTION_CONFIRM_DOUBLE)
    payload = json.loads(btn["value"])
    assert payload["level"] == "double"
    assert payload["token"] == "TOK-XYZ"

    # phase 2: confirm resubmits WITH the exact token
    r2 = FakeRespond()
    await _submit(
        ctx=ctx,
        respond=r2,
        user_id="U1",
        site="oviedo",
        verb=verb,
        args={},
        confirm=True,
        token=payload["token"],
    )
    assert seen_tokens == ["TOK-XYZ"]
    assert "ok" in _block_text(r2.last["blocks"])


@pytest.mark.asyncio
async def test_pending_confirm_aliased_contract_roundtrip(settings):
    """FIX 6: the REAL backend returns status=pending_confirm with confirm_token /
    confirm_expires_in_s. The app must surface that token in the double-confirm
    dialog and resubmit it on the confirm action."""
    seen_tokens: list[str | None] = []

    def handler(req: httpx.Request) -> httpx.Response:
        body = json.loads(req.content)
        if not body["confirm"]:
            return httpx.Response(
                200,
                json={
                    "ok": False,
                    "status": "pending_confirm",
                    "confirm_required": True,
                    "confirm_token": "CONFIRM-123",
                    "confirm_expires_in_s": 150.0,
                    "detail": "reset requires double-confirm",
                },
            )
        seen_tokens.append(body.get("token"))
        return httpx.Response(200, json={"status": "ok", "detail": "reset complete", "result": {}})

    ctx = make_ctx(settings, httpx.MockTransport(handler))
    verb = ctx.catalog.get("reset")

    # phase 1: pending_confirm -> double-confirm dialog carrying the token
    r1 = FakeRespond()
    await _submit(
        ctx=ctx, respond=r1, user_id="U1", site="oviedo",
        verb=verb, args={}, confirm=False, token=None,
    )
    actions = next(b for b in r1.last["blocks"] if b["type"] == "actions")
    btn = next(e for e in actions["elements"] if e["action_id"] == formatting.ACTION_CONFIRM_DOUBLE)
    payload = json.loads(btn["value"])
    assert payload["level"] == "double"
    assert payload["token"] == "CONFIRM-123"  # token actually surfaced

    # phase 2: confirm resubmits WITH that exact token
    r2 = FakeRespond()
    await _submit(
        ctx=ctx, respond=r2, user_id="U1", site="oviedo",
        verb=verb, args={}, confirm=True, token=payload["token"],
    )
    assert seen_tokens == ["CONFIRM-123"]
    assert "ok" in _block_text(r2.last["blocks"])


def test_command_response_parses_backend_aliases():
    """FIX 6: CommandResponse maps confirm_token/confirm_expires_in_s -> token/expires_at."""
    from quantar_slack.backend import CommandResponse

    resp = CommandResponse.model_validate(
        {
            "ok": False,
            "status": "pending_confirm",
            "confirm_token": "TOK-9",
            "confirm_expires_in_s": 120.0,
            "detail": "x",
        }
    )
    assert resp.token == "TOK-9"
    assert resp.expires_at == 120.0


@pytest.mark.asyncio
async def test_backend_denied_renders_lock(settings):
    def handler(req: httpx.Request) -> httpx.Response:
        return httpx.Response(403, json={"status": "denied", "detail": "operator role required"})

    ctx = make_ctx(settings, httpx.MockTransport(handler))
    verb = ctx.catalog.get("repeater_on")
    respond = FakeRespond()
    await _submit(
        ctx=ctx,
        respond=respond,
        user_id="U1",
        site="oviedo",
        verb=verb,
        args={},
        confirm=True,
        token=None,
    )
    assert "Denied" in _block_text(respond.last["blocks"])


@pytest.mark.asyncio
async def test_backend_transport_error(settings):
    def handler(req: httpx.Request) -> httpx.Response:
        raise httpx.ConnectError("boom")

    ctx = make_ctx(settings, httpx.MockTransport(handler))
    verb = ctx.catalog.get("status")
    respond = FakeRespond()
    await _submit(
        ctx=ctx,
        respond=respond,
        user_id="U1",
        site="oviedo",
        verb=verb,
        args={},
        confirm=False,
        token=None,
    )
    assert "Backend unavailable" in _block_text(respond.last["blocks"])
