"""Slack slash-command handling.

Two layers:

* :func:`verify_slack_signature` — validates ``X-Slack-Signature`` (HMAC-SHA256
  over ``v0:<timestamp>:<raw_body>`` with the signing secret) and a ±window
  timestamp check (replay protection). Constant-time compare. Fail-closed.
* :class:`SlackCommandService` — a clean, transport-agnostic API the FastAPI
  routes (and the separate Socket-Mode Bolt app in ``slack/``) can both call. It
  maps a Slack ``user_id`` to the actor identity ``slack:<user_id>``, runs
  authz, drives the confirm flows, calls the commander, and formats Slack
  responses.

Slash commands (SPEC verb mapping):
  /status  -> status        /rssi   -> rssi        /alarms  -> alarms
  /rptr on|off -> repeater_on|repeater_off
  /power <watts> -> set_power
  /disable on|off -> station_disable
  /reset   -> reset

Double-confirm flow over slash commands (no interactive components required):
  first call returns a one-time token; the user re-runs the command with
  ``confirm <token>`` appended. The Bolt app may instead render a button whose
  ``value`` carries the token and call :meth:`run` with it.

No network/secret access at import time.
"""

from __future__ import annotations

import hashlib
import hmac
import logging
import time
from dataclasses import dataclass
from typing import Any

from .authz import AuthzEngine, Decision
from .commander import Commander
from .models import CmdResult

log = logging.getLogger("quantar.slack")

# slash command -> (verb, positional-arg-parser)
_SIMPLE_VERBS = {
    "/status": "status",
    "/rssi": "rssi",
    "/alarms": "alarms",
    "/reset": "reset",
}


def verify_slack_signature(
    *,
    signing_secret: str,
    timestamp: str | None,
    signature: str | None,
    raw_body: bytes,
    window_s: int = 300,
    now: float | None = None,
) -> bool:
    """Verify a Slack request signature. Fail-closed on any missing input.

    Slack computes ``v0=HMAC_SHA256(secret, "v0:{ts}:{body}")``. We recompute and
    constant-time compare, and reject timestamps outside ``±window_s``.
    """
    if not signing_secret or not timestamp or not signature:
        return False
    try:
        ts = int(timestamp)
    except (TypeError, ValueError):
        return False
    current = int(now if now is not None else time.time())
    if abs(current - ts) > window_s:
        return False  # stale or future-dated -> replay protection
    basestring = b"v0:" + timestamp.encode("ascii") + b":" + raw_body
    digest = hmac.new(signing_secret.encode("utf-8"), basestring, hashlib.sha256).hexdigest()
    expected = f"v0={digest}"
    return hmac.compare_digest(expected, signature)


def actor_for_slack_user(user_id: str) -> str:
    """Canonical actor identity for a Slack user id (matches SPEC ``cmd.actor``)."""
    return f"slack:{user_id}"


@dataclass(slots=True)
class ParsedCommand:
    verb: str
    args: dict[str, Any]
    confirm: bool
    token: str | None
    error: str | None = None


def parse_slash_command(command: str, text: str) -> ParsedCommand:
    """Map a Slack slash command + text into (verb, args, confirm, token).

    Grammar (text is whitespace-split):
      /status | /rssi [samples [dwell]] | /alarms
      /rptr on|off [confirm]
      /power <watts> [confirm]
      /disable on|off [confirm <token>]
      /reset [confirm <token>]

    A trailing ``confirm`` sets confirm=true; ``confirm <token>`` also carries a
    double-confirm token.
    """
    tokens = text.split()
    confirm = False
    token: str | None = None
    # peel a trailing "confirm [<token>]"
    if "confirm" in tokens:
        idx = tokens.index("confirm")
        confirm = True
        if idx + 1 < len(tokens):
            token = tokens[idx + 1]
        tokens = tokens[:idx]

    if command in _SIMPLE_VERBS and command != "/rssi":
        return ParsedCommand(_SIMPLE_VERBS[command], {}, confirm, token)

    if command == "/rssi":
        args: dict[str, Any] = {}
        if len(tokens) >= 1:
            args["samples"] = tokens[0]
        if len(tokens) >= 2:
            args["dwell"] = tokens[1]
        return ParsedCommand("rssi", args, confirm, token)

    if command == "/rptr":
        if not tokens or tokens[0].lower() not in ("on", "off"):
            return ParsedCommand("", {}, confirm, token, error="usage: /rptr on|off")
        verb = "repeater_on" if tokens[0].lower() == "on" else "repeater_off"
        return ParsedCommand(verb, {}, confirm, token)

    if command == "/power":
        if not tokens:
            return ParsedCommand("", {}, confirm, token, error="usage: /power <watts>")
        return ParsedCommand("set_power", {"watts": tokens[0]}, confirm, token)

    if command == "/disable":
        if not tokens or tokens[0].lower() not in ("on", "off"):
            return ParsedCommand("", {}, confirm, token, error="usage: /disable on|off")
        return ParsedCommand("station_disable", {"state": tokens[0].lower()}, confirm, token)

    return ParsedCommand("", {}, confirm, token, error=f"unknown command {command}")


