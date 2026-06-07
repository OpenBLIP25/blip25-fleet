"""Runtime configuration (pydantic-settings).

All config comes from environment variables (12-factor) with an optional
``.env`` file for local dev. Secrets (DB password, Slack signing secret, service
token) are env-only and never committed.

Importing this module has NO side effects beyond defining classes. Call
:func:`get_settings` (cached) to materialise settings from the environment.
"""

from __future__ import annotations

from functools import lru_cache
from pathlib import Path

from pydantic_settings import BaseSettings, SettingsConfigDict

# Repo-relative default for the verb allowlist and authz store. Resolved at
# call time (not import time) so tests can override via env.
_BACKEND_DIR = Path(__file__).resolve().parent.parent
_FLEET_DIR = _BACKEND_DIR.parent.parent
_DEFAULT_VERBS = _FLEET_DIR / "catalog" / "verbs.yaml"
_DEFAULT_ACTORS = _BACKEND_DIR / "config" / "actors.example.yaml"
_DEFAULT_THRESHOLDS = _BACKEND_DIR / "config" / "thresholds.example.yaml"


class Thresholds(BaseSettings):
    """Alert thresholds for the rules engine. Overridable via env / yaml.

    A trip is declared when the measured value crosses the ``*_trip`` bound; it
    clears only after it returns past the ``*_clear`` bound (hysteresis), to stop
    alert flapping around a single threshold.
    """

    model_config = SettingsConfigDict(env_prefix="QF_THRESH_", extra="ignore")

    # Heatsink over-temperature (deg C).
    heatsink_trip_c: float = 75.0
    heatsink_clear_c: float = 70.0

    # Under-voltage on any monitored rail / battery (volts). Per-rail nominal.
    v28_min: float = 25.0
    v14_min: float = 12.5
    v5_min: float = 4.7
    batt_min_v: float = 12.0

    # Voltage hysteresis: clear once back above min + this margin.
    voltage_clear_margin_v: float = 0.5

    # How long (s) without telemetry/status before we synthesise an offline
    # alert if the retained status did not already say offline.
    offline_after_s: float = 120.0


class Settings(BaseSettings):
    """Top-level backend settings."""

    model_config = SettingsConfigDict(
        env_prefix="QF_",
        env_file=".env",
        env_file_encoding="utf-8",
        extra="ignore",
    )

    # --- service ---------------------------------------------------------
    service_name: str = "quantar-backend"
    log_level: str = "INFO"

    # --- database --------------------------------------------------------
    # asyncpg DSN, e.g. postgresql://quantar:pw@timescaledb:5432/quantar
    db_dsn: str = "postgresql://quantar:quantar@localhost:5432/quantar"
    db_pool_min: int = 1
    db_pool_max: int = 8

    # --- MQTT ------------------------------------------------------------
    mqtt_host: str = "localhost"
    mqtt_port: int = 8883
    mqtt_client_id: str = "quantar-backend"
    mqtt_keepalive: int = 30
    # TLS material (mTLS). If tls_enable is false (dev only) a plain socket is used.
    mqtt_tls_enable: bool = True
    mqtt_ca_cert: str | None = None
    mqtt_client_cert: str | None = None
    mqtt_client_key: str | None = None
    mqtt_reconnect_min_s: float = 1.0
    mqtt_reconnect_max_s: float = 30.0

    # --- catalog / authz stores -----------------------------------------
    verbs_path: Path = _DEFAULT_VERBS
    actors_path: Path = _DEFAULT_ACTORS
    thresholds_path: Path | None = _DEFAULT_THRESHOLDS

    # --- command path ----------------------------------------------------
    # How long to await a cmd/result before returning status=timeout.
    cmd_result_timeout_s: float = 15.0
    # Per-site reset-causing cooldown (s) enforced on top of verb rate limits.
    reset_cooldown_s: float = 300.0

    # --- slack -----------------------------------------------------------
    slack_signing_secret: str = ""
    slack_bot_token: str = ""  # used by the separate Bolt app; here for parity
    slack_timestamp_window_s: int = 300
    # Direct HTTP slash-command webhook. OFF by default: the shipped Bolt app uses
    # Socket Mode and posts to /command, so this redundant public endpoint stays
    # closed unless a webhook-style deployment explicitly opts in.
    slack_http_endpoint_enable: bool = False
    # When the HTTP endpoint is enabled, lock it to a workspace + channel allowlist.
    slack_team_id: str = ""              # if set, the form team_id must match
    slack_channel_allowlist: str = ""    # CSV of allowed channel ids; EMPTY => deny all

    def allowed_slack_channels(self) -> set[str]:
        """Parsed channel allowlist for the HTTP webhook (empty => deny all)."""
        return {c.strip() for c in self.slack_channel_allowlist.split(",") if c.strip()}

    # --- api -------------------------------------------------------------
    # Generic programmatic token. Its holder acts ONLY as the fixed actor
    # ``api_service_actor`` — it can never assert an arbitrary body.actor. Bind
    # that actor's role/scope in the actor store (default: a viewer pinned to
    # ``api:service``). See _authenticate_caller in main.py.
    api_service_token: str = ""
    api_service_actor: str = "api:service"  # the FIXED actor the generic token acts as
    # Token for the TRUSTED Slack relay. A caller presenting this token MAY
    # assert ``slack:<user>`` actors (the relay has already verified the Slack
    # user). It must be protected as strongly as admin credentials.
    slack_relay_token: str = ""
    cors_enable: bool = False

    def load_thresholds(self) -> Thresholds:
        """Build a Thresholds object, layering optional yaml then env over it."""
        import yaml  # local import: no yaml read at module import

        data: dict[str, object] = {}
        if self.thresholds_path and Path(self.thresholds_path).is_file():
            loaded = yaml.safe_load(Path(self.thresholds_path).read_text()) or {}
            if isinstance(loaded, dict):
                data = loaded
        # env (QF_THRESH_*) wins over yaml via BaseSettings precedence.
        return Thresholds(**data)


@lru_cache(maxsize=1)
def get_settings() -> Settings:
    """Cached settings accessor. First call reads the environment."""
    return Settings()
