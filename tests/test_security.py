"""Regression tests for password hashing, signed tokens, and public share IDs."""
from __future__ import annotations

import base64
import hashlib
import hmac
import importlib.util
import json
import sys
from contextlib import contextmanager
from pathlib import Path
from types import ModuleType, SimpleNamespace
from unittest.mock import patch

import bcrypt
import pytest


@pytest.fixture(scope="module")
def security():
    """Load real helpers with database/JWT dependencies safely stubbed."""
    models = ModuleType("backend.database.models")

    class File:
        pass

    class Directory:
        pass

    models.File = File
    models.Directory = Directory
    connection = ModuleType("backend.database.connection")
    connection.POOL = None
    jwt_handler = ModuleType("backend.server.jwt_handler")
    jwt_handler.SECRET_KEY = "test-only-secret-never-used-in-production"

    source = Path(__file__).resolve().parents[1] / "backend" / "server" / "security.py"
    spec = importlib.util.spec_from_file_location("_storelimitless_security_test", source)
    assert spec is not None and spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    with patch.dict(sys.modules, {
        "backend.database.models": models,
        "backend.database.connection": connection,
        "backend.server.jwt_handler": jwt_handler,
    }):
        spec.loader.exec_module(module)
    return module


def _signed_payload(security, payload) -> str:
    encoded = base64.urlsafe_b64encode(
        json.dumps(payload, separators=(",", ":"), sort_keys=True).encode()
    ).rstrip(b"=").decode("ascii")
    signature = hmac.new(
        security.SECRET_KEY.encode(), encoded.encode("ascii"), hashlib.sha256
    ).digest()
    return encoded + "." + base64.urlsafe_b64encode(signature).rstrip(b"=").decode("ascii")


def _zip_payload(security, **overrides):
    payload = {
        "file_ids": [11], "folder_ids": [], "username": "test-user",
        "exp": int(security.time()) + 300, "type": "zip",
    }
    payload.update(overrides)
    return payload


def _private_payload(security, **overrides):
    payload = {
        "file_id": 11, "username": "test-user", "type": "private-stream",
        "session_hash": hashlib.sha256(b"session").hexdigest(),
        "exp": int(security.time()) + 300,
    }
    payload.update(overrides)
    return payload


class FakeConnection:
    def __init__(self, row):
        self.row = row
        self.query = ""
        self.params = None

    def execute(self, query, params):
        self.query = query
        self.params = params
        return self

    def fetchone(self):
        return self.row


class FakePool:
    def __init__(self, row):
        self.connection_obj = FakeConnection(row)
        self.entered = False

    @contextmanager
    def connection(self):
        self.entered = True
        yield self.connection_obj


def test_password_hash_uses_existing_bcrypt_storage_format(security):
    encoded = security.hash_password("correct horse battery staple")
    assert encoded.startswith("$2b$12$")
    assert security.verify_password("correct horse battery staple", encoded)


def test_password_verification_rejects_wrong_password(security):
    encoded = security.hash_password("right-password")
    assert security.verify_password("wrong-password", encoded) is False


def test_password_verification_accepts_existing_bcrypt_hashes(security):
    legacy = bcrypt.hashpw(b"existing-password", bcrypt.gensalt(rounds=12)).decode("ascii")
    assert security.verify_password("existing-password", legacy)


@pytest.mark.parametrize(
    "stored_hash",
    [
        "",
        "not-bcrypt",
        "$2b$12$invalid",
        "$2b$12$" + "!" * 53,
        "$2b$99$" + "a" * 53,
        "💥",
    ],
)
def test_password_verification_rejects_malformed_hash_without_raising(security, stored_hash):
    assert security.verify_password("password", stored_hash) is False


def test_password_verification_keeps_legacy_72_byte_bcrypt_behavior(security):
    encoded = security.hash_password("a" * 72)
    assert security.verify_password("a" * 72 + "different-suffix", encoded)


def test_password_helpers_reject_non_string_inputs(security):
    with pytest.raises(TypeError, match="Password must be a string"):
        security.hash_password(None)


def test_zip_token_round_trip_deduplicates_selections(security):
    token = security.create_public_zip_token(
        [11, 11, 12], "test-user", folder_ids=[31, 31], session_token="login-session"
    )
    decoded = security.verify_public_zip_token(token)
    assert decoded["file_ids"] == [11, 12]
    assert decoded["folder_ids"] == [31]
    assert decoded["username"] == "test-user"
    assert decoded["session_hash"] == hashlib.sha256(b"login-session").hexdigest()


