"""HTTP transport restricted to publicly routable destinations.

DNS is resolved at socket creation and only the validated numeric address is
used to connect. The original hostname remains intact for TLS/SNI and Host.
Every requests redirect passes through the same adapter. Do not use proxies
from the environment for user-submitted links.
"""
from __future__ import annotations

import ipaddress
import socket
from urllib.parse import urlsplit

from requests import Session
from requests.adapters import HTTPAdapter
from urllib3.connection import HTTPConnection, HTTPSConnection
from urllib3.connectionpool import HTTPConnectionPool, HTTPSConnectionPool
from urllib3.exceptions import NewConnectionError
from urllib3.util.connection import create_connection


def _public_addresses(host: str, port: int) -> list[str]:
    if not host or "%" in host:
        raise ValueError("Invalid remote hostname")
    records = socket.getaddrinfo(host, port, type=socket.SOCK_STREAM)
    # CDN hostnames can publish multiple A/AAAA answers, and some resolvers
    # return a mixture of globally routable and special-use addresses. Never
    # fail a usable public endpoint merely because another candidate is private:
    # discard every unsafe candidate and connect only to the validated public
    # set. If DNS returns no public candidate, fail closed.
    addresses: list[str] = []
    for record in records:
        value = record[4][0]
        if value in addresses:
            continue
        address = ipaddress.ip_address(value)
        if isinstance(address, ipaddress.IPv6Address) and address.ipv4_mapped:
            address = address.ipv4_mapped
        if (not address.is_global or address.is_multicast or address.is_reserved
                or address.is_loopback or address.is_link_local
                or (isinstance(address, ipaddress.IPv6Address)
                    and (address.sixtofour is not None or address.teredo is not None
                         or address in ipaddress.ip_network("64:ff9b::/96")))):
            continue
        addresses.append(value)
    if not addresses:
        raise ValueError("Remote URL must resolve to at least one public IP address")
    return addresses


def validate_public_url(url: str) -> None:
    parsed = urlsplit(url)
    if (parsed.scheme not in {"http", "https"} or not parsed.hostname
            or parsed.username is not None or parsed.password is not None):
        raise ValueError("Expected a public HTTP(S) URL without credentials")
    _public_addresses(parsed.hostname, parsed.port or (443 if parsed.scheme == "https" else 80))


class _PublicConnection:
    def _new_conn(self):
        try:
            addresses = _public_addresses(self.host, self.port)
            last_error = None
            for address in addresses:
                try:
                    return create_connection((address, self.port), self.timeout,
                                             source_address=self.source_address,
                                             socket_options=self.socket_options)
                except OSError as error:
                    last_error = error
            raise last_error or OSError("Could not connect")
        except (ValueError, OSError) as error:
            raise NewConnectionError(self, "Remote connection rejected or unavailable") from error


class _HTTP(_PublicConnection, HTTPConnection):
    pass


class _HTTPS(_PublicConnection, HTTPSConnection):
    pass


class _HTTPPool(HTTPConnectionPool):
    ConnectionCls = _HTTP


class _HTTPSPool(HTTPSConnectionPool):
    ConnectionCls = _HTTPS


class _PublicAdapter(HTTPAdapter):
    def init_poolmanager(self, connections, maxsize, block=False, **kwargs):
        super().init_poolmanager(connections, maxsize, block=block, **kwargs)
        self.poolmanager.pool_classes_by_scheme = {"http": _HTTPPool, "https": _HTTPSPool}

    def proxy_manager_for(self, *args, **kwargs):
        raise ValueError("Proxies are not allowed for remote imports")

    def send(self, request, **kwargs):
        # Reject credentials even if supplied by a redirect.
        parsed = urlsplit(request.url)
        if (parsed.scheme not in {"http", "https"} or not parsed.hostname
                or parsed.username is not None or parsed.password is not None):
            raise ValueError("Invalid remote import destination")
        return super().send(request, **kwargs)


def request(method: str, url: str, **kwargs):
    # A streamed Requests response still reads from its adapter/pool after
    # session.request() returns. Closing the Session here tears down that pool
    # before iter_content() has consumed the body, which can leave direct-link
    # imports stuck at 0 B or fail on the first read. Keep the owning Session
    # alive until the caller closes the response.
    if kwargs.get("stream", False):
        session = Session()
        session.trust_env = False
        session.mount("http://", _PublicAdapter())
        session.mount("https://", _PublicAdapter())
        try:
            response = session.request(method, url, **kwargs)
        except BaseException:
            session.close()
            raise

        original_close = response.close
        session_closed = False

        def close_response() -> None:
            nonlocal session_closed
            try:
                original_close()
            finally:
                if not session_closed:
                    session_closed = True
                    session.close()

        response.close = close_response
        return response

    with Session() as session:
        session.trust_env = False
        session.mount("http://", _PublicAdapter())
        session.mount("https://", _PublicAdapter())
        return session.request(method, url, **kwargs)


def get(url: str, **kwargs):
    return request("GET", url, **kwargs)


def head(url: str, **kwargs):
    return request("HEAD", url, **kwargs)
