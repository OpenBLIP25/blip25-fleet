"""Fleet alerts → Slack.

Design decision (see slack/README.md): the **backend** is the single writer of
the ``quantar/<site>/alert`` retained latches (SPEC §3.3) and the single MQTT
subscriber. Having the Slack app *also* subscribe to MQTT would create duplicate
alerting and a second cert/ACL principal for no benefit. So this module is a
**formatting + dispatch helper that the backend imports** (or calls over the
backend's own Slack webhook): given a SPEC §3.3 alert payload it posts a rendered
message to the configured alert channel.

It is deliberately:
  * idempotent-friendly — the backend owns the trip/clear edge logic; we just
    render whatever ``active`` it tells us, so we never double-fire.
  * import-side-effect free — no Slack client is created until ``AlertDispatcher``
    is constructed and a method is called.

Three alert sources requested in the brief are all handled through the single
``post_alert`` entrypoint, because the backend rules engine already normalizes
them to the §3.3 shape:
  * idle→active "repeater in use"  -> kind="in_use", active=true/false
  * temp/voltage/alarm thresholds  -> kind=over_temp/under_voltage/alarm_active
  * offline (LWT)                  -> kind="offline"
"""

from __future__ import annotations

from typing import Any, Protocol

from . import formatting


class SlackPoster(Protocol):
    """Minimal async surface we need from a Slack WebClient (chat.postMessage)."""

    async def chat_postMessage(self, **kwargs: Any) -> Any: ...  # noqa: N802


def render_alert(alert: dict[str, Any]) -> list[dict[str, Any]]:
    """Render any §3.3 alert (or the derived ``in_use`` kind) to Block Kit.

    Exposed as a pure function so the backend can render without a Slack client
    (e.g. when it posts via an incoming-webhook URL instead of the bot token).
    """
    if alert.get("kind") == "in_use":
        site = str(alert.get("site", "?"))
        return formatting.in_use_message(site, bool(alert.get("active", True)))
    return formatting.alert_message(alert)


def fallback_text(alert: dict[str, Any]) -> str:
    """Plain-text fallback / notification text for the alert (no Block Kit)."""
    site = alert.get("site", "?")
    kind = alert.get("kind", "alert")
    active = bool(alert.get("active", True))
    state = "active" if active else "cleared"
    msg = str(alert.get("message", "")).strip()
    base = f"[{site}] {kind} {state}"
    return f"{base}: {msg}" if msg else base


class AlertDispatcher:
    """Posts rendered alerts to the alert channel via a Slack WebClient.

    Construct with the bot's async ``WebClient`` and the alert channel id. The
    backend (or alerts ingest loop) calls :meth:`post_alert` per normalized §3.3
    alert. No edge/latch logic lives here — the backend owns that.
    """

    def __init__(self, client: SlackPoster, alert_channel: str) -> None:
        self._client = client
        self._alert_channel = alert_channel

    async def post_alert(self, alert: dict[str, Any]) -> None:
        """Render and post one normalized alert payload to the alert channel."""
        blocks = render_alert(alert)
        await self._client.chat_postMessage(
            channel=self._alert_channel,
            blocks=blocks,
            text=fallback_text(alert),
            unfurl_links=False,
            unfurl_media=False,
        )
