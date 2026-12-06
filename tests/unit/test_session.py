from __future__ import annotations

import pytest

from lockkeeper.api.session import MAX_AGE_S, sign, verify

SECRET = b"s" * 32
NOW = 1_800_000_000


def test_a_signed_cookie_verifies_to_its_user() -> None:
    assert verify(sign("lee", SECRET, NOW), SECRET, NOW + 60) == "lee"


def test_the_value_is_username_issued_at_and_a_hex_mac() -> None:
    name, issued, mac = sign("lee", SECRET, NOW).split("|")
    assert (name, issued) == ("lee", str(NOW))
    assert len(mac) == 64
    int(mac, 16)


def test_a_changed_username_is_refused() -> None:
    _, issued, mac = sign("dana", SECRET, NOW).split("|")
    assert verify(f"lee|{issued}|{mac}", SECRET, NOW) is None


def test_a_changed_issue_time_is_refused() -> None:
    name, _, mac = sign("dana", SECRET, NOW).split("|")
    assert verify(f"{name}|{NOW + 1000}|{mac}", SECRET, NOW + 1000) is None


def test_another_secret_is_refused() -> None:
    assert verify(sign("lee", b"x" * 32, NOW), SECRET, NOW) is None


def test_the_cookie_expires_after_twelve_hours() -> None:
    cookie = sign("lee", SECRET, NOW)
    assert MAX_AGE_S == 43_200
    assert verify(cookie, SECRET, NOW + MAX_AGE_S) == "lee"
    assert verify(cookie, SECRET, NOW + MAX_AGE_S + 1) is None


def test_a_cookie_from_the_future_is_refused() -> None:
    assert verify(sign("lee", SECRET, NOW + 10), SECRET, NOW) is None


@pytest.mark.parametrize(
    "value", ["", "lee", "lee|1", "a|b|c", "lee|x|" + "0" * 64, "||", "a|1|2|3"]
)
def test_malformed_cookies_are_refused(value: str) -> None:
    assert verify(value, SECRET, NOW) is None


def test_a_username_with_a_pipe_cannot_be_signed() -> None:
    with pytest.raises(ValueError, match="'\\|'"):
        sign("le|e", SECRET, NOW)
