"""Read-only loader for the shared verb allowlist (``catalog/verbs.yaml``).

The Slack app loads the SAME allowlist as the agent + backend, but only to drive
presentation: which verbs exist, their danger level (none / confirm /
double-confirm), arg schema (for client-side parsing hints), and the min role
shown in confirm dialogs. The backend remains the authoritative authz point;
this loader never authorizes anything.
"""

from __future__ import annotations

import os
from functools import lru_cache
from pathlib import Path
from typing import Any, Literal

import yaml
from pydantic import BaseModel, Field, field_validator

DangerLevel = Literal["none", "confirm", "double-confirm"]
VerbClass = Literal["read-only", "rf-affecting", "reset-causing"]


class VerbArg(BaseModel):
    """A single argument spec as declared in verbs.yaml."""

    type: str
    default: Any | None = None
    min: int | None = None
    max: int | None = None
    values: list[str] | None = None
    transform: str | None = None

    @field_validator("values", mode="before")
    @classmethod
    def _stringify_values(cls, value: object) -> list[str] | None:
        # YAML parses unquoted enum members like `[on, off]` as booleans;
        # normalize every enum member to a lowercase string.
        if value is None:
            return None
        return [str(v).lower() for v in value]  # type: ignore[union-attr]


class Verb(BaseModel):
    """A single verb entry from the allowlist (presentation-relevant subset)."""

    name: str
    klass: VerbClass = Field(alias="klass")
    summary: str = ""
    args: dict[str, VerbArg] = Field(default_factory=dict)
    min_role: str = "viewer"
    danger: DangerLevel = "none"
    rate_limit_per_min: int | None = None

    model_config = {"populate_by_name": True}

    @property
    def needs_confirm(self) -> bool:
        return self.danger in ("confirm", "double-confirm")

    @property
    def needs_double_confirm(self) -> bool:
        return self.danger == "double-confirm"


class VerbCatalog(BaseModel):
    """Parsed verbs.yaml: version, role ranks, and verbs by name."""

    version: int
    roles: dict[str, int] = Field(default_factory=dict)
    dangerous_token_ttl_s: int = 120
    verbs: dict[str, Verb] = Field(default_factory=dict)

    def get(self, verb: str) -> Verb | None:
        return self.verbs.get(verb)

    def role_rank(self, role: str) -> int:
        return self.roles.get(role, 0)


def _resolve_path(path: str) -> Path:
    """Resolve a verbs.yaml path relative to this file when not absolute."""
    p = Path(path)
    if p.is_absolute():
        return p
    # Relative paths are resolved against the slack/ package parent so the
    # default ``../catalog/verbs.yaml`` works regardless of CWD.
    here = Path(__file__).resolve().parent.parent  # slack/
    return (here / p).resolve()


def load_catalog(path: str | None = None) -> VerbCatalog:
    """Load and parse the verb allowlist. Side-effecting (reads a file) by design.

    Resolution order: explicit ``path`` arg → ``QUANTAR_SLACK_VERBS_YAML_PATH``
    env → the packaged default ``../catalog/verbs.yaml``.
    """
    raw_path = path or os.environ.get("QUANTAR_SLACK_VERBS_YAML_PATH") or "../catalog/verbs.yaml"
    resolved = _resolve_path(raw_path)
    data = yaml.safe_load(resolved.read_text(encoding="utf-8"))

    verbs: dict[str, Verb] = {}
    for name, spec in (data.get("verbs") or {}).items():
        verbs[name] = Verb.model_validate({"name": name, **spec})

    defaults = data.get("defaults") or {}
    return VerbCatalog(
        version=int(data["version"]),
        roles=data.get("roles") or {},
        dangerous_token_ttl_s=int(defaults.get("dangerous_token_ttl_s", 120)),
        verbs=verbs,
    )


@lru_cache(maxsize=1)
def get_catalog() -> VerbCatalog:
    """Cached catalog load. Call inside handlers, not at import."""
    return load_catalog()
