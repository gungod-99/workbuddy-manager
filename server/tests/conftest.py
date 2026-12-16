"""Isolate per-key gateway rate limiter state across tests."""
from __future__ import annotations

import pytest


@pytest.fixture(autouse=True)
def _reset_gateway_rate_limiter():
    from server.routers import gateway

    gateway._rate.clear()
    yield
    gateway._rate.clear()
