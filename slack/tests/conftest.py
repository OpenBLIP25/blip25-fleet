"""Shared test fixtures. Offline only — no real Slack/MQTT/serial."""

from __future__ import annotations

import pytest

from quantar_slack.config import Settings
from quantar_slack.verbs import VerbCatalog, load_catalog


@pytest.fixture(scope="session")
def catalog() -> VerbCatalog:
    # Resolves ../catalog/verbs.yaml relative to the slack package.
    return load_catalog()


@pytest.fixture
def settings() -> Settings:
    return Settings(
        SLACK_BOT_TOKEN="xoxb-test",  # type: ignore[call-arg]
        SLACK_APP_TOKEN="xapp-test",  # type: ignore[call-arg]
        backend_service_token="svc-test",
        backend_base_url="http://backend.test",
        channel_allowlist=["C-ALLOWED"],
        alert_channel="C-ALERTS",
        user_rate_limit_per_min=3,
    )
