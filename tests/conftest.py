"""Suite-wide: tests never reach the network.

A test that opens a connection to another host fails at once with a message that
names it, instead of quietly calling a real API (one used to send requests to
api.stripe.com whenever the stripe extra was installed, as it is in CI).
Loopback connections stay allowed, except to the HTTPS proxy, which is how a
sandboxed run would leave the machine. Child processes are not covered.
"""

from __future__ import annotations

import ipaddress
import os
import socket
from urllib.parse import urlparse

import pytest


def _proxy_ports() -> set[int]:
    ports = set()
    for name in ("HTTPS_PROXY", "https_proxy", "HTTP_PROXY", "http_proxy", "ALL_PROXY"):
        value = os.environ.get(name, "")
        try:
            port = urlparse(value).port if value else None
        except ValueError:
            port = None
        if port:
            ports.add(port)
    return ports


def _is_loopback(host: str) -> bool:
    if host in ("localhost", "testserver"):
        return True
    try:
        return ipaddress.ip_address(host.split("%")[0]).is_loopback
    except ValueError:
        return False


#: Every blocked attempt, so a test fails even when the code under test (or an
#: SDK's retry loop) swallows the exception the guard raised.
_attempts: list[str] = []


@pytest.fixture(autouse=True, scope="session")
def _no_network():
    real_connect = socket.socket.connect
    proxy_ports = _proxy_ports()

    def guarded(self, address):
        if self.family in (socket.AF_INET, socket.AF_INET6) and isinstance(address, tuple):
            host, port = str(address[0]), address[1]
            if not _is_loopback(host) or port in proxy_ports:
                _attempts.append(f"{host}:{port}")
                raise RuntimeError(
                    f"test tried to reach the network ({host}:{port}); mock the client instead"
                )
        return real_connect(self, address)

    socket.socket.connect = guarded
    try:
        yield
    finally:
        socket.socket.connect = real_connect


@pytest.fixture(autouse=True)
def _fail_on_network_attempt(_no_network):
    _attempts.clear()
    yield
    if _attempts:
        tried = sorted(set(_attempts))
        _attempts.clear()
        pytest.fail(f"test tried to reach the network: {tried}; mock the client instead")


@pytest.fixture(autouse=True)
def _fresh_chat_rate_limit(monkeypatch):
    """Give each test its own chat rate limiter.

    ``solvent.gateway`` builds one limiter when it is first imported, on a file
    in whichever home was set then, and every later test shared it: chat tests
    that all speak as ``dashboard:op`` could exhaust its 5-a-minute burst and
    fail depending on test order. A test that imports the gateway itself gets
    the module's limiter for its own home.
    """
    import sys

    gateway = sys.modules.get("solvent.gateway")
    if gateway is not None:
        from solvent.rate_limit import RateLimiter

        monkeypatch.setattr(gateway, "_rate_limiter", RateLimiter(":memory:"))
