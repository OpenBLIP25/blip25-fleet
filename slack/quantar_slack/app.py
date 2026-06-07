"""Quantar Fleet Slack app — Bolt in Socket Mode (outbound-only, no endpoint).

Responsibilities (thin):
  * register slash commands and confirm-button actions;
  * enforce the channel allowlist + a client-side per-user rate-limit hint;
  * resolve the Slack user id as the actor (``slack:U…``);
  * forward to the backend (single authz/audit/MQTT point) over HTTP;
  * render allow / deny / confirm / result back into Slack.

Safety lives in the backend. This module never publishes MQTT and never decides
authorization; it only gates *presentation* (parse errors, channel scope) and
relays the danger-confirm handshake the backend drives.

Nothing here connects at import time — :func:`build_app` constructs the App and
:func:`main` starts the Socket Mode handler.
"""

from __future__ import annotations

import json
import logging
from typing import Any

from slack_bolt.app.async_app import AsyncApp
from slack_bolt.context.ack.async_ack import AsyncAck
from slack_bolt.context.respond.async_respond import AsyncRespond

from . import formatting
from .backend import BackendClient, BackendError, CommandResponse
from .commands import ParseError, parse_command
from .config import Settings, get_settings
from .ratelimit import SlidingWindowRateLimiter
from .verbs import Verb, VerbCatalog, get_catalog

logger = logging.getLogger("quantar_slack")

# Shorthand for the loosely-typed Slack payload dicts Bolt hands to handlers.
D = dict[str, Any]

SLASH_COMMANDS = ["/status", "/rssi", "/alarms", "/rptr", "/power", "/disable", "/reset"]


class SlackContext:
    """Shared dependencies threaded into handlers (built once in build_app)."""

    def __init__(
        self,
        settings: Settings,
        catalog: VerbCatalog,
        backend: BackendClient,
        rate_limiter: SlidingWindowRateLimiter,
    ) -> None:
        self.settings = settings
        self.catalog = catalog
        self.backend = backend
        self.rate_limiter = rate_limiter


def actor_id(user_id: str) -> str:
    """The actor identity forwarded to the backend (never a role)."""
    return f"slack:{user_id}"


async def _render_response(
    respond: AsyncRespond,
    *,
    ctx: SlackContext,
    site: str,
    verb: Verb,
    resp: CommandResponse,
    args: dict[str, Any],
    user_id: str,
) -> None:
    """Turn a backend CommandResponse into the right Slack message / next step."""
    status = resp.status

    if status == "ok":
        if verb.name == "status":
            blocks = formatting.status_card(site, resp.result or {}, resp.detail)
        elif verb.name == "rssi":
            blocks = formatting.rssi_card(site, resp.result or {}, resp.detail)
        elif verb.name == "alarms":
            blocks = formatting.alarms_card(site, resp.result or {}, resp.detail)
        else:
            blocks = formatting.ok_result_message(site, verb.name, resp.detail, resp.result)
        await respond(blocks=blocks, replace_original=True)
        return

    if status == "denied":
        await respond(
            blocks=formatting.denied_message(site, verb.name, resp.detail),
            replace_original=True,
        )
        return

    if status in ("pending_confirm", "confirm_required"):
        # The backend gates the danger flow. For double-confirm it returns a
        # one-shot token bound to (actor, site, verb, args); render the matching
        # dialog. For single confirm there is no token.
        if resp.token:
            blocks = formatting.double_confirm_dialog(
                site=site,
                verb=verb.name,
                args=args,
                token=resp.token,
                min_role=verb.min_role,
                klass=verb.klass,
                expires_at=resp.expires_at,
            )
        else:
            blocks = formatting.single_confirm_dialog(
                site=site,
                verb=verb.name,
                args=args,
                min_role=verb.min_role,
                klass=verb.klass,
            )
        await respond(blocks=blocks, replace_original=True)
        return

    # error | timeout | busy | rejected | anything else
    await respond(
        blocks=formatting.backend_status_message(site, verb.name, status, resp.detail),
        replace_original=True,
    )


async def _submit(
    *,
    ctx: SlackContext,
    respond: AsyncRespond,
    user_id: str,
    site: str,
    verb: Verb,
    args: dict[str, Any],
    confirm: bool,
    token: str | None,
) -> None:
    """Forward to the backend and render the response (or a transport error)."""
    try:
        resp = await ctx.backend.submit_command(
            actor=actor_id(user_id),
            site=site,
            verb=verb.name,
            args=args,
            confirm=confirm,
            token=token,
        )
    except BackendError as exc:
        logger.warning("backend error verb=%s site=%s: %s", verb.name, site, exc)
        await respond(
            blocks=formatting.error_message(f"Backend unavailable: {exc}"),
            replace_original=bool(token or confirm),
        )
        return
    await _render_response(
        respond, ctx=ctx, site=site, verb=verb, resp=resp, args=args, user_id=user_id
    )


def _gate_and_parse(
    ctx: SlackContext, *, channel_id: str, user_id: str, slash: str, text: str
) -> tuple[Verb, str, dict[str, Any]] | list[dict[str, Any]]:
    """Channel allowlist + rate-limit + parse. Returns (verb, site, args) or error blocks."""
    if not ctx.settings.channel_allowed(channel_id):
        return formatting.error_message(
            "This channel is not allowed to issue Quantar fleet commands."
        )

    if not ctx.rate_limiter.allow(user_id):
        wait = int(ctx.rate_limiter.retry_after_s(user_id)) + 1
        return formatting.error_message(
            f"Rate limit: too many commands. Try again in ~{wait}s (backend is authoritative)."
        )

    try:
        parsed = parse_command(slash, text, ctx.catalog)
    except ParseError as exc:
        return formatting.error_message(str(exc))

    verb = ctx.catalog.get(parsed.verb)
    if verb is None:
        return formatting.error_message(f"Unknown verb `{parsed.verb}` (not in allowlist).")
    return verb, parsed.site, parsed.args


