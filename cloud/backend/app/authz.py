"""Authorization core — the safety-critical heart of the backend.

``authorize(...)`` turns an authenticated *actor* + *site* + *verb* + *args*
into a :class:`Decision`. It performs the steps from ``docs/security_model.md``
§3, **in order, aborting on the first failure** (fail-closed):

1. actor -> role lookup (unknown actor => denied; NO implicit role)
2. role gate (role.rank >= verb.min_role.rank)
3. site scope (actor permitted for the site)
4. arg validation (type / range / enum, with verb-defined transforms/defaults)
5. rate limit: per-actor token bucket AND per-(actor,verb) token bucket, plus a
   per-site cooldown for reset-causing verbs
6. danger gate: ``confirm`` (single) / ``double-confirm`` (server-issued,
   single-use token bound to actor+site+verb+args, TTL from verbs.yaml,
   consumed on use)

The module is pure-ish and unit-testable: the clock, the token-bucket store and
the confirm-token store are all injected. It performs NO I/O — the caller
(``commander``) is responsible for audit writes and publishing.
"""

from __future__ import annotations

import hmac
import json
import secrets
import time
from collections.abc import Callable
from dataclasses import dataclass, field
from typing import Any

from .actors import ActorStore
from .catalog import ArgSpec, Catalog, VerbSpec

Clock = Callable[[], float]


# ---------------------------------------------------------------------------
# Decision result
# ---------------------------------------------------------------------------


@dataclass(slots=True)
class Decision:
    """Outcome of :func:`authorize`.

    Exactly one of the terminal states is true:

    * ``allowed`` — caller may publish the cmd. ``norm_args`` are validated.
    * ``needs_confirm`` — a double-confirm token was issued (``confirm_token``);
      the caller must resubmit. (Single-step ``confirm`` is handled inline: a
      missing ``confirm=true`` for a ``confirm`` verb also surfaces here with
      ``confirm_token=None``.)
    * neither => denied; ``reason`` is the machine code, ``message`` human text.
    """

    allowed: bool
    actor: str
    site: str
    verb: str
    norm_args: dict[str, Any] = field(default_factory=dict)
    role: str | None = None
    confirm_level: str = "none"
    needs_confirm: bool = False
    confirm_token: str | None = None
    confirm_expires_in_s: float | None = None
    reason: str | None = None  # machine code, e.g. "rate_limited"
    message: str | None = None  # human-readable
    token_id: str | None = None  # token consumed for this decision (audit)

    @property
    def denied(self) -> bool:
        return not self.allowed and not self.needs_confirm


# ---------------------------------------------------------------------------
# Rate limiting — token buckets (injected store, injected clock)
# ---------------------------------------------------------------------------


@dataclass(slots=True)
class _Bucket:
    tokens: float
    last: float


class TokenBucketStore:
    """In-memory token-bucket store keyed by an opaque string.

    A bucket refills at ``rate_per_min/60`` tokens/sec up to ``capacity``. Each
    allowed action consumes one token. Empty bucket => denied. The clock is
    injected so tests are deterministic.
    """

    def __init__(self, clock: Clock | None = None) -> None:
        self._clock: Clock = clock or time.monotonic
        self._buckets: dict[str, _Bucket] = {}

    def _refill(self, b: _Bucket, capacity: float, rate_per_sec: float, now: float) -> None:
        elapsed = max(0.0, now - b.last)
        b.tokens = min(capacity, b.tokens + elapsed * rate_per_sec)
        b.last = now

    def allow(self, key: str, rate_per_min: int) -> bool:
        """Try to consume one token from bucket ``key`` sized ``rate_per_min``.

        Returns True (and consumes) if a token was available, else False and
        consumes nothing. ``rate_per_min <= 0`` denies unconditionally.
        """
        if rate_per_min <= 0:
            return False
        now = self._clock()
        capacity = float(rate_per_min)
        rate_per_sec = rate_per_min / 60.0
        b = self._buckets.get(key)
        if b is None:
            b = _Bucket(tokens=capacity, last=now)
            self._buckets[key] = b
        else:
            self._refill(b, capacity, rate_per_sec, now)
        if b.tokens >= 1.0:
            b.tokens -= 1.0
            return True
        return False

    def check(self, key: str, rate_per_min: int) -> bool:
        """Non-consuming availability check (>= 1 token would be available)."""
        if rate_per_min <= 0:
            return False
        return self.peek(key, rate_per_min) >= 1.0

    def peek(self, key: str, rate_per_min: int) -> float:
        """Current token count for ``key`` (for tests/diagnostics), no consume."""
        now = self._clock()
        b = self._buckets.get(key)
        if b is None:
            return float(rate_per_min)
        self._refill(b, float(rate_per_min), rate_per_min / 60.0, now)
        return b.tokens


