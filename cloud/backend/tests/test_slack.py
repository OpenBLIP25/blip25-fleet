"""Tests for Slack signature verification + slash-command parsing/flow."""

from __future__ import annotations

import hashlib
import hmac
import time

import pytest

from app.slack_handler import (
    SlackCommandService,
    actor_for_slack_user,
    parse_slash_command,
    verify_slack_signature,
)
from tests.conftest import FakeDB, FakeTransport, ok_result


def _sign(secret: str, ts: str, body: bytes) -> str:
    base = b"v0:" + ts.encode() + b":" + body
    return "v0=" + hmac.new(secret.encode(), base, hashlib.sha256).hexdigest()


def test_signature_valid():
    secret = "shhh"
    ts = str(int(time.time()))
    body = b"command=/status&user_id=U1"
    sig = _sign(secret, ts, body)
    assert verify_slack_signature(
        signing_secret=secret, timestamp=ts, signature=sig, raw_body=body
    )


def test_signature_rejects_tampered_body():
    secret = "shhh"
    ts = str(int(time.time()))
    body = b"command=/status"
    sig = _sign(secret, ts, body)
    assert not verify_slack_signature(
        signing_secret=secret, timestamp=ts, signature=sig, raw_body=b"command=/reset"
    )


def test_signature_rejects_stale_timestamp():
    secret = "shhh"
    ts = str(int(time.time()) - 10_000)
    body = b"x"
    sig = _sign(secret, ts, body)
    assert not verify_slack_signature(
        signing_secret=secret, timestamp=ts, signature=sig, raw_body=body, window_s=300
    )


def test_signature_fail_closed_on_missing_inputs():
    assert not verify_slack_signature(
        signing_secret="", timestamp=None, signature=None, raw_body=b""
    )


def test_actor_mapping():
    assert actor_for_slack_user("U999") == "slack:U999"


def test_parse_rptr():
    p = parse_slash_command("/rptr", "on")
    assert p.verb == "repeater_on" and not p.confirm
    p = parse_slash_command("/rptr", "off confirm")
    assert p.verb == "repeater_off" and p.confirm


def test_parse_power():
    p = parse_slash_command("/power", "95")
    assert p.verb == "set_power" and p.args == {"watts": "95"}


def test_parse_disable_double_confirm_token():
    p = parse_slash_command("/disable", "on confirm TOK123")
    assert p.verb == "station_disable"
    assert p.args == {"state": "on"}
    assert p.confirm and p.token == "TOK123"


def test_parse_rssi_args():
    p = parse_slash_command("/rssi", "5 2")
    assert p.verb == "rssi" and p.args == {"samples": "5", "dwell": "2"}


def test_parse_bad_rptr():
    p = parse_slash_command("/rptr", "sideways")
    assert p.error


@pytest.fixture
def service(engine):
    db = FakeDB()

    def commander_factory(site):
        from app.commander import Commander

        return Commander(
            FakeTransport(reply=ok_result("status", site)), db, verbs_version=3, timeout_s=5
        )

    svc = SlackCommandService(engine, commander_factory)
    svc._db = db  # type: ignore[attr-defined]
    return svc


async def test_slack_status_ok(service):
    resp = await service.run(
        slack_user_id="viewer", site="oviedo", command="/status", text=""
    )
    assert resp["response_type"] == "in_channel"
    assert ":white_check_mark:" in resp["text"]


async def test_slack_denied_unknown_actor(service):
    resp = await service.run(
        slack_user_id="ghost", site="oviedo", command="/status", text=""
    )
    assert ":no_entry:" in resp["text"]
    assert "unknown_actor" in resp["text"]


async def test_slack_confirm_prompt(service):
    resp = await service.run(
        slack_user_id="oper", site="oviedo", command="/rptr", text="off"
    )
    assert "confirm" in resp["text"].lower()


async def test_slack_double_confirm_issues_token(service):
    resp = await service.run(
        slack_user_id="admin", site="oviedo", command="/reset", text=""
    )
    assert "double-confirm" in resp["text"].lower()
