import pytest

from app.core.security import hash_password, verify_password


def test_hash_password_returns_a_salted_argon2id_hash() -> None:
    candidate = "correct horse battery staple"

    first_hash = hash_password(candidate)
    second_hash = hash_password(candidate)

    assert first_hash != candidate
    assert first_hash != second_hash
    assert first_hash.startswith("$argon2id$")


def test_verify_password_accepts_the_matching_password() -> None:
    candidate = "correct horse battery staple"

    assert verify_password(candidate, hash_password(candidate))


def test_verify_password_rejects_a_mismatch() -> None:
    password_hash = hash_password("correct horse battery staple")

    assert not verify_password("wrong password", password_hash)


@pytest.mark.parametrize("password_hash", ["", "not-a-valid-hash"])
def test_verify_password_rejects_malformed_hash(password_hash: str) -> None:
    assert not verify_password("any password", password_hash)
