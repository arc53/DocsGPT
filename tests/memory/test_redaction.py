"""Credentials are masked in what is kept for memory, and ordinary sentences are left alone."""

import time

import pytest

from docsgpt.memory.redaction import MASK, has_secret, redact


@pytest.mark.unit
@pytest.mark.parametrize(
    "said, secret",
    [
        ("my password is hunter2", "hunter2"),
        ("my password is correcthorse", "correcthorse"),
        ("The password was changed to Tr0ub4dor&3 yesterday", "Tr0ub4dor&3"),
        ("password for the vpn: hunter2", "hunter2"),
        ("DB_PASSWORD=swordfish", "swordfish"),
        ('{"api_key": "abcd1234efgh"}', "abcd1234efgh"),
        ("the api key is zx81-qq-77", "zx81-qq-77"),
        ("postgres://app:s3cr3t@db:5432/x", "s3cr3t"),
        ("Authorization: Bearer abcdefghijklmnop.qrst", "abcdefghijklmnop.qrst"),
        ("my pin is 4921", "4921"),
        ("aws AKIAIOSFODNN7EXAMPLE", "AKIAIOSFODNN7EXAMPLE"),
        ('{"password": "correct horse, battery"}', "battery"),
        (r'{\"password\": \"hunter2Zq9x\"}', "hunter2Zq9x"),
        ("Authorization: Token hunter2Zq9x", "hunter2Zq9x"),
        ("Authorization: hunter2Zq9xhunter2Zq9x", "hunter2Zq9x"),
        ("Cookie: theme=dark; sessionid=hunter2Zq9x", "hunter2Zq9x"),
        ("mysql --password swordfish -u root", "swordfish"),
        (r"-----BEGIN PRIVATE KEY-----\nMIIEvQIBADANBgkqhkiG9w0", "MIIEvQIBADAN"),
    ],
)
def test_a_credential_is_masked(said, secret):
    kept = redact(said)
    assert secret not in kept
    assert MASK in kept
    assert has_secret(said) and has_secret(kept)


@pytest.mark.unit
@pytest.mark.parametrize("unit", [
    "a.", "ab-", "http://a", "api ", "token ", "password=a ", "bearer ", "a:b@", "password='a ", "--token ",
    "cookie: a=", "\\",
])
def test_masking_takes_time_in_line_with_the_length(unit):
    """It runs while an answer is being saved, on text anyone may have written."""

    def _seconds(size):
        said = (unit * size)[:size]
        started = time.perf_counter()
        redact(said)
        return time.perf_counter() - started

    # Quadratic, this text took 35 seconds.
    assert _seconds(80_000) < 2


@pytest.mark.unit
@pytest.mark.parametrize(
    "said",
    [
        "max tokens: 4096",
        "The password is required for the staging site",
        "My password was reset",
        "The session token is stored in Redis",
        "Prefers Python and metric units",
        "The meeting is at 10:30 on 2026-12-28",
        "Authorization: ask the owner first",
        "Password rules: eight characters. Password help: https://example.com/reset1",
        "Run it with --max-tokens 4096",
        "",
    ],
)
def test_ordinary_text_is_kept(said):
    assert redact(said) == said
    assert not has_secret(said)
