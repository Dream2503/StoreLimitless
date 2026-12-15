import pytest

from core.distributed.security import NonceStore, ReplayError, sign_request, verify_request


def test_signed_request_verifies_once_and_rejects_replay():
    secret = "x" * 48
    body = b'{"job_id":"job"}'
    headers = sign_request(secret, "POST", "/worker/jobs", body, timestamp=1000,
                           nonce="0123456789abcdef")
    store = NonceStore()
    verify_request(secret, "POST", "/worker/jobs", body, headers, store, now=1000)
    with pytest.raises(ReplayError):
        verify_request(secret, "POST", "/worker/jobs", body, headers, store, now=1000)


def test_signature_binds_method_path_and_body():
    secret = "x" * 48
    body = b"first"
    headers = sign_request(secret, "POST", "/worker/jobs", body, timestamp=1000,
                           nonce="0123456789abcdef")
    with pytest.raises(PermissionError):
        verify_request(secret, "POST", "/worker/jobs", b"second", headers, NonceStore(), now=1000)


def test_stale_request_is_rejected():
    secret = "x" * 48
    headers = sign_request(secret, "POST", "/worker/jobs", b"", timestamp=900,
                           nonce="0123456789abcdef")
    with pytest.raises(ReplayError):
        verify_request(secret, "POST", "/worker/jobs", b"", headers, NonceStore(), now=1000)
