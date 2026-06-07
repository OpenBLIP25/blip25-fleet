"""Block Kit builders for the Quantar Fleet Slack app.

Pure functions: input dict/values -> Slack Block Kit JSON (lists of block dicts).
No I/O, no Slack client calls. Easy to unit-test offline.

The ``action_id`` / ``value`` conventions used by the confirm buttons are the
contract between :mod:`formatting` and :mod:`app`:

* single confirm  -> action_id ``confirm_single``  value = ConfirmPayload JSON
* double confirm  -> action_id ``confirm_double``  value = ConfirmPayload JSON
                     (carries the backend's one-shot token)
* cancel          -> action_id ``confirm_cancel``  value = ConfirmPayload JSON
"""

from __future__ import annotations

import json
from typing import Any

# action_ids dispatched by app.py
ACTION_CONFIRM_SINGLE = "confirm_single"
ACTION_CONFIRM_DOUBLE = "confirm_double"
ACTION_CONFIRM_CANCEL = "confirm_cancel"

Block = dict[str, Any]

# Severity -> emoji used in alert + status rendering.
_SEVERITY_EMOJI = {"critical": ":rotating_light:", "warning": ":warning:"}
_ALERT_KIND_LABEL = {
    "offline": "Station offline",
    "over_temp": "Over temperature",
    "under_voltage": "Under voltage",
    "alarm_active": "Alarm active",
    "station_disabled": "Station disabled",
}


def _section(text: str) -> Block:
    return {"type": "section", "text": {"type": "mrkdwn", "text": text}}


def _context(text: str) -> Block:
    return {"type": "context", "elements": [{"type": "mrkdwn", "text": text}]}


def _divider() -> Block:
    return {"type": "divider"}


def _header(text: str) -> Block:
    # header blocks are plain_text and capped at 150 chars by Slack.
    return {"type": "header", "text": {"type": "plain_text", "text": text[:150], "emoji": True}}


def _fmt(value: Any, suffix: str = "") -> str:
    """Render a possibly-null numeric/string field for a status card."""
    if value is None:
        return "_n/a_"
    return f"{value}{suffix}"


# --------------------------------------------------------------------------- #
# Generic ack / error / deny renderers
# --------------------------------------------------------------------------- #
def error_message(text: str) -> list[Block]:
    """A user-facing error (parse error, channel denial, backend transport)."""
    return [_section(f":no_entry: {text}")]


def working_message(site: str, verb: str) -> list[Block]:
    """Ephemeral "working…" placeholder while the backend processes a command."""
    return [_context(f":hourglass_flowing_sand: Submitting `{verb}` for *{site}*…")]


def denied_message(site: str, verb: str, detail: str) -> list[Block]:
    """Backend denied the command (authz/role/rate/site scope)."""
    body = detail.strip() or "Command denied by backend."
    return [_section(f":lock: *Denied* — `{verb}` on *{site}*\n>{body}")]


def backend_status_message(site: str, verb: str, status: str, detail: str) -> list[Block]:
    """Render a non-ok, non-denied backend outcome (error/timeout/busy/rejected)."""
    icon = {
        "error": ":x:",
        "timeout": ":hourglass:",
        "busy": ":no_entry_sign:",
        "rejected": ":warning:",
    }.get(status, ":grey_question:")
    body = detail.strip() or status
    return [_section(f"{icon} `{verb}` on *{site}* → *{status}*\n>{body}")]


