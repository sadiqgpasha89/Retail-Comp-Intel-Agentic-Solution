"""Partner feed adapter: reads one page of a permitted, paginated JSON feed over HTTPS.

Contract (version "1"). Request: ``GET <feed url>?limit=N[&cursor=C][&updated_since=W]`` with
``Authorization: Bearer <token>``. Response::

    {"schema_version": "1", "listings": [{"competitor_sku", "title", "price", "currency", ...}],
     "next_cursor": null, "watermark": "2026-11-29T00:00:00Z"}

Listing fields are the columns of the file import. The adapter reads only; it follows no redirect.
"""

import ipaddress
import json
import os
import re
import socket
from typing import Any, Dict, List, Optional
from urllib.parse import urlsplit

import httpx
from pydantic import BaseModel, ConfigDict, Field, ValidationError

from retail_intel.core.config import settings
from retail_intel.domain.sources import FeedConfig

MAX_PAGE_BYTES = 5 * 1024 * 1024
MAX_PAGE_LISTINGS = 1000


class FeedError(Exception):
    """A failure that a retry cannot repair."""


class TransientFeedError(FeedError):
    """A failure that a later attempt may not see: network, time limit, HTTP 429 or 5xx."""

    def __init__(self, message: str, retry_after: Optional[float] = None):
        super().__init__(message)
        self.retry_after = retry_after


class FeedPage(BaseModel):
    model_config = ConfigDict(extra="forbid")

    schema_version: str = Field(pattern=r"^1$")
    listings: List[Dict[str, Any]] = Field(max_length=MAX_PAGE_LISTINGS)
    next_cursor: Optional[str] = Field(default=None, min_length=1, max_length=500)
    watermark: Optional[str] = Field(default=None, max_length=100)


def token_prefix(tenant_id: str) -> str:
    return "FEED_TOKEN_" + re.sub(r"[^A-Z0-9]", "_", tenant_id.upper()) + "_"


def check_feed_config(feed: FeedConfig, tenant_id: str) -> None:
    """The operator approves hosts. A tenant can name only its own token variables."""
    parts = urlsplit(feed.url)
    host = (parts.hostname or "").lower()
    if host not in settings.feed_hosts:
        raise FeedError(f"Feed host '{host}' is not in FEED_ALLOWED_HOSTS")
    local_test = settings.feed_allow_local_http and settings.app_env.lower() != "production" and parts.scheme == "http"
    if parts.scheme != "https" and not local_test:
        raise FeedError("A feed URL must use https")
    if parts.username or parts.password or parts.query or parts.fragment:
        raise FeedError("A feed URL must not hold credentials, a query or a fragment")
    if feed.token_env and not re.fullmatch(re.escape(token_prefix(tenant_id)) + r"[A-Z0-9_]+", feed.token_env):
        raise FeedError(f"The token variable name must start with {token_prefix(tenant_id)}")


def _check_address(feed: FeedConfig) -> None:
    """Refuses a host that resolves to a private or local address (except an allowed local test over http)."""
    parts = urlsplit(feed.url)
    if parts.scheme == "http":
        return  # only reachable when check_feed_config allowed a local test
    try:
        addresses = {info[4][0] for info in socket.getaddrinfo(parts.hostname, parts.port or 443)}
    except OSError as exc:
        raise TransientFeedError(f"The feed host does not resolve ({type(exc).__name__})")
    if any(not ipaddress.ip_address(a.split("%")[0]).is_global for a in addresses):
        raise FeedError("The feed host resolves to an address that is not public")


class PartnerFeedAdapter:
    def __init__(self, transport: Optional[httpx.BaseTransport] = None, resolve=_check_address):
        self._transport = transport
        self._resolve = resolve

    def fetch(self, feed: FeedConfig, tenant_id: str, cursor: Optional[str], since: Optional[str]):
        """Returns (raw bytes, parsed page)."""
        check_feed_config(feed, tenant_id)
        self._resolve(feed)
        headers = {"Accept": "application/json"}
        if feed.token_env:
            token = os.environ.get(feed.token_env)
            if not token:
                raise FeedError(f"The environment variable {feed.token_env} is not set on the worker")
            headers["Authorization"] = f"Bearer {token}"
        params = {"limit": str(feed.page_size)}
        if cursor:
            params["cursor"] = cursor
        if since:
            params["updated_since"] = since
        try:
            with httpx.Client(
                transport=self._transport,
                timeout=settings.feed_timeout_seconds,
                follow_redirects=False,
                trust_env=False,
            ) as client:
                with client.stream("GET", feed.url, params=params, headers=headers) as response:
                    status = response.status_code
                    if status == 429 or status >= 500:
                        after = response.headers.get("retry-after", "")
                        raise TransientFeedError(
                            f"The feed answered HTTP {status}", min(float(after), 3600) if after.isdigit() else None
                        )
                    if status != 200:
                        raise FeedError(f"The feed answered HTTP {status}")
                    body = bytearray()
                    for chunk in response.iter_bytes():
                        body += chunk
                        if len(body) > MAX_PAGE_BYTES:
                            raise FeedError(f"A feed page is larger than {MAX_PAGE_BYTES} bytes")
        except httpx.HTTPError as exc:
            raise TransientFeedError(f"The feed request failed ({type(exc).__name__})")
        try:
            page = FeedPage.model_validate(json.loads(bytes(body).decode("utf-8")))
        except (ValueError, ValidationError, RecursionError):
            raise FeedError("A feed page does not follow contract version 1")
        return bytes(body), page