class ResetCooldownStore:
    """Per-site cooldown for reset-causing verbs (one allowed per window)."""

    def __init__(self, clock: Clock | None = None) -> None:
        self._clock: Clock = clock or time.monotonic
        self._last: dict[str, float] = {}

    def remaining(self, site: str, cooldown_s: float) -> float:
        last = self._last.get(site)
        if last is None:
            return 0.0
        return max(0.0, cooldown_s - (self._clock() - last))

    def mark(self, site: str) -> None:
        self._last[site] = self._clock()


# ---------------------------------------------------------------------------
# Double-confirm token store (server-issued, single-use, bound + TTL)
# ---------------------------------------------------------------------------


def _args_fingerprint(args: dict[str, Any]) -> str:
    """Stable canonical fingerprint of normalized args for token binding."""
    return json.dumps(args, sort_keys=True, separators=(",", ":"), default=str)


@dataclass(slots=True)
class _ConfirmToken:
    token_id: str
    actor: str
    site: str
    verb: str
    args_fp: str
    expires_at: float


class ConfirmStoreFull(Exception):
    """Raised when the confirm-token store is at capacity (memory-DoS guard)."""


class ConfirmTokenStore:
    """Single-use, bound, TTL'd confirm tokens for double-confirm verbs.

    A token is bound to ``(actor, site, verb, args_fingerprint)``. ``consume``
    succeeds at most once per token and only for an exact binding match before
    expiry; it deletes the token on success AND on a definite mismatch is left
    intact (so a fat-finger does not burn the token), but an expired token is
    purged. The clock is injected.

    Bounded to defeat a memory-DoS: at most ``max_per_actor`` outstanding tokens
    per actor and ``max_tokens`` globally. Expired tokens are purged on each
    :meth:`issue` before the caps are enforced.
    """

    def __init__(
        self,
        clock: Clock | None = None,
        *,
        max_tokens: int = 10000,
        max_per_actor: int = 8,
    ) -> None:
        self._clock: Clock = clock or time.monotonic
        self._tokens: dict[str, _ConfirmToken] = {}
        self._max_tokens = max_tokens
        self._max_per_actor = max_per_actor

    def issue(
        self, actor: str, site: str, verb: str, args: dict[str, Any], ttl_s: float
    ) -> tuple[str, float]:
        """Mint a token bound to the request. Returns (token, expires_in_s).

        Raises :class:`ConfirmStoreFull` if the per-actor or global cap is
        reached (fail-closed). Purges expired tokens first so the caps reflect
        only live pending confirmations.
        """
        self.purge_expired()
        outstanding = sum(1 for t in self._tokens.values() if t.actor == actor)
        if outstanding >= self._max_per_actor or len(self._tokens) >= self._max_tokens:
            raise ConfirmStoreFull(
                f"confirm-token store full (actor={outstanding}, total={len(self._tokens)})"
            )
        token_id = secrets.token_urlsafe(24)
        expires_at = self._clock() + ttl_s
        self._tokens[token_id] = _ConfirmToken(
            token_id=token_id,
            actor=actor,
            site=site,
            verb=verb,
            args_fp=_args_fingerprint(args),
            expires_at=expires_at,
        )
        return token_id, ttl_s

    def consume(
        self, token_id: str, actor: str, site: str, verb: str, args: dict[str, Any]
    ) -> tuple[bool, str | None]:
        """Validate + consume a token. Returns (ok, reason_if_not_ok).

        Uses constant-time comparison on the token id and requires an exact
        binding match. On success the token is removed (single-use). Expired
        tokens are purged and reported as ``token_expired``.
        """
        now = self._clock()
        tok = self._tokens.get(token_id)
        if tok is None:
            return False, "token_unknown"
        if now >= tok.expires_at:
            # purge expired
            self._tokens.pop(token_id, None)
            return False, "token_expired"
        # constant-time id check (the dict lookup already matched, but be explicit)
        if not hmac.compare_digest(tok.token_id, token_id):
            return False, "token_unknown"
        if tok.actor != actor or tok.site != site or tok.verb != verb:
            return False, "token_mismatch"
        if tok.args_fp != _args_fingerprint(args):
            return False, "token_mismatch"
        # single-use: consume now.
        self._tokens.pop(token_id, None)
        return True, None

    def purge_expired(self) -> None:
        now = self._clock()
        for k in [k for k, t in self._tokens.items() if now >= t.expires_at]:
            self._tokens.pop(k, None)


