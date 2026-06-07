"""Shared pytest fixtures for the agent test suite (all offline)."""

from __future__ import annotations

import uuid

import pytest

from quantar_agent.catalog import load_catalog
from quantar_agent.models import Command, CommandOrigin, utc_now
from quantar_agent.protocol import QuantarProtocol
from quantar_agent.serial_backend import MockSerialBackend


@pytest.fixture
def catalog():
    return load_catalog()  # packaged default: fleet/catalog/verbs.yaml


@pytest.fixture
def mock_backend():
    # Fast deferred reset so reset-recovery tests run quickly.
    return MockSerialBackend(deferred_reset_s=0.05)


@pytest.fixture
def protocol(mock_backend):
    p = QuantarProtocol(mock_backend, cmd_timeout=1.0)
    p.enter_rss()
    return p


def make_command(verb: str, args: dict | None = None, *, version: int, ts: str | None = None):
    """Build a well-formed Command for queue tests."""
    return Command(
        id=str(uuid.uuid4()),
        ts=ts or utc_now(),
        verb=verb,
        args=args or {},
        actor="test:actor",
        origin=CommandOrigin.api,
        reason="test",
        verbs_version=version,
        nonce=str(uuid.uuid4()),
    )