def register(app: AsyncApp, ctx: SlackContext) -> None:
    """Register all slash-command and action handlers on ``app``."""

    async def handle_slash(ack: AsyncAck, command: dict[str, Any], respond: AsyncRespond) -> None:
        await ack()
        slash = command.get("command", "")
        text = command.get("text", "") or ""
        channel_id = command.get("channel_id", "")
        user_id = command.get("user_id", "")

        gated = _gate_and_parse(
            ctx, channel_id=channel_id, user_id=user_id, slash=slash, text=text
        )
        if isinstance(gated, list):
            await respond(blocks=gated, response_type="ephemeral")
            return
        verb, site, args = gated

        # First submission: confirm=False, no token. The backend decides whether
        # a confirm step is required (and, for double-confirm, mints the token).
        await _submit(
            ctx=ctx,
            respond=respond,
            user_id=user_id,
            site=site,
            verb=verb,
            args=args,
            confirm=False,
            token=None,
        )

    for slash in SLASH_COMMANDS:
        app.command(slash)(handle_slash)

    async def _handle_confirm(
        ack: AsyncAck, body: D, action: D, respond: AsyncRespond, *, level: str
    ) -> None:
        await ack()
        user_id = body.get("user", {}).get("id", "")
        channel_id = body.get("channel", {}).get("id", "") or body.get("container", {}).get(
            "channel_id", ""
        )

        # Re-enforce the channel allowlist on the button action too (the message
        # could have been moved/shared). Backend re-checks regardless.
        if channel_id and not ctx.settings.channel_allowed(channel_id):
            await respond(
                blocks=formatting.error_message(
                    "This channel is not allowed to confirm commands."
                ),
                replace_original=True,
            )
            return

        try:
            payload = json.loads(action.get("value", "{}"))
        except (ValueError, TypeError):
            await respond(
                blocks=formatting.error_message("Malformed confirm payload."),
                replace_original=True,
            )
            return

        site = str(payload.get("site", ""))
        verb_name = str(payload.get("verb", ""))
        args = payload.get("args", {}) or {}
        token = payload.get("token")

        verb = ctx.catalog.get(verb_name)
        if verb is None:
            await respond(
                blocks=formatting.error_message(f"Unknown verb `{verb_name}`."),
                replace_original=True,
            )
            return

        # Double-confirm MUST carry the backend's one-shot token; single must not.
        if level == "double" and not token:
            await respond(
                blocks=formatting.error_message(
                    "Missing confirmation token; please re-run the command."
                ),
                replace_original=True,
            )
            return

        await _submit(
            ctx=ctx,
            respond=respond,
            user_id=user_id,
            site=site,
            verb=verb,
            args=args,
            confirm=True,
            token=token if level == "double" else None,
        )

    @app.action(formatting.ACTION_CONFIRM_SINGLE)
    async def on_confirm_single(
        ack: AsyncAck, body: D, action: D, respond: AsyncRespond
    ) -> None:
        await _handle_confirm(ack, body, action, respond, level="single")

    @app.action(formatting.ACTION_CONFIRM_DOUBLE)
    async def on_confirm_double(
        ack: AsyncAck, body: D, action: D, respond: AsyncRespond
    ) -> None:
        await _handle_confirm(ack, body, action, respond, level="double")

    @app.action(formatting.ACTION_CONFIRM_CANCEL)
    async def on_cancel(ack: AsyncAck, body: D, action: D, respond: AsyncRespond) -> None:
        await ack()
        try:
            payload = json.loads(action.get("value", "{}"))
        except (ValueError, TypeError):
            payload = {}
        await respond(
            blocks=formatting.cancelled_message(
                str(payload.get("site", "?")), str(payload.get("verb", "?"))
            ),
            replace_original=True,
        )


def build_app(settings: Settings | None = None) -> tuple[AsyncApp, SlackContext]:
    """Construct the Bolt AsyncApp + shared context. No network I/O here."""
    settings = settings or get_settings()
    catalog = get_catalog()
    backend = BackendClient(
        base_url=settings.backend_base_url,
        service_token=settings.backend_service_token,
        timeout_s=settings.backend_timeout_s,
        command_timeout_s=settings.backend_command_timeout_s,
    )
    rate_limiter = SlidingWindowRateLimiter(settings.user_rate_limit_per_min, period_s=60.0)
    ctx = SlackContext(settings, catalog, backend, rate_limiter)

    app = AsyncApp(token=settings.slack_bot_token)
    register(app, ctx)
    return app, ctx


async def _run_async() -> None:
    from slack_bolt.adapter.socket_mode.async_handler import AsyncSocketModeHandler

    settings = get_settings()
    logging.basicConfig(
        level=logging.INFO,
        format='{"ts":"%(asctime)s","level":"%(levelname)s","logger":"%(name)s","msg":%(message)r}',
    )
    app, _ctx = build_app(settings)
    handler = AsyncSocketModeHandler(app, settings.slack_app_token)
    logger.info("starting quantar-slack in Socket Mode")
    await handler.start_async()


def main() -> None:
    """Console entrypoint (``quantar-slack``). Starts Socket Mode."""
    import asyncio

    asyncio.run(_run_async())


if __name__ == "__main__":
    main()