# --------------------------------------------------------------------------- #
# Read-only result cards (status / rssi / alarms)
# --------------------------------------------------------------------------- #
def status_card(site: str, result: dict[str, Any], detail: str = "") -> list[Block]:
    """Render a station status snapshot (the ``status`` verb result).

    ``result`` is whatever the backend returned for the verb; we read the common
    SPEC §3.1 ``station`` shape but tolerate missing keys.
    """
    station = result.get("station", result) if isinstance(result, dict) else {}
    enabled = station.get("enabled")
    repeater = station.get("repeater")
    pa_on = station.get("pa_on")

    def _onoff(v: Any, on: str, off: str) -> str:
        if v is None:
            return "_n/a_"
        return on if v else off

    enabled_txt = _onoff(enabled, ":white_check_mark: yes", ":no_entry: no")
    repeater_txt = _onoff(repeater, ":satellite_antenna: ON", "OFF")
    pa_txt = _onoff(pa_on, "ON", "OFF")
    fields = [
        {"type": "mrkdwn", "text": f"*Enabled:*\n{enabled_txt}"},
        {"type": "mrkdwn", "text": f"*Repeater:*\n{repeater_txt}"},
        {"type": "mrkdwn", "text": f"*PA:*\n{pa_txt}"},
    ]
    blocks: list[Block] = [
        _header(f"Station status — {site}"),
        {"type": "section", "fields": fields},
    ]
    raw = station.get("status_raw")
    if raw:
        blocks.append(_context(f"STATION_STATUS raw: `{raw}`"))
    if detail:
        blocks.append(_context(detail))
    return blocks


def rssi_card(site: str, result: dict[str, Any], detail: str = "") -> list[Block]:
    """Render an RSSI reading."""
    rssi = None
    if isinstance(result, dict):
        rssi = result.get("rssi_dbm")
        if rssi is None and isinstance(result.get("rf"), dict):
            rssi = result["rf"].get("rssi_dbm")
    text = f"*{site}* RSSI: *{_fmt(rssi, ' dBm')}*"
    blocks: list[Block] = [_section(f":signal_strength: {text}")]
    if detail:
        blocks.append(_context(detail))
    return blocks


def alarms_card(site: str, result: dict[str, Any], detail: str = "") -> list[Block]:
    """Render the alarm report (``alarms`` verb result)."""
    active: list[str] = []
    if isinstance(result, dict):
        alarms = result.get("alarms", result)
        if isinstance(alarms, dict):
            active = list(alarms.get("active") or [])
        elif isinstance(result.get("active"), list):
            active = list(result["active"])
    if active:
        lines = "\n".join(f"• `{a}`" for a in active)
        body = f":rotating_light: *{site}* has {len(active)} active alarm(s):\n{lines}"
    else:
        body = f":white_check_mark: *{site}*: no active alarms."
    blocks: list[Block] = [_section(body)]
    if detail:
        blocks.append(_context(detail))
    return blocks


def ok_result_message(
    site: str, verb: str, detail: str, result: dict[str, Any] | None
) -> list[Block]:
    """Render a successful state-changing command result (rptr/power/disable/reset)."""
    body = detail.strip() or "Command completed."
    blocks: list[Block] = [_section(f":white_check_mark: `{verb}` on *{site}* → *ok*\n>{body}")]
    if result:
        pretty = ", ".join(f"{k}=`{v}`" for k, v in result.items())
        if pretty:
            blocks.append(_context(pretty))
    return blocks


# --------------------------------------------------------------------------- #
# Confirm dialogs (single + double)
# --------------------------------------------------------------------------- #
def _confirm_value(payload: dict[str, Any]) -> str:
    """Serialize a ConfirmPayload to a button ``value`` (Slack caps at 2000 chars)."""
    return json.dumps(payload, separators=(",", ":"))


def _args_summary(args: dict[str, Any]) -> str:
    if not args:
        return ""
    return " " + " ".join(f"{k}={v}" for k, v in args.items())


def single_confirm_dialog(
    *, site: str, verb: str, args: dict[str, Any], min_role: str, klass: str
) -> list[Block]:
    """Confirm dialog for a single-step (rf-affecting) command.

    Includes a Confirm + Cancel button. The button ``value`` carries the
    ConfirmPayload that app.py re-submits with ``confirm=true``.
    """
    payload = {"site": site, "verb": verb, "args": args, "level": "single"}
    summary = f"`{verb}`{_args_summary(args)} on *{site}*"
    return [
        _section(
            f":warning: *Confirm RF-affecting command*\n{summary}\n"
            f"_Class:_ `{klass}`  _Min role:_ `{min_role}`\n"
            "This changes the live transmit path. Press *Confirm* to proceed."
        ),
        {
            "type": "actions",
            "elements": [
                {
                    "type": "button",
                    "style": "primary",
                    "text": {"type": "plain_text", "text": "Confirm", "emoji": True},
                    "action_id": ACTION_CONFIRM_SINGLE,
                    "value": _confirm_value(payload),
                },
                {
                    "type": "button",
                    "text": {"type": "plain_text", "text": "Cancel", "emoji": True},
                    "action_id": ACTION_CONFIRM_CANCEL,
                    "value": _confirm_value(payload),
                },
            ],
        },
    ]


