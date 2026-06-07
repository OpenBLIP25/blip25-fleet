"""Configuration for the Quantar Fleet Slack app.

All settings come from the environment (secrets) and/or an optional YAML/env
file. NOTHING here opens a socket or reads a serial port at import time — a
``Settings`` object is only constructed when ``get_settings()`` is called.
"""

from __future__ import annotations

from functools import lru_cache

from pydantic import Field, field_validator
from pydantic_settings import BaseSettings, SettingsConfigDict


def _split_csv(value: str | list[str] | None) -> list[str]:
    """Accept a comma-separated string OR a real list, return a clean list."""
    if value is None:
        return []
    if isinstance(value, str):
        return [item.strip() for item in value.split(",") if item.strip()]
    return [str(item).strip() for item in value if str(item).strip()]


class Settings(BaseSettings):
    """Runtime configuration, populated from ``QUANTAR_SLACK_*`` env vars.

    Slack tokens use their conventional names so they can be shared with the
    standard Bolt tooling/manifest:

    * ``SLACK_BOT_TOKEN``  — ``xoxb-…`` bot token (chat:write, commands).
    * ``SLACK_APP_TOKEN``  — ``xapp-…`` app-level token with ``connections:write``
      (required for Socket Mode; this is what makes the app outbound-only).
    """

    model_config = SettingsConfigDict(
        env_prefix="QUANTAR_SLACK_",
        env_file=".env",
        env_file_encoding="utf-8",
        extra="ignore",
        case_sensitive=False,
    )

    # --- Slack credentials (Socket Mode => no public endpoint) ---------------
    slack_bot_token: str = Field(..., alias="SLACK_BOT_TOKEN")
    slack_app_token: str = Field(..., alias="SLACK_APP_TOKEN")

    # --- Backend (the single authz/audit point) -----------------------------
    backend_base_url: str = Field(
        "http://127.0.0.1:8000",
        description="Base URL of the cloud backend FastAPI service.",
    )
    backend_service_token: str = Field(
        ...,
        description="Bearer/service token the app uses to authenticate to the backend.",
    )
    backend_timeout_s: float = Field(15.0, gt=0)
    # RESET can take ~40 s of deferred-reset recovery on the agent side; give the
    # backend room to return a final result without the app timing out first.
    backend_command_timeout_s: float = Field(60.0, gt=0)

    # --- Slack surface controls ----------------------------------------------
    channel_allowlist: list[str] = Field(
        default_factory=list,
        description="Slack channel IDs allowed to issue commands. Empty == deny all.",
    )
    alert_channel: str = Field(
        ...,
        description="Channel ID where fleet alerts are posted.",
    )

    # --- Client-side rate-limit hint (backend is authoritative) --------------
    user_rate_limit_per_min: int = Field(20, ge=1)

    # --- Path to the shared verb allowlist -----------------------------------
    verbs_yaml_path: str = Field(
        "../catalog/verbs.yaml",
        description="Path to catalog/verbs.yaml; loaded read-only for confirm/role rendering.",
    )

    @field_validator("channel_allowlist", mode="before")
    @classmethod
    def _coerce_channel_allowlist(cls, value: object) -> list[str]:
        return _split_csv(value)  # type: ignore[arg-type]

    @field_validator("backend_base_url")
    @classmethod
    def _strip_trailing_slash(cls, value: str) -> str:
        return value.rstrip("/")

    def channel_allowed(self, channel_id: str) -> bool:
        """True if ``channel_id`` may issue commands. Empty allowlist => deny all."""
        return channel_id in self.channel_allowlist


@lru_cache(maxsize=1)
def get_settings() -> Settings:
    """Construct (and cache) the Settings. Call inside functions, not at import."""
    return Settings()  # type: ignore[call-arg]