def test_zip_token_expiry_is_clamped_to_sixty_seconds(security, monkeypatch):
    monkeypatch.setattr(security, "time", lambda: 1000.9)
    token = security.create_public_zip_token([11], "test-user", expires_in=1)
    assert security.verify_public_zip_token(token)["exp"] == 1060


def test_zip_token_accepts_five_hundred_records(security):
    token = security.create_public_zip_token(list(range(1, 501)), "test-user")
    assert len(security.verify_public_zip_token(token)["file_ids"]) == 500


@pytest.mark.parametrize(
    "overrides",
    [
        {"file_ids": [], "folder_ids": []}, {"file_ids": [0]}, {"file_ids": [-1]},
        {"file_ids": [True]}, {"file_ids": [1, 1]}, {"folder_ids": [2, 2]},
        {"file_ids": list(range(1, 502))}, {"file_ids": "11"}, {"folder_ids": [False]},
        {"username": ""}, {"username": 7}, {"exp": True},
    ],
)
def test_zip_token_rejects_invalid_selection_fields(security, overrides):
    with pytest.raises(ValueError, match="Invalid or expired ZIP download token"):
        security.verify_public_zip_token(_signed_payload(security, _zip_payload(security, **overrides)))


@pytest.mark.parametrize("payload", [None, [], "not-an-object", 42])
def test_zip_token_rejects_signed_non_object_payloads(security, payload):
    with pytest.raises(ValueError, match="Invalid or expired ZIP download token"):
        security.verify_public_zip_token(_signed_payload(security, payload))


def test_zip_token_rejects_expired_payload(security):
    payload = _zip_payload(security, exp=int(security.time()) - 1)
    with pytest.raises(ValueError, match="Invalid or expired ZIP download token"):
        security.verify_public_zip_token(_signed_payload(security, payload))


def test_zip_token_rejects_non_hex_session_hash(security):
    payload = _zip_payload(security, session_hash="g" * 64)
    with pytest.raises(ValueError, match="Invalid or expired ZIP download token"):
        security.verify_public_zip_token(_signed_payload(security, payload))


def test_zip_token_rejects_tampering_and_malformed_input(security):
    token = security.create_public_zip_token([11], "test-user")
    # Change a payload character, not the final base64 character: the latter
    # can alter only unused padding bits and decode to the original token bytes.
    replacement = "A" if token[0] != "A" else "B"
    with pytest.raises(ValueError, match="Invalid or expired ZIP download token"):
        security.verify_public_zip_token(replacement + token[1:])
    with pytest.raises(ValueError, match="Invalid or expired ZIP download token"):
        security.verify_public_zip_token("not-a-token")


def test_public_stream_token_round_trip(security):
    token = security.create_public_stream_token(SimpleNamespace(id=73), "test-user")
    assert security.verify_public_stream_token(token) == {"file_id": 73, "username": "test-user"}


@pytest.mark.parametrize("invalid_id", [None, 0, -1, True, "73"])
def test_public_stream_token_requires_positive_persisted_id(security, invalid_id):
    with pytest.raises(ValueError, match="persisted file ID"):
        security.create_public_stream_token(SimpleNamespace(id=invalid_id), "test-user")


@pytest.mark.parametrize("payload", [None, [], "not-an-object", 42])
def test_stream_token_rejects_signed_non_object_payloads(security, payload):
    with pytest.raises(ValueError, match="Invalid public stream token"):
        security.verify_public_stream_token(_signed_payload(security, payload))


@pytest.mark.parametrize(
    "overrides",
    [
        {"file_id": 0}, {"file_id": -3}, {"file_id": True}, {"file_id": "11"},
        {"username": ""}, {"username": 42}, {"type": "unknown"},
    ],
)
def test_stream_token_rejects_invalid_signed_fields(security, overrides):
    with pytest.raises(ValueError, match="Invalid public stream token"):
        security.verify_public_stream_token(_signed_payload(security, _private_payload(security, **overrides)))


def test_legacy_public_stream_token_without_expiry_stays_supported(security):
    token = security.create_public_stream_token(SimpleNamespace(id=11), "test-user")
    assert "exp" not in security.verify_public_stream_token(token)