def double_confirm_dialog(
    *,
    site: str,
    verb: str,
    args: dict[str, Any],
    token: str,
    min_role: str,
    klass: str,
    expires_at: str | float | None = None,
) -> list[Block]:
    """Second-step confirm dialog for a reset-causing command.

    The backend has already issued a one-shot ``token`` bound to
    (actor, site, verb, args). The Confirm button re-submits with that exact
    token; the backend consumes it on use.
    """
    payload = {
        "site": site,
        "verb": verb,
        "args": args,
        "level": "double",
        "token": token,
    }
    summary = f"`{verb}`{_args_summary(args)} on *{site}*"
    if expires_at is None:
        expiry = ""
    elif isinstance(expires_at, (int, float)):
        expiry = f"\n_Token expires in:_ {expires_at:.0f}s"
    else:
        expiry = f"\n_Token expires:_ {expires_at}"
    return [
        _section(
            f":rotating_light: *DANGER — reset-causing command*\n{summary}\n"
            f"_Class:_ `{klass}`  _Min role:_ `{min_role}`\n"
            "This takes the station *OFF AIR* (deferred reset). "
            "Press *Confirm reset* to proceed — this is a one-shot token."
            f"{expiry}"
        ),
        {
            "type": "actions",
            "elements": [
                {
                    "type": "button",
                    "style": "danger",
                    "text": {"type": "plain_text", "text": "Confirm reset", "emoji": True},
                    "action_id": ACTION_CONFIRM_DOUBLE,
                    "value": _confirm_value(payload),
                },
                {
                    "type": "button",
                    "text": {"type": "plain_text", "text": "Cancel", "emoji": True},
                    "action_id": ACTION_CONFIRM_CANCEL,
                    "value": _confirm_value(payload),
                },
            ],
        },
    ]


def cancelled_message(site: str, verb: str) -> list[Block]:
    return [_section(f":wastebasket: Cancelled `{verb}` on *{site}*.")]


# --------------------------------------------------------------------------- #
# Alert messages (consumed by alerts.py / pushed by the backend)
# --------------------------------------------------------------------------- #
def alert_message(alert: dict[str, Any]) -> list[Block]:
    """Render a SPEC §3.3 alert payload into Block Kit.

    Handles ``active:true`` (trip) and ``active:false`` (clear) for every
    ``kind``. Offline/online and in-use notices are derived by alerts.py and
    passed in via this same shape (kind=offline / in_use).
    """
    kind = str(alert.get("kind", "unknown"))
    site = str(alert.get("site", "?"))
    severity = str(alert.get("severity", "warning"))
    active = bool(alert.get("active", True))
    message = str(alert.get("message", "")).strip()
    value = alert.get("value")
    threshold = alert.get("threshold")
    label = _ALERT_KIND_LABEL.get(kind, kind.replace("_", " ").title())

    if not active:
        body = f":white_check_mark: *CLEARED* — {label} on *{site}*"
        if message:
            body += f"\n>{message}"
        return [_section(body)]

    emoji = _SEVERITY_EMOJI.get(severity, ":warning:")
    body = f"{emoji} *{severity.upper()}* — {label} on *{site}*"
    if message:
        body += f"\n>{message}"
    blocks: list[Block] = [_section(body)]
    if value is not None or threshold is not None:
        blocks.append(_context(f"value={_fmt(value)} threshold={_fmt(threshold)}"))
    return blocks


def in_use_message(site: str, active: bool) -> list[Block]:
    """Render the idle↔active "repeater in use" notice (derived from events)."""
    if active:
        return [
            _section(
                f":satellite_antenna: *{site}* repeater is now *in use* (RX busy / repeating)."
            )
        ]
    return [_context(f":mute: *{site}* repeater idle.")]
