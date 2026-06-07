"""Verb allowlist loader — the single source of truth for authz decisions.

Loads ``catalog/verbs.yaml`` (the shared safety contract) and exposes a typed,
read-only view: roles + ranks, per-verb ``min_role`` / ``danger`` / arg schema /
rate limits, and the global defaults. The backend, agent and Slack app all load
the *same* file; the ``version`` is echoed into every audit row and ``cmd``.

This module does NOT read the file at import time — call :func:`load_catalog`.
"""

from __future__ import annotations

from pathlib import Path
from typing import Any, Literal

import yaml
from pydantic import BaseModel, ConfigDict, Field, ValidationError, field_validator


def _yaml_token_str(x: Any) -> str:
    """Render a YAML-parsed enum token back to its source string.

    PyYAML turns bare ``on``/``off``/``yes``/``no`` into Python booleans. The
    verb allowlist intends them as the literal lowercase tokens (which the agent
    then transforms, e.g. to ``ON``). Map booleans back to the canonical token.
    """
    if isinstance(x, bool):
        return "on" if x else "off"
    return str(x)


DangerLevel = Literal["none", "confirm", "double-confirm"]
VerbKlass = Literal["read-only", "rf-affecting", "reset-causing"]
ArgType = Literal["int", "enum"]


class ArgSpec(BaseModel):
    """Schema for a single verb argument (from verbs.yaml ``args``)."""

    model_config = ConfigDict(extra="ignore")

    type: ArgType
    default: Any | None = None
    min: int | None = None
    max: int | None = None
    values: list[str] | None = None
    transform: Literal["upper", "lower"] | None = None

    @field_validator("values", mode="before")
    @classmethod
    def _coerce_values(cls, v: Any) -> Any:
        # YAML parses bare `on`/`off`/`yes`/`no` as booleans; the verb allowlist
        # writes enum members like `[on, off]`. Coerce every member to its
        # string form so the schema is faithful to the YAML author's intent.
        if v is None:
            return v
        if isinstance(v, list):
            return [_yaml_token_str(x) for x in v]
        return v


class VerbSpec(BaseModel):
    """A single verb definition."""

    model_config = ConfigDict(extra="ignore")

    name: str
    klass: VerbKlass
    summary: str = ""
    command: str
    prompt: str = "RSS"
    args: dict[str, ArgSpec] = Field(default_factory=dict)
    min_role: str
    danger: DangerLevel
    rate_limit_per_min: int
    decode: str | None = None
    readback: str | None = None
    deferred_reset_s: int | None = None
    reset_recovery: bool = False

    @property
    def is_reset_causing(self) -> bool:
        return self.klass == "reset-causing"

    @property
    def is_read_only(self) -> bool:
        return self.klass == "read-only"


class Defaults(BaseModel):
    model_config = ConfigDict(extra="ignore")

    actor_rate_limit_per_min: int = 20
    cmd_ttl_s: int = 30
    dangerous_token_ttl_s: int = 120


class Catalog(BaseModel):
    """Parsed, validated verbs.yaml. Treat as immutable after load."""

    model_config = ConfigDict(frozen=False)

    version: int
    roles: dict[str, int]
    defaults: Defaults
    verbs: dict[str, VerbSpec]

    # -- role helpers ----------------------------------------------------
    def role_rank(self, role: str | None) -> int | None:
        """Rank for a role name, or ``None`` if the role is unknown."""
        if role is None:
            return None
        return self.roles.get(role)

    def get_verb(self, verb: str) -> VerbSpec | None:
        return self.verbs.get(verb)

    def role_satisfies(self, role: str | None, verb: VerbSpec) -> bool:
        """True iff ``role`` rank >= verb.min_role rank. Fail-closed on unknown."""
        actor_rank = self.role_rank(role)
        need_rank = self.role_rank(verb.min_role)
        if actor_rank is None or need_rank is None:
            return False
        return actor_rank >= need_rank


def load_catalog(path: str | Path) -> Catalog:
    """Read + validate verbs.yaml. Raises on malformed / missing file.

    Fail-closed: any parse/validation error propagates so the service refuses to
    start with a bad safety contract rather than running with a degraded one.
    """
    p = Path(path)
    raw = yaml.safe_load(p.read_text(encoding="utf-8"))
    if not isinstance(raw, dict):
        raise ValueError(f"verbs.yaml at {p} did not parse to a mapping")

    verbs_in: dict[str, Any] = raw.get("verbs") or {}
    verbs: dict[str, VerbSpec] = {}
    for name, spec in verbs_in.items():
        merged = {"name": name, **(spec or {})}
        try:
            verbs[name] = VerbSpec(**merged)
        except ValidationError as exc:  # pragma: no cover - defensive
            raise ValueError(f"verb {name!r} failed validation: {exc}") from exc

    try:
        cat = Catalog(
            version=int(raw["version"]),
            roles={str(k): int(v) for k, v in (raw.get("roles") or {}).items()},
            defaults=Defaults(**(raw.get("defaults") or {})),
            verbs=verbs,
        )
    except (KeyError, ValidationError) as exc:
        raise ValueError(f"verbs.yaml at {p} is invalid: {exc}") from exc

    if not cat.roles:
        raise ValueError("verbs.yaml defines no roles")
    if not cat.verbs:
        raise ValueError("verbs.yaml defines no verbs")
    # Every verb's min_role must reference a defined role.
    for v in cat.verbs.values():
        if v.min_role not in cat.roles:
            raise ValueError(f"verb {v.name!r} has unknown min_role {v.min_role!r}")
    return cat