# ---------------------------------------------------------------------------
# Arg validation
# ---------------------------------------------------------------------------


class ArgError(ValueError):
    """Raised when an argument fails the verb schema."""


def _validate_arg(name: str, spec: ArgSpec, value: Any) -> Any:
    if spec.type == "int":
        if isinstance(value, bool):  # bool is an int subclass; reject it
            raise ArgError(f"{name}: expected int, got bool")
        if not isinstance(value, int):
            # accept integral floats / numeric strings, reject the rest
            if isinstance(value, float) and value.is_integer():
                value = int(value)
            elif isinstance(value, str) and value.strip().lstrip("-").isdigit():
                value = int(value)
            else:
                raise ArgError(f"{name}: expected int, got {type(value).__name__}")
        if spec.min is not None and value < spec.min:
            raise ArgError(f"{name}: {value} < min {spec.min}")
        if spec.max is not None and value > spec.max:
            raise ArgError(f"{name}: {value} > max {spec.max}")
        return value
    if spec.type == "enum":
        sval = str(value)
        if spec.transform == "upper":
            sval = sval.upper()
        elif spec.transform == "lower":
            sval = sval.lower()
        allowed = spec.values or []
        # Compare case-insensitively against the declared values, then emit the
        # transformed (canonical) form the agent expects.
        match = next((v for v in allowed if v.lower() == str(value).lower()), None)
        if match is None:
            raise ArgError(f"{name}: {value!r} not in {allowed}")
        if spec.transform == "upper":
            return match.upper()
        if spec.transform == "lower":
            return match.lower()
        return match
    raise ArgError(f"{name}: unsupported arg type {spec.type!r}")  # pragma: no cover


def validate_args(verb: VerbSpec, args: dict[str, Any]) -> dict[str, Any]:
    """Validate + normalize ``args`` against the verb schema.

    * Unknown args are rejected (no silent drop).
    * Missing args use the schema default if present, else are an error.
    * Returns the normalized arg dict (transforms applied).
    """
    schema = verb.args or {}
    unknown = set(args) - set(schema)
    if unknown:
        raise ArgError(f"unknown args: {sorted(unknown)}")
    out: dict[str, Any] = {}
    for name, spec in schema.items():
        if name in args and args[name] is not None:
            out[name] = _validate_arg(name, spec, args[name])
        elif spec.default is not None:
            out[name] = _validate_arg(name, spec, spec.default)
        else:
            raise ArgError(f"missing required arg: {name}")
    return out