@pytest.mark.parametrize("token_type", ["private-stream", "private-download"])
def test_session_bound_stream_tokens_round_trip(security, token_type):
    token = security.create_session_bound_stream_token(
        SimpleNamespace(id=19), "test-user", "login-session",
        token_type=token_type, expires_in=300,
    )
    decoded = security.verify_public_stream_token(token)
    assert decoded["file_id"] == 19
    assert decoded["username"] == "test-user"
    assert decoded["type"] == token_type
    assert decoded["session_hash"] == hashlib.sha256(b"login-session").hexdigest()


def test_session_bound_stream_rejects_unsupported_type(security):
    with pytest.raises(ValueError, match="Invalid private stream token type"):
        security.create_session_bound_stream_token(
            SimpleNamespace(id=19), "test-user", "session", token_type="public"
        )


def test_private_stream_token_rejects_expiry(security):
    payload = _private_payload(security, exp=int(security.time()) - 1)
    with pytest.raises(ValueError, match="Invalid public stream token"):
        security.verify_public_stream_token(_signed_payload(security, payload))


def test_private_stream_token_rejects_non_hex_session_hash(security):
    payload = _private_payload(security, session_hash="z" * 64)
    with pytest.raises(ValueError, match="Invalid public stream token"):
        security.verify_public_stream_token(_signed_payload(security, payload))


def test_stream_token_rejects_signature_tampering(security):
    token = security.create_public_stream_token(SimpleNamespace(id=11), "test-user")
    replacement = "A" if token[-1] != "A" else "B"
    with pytest.raises(ValueError, match="Invalid public stream token"):
        security.verify_public_stream_token(token[:-1] + replacement)


@pytest.mark.parametrize(
    "function_name", ["create_public_share_id", "create_public_directory_share_id"]
)
def test_share_id_creators_use_owner_scoped_database_queries(security, monkeypatch, function_name):
    pool = FakePool({"public_slug": "a" * 32})
    monkeypatch.setattr(security, "POOL", pool)
    actual = getattr(security, function_name)(SimpleNamespace(id=21), "alice")
    assert actual == "a" * 32
    assert pool.entered
    assert "WHERE id = %s AND username = %s" in pool.connection_obj.query
    assert pool.connection_obj.params == (21, "alice")


@pytest.mark.parametrize(
    "function_name", ["create_public_share_id", "create_public_directory_share_id"]
)
def test_share_id_creators_reject_unpersisted_entities_before_query(security, monkeypatch, function_name):
    pool = FakePool(None)
    monkeypatch.setattr(security, "POOL", pool)
    with pytest.raises(ValueError, match="without an ID"):
        getattr(security, function_name)(SimpleNamespace(id=None), "alice")
    assert not pool.entered


@pytest.mark.parametrize(
    "function_name", ["create_public_share_id", "create_public_directory_share_id"]
)
@pytest.mark.parametrize("row", [None, {"public_slug": None}, {"public_slug": ""}])
def test_share_id_creators_reject_missing_database_slug(security, monkeypatch, function_name, row):
    monkeypatch.setattr(security, "POOL", FakePool(row))
    with pytest.raises(ValueError, match="Public slug not found"):
        getattr(security, function_name)(SimpleNamespace(id=21), "alice")


@pytest.mark.parametrize(
    ("function_name", "row", "expected"),
    [
        ("resolve_public_share_id", {"file_id": 41, "username": "alice"},
         {"file_id": 41, "username": "alice"}),
        ("resolve_public_directory_share_id", {"directory_id": 42, "username": "bob"},
         {"directory_id": 42, "username": "bob"}),
    ],
)
def test_share_id_resolvers_return_database_owner_and_identity(
    security, monkeypatch, function_name, row, expected
):
    pool = FakePool(row)
    monkeypatch.setattr(security, "POOL", pool)
    assert getattr(security, function_name)("a" * 32) == expected
    assert "WHERE public_slug = %s" in pool.connection_obj.query
    assert pool.connection_obj.params == ("a" * 32,)


@pytest.mark.parametrize(
    "function_name", ["resolve_public_share_id", "resolve_public_directory_share_id"]
)
def test_share_id_resolvers_return_none_for_unknown_slug(security, monkeypatch, function_name):
    monkeypatch.setattr(security, "POOL", FakePool(None))
    assert getattr(security, function_name)("b" * 32) is None
