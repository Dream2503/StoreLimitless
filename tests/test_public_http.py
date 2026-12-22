"""Regression tests for the public-only HTTP transport."""
from __future__ import annotations

import socket
import unittest
from unittest.mock import Mock, patch

from requests import Response, Session
from requests.exceptions import ConnectionError
from urllib3.exceptions import NewConnectionError

from core.ingestion.public_http import (
    _HTTP,
    _PublicAdapter,
    _public_addresses,
    request,
    validate_public_url,
)


def _dns_record(address: str):
    return (socket.AF_INET6 if ":" in address else socket.AF_INET,
            socket.SOCK_STREAM, socket.IPPROTO_TCP, "", (address, 443, 0, 0)
            if ":" in address else (address, 443))


class PublicHTTPTransportTests(unittest.TestCase):
    def test_mixed_dns_answers_keep_only_public_candidates(self):
        records = [
            _dns_record("10.12.0.8"),
            _dns_record("8.8.8.8"),
            _dns_record("169.254.10.20"),
            _dns_record("8.8.8.8"),
        ]
        with patch("core.ingestion.public_http.socket.getaddrinfo", return_value=records):
            self.assertEqual(_public_addresses("download.example", 443), ["8.8.8.8"])
            validate_public_url("https://download.example/file.zip")

    def test_private_only_dns_answer_fails_closed(self):
        records = [_dns_record("10.0.0.7"), _dns_record("192.168.1.4")]
        with patch("core.ingestion.public_http.socket.getaddrinfo", return_value=records):
            with self.assertRaisesRegex(ValueError, "public IP address"):
                validate_public_url("https://private.example/file.zip")

    def test_connection_rechecks_dns_and_blocks_rebinding_to_private_ip(self):
        public_records = [_dns_record("8.8.8.8")]
        private_records = [_dns_record("10.0.0.7")]
        with patch(
            "core.ingestion.public_http.socket.getaddrinfo",
            side_effect=[public_records, private_records],
        ), patch("core.ingestion.public_http.create_connection") as connect:
            validate_public_url("https://cdn.example/file.zip")
            connection = _HTTP("cdn.example", 443, timeout=1)
            with self.assertRaises(NewConnectionError):
                connection._new_conn()
            connect.assert_not_called()

    def test_redirect_to_private_address_is_blocked(self):
        class RedirectAdapter(_PublicAdapter):
            def send(self, request, **kwargs):
                if request.url == "https://source.example/file.zip":
                    response = Response()
                    response.status_code = 302
                    response.headers["Location"] = "http://127.0.0.1:9/private"
                    response.url = request.url
                    response.request = request
                    return response
                return super().send(request, **kwargs)

        private_records = [_dns_record("127.0.0.1")]
        with Session() as session, patch(
            "core.ingestion.public_http.socket.getaddrinfo",
            return_value=private_records,
        ), patch("core.ingestion.public_http.create_connection") as connect:
            session.trust_env = False
            adapter = RedirectAdapter()
            session.mount("http://", adapter)
            session.mount("https://", adapter)
            with self.assertRaises(ConnectionError):
                session.get("https://source.example/file.zip", timeout=1)
            connect.assert_not_called()


    def test_streamed_response_keeps_owning_session_open_until_close(self):
        response = Response()
        response.status_code = 200
        response.raw = Mock()

        class FakeSession:
            def __init__(self):
                self.closed = False

            def mount(self, prefix, adapter):
                pass

            def request(self, method, url, **kwargs):
                return response

            def close(self):
                self.closed = True

        session = FakeSession()
        with patch("core.ingestion.public_http.Session", return_value=session):
            streamed = request("GET", "https://download.example/file.bin", stream=True)
            self.assertIs(streamed, response)
            self.assertFalse(session.closed)
            streamed.close()
            self.assertTrue(session.closed)


if __name__ == "__main__":
    unittest.main()
