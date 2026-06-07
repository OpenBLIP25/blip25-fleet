"""Authz store — maps an actor identity to a role + allowed sites.

The store is loaded from a YAML file (see ``config/actors.example.yaml``). It is
the *only* place a role is assigned to an actor. There is **no implicit role**:
an actor not present in the store is unknown and every command is denied
(fail-closed, per security_model.md).

No file is read at import time — call :func:`load_actor_store`.
"""

from __future__ import annotations

from pathlib import Path

import yaml
from pydantic import BaseModel, ConfigDict, Field


class ActorEntry(BaseModel):
    """One actor's role + site scope."""

    model_config = ConfigDict(extra="ignore")

    role: str
    # Sites this actor may target. The literal "*" means all sites.
    sites: list[str] = Field(default_factory=list)
    display: str | None = None

    def may_target(self, site: str) -> bool:
        """Site-scope check. ``["*"]`` grants all sites; empty grants none."""
        return "*" in self.sites or site in self.sites


class ActorStore(BaseModel):
    """In-memory actor -> entry map."""

    model_config = ConfigDict(frozen=False)

    actors: dict[str, ActorEntry] = Field(default_factory=dict)

    def lookup(self, actor: str) -> ActorEntry | None:
        """Return the entry for ``actor`` or ``None`` if unknown (deny)."""
        return self.actors.get(actor)


def load_actor_store(path: str | Path) -> ActorStore:
    """Read + validate the actor store. Raises on a malformed file.

    Fail-closed: a missing/empty file yields an empty store (everyone denied),
    but a *malformed* file raises so the operator notices.
    """
    p = Path(path)
    if not p.is_file():
        # An absent store denies everyone, which is the safe default. We do not
        # silently invent actors.
        return ActorStore(actors={})

    raw = yaml.safe_load(p.read_text(encoding="utf-8"))
    if raw is None:
        return ActorStore(actors={})
    if not isinstance(raw, dict):
        raise ValueError(f"actor store at {p} did not parse to a mapping")

    entries_in = raw.get("actors")
    if entries_in is None:
        # Allow a top-level mapping of id -> entry too.
        entries_in = raw
    if not isinstance(entries_in, dict):
        raise ValueError(f"actor store at {p} has no 'actors' mapping")

    actors: dict[str, ActorEntry] = {}
    for actor_id, spec in entries_in.items():
        if not isinstance(spec, dict):
            raise ValueError(f"actor {actor_id!r} entry is not a mapping")
        actors[str(actor_id)] = ActorEntry(**spec)
    return ActorStore(actors=actors)
