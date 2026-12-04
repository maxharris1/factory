"""Tests for lib/account_diagnostics.py: strict redaction, hashed short fingerprints, and SQLite storage."""

from __future__ import annotations

import hashlib
import sqlite3

from lib import account_diagnostics


def test_scrub_text_redacts_secrets_emails_orgs_urls_and_raw_fingerprints() -> None:
    raw = (
        "auth failed for user@example.com org_12345678 "
        "4b0c6c5e-0000-4000-8000-00000000a001 "
        "fp=9f3e2a1b7c6d Bearer CanaryBearer9988 "
        "https://secret.example.com/oauth/callback?code=abc "
        "sk-ant-oat01-Zq7vW2xK9mP4rT8sY1uN6bH3cJ5dF0gL\x07\x00"
    )
    cleaned = account_diagnostics.scrub_text(raw)
    for forbidden in (
        "user@example.com",
        "org_12345678",
        "4b0c6c5e-0000-4000-8000-00000000a001",
        "9f3e2a1b7c6d",
        "CanaryBearer9988",
        "secret.example.com",
        "sk-ant-oat01-",
        "\x07",
        "\x00",
    ):
        assert forbidden not in cleaned


def test_scrub_text_clips_lines_and_bytes() -> None:
    lines = "\n".join(f"line-{i:03d}" for i in range(60))
    clipped = account_diagnostics.scrub_text(lines)
    out_lines = clipped.splitlines()
    assert len(out_lines) == account_diagnostics.MAX_LINES
    assert out_lines[-1] == "line-059"

    huge = "a" * (account_diagnostics.MAX_OUTPUT_BYTES * 3)
    assert len(account_diagnostics.scrub_text(huge).encode("utf-8")) <= account_diagnostics.MAX_OUTPUT_BYTES


def test_short_fingerprint_is_hashed_and_never_exposes_raw_prefix() -> None:
    raw_fp = "9f3e2a1b7c6d"
    short = account_diagnostics.short_fingerprint(raw_fp)
    assert len(short) == 8
    assert short == hashlib.sha256(raw_fp.encode("utf-8")).hexdigest()[:8]
    assert not raw_fp.startswith(short)
    assert account_diagnostics.short_fingerprint("not-a-hex-fp!") == ""
    assert account_diagnostics.short_fingerprint(None) == ""


def test_record_and_read_all_round_trip_and_preserve_metadata() -> None:
    conn = sqlite3.connect(":memory:")
    try:
        assert account_diagnostics.read_all(conn) == {}
        account_diagnostics.record(
            conn,
            account="cursor-b",
            device="pc",
            now=1_800_000_000.0,
            source="doctor",
            exit_code=1,
            cli_version="cursor-agent 1.2.3",
            fingerprint="abcdef123456",
            gh_status="ok",
            detail="not logged in (user@example.com)",
            raw_output="Bearer secret123\nerror: login required",
        )
        # Follow-up signin diagnostic without cli_version preserves prior cli_version.
        account_diagnostics.record(
            conn,
            account="cursor-b",
            device="pc",
            now=1_800_000_060.0,
            source="signin",
            exit_code=0,
            detail="ok",
            raw_output="signed in",
        )
        rows = account_diagnostics.read_all(conn)
    finally:
        conn.close()

    diag = rows[("cursor-b", "pc")]
    assert diag.source == "signin"
    assert diag.cli_version == "cursor-agent 1.2.3"
    assert diag.fingerprint_short == hashlib.sha256(b"abcdef123456").hexdigest()[:8]
    assert diag.gh_status == "ok"
    assert diag.detail == "ok"
    assert diag.redacted_output == "signed in"
