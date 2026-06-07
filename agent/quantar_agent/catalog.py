"""Verb allowlist — the agent-side enforcement of ``catalog/verbs.yaml``.

This is defense in depth (SPEC §4, security_model.md §5): the agent re-validates
every command against the *same* allowlist the backend used, and **only ever
sends a command string rendered from a verb's template** — there is no raw
passthrough, anywhere.

Loading and validation are pure functions over a parsed YAML document; nothing
here performs I/O beyond :func:`load_catalog` reading the YAML file on demand.
"""

from __future__ import annotations

from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

import yaml


class CatalogError(Exception):
    """Raised when the catalog file is malformed."""


class ArgError(ValueError):
    """Raised when command args fail the verb's arg schema (-> status=denied)."""


@dataclass(frozen=True)
class ArgSpec:
    """A single argument's schema from ``verbs.yaml``."""

    name: str
    type: str  # "int" | "enum"
    default: Any | None = None
    min: int | None = None
    max: int | None = None
    values: tuple[str, ...] | None = None
    transform: str | None = None  # e.g. "upper"

    def coerce(self, raw: Any) -> Any:
        """Validate + coerce a single supplied value, applying transforms."""
        if self.type == "int":
            if isinstance(raw, bool) or not isinstance(raw, int):
                # Accept numeric strings, reject floats/bools.
                try:
                    raw = int(str(raw))
                except (TypeError, ValueError) as exc:
                    raise ArgError(f"arg {self.name!r} must be an int") from exc
            if self.min is not None and raw < self.min:
                raise ArgError(f"arg {self.name!r}={raw} below min {self.min}")
            if self.max is not None and raw > self.max:
                raise ArgError(f"arg {self.name!r}={raw} above max {self.max}")
            return raw
        if self.type == "enum":
            val = str(raw)
            if self.transform == "upper":
                val = val.upper()
            allowed = self.values or ()
            # The verbs.yaml enum values are lowercase; compare case-insensitively
            # then emit the transformed (rendered) form.
            lowered = {v.lower() for v in allowed}
            if val.lower() not in lowered:
                raise ArgError(
                    f"arg {self.name!r}={raw!r} not in {sorted(allowed)}"
                )
            return val
        raise CatalogError(f"unsupported arg type {self.type!r}")


@dataclass(frozen=True)
class Verb:
    """One allowlisted verb."""

    name: str
    klass: str
    summary: str
    command: str  # template with {placeholders}
    prompt: str
    args: dict[str, ArgSpec]
    min_role: str
    danger: str
    rate_limit_per_min: int
    decode: str | None = None
    readback: str | None = None
    deferred_reset_s: float | None = None
    reset_recovery: bool = False

    @property
    def is_reset_causing(self) -> bool:
        return self.klass == "reset-causing"


@dataclass(frozen=True)
class Catalog:
    """Parsed ``verbs.yaml``: the version + the verb map + defaults."""

    version: int
    verbs: dict[str, Verb]
    cmd_ttl_s: int
    actor_rate_limit_per_min: int = 20
    dangerous_token_ttl_s: int = 120
    roles: dict[str, int] = field(default_factory=dict)

    # -- allowlist surface --------------------------------------------------- #
    def is_allowed(self, verb: str) -> bool:
        """True iff ``verb`` is a named verb in the allowlist."""
        return verb in self.verbs

    def get(self, verb: str) -> Verb:
        try:
            return self.verbs[verb]
        except KeyError as exc:
            raise ArgError(f"unknown verb {verb!r}") from exc

    def validate_args(self, verb: str, args: dict[str, Any] | None) -> dict[str, Any]:
        """Validate + coerce supplied args against the verb schema.

        Returns the fully-resolved arg dict (defaults filled, transforms applied).
        Raises :class:`ArgError` on any type/range/enum violation or unknown arg.
        """
        v = self.get(verb)
        supplied = dict(args or {})
        unknown = set(supplied) - set(v.args)
        if unknown:
            raise ArgError(f"verb {verb!r} got unknown args {sorted(unknown)}")

        resolved: dict[str, Any] = {}
        for name, spec in v.args.items():
            if name in supplied:
                resolved[name] = spec.coerce(supplied[name])
            elif spec.default is not None:
                resolved[name] = spec.coerce(spec.default)
            else:
                raise ArgError(f"verb {verb!r} missing required arg {name!r}")
        return resolved

    def render_command(self, verb: str, args: dict[str, Any] | None) -> str:
        """Render the exact command string to send to the station.

        Always validates args first, so callers cannot bypass the schema.
        """
        v = self.get(verb)
        resolved = self.validate_args(verb, args)
        try:
            return v.command.format(**resolved)
        except KeyError as exc:  # template placeholder with no matching arg
            raise CatalogError(
                f"verb {verb!r} template {v.command!r} missing arg {exc}"
            ) from exc