def _slack_response(text: str, *, ephemeral: bool = True) -> dict[str, Any]:
    return {
        "response_type": "ephemeral" if ephemeral else "in_channel",
        "text": text,
    }


class SlackCommandService:
    """Transport-agnostic Slack command service (FastAPI + Bolt share this)."""

    def __init__(
        self,
        authz: AuthzEngine,
        commander_factory: Any,
        *,
        origin: str = "slack",
        timeout_for: Any = None,
    ) -> None:
        # commander_factory(site) -> Commander bound to that site's transport.
        # timeout_for(verb) -> per-verb await timeout (reset verbs need longer);
        # None falls back to the commander's own default.
        self._authz = authz
        self._commander_factory = commander_factory
        self._origin = origin
        self._timeout_for = timeout_for

    async def run(
        self,
        *,
        slack_user_id: str,
        site: str,
        command: str,
        text: str,
        source_ip: str | None = None,
    ) -> dict[str, Any]:
        """Run a slash command end-to-end and return a Slack response dict."""
        actor = actor_for_slack_user(slack_user_id)
        parsed = parse_slash_command(command, text)
        if parsed.error:
            return _slack_response(f":warning: {parsed.error}")

        decision = self._authz.authorize(
            actor=actor,
            site=site,
            verb=parsed.verb,
            args=parsed.args,
            confirm=parsed.confirm,
            token=parsed.token,
        )
        return await self._render(decision, parsed, actor, site, source_ip)

    async def _render(
        self,
        decision: Decision,
        parsed: ParsedCommand,
        actor: str,
        site: str,
        source_ip: str | None,
    ) -> dict[str, Any]:
        commander: Commander = self._commander_factory(site)

        if decision.needs_confirm:
            if decision.confirm_level == "double-confirm":
                ttl = decision.confirm_expires_in_s or 0
                return _slack_response(
                    f":lock: *{decision.verb}* on *{site}* needs double-confirm.\n"
                    f"Re-run within {ttl:.0f}s:\n"
                    f"`{_reconstruct(parsed, decision.confirm_token)}`"
                )
            # single confirm
            return _slack_response(
                f":warning: *{decision.verb}* on *{site}* needs confirmation.\n"
                f"Re-run: `{_reconstruct(parsed, None, add_confirm=True)}`"
            )

        if decision.denied:
            await commander.record_denial(decision, origin=self._origin, source_ip=source_ip)
            return _slack_response(
                f":no_entry: denied: {decision.message} (`{decision.reason}`)"
            )

        # allowed -> execute (reset-causing verbs get a longer await window)
        timeout_s = self._timeout_for(decision.verb) if self._timeout_for else None
        result: CmdResult = await commander.execute(
            decision,
            origin=self._origin,
            reason="slack",
            source_ip=source_ip,
            timeout_s=timeout_s,
        )
        return _slack_response(self._format_result(result), ephemeral=result.status != "ok")

    @staticmethod
    def _format_result(result: CmdResult) -> str:
        icon = {
            "ok": ":white_check_mark:",
            "denied": ":no_entry:",
            "error": ":x:",
            "timeout": ":hourglass:",
            "busy": ":hourglass_flowing_sand:",
            "rejected": ":no_entry_sign:",
        }.get(result.status, ":grey_question:")
        detail = result.detail or ""
        return (
            f"{icon} *{result.verb}* on *{result.site}*: `{result.status}` {detail}".strip()
        )


def _reconstruct(parsed: ParsedCommand, token: str | None, *, add_confirm: bool = False) -> str:
    """Rebuild the slash-command string the user should re-run for confirm."""
    # We only reconstruct the trailing confirm portion; the leading command and
    # args are best reproduced by the caller. This returns the suffix to append.
    if token:
        return f"... confirm {token}"
    if add_confirm:
        return "... confirm"
    return "... confirm"