# ---------------------------------------------------------------------------
# The authorize() entry point
# ---------------------------------------------------------------------------


@dataclass(slots=True)
class AuthzEngine:
    """Bundles the catalog + stores + clock for the authz decision.

    Construct once at startup; the stores hold the rate-limit and confirm-token
    state. The clock is injectable for tests.
    """

    catalog: Catalog
    actors: ActorStore
    clock: Clock = time.monotonic
    reset_cooldown_s: float = 300.0
    buckets: TokenBucketStore = field(default=None)  # type: ignore[assignment]
    cooldown: ResetCooldownStore = field(default=None)  # type: ignore[assignment]
    tokens: ConfirmTokenStore = field(default=None)  # type: ignore[assignment]

    def __post_init__(self) -> None:
        if self.buckets is None:
            self.buckets = TokenBucketStore(self.clock)
        if self.cooldown is None:
            self.cooldown = ResetCooldownStore(self.clock)
        if self.tokens is None:
            self.tokens = ConfirmTokenStore(self.clock)

    def authorize(
        self,
        actor: str,
        site: str,
        verb: str,
        args: dict[str, Any] | None = None,
        confirm: bool = False,
        token: str | None = None,
    ) -> Decision:
        """Run the full authz pipeline. Pure w.r.t. I/O; mutates injected stores."""
        args = dict(args or {})

        def deny(reason: str, message: str, role: str | None = None) -> Decision:
            return Decision(
                allowed=False,
                actor=actor,
                site=site,
                verb=verb,
                role=role,
                reason=reason,
                message=message,
            )

        # ---- 0. verb must exist in the allowlist -----------------------
        vspec: VerbSpec | None = self.catalog.get_verb(verb)
        if vspec is None:
            return deny("unknown_verb", f"verb {verb!r} is not in the allowlist")

        # ---- 1. actor -> role (no implicit role) -----------------------
        entry = self.actors.lookup(actor)
        if entry is None:
            return deny("unknown_actor", f"actor {actor!r} is not authorized")
        role = entry.role
        if self.catalog.role_rank(role) is None:
            return deny("unknown_role", f"actor {actor!r} has unknown role {role!r}", role)

        # ---- 2. role gate ----------------------------------------------
        if not self.catalog.role_satisfies(role, vspec):
            return deny(
                "role_denied",
                f"role {role!r} cannot run {verb!r} (requires {vspec.min_role!r})",
                role,
            )

        # ---- 3. site scope ---------------------------------------------
        if not entry.may_target(site):
            return deny("site_scope", f"actor {actor!r} not permitted for site {site!r}", role)

        # ---- 4. arg validation -----------------------------------------
        try:
            norm_args = validate_args(vspec, args)
        except ArgError as exc:
            return deny("bad_args", str(exc), role)

        # ---- 5. rate limit (CHECK only; consume only on final allow) ---
        # Rationale: a command that still needs confirmation (or a token issue)
        # has not executed, so it must not burn rate budget. We do a
        # non-consuming availability check here to fail fast, then consume the
        # tokens atomically in _allow() once the decision is a terminal ALLOW.
        # Reset-causing verbs (rate_limit_per_min=1) would otherwise be
        # un-double-confirmable: the issue step would eat the only token.
        actor_key = f"actor:{actor}"
        verb_key = f"actor-verb:{actor}:{verb}"
        actor_limit = self.catalog.defaults.actor_rate_limit_per_min
        # Per-site reset-causing cooldown FIRST (checked here; committed on
        # allow). It is the reset-specific guard and gives the clearest reason;
        # checking it ahead of the shared rate buckets means a site still in its
        # post-reset cooldown reports `reset_cooldown` rather than the noisier
        # `rate_limited` (reset verbs have rate_limit_per_min=1).
        if vspec.is_reset_causing:
            remaining = self.cooldown.remaining(site, self.reset_cooldown_s)
            if remaining > 0:
                return deny(
                    "reset_cooldown",
                    f"site {site!r} reset cooldown: {remaining:.0f}s remaining",
                    role,
                )
        if not self.buckets.check(actor_key, actor_limit):
            return deny("rate_limited", f"actor {actor!r} rate limit exceeded", role)
        if not self.buckets.check(verb_key, vspec.rate_limit_per_min):
            return deny("rate_limited", f"{actor!r}/{verb!r} rate limit exceeded", role)

        # ---- 6. danger gate --------------------------------------------
        danger = vspec.danger
        if danger == "none":
            return self._allow(actor, site, verb, norm_args, role, danger, None, vspec)

        if danger == "confirm":
            if not confirm:
                d = Decision(
                    allowed=False,
                    actor=actor,
                    site=site,
                    verb=verb,
                    norm_args=norm_args,
                    role=role,
                    confirm_level="confirm",
                    needs_confirm=True,
                    reason="confirm_required",
                    message=f"{verb!r} requires confirmation (confirm=true)",
                )
                return d
            return self._allow(actor, site, verb, norm_args, role, danger, None, vspec)

        if danger == "double-confirm":
            ttl = float(self.catalog.defaults.dangerous_token_ttl_s)
            if not token:
                # First step: issue a bound, single-use token; do NOT allow yet.
                try:
                    token_id, expires_in = self.tokens.issue(actor, site, verb, norm_args, ttl)
                except ConfirmStoreFull:
                    return deny(
                        "confirm_store_full",
                        "too many pending confirmations; retry shortly",
                        role,
                    )
                return Decision(
                    allowed=False,
                    actor=actor,
                    site=site,
                    verb=verb,
                    norm_args=norm_args,
                    role=role,
                    confirm_level="double-confirm",
                    needs_confirm=True,
                    confirm_token=token_id,
                    confirm_expires_in_s=expires_in,
                    reason="double_confirm_required",
                    message=(
                        f"{verb!r} on {site!r} requires double-confirm; "
                        f"resubmit with this token within {expires_in:.0f}s"
                    ),
                )
            ok, why = self.tokens.consume(token, actor, site, verb, norm_args)
            if not ok:
                return deny(why or "token_invalid", f"confirm token rejected: {why}", role)
            return self._allow(actor, site, verb, norm_args, role, danger, token, vspec)

        return deny("danger_unknown", f"unhandled danger level {danger!r}", role)  # pragma: no cover

    def _allow(
        self,
        actor: str,
        site: str,
        verb: str,
        norm_args: dict[str, Any],
        role: str,
        danger: str,
        token_id: str | None,
        vspec: VerbSpec,
    ) -> Decision:
        """Final ALLOW: consume rate-limit tokens + mark cooldown, then decide.

        Consuming happens *here* (not at step 5) so that confirm/token-issue
        steps do not spend budget. We re-check on consume to remain correct even
        if time advanced between the step-5 check and now.
        """
        actor_limit = self.catalog.defaults.actor_rate_limit_per_min
        if not self.buckets.allow(f"actor:{actor}", actor_limit):
            return Decision(
                allowed=False, actor=actor, site=site, verb=verb, role=role,
                reason="rate_limited", message=f"actor {actor!r} rate limit exceeded",
            )
        if not self.buckets.allow(f"actor-verb:{actor}:{verb}", vspec.rate_limit_per_min):
            return Decision(
                allowed=False, actor=actor, site=site, verb=verb, role=role,
                reason="rate_limited", message=f"{actor!r}/{verb!r} rate limit exceeded",
            )
        if vspec.is_reset_causing:
            self.cooldown.mark(site)
        return Decision(
            allowed=True,
            actor=actor,
            site=site,
            verb=verb,
            norm_args=norm_args,
            role=role,
            confirm_level=danger,
            token_id=token_id,
        )
