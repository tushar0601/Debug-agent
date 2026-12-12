"""Real Argon2id and JWT checks using synthetic, isolated credentials."""

import base64
import json
from datetime import UTC, datetime
from uuid import uuid4

import jwt
import pytest
from argon2 import extract_parameters
from argon2.low_level import Type

from backend.app.core.security import (
    InvalidAccessToken,
    create_access_token,
    decode_access_token,
    hash_password,
    verify_password,
)
from shared.config import BackendSettings
from shared.enums import UserRole


@pytest.fixture
def settings():
    return BackendSettings(_env_file=None)


def valid_payload():
    now = int(datetime.now(UTC).timestamp())
    return {"sub": str(uuid4()), "role": "USER", "iat": now, "exp": now + 86400}


def sign(payload, settings):
    return jwt.encode(payload, settings.jwt_secret_key.get_secret_value(), algorithm="HS256")


def test_password_hashing_uses_argon2id_with_distinct_salts():
    password = "  test-only-Passphrase-\u03bb  "
    first, second = hash_password(password), hash_password(password)
    assert first != second
    assert password not in first
    assert first.startswith("$argon2id$")
    params = extract_parameters(first)
    assert params.type == Type.ID
    assert (params.memory_cost, params.time_cost, params.parallelism) == (65536, 3, 4)
    assert verify_password(password, first)
    assert verify_password(password, second)
    assert not verify_password("incorrect-password", first)
    assert not verify_password(password.strip(), first)


@pytest.mark.parametrize("stored_hash", ["", "not-an-argon2-hash", "$argon2id$broken"])
def test_malformed_stored_hash_fails_closed(stored_hash):
    assert verify_password("test-password", stored_hash) is False


@pytest.mark.parametrize("role", [UserRole.ADMIN, UserRole.USER])
def test_token_roundtrip_and_24_hour_lifetime(settings, role):
    user_id = uuid4()
    before = int(datetime.now(UTC).timestamp())
    token = create_access_token(user_id, role, settings)
    claims = decode_access_token(token, settings)
    assert claims.sub == user_id
    assert claims.role == role
    assert claims.exp - claims.iat == 86400
    assert before <= claims.iat <= int(datetime.now(UTC).timestamp())
    payload = jwt.decode(token, settings.jwt_secret_key.get_secret_value(), algorithms=["HS256"])
    assert set(payload) == {"sub", "role", "iat", "exp"}


@pytest.mark.parametrize("missing", ["sub", "role", "iat", "exp"])
def test_missing_claims_are_rejected(settings, missing):
    payload = valid_payload()
    del payload[missing]
    with pytest.raises(InvalidAccessToken, match="Invalid or expired access token"):
        decode_access_token(sign(payload, settings), settings)


@pytest.mark.parametrize("claim,value", [
    ("sub", "not-a-uuid"), ("sub", 123), ("sub", None),
    ("role", "SUPERADMIN"), ("role", 1), ("role", None),
    ("iat", "123"), ("iat", True), ("iat", 1.5), ("iat", -1),
    ("exp", "9999999999"), ("exp", True), ("exp", 9999999999.5),
])
def test_invalid_claim_types_and_values_are_rejected(settings, claim, value):
    payload = valid_payload()
    payload[claim] = value
    with pytest.raises(InvalidAccessToken):
        decode_access_token(sign(payload, settings), settings)


@pytest.mark.parametrize("scenario", ["expired", "future_iat", "reversed", "excess_lifetime"])
def test_invalid_token_times_are_rejected(settings, scenario):
    payload = valid_payload()
    now = payload["iat"]
    if scenario == "expired":
        payload.update(iat=now - 86401, exp=now - 1)
    elif scenario == "future_iat":
        payload.update(iat=now + 3600, exp=now + 90000)
    elif scenario == "reversed":
        payload.update(iat=now, exp=now - 1)
    else:
        payload["exp"] += 1
    with pytest.raises(InvalidAccessToken):
        decode_access_token(sign(payload, settings), settings)


def test_wrong_signature_and_altered_role_are_rejected(settings):
    payload = valid_payload()
    wrong_signature = jwt.encode(payload, "different-test-only-key-" * 4, algorithm="HS256")
    token = sign(payload, settings)
    header, _, signature = token.split(".")
    payload["role"] = "ADMIN"
    tampered_payload = base64.urlsafe_b64encode(json.dumps(payload).encode()).rstrip(b"=").decode()
    for invalid in (wrong_signature, f"{header}.{tampered_payload}.{signature}"):
        with pytest.raises(InvalidAccessToken) as error:
            decode_access_token(invalid, settings)
        assert str(error.value) == "Invalid or expired access token"
        assert invalid not in str(error.value)


@pytest.mark.parametrize("algorithm", ["HS384", "none"])
def test_token_header_cannot_select_algorithm(settings, algorithm):
    key = settings.jwt_secret_key.get_secret_value() if algorithm != "none" else ""
    token = jwt.encode(valid_payload(), key, algorithm=algorithm)
    with pytest.raises(InvalidAccessToken):
        decode_access_token(token, settings)


@pytest.mark.parametrize("token", ["", "invalid-token", "a.b.c"])
def test_malformed_tokens_are_rejected(settings, token):
    with pytest.raises(InvalidAccessToken):
        decode_access_token(token, settings)
