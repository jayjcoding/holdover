"""Where we are willing to send events.

Anyone can type an address into Setup, so without limits this server could be used to reach
machines that only it can see. Names are looked up once and we connect to exactly the address
we checked. A name that changes its answer between the check and the connection gains nothing.
"""

import asyncio
import ipaddress
import socket
from collections.abc import Iterable
from urllib.parse import urlsplit

import httpcore
import httpx

CARRIES_IPV4 = [ipaddress.ip_network("64:ff9b::/96"), ipaddress.ip_network("2002::/16")]


class NotAllowed(OSError):
    """An address inside a private network."""


def is_public(address: str) -> bool:
    ip = ipaddress.ip_address(address.partition("%")[0])
    if ip.version == 6 and ip.ipv4_mapped:
        ip = ip.ipv4_mapped
    disguised = ip.version == 6 and any(ip in network for network in CARRIES_IPV4)
    return ip.is_global and not ip.is_multicast and not disguised


async def look_up(host: str, port: int) -> list[str]:
    loop = asyncio.get_running_loop()
    found = await loop.getaddrinfo(host, port, type=socket.SOCK_STREAM)
    return list(dict.fromkeys(entry[4][0] for entry in found))


async def problem_with(url: str, base_url: str) -> str | None:
    """Why we cannot send to this address, in words for the person who typed it."""
    try:
        parts = urlsplit(url)
        host, port = parts.hostname, parts.port or (443 if parts.scheme == "https" else 80)
        httpx.URL(url)
    except (ValueError, httpx.InvalidURL):
        return "That is not a web address we can read."
    if parts.scheme not in ("http", "https") or not host:
        return "The address needs to start with https:// or http://."
    if parts.username or parts.password:
        return "Leave the username and password out of the address."
    if host == urlsplit(base_url).hostname:
        return "That is Holdover’s own address. Events would go round in circles."
    try:
        addresses = await look_up(host, port)
    except (OSError, UnicodeError):
        return f"We cannot find {host}. Check the spelling."
    if not all(map(is_public, addresses)):
        return f"{host} is inside a private network, so we cannot reach it from here."
    return None


class _PublicOnly(httpcore.AsyncNetworkBackend):
    def __init__(self, own: tuple[str, int]):
        self._own = own  # the sample apps live on our own address, wherever that is
        self._real = httpcore.AnyIOBackend()

    async def connect_tcp(
        self,
        host: str,
        port: int,
        timeout: float | None = None,  # noqa: ASYNC109 (the interface asks for it)
        local_address: str | None = None,
        socket_options: Iterable | None = None,
    ) -> httpcore.AsyncNetworkStream:
        if (host, port) == self._own:
            return await self._real.connect_tcp(host, port, timeout, local_address, socket_options)
        addresses = await look_up(host, port)
        if not all(map(is_public, addresses)):
            raise NotAllowed("This address is inside a private network, so we did not connect")
        for address in addresses[:-1]:
            try:
                return await self._real.connect_tcp(
                    address, port, timeout, local_address, socket_options
                )
            except httpcore.ConnectError:
                continue  # for example IPv6 on a host that has none
        return await self._real.connect_tcp(
            addresses[-1], port, timeout, local_address, socket_options
        )

    async def connect_unix_socket(self, *args, **kwargs):
        raise NotAllowed("Not a web address")

    async def sleep(self, seconds: float) -> None:
        await self._real.sleep(seconds)


def client(base_url: str, max_connections: int) -> httpx.AsyncClient:
    """The only client that may be used to call addresses people typed in."""
    own = urlsplit(base_url)
    limits = httpx.Limits(
        max_connections=max_connections, max_keepalive_connections=max_connections // 2
    )
    transport = httpx.AsyncHTTPTransport(limits=limits)
    # httpx offers no public way to set this. tests/test_outbound.py fails if it stops working.
    transport._pool._network_backend = _PublicOnly(
        (own.hostname, own.port or (443 if own.scheme == "https" else 80))
    )
    return httpx.AsyncClient(transport=transport, timeout=None, trust_env=False)
