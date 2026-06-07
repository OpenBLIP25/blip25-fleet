"""Agent configuration — pydantic-settings, YAML file + env override.

Env vars are prefixed ``QUANTAR_`` (e.g. ``QUANTAR_SITE=oviedo``). A YAML file
(default ``config.yaml``) provides the base; env vars override individual keys.
No I/O happens at import time — call :func:`load_config` from ``main()``.
"""

from __future__ import annotations

import re
from pathlib import Path
from typing import Any

import yaml
from pydantic import Field, field_validator
from pydantic_settings import BaseSettings, SettingsConfigDict

_SITE_RE = re.compile(r"^[a-z0-9-]+$")


class MqttConfig(BaseSettings):
    """MQTT broker + mTLS material (SPEC §2, mqtt_topics.md ACL)."""

    model_config = SettingsConfigDict(env_prefix="QUANTAR_MQTT_", extra="ignore")

    host: str = "localhost"
    port: int = 8883
    tls: bool = True
    ca_cert: str | None = None
    client_cert: str | None = None
    client_key: str | None = None
    # Empty client_id -> derived from site in mqtt_client.
    client_id: str | None = None
    keepalive_s: int = 30
    reconnect_min_s: float = 1.0
    reconnect_max_s: float = 60.0


class ApiConfig(BaseSettings):
    """Localhost-only debug API bind (api.py)."""

    model_config = SettingsConfigDict(env_prefix="QUANTAR_API_", extra="ignore")

    # Opt-in: the localhost-only debug API is DISABLED by default. Enable it
    # deliberately (e.g. `api: {enabled: true}` or QUANTAR_API_ENABLED=1). Even
    # when enabled it only serves read-only verbs and binds 127.0.0.1.
    host: str = "127.0.0.1"
    port: int = 8088
    enabled: bool = False


class AgentConfig(BaseSettings):
    """Top-level agent configuration."""

    model_config = SettingsConfigDict(env_prefix="QUANTAR_", extra="ignore")

    site: str = "oviedo"
    serial_port: str = "/dev/ttyUSB0"
    serial_baud: int = 9600
    serial_cmd_timeout_s: float = 3.0

    # Verb allowlist path (None -> packaged default in catalog.py).
    verbs_path: str | None = None

    poll_interval_s: float = 15.0  # telemetry cadence (SPEC: 10-30 s)
    cmd_ttl_s: int = 30  # overridden by verbs.yaml defaults if present
    # Tolerance for a clock skew between backend and agent; a cmd.ts more than
    # this far in the FUTURE is rejected (a stale PAST ts is bounded by cmd_ttl_s).
    clock_skew_s: float = 5.0

    # Deferred-reset recovery knobs (SPEC §5). stable_gap is the "answer twice"
    # interval; scaled small in --mock tests via env override.
    reset_stable_gap_s: float = 3.0
    reset_poll_interval_s: float = 1.0
    reset_grace_s: float = 10.0  # extra offline-alert suppression beyond deferred

    nonce_lru_size: int = 4096

    mock: bool = False  # use MockSerialBackend + NullTransport MQTT
    mock_deferred_reset_s: float = 0.1  # fast deferred reset for --mock

    mqtt: MqttConfig = Field(default_factory=MqttConfig)
    api: ApiConfig = Field(default_factory=ApiConfig)

    @field_validator("site")
    @classmethod
    def _slug(cls, v: str) -> str:
        if not _SITE_RE.match(v):
            raise ValueError(f"site must match [a-z0-9-]+, got {v!r}")
        return v

    @property
    def mqtt_client_id(self) -> str:
        return self.mqtt.client_id or f"quantar-agent-{self.site}"


def _deep_merge(base: dict[str, Any], over: dict[str, Any]) -> dict[str, Any]:
    out = dict(base)
    for k, v in over.items():
        if isinstance(v, dict) and isinstance(out.get(k), dict):
            out[k] = _deep_merge(out[k], v)
        else:
            out[k] = v
    return out


def load_config(path: str | Path | None = None, **overrides: Any) -> AgentConfig:
    """Load config from a YAML file, then apply env overrides + kwargs.

    Precedence (low -> high): YAML file -> env vars (pydantic-settings) ->
    explicit keyword overrides (e.g. ``mock=True`` from ``--mock``).
    """
    file_data: dict[str, Any] = {}
    if path is not None:
        p = Path(path)
        if p.exists():
            with p.open("r", encoding="utf-8") as fh:
                loaded = yaml.safe_load(fh)
            if isinstance(loaded, dict):
                file_data = loaded

    merged = _deep_merge(file_data, overrides)
    # Build nested sub-models explicitly so env_prefix works for nested settings.
    mqtt = MqttConfig(**(merged.pop("mqtt", {}) or {}))
    api = ApiConfig(**(merged.pop("api", {}) or {}))
    return AgentConfig(mqtt=mqtt, api=api, **merged)