# --------------------------------------------------------------------------- #
# Loading                                                                     #
# --------------------------------------------------------------------------- #
def _yaml_scalar_to_str(v: Any) -> str:
    """Normalise a YAML scalar back to its source token.

    YAML 1.1 (PyYAML) parses bare ``on``/``off``/``yes``/``no`` as booleans, so
    an enum like ``values: [on, off]`` arrives as ``[True, False]``. Map those
    back to the lowercase keyword the command template expects.
    """
    if v is True:
        return "on"
    if v is False:
        return "off"
    return str(v)


def _parse_arg(name: str, raw: dict[str, Any]) -> ArgSpec:
    values = raw.get("values")
    return ArgSpec(
        name=name,
        type=str(raw["type"]),
        default=raw.get("default"),
        min=raw.get("min"),
        max=raw.get("max"),
        values=tuple(_yaml_scalar_to_str(v) for v in values) if values else None,
        transform=raw.get("transform"),
    )


def _parse_verb(name: str, raw: dict[str, Any]) -> Verb:
    args = {an: _parse_arg(an, av) for an, av in (raw.get("args") or {}).items()}
    return Verb(
        name=name,
        klass=str(raw["klass"]),
        summary=str(raw.get("summary", "")).strip(),
        command=str(raw["command"]),
        prompt=str(raw.get("prompt", "RSS")),
        args=args,
        min_role=str(raw["min_role"]),
        danger=str(raw.get("danger", "none")),
        rate_limit_per_min=int(raw.get("rate_limit_per_min", 0)),
        decode=raw.get("decode"),
        readback=raw.get("readback"),
        deferred_reset_s=(
            float(raw["deferred_reset_s"]) if "deferred_reset_s" in raw else None
        ),
        reset_recovery=bool(raw.get("reset_recovery", False)),
    )


def parse_catalog(doc: dict[str, Any]) -> Catalog:
    """Parse an already-loaded YAML document into a :class:`Catalog`."""
    if "version" not in doc or "verbs" not in doc:
        raise CatalogError("verbs.yaml must have 'version' and 'verbs'")
    defaults = doc.get("defaults") or {}
    verbs = {n: _parse_verb(n, v) for n, v in doc["verbs"].items()}
    return Catalog(
        version=int(doc["version"]),
        verbs=verbs,
        cmd_ttl_s=int(defaults.get("cmd_ttl_s", 30)),
        actor_rate_limit_per_min=int(defaults.get("actor_rate_limit_per_min", 20)),
        dangerous_token_ttl_s=int(defaults.get("dangerous_token_ttl_s", 120)),
        roles={k: int(v) for k, v in (doc.get("roles") or {}).items()},
    )


# Default location: fleet/catalog/verbs.yaml (two dirs up from agent/).
DEFAULT_CATALOG_PATH = (
    Path(__file__).resolve().parents[2] / "catalog" / "verbs.yaml"
)


def load_catalog(path: str | Path | None = None) -> Catalog:
    """Load and parse ``verbs.yaml`` from ``path`` (default: the repo catalog)."""
    p = Path(path) if path is not None else DEFAULT_CATALOG_PATH
    if not p.exists():
        raise CatalogError(f"verbs.yaml not found at {p}")
    with p.open("r", encoding="utf-8") as fh:
        doc = yaml.safe_load(fh)
    if not isinstance(doc, dict):
        raise CatalogError(f"verbs.yaml at {p} is not a mapping")
    return parse_catalog(doc)
