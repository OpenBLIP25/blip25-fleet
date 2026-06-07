"""Alert dispatch tests (no real Slack)."""

from __future__ import annotations

import pytest

from quantar_slack.alerts import AlertDispatcher, fallback_text, render_alert


class FakeSlack:
    def __init__(self) -> None:
        self.calls: list[dict] = []

    async def chat_postMessage(self, **kwargs):  # noqa: N802
        self.calls.append(kwargs)


def test_render_alert_threshold():
    blocks = render_alert(
        {
            "site": "oviedo",
            "kind": "under_voltage",
            "active": True,
            "severity": "critical",
            "value": 11.2,
            "threshold": 12.0,
            "message": "low",
        }
    )
    assert blocks  # non-empty block list


def test_render_in_use_derived_kind():
    active = render_alert({"site": "oviedo", "kind": "in_use", "active": True})
    idle = render_alert({"site": "oviedo", "kind": "in_use", "active": False})
    assert active and idle


def test_fallback_text():
    assert "oviedo" in fallback_text(
        {"site": "oviedo", "kind": "over_temp", "active": True, "message": "hot"}
    )
    assert "cleared" in fallback_text({"site": "oviedo", "kind": "over_temp", "active": False})


@pytest.mark.asyncio
async def test_dispatcher_posts_to_alert_channel():
    slack = FakeSlack()
    disp = AlertDispatcher(slack, "C-ALERTS")
    await disp.post_alert(
        {"site": "oviedo", "kind": "offline", "active": True, "severity": "critical"}
    )
    assert slack.calls[0]["channel"] == "C-ALERTS"
    assert slack.calls[0]["blocks"]
    assert "offline" in slack.calls[0]["text"]
