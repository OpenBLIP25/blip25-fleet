"""Slash-command parsing and client-side validation.

This is *presentation-side* validation only — friendly error messages and confirm
gating. The backend re-validates args against verbs.yaml and is authoritative.
"""

from __future__ import annotations

import re
from dataclasses import dataclass, field

from .verbs import VerbCatalog

# <site> slug per SPEC §2: lowercase [a-z0-9-]+
_SITE_RE = re.compile(r"^[a-z0-9-]+$")

# Map each slash command to a (verb, parser) pair. The parser turns the trailing
# free-text into the verb args, or raises ParseError with a usage hint.
SLASH_TO_VERB: dict[str, str] = {
    "/status": "status",
    "/rssi": "rssi",
    "/alarms": "alarms",
    "/rptr": None,  # resolved to repeater_on / repeater_off from the arg
    "/power": "set_power",
    "/disable": "station_disable",
    "/reset": "reset",
}


class ParseError(ValueError):
    """Raised when a slash command cannot be parsed; message is user-facing."""


@dataclass(slots=True)
class ParsedCommand:
    """A parsed, client-side-validated command ready to forward to the backend."""

    slash: str
    site: str
    verb: str
    args: dict[str, object] = field(default_factory=dict)


def _require_site(slash: str, tokens: list[str], usage: str) -> str:
    if not tokens:
        raise ParseError(usage)
    site = tokens[0].strip().lower()
    if not _SITE_RE.match(site):
        raise ParseError(f"`{site}` is not a valid site slug (expected `[a-z0-9-]+`).")
    return site


def _parse_int(name: str, raw: str) -> int:
    try:
        return int(raw)
    except ValueError as exc:
        raise ParseError(f"`{name}` must be an integer, got `{raw}`.") from exc


def parse_command(slash: str, text: str, catalog: VerbCatalog) -> ParsedCommand:
    """Parse ``/<slash> <text>`` into a :class:`ParsedCommand`.

    Validates the site slug and arg shapes against the verb's declared schema so
    obvious mistakes are caught before a backend round-trip. Raises
    :class:`ParseError` (user-facing message) on any problem.
    """
    slash = slash if slash.startswith("/") else f"/{slash}"
    if slash not in SLASH_TO_VERB:
        raise ParseError(f"Unknown command `{slash}`.")

    tokens = text.split()

    if slash == "/status":
        site = _require_site(slash, tokens, "Usage: `/status <site>`")
        return ParsedCommand(slash, site, "status", {})

    if slash == "/rssi":
        site = _require_site(slash, tokens, "Usage: `/rssi <site> [samples] [dwell]`")
        args: dict[str, object] = {}
        if len(tokens) >= 2:
            samples = _parse_int("samples", tokens[1])
            args["samples"] = _clamp_int("samples", samples, catalog, "rssi")
        if len(tokens) >= 3:
            dwell = _parse_int("dwell", tokens[2])
            args["dwell"] = _clamp_int("dwell", dwell, catalog, "rssi")
        return ParsedCommand(slash, site, "rssi", args)

    if slash == "/alarms":
        site = _require_site(slash, tokens, "Usage: `/alarms <site>`")
        return ParsedCommand(slash, site, "alarms", {})

    if slash == "/rptr":
        usage = "Usage: `/rptr <site> on|off`"
        site = _require_site(slash, tokens, usage)
        if len(tokens) < 2:
            raise ParseError(usage)
        state = tokens[1].strip().lower()
        if state not in ("on", "off"):
            raise ParseError(usage)
        verb = "repeater_on" if state == "on" else "repeater_off"
        return ParsedCommand(slash, site, verb, {})

    if slash == "/power":
        usage = "Usage: `/power <site> <watts>`"
        site = _require_site(slash, tokens, usage)
        if len(tokens) < 2:
            raise ParseError(usage)
        watts = _parse_int("watts", tokens[1])
        watts = _clamp_int("watts", watts, catalog, "set_power", reject_out_of_range=True)
        return ParsedCommand(slash, site, "set_power", {"watts": watts})

    if slash == "/disable":
        usage = "Usage: `/disable <site> on|off`"
        site = _require_site(slash, tokens, usage)
        if len(tokens) < 2:
            raise ParseError(usage)
        state = tokens[1].strip().lower()
        if state not in ("on", "off"):
            raise ParseError(usage)
        return ParsedCommand(slash, site, "station_disable", {"state": state})

    if slash == "/reset":
        site = _require_site(slash, tokens, "Usage: `/reset <site>`")
        return ParsedCommand(slash, site, "reset", {})

    raise ParseError(f"Unhandled command `{slash}`.")  # pragma: no cover


def _clamp_int(
    name: str,
    value: int,
    catalog: VerbCatalog,
    verb_name: str,
    *,
    reject_out_of_range: bool = False,
) -> int:
    """Validate an int arg against the verb's declared min/max.

    For optional read-only knobs (rssi) we clamp silently. For rf-affecting args
    (set_power watts) we reject out-of-range to avoid surprising the operator.
    """
    verb = catalog.get(verb_name)
    spec = verb.args.get(name) if verb else None
    if spec is None:
        return value
    lo, hi = spec.min, spec.max
    if reject_out_of_range:
        if lo is not None and value < lo:
            raise ParseError(f"`{name}` must be >= {lo} (got {value}).")
        if hi is not None and value > hi:
            raise ParseError(f"`{name}` must be <= {hi} (got {value}).")
        return value
    if lo is not None:
        value = max(lo, value)
    if hi is not None:
        value = min(hi, value)
    return value
