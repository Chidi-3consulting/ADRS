"""The visitor's network address, for rate limits and the audit log.

Behind a hosting proxy the connection comes from the proxy, and the visitor's address is in
X-Forwarded-For. Each proxy appends the address it received the request from, so the entry
the outermost trusted proxy wrote is the n-th from the right, where n is how many proxies sit
in front of the app. Entries further left were sent by the visitor and can say anything.

TRUSTED_PROXY_HOPS (default 0) is that number. With 0 the header is ignored. Check the value
on each host by logging the header once: a wrong value lets visitors choose their address or
counts everyone as one visitor."""

import ipaddress
import os

from starlette.requests import Request


def _hops() -> int:
    try:
        return max(0, int(os.environ.get("TRUSTED_PROXY_HOPS", "0")))
    except ValueError:
        return 0


def client_ip(request: Request) -> str:
    peer = request.client.host if request.client else "127.0.0.1"
    hops = _hops()
    if not hops:
        return peer
    entries = [e.strip() for e in request.headers.get("x-forwarded-for", "").split(",") if e.strip()]
    if not entries:
        return peer
    candidate = entries[-hops] if len(entries) >= hops else entries[0]
    try:
        return str(ipaddress.ip_address(candidate))
    except ValueError:
        return peer
