"""Uvicorn must honour the proxy ranges the deployment guide recommends.

Login limits use the client IP. If a trusted range is ignored, every visitor
looks like the proxy and they all share one limit.
"""

import asyncio

import pytest
from uvicorn.middleware.proxy_headers import ProxyHeadersMiddleware

TRUSTED = "10.0.0.0/8,172.16.0.0/12"


def _client_seen_by_app(peer: str, forwarded_for: str) -> str:
    seen = {}

    async def app(scope, receive, send):
        seen["client"] = scope["client"][0]

    scope = {
        "type": "http",
        "scheme": "http",
        "client": (peer, 12345),
        "headers": [(b"x-forwarded-for", forwarded_for.encode())],
    }
    asyncio.run(ProxyHeadersMiddleware(app, trusted_hosts=TRUSTED)(scope, None, None))
    return seen["client"]


@pytest.mark.parametrize("proxy", ["10.1.2.3", "172.20.0.5"])
def test_client_ip_is_read_from_a_proxy_in_a_trusted_range(proxy):
    assert _client_seen_by_app(proxy, "203.0.113.9") == "203.0.113.9"


def test_client_cannot_fake_its_ip_through_the_proxy():
    # The proxy appends the real address after whatever the client sent.
    assert _client_seen_by_app("10.1.2.3", "198.51.100.1, 203.0.113.9") == "203.0.113.9"


def test_forwarded_header_is_ignored_outside_the_trusted_ranges():
    assert _client_seen_by_app("203.0.113.50", "198.51.100.1") == "203.0.113.50"
