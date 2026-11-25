"""Focused tests for account profile isolation and Windows download safety."""

from __future__ import annotations

import sys
from pathlib import Path

import pytest

CODE_DIR = Path(__file__).resolve().parents[1] / "code"
if str(CODE_DIR) not in sys.path:
    sys.path.insert(0, str(CODE_DIR))

from engine.download import (
    build_safe_download_path,
    sanitize_windows_component,
    validate_saved_file,
)
from engine.profiles import resolve_account_profile, sanitize_error_text


def test_windows_safe_naming_and_existing_file_protection(tmp_path: Path) -> None:
    assert sanitize_windows_component("CON.pdf") == "_CON.pdf"
    assert sanitize_windows_component('ACORD: 130*?.pdf') == "ACORD_ 130__.pdf"
    assert sanitize_windows_component("../../secret.pdf") == "secret.pdf"

    first_path = build_safe_download_path(tmp_path, "ACORD 130 - SOS TOWING INC.pdf")
    assert first_path == (tmp_path / "ACORD 130 - SOS TOWING INC" / "ACORD 130 - SOS TOWING INC.pdf").resolve()

    first_path.parent.mkdir(parents=True, exist_ok=True)
    first_path.write_bytes(b"%PDF-1.4 sample content")
    validate_saved_file(first_path)

    # Existing file must not be overwritten; timestamp suffix added instead
    second_path = build_safe_download_path(tmp_path, "ACORD 130 - SOS TOWING INC.pdf")
    assert second_path != first_path
    assert second_path.parent == first_path.parent
    assert second_path.name.startswith("ACORD 130 - SOS TOWING INC_")
    assert second_path.suffix == ".pdf"


def test_validate_saved_file_rejects_empty_and_html_login_pages(tmp_path: Path) -> None:
    empty = tmp_path / "empty.pdf"
    empty.write_bytes(b"")
    with pytest.raises(RuntimeError, match="empty"):
        validate_saved_file(empty)

    html_disguised = tmp_path / "ACORD.pdf"
    html_disguised.write_text("<!DOCTYPE html><html><body>Login Required</body></html>", encoding="utf-8")
    with pytest.raises(RuntimeError, match="HTML login or error page"):
        validate_saved_file(html_disguised)


def test_account_profile_isolation_and_secret_scrubbing() -> None:
    env = {
        "PORTAL_URL": "https://iq.wcinsnow.com/",
        "PORTAL_USERNAME": "alice@example.com",
        "PORTAL_PASSWORD": "AliceSuperSecretPassword!",
        "IQ_ALT_USERNAME": "bob@example.com",
        "IQ_ALT_PASSWORD": "BobOtherSecretPassword!",
    }

    creds_a = resolve_account_profile("iq_default", bot_id="iq_acord", env_override=env)
    creds_b = resolve_account_profile("iq_alt", bot_id="iq_acord", env_override=env)

    assert creds_a.username == "alice@example.com"
    assert creds_b.username == "bob@example.com"
    assert creds_a.password != creds_b.password
    assert "AliceSuperSecretPassword!" not in repr(creds_a)

    # Profile cannot be used for an unauthorized bot
    with pytest.raises(RuntimeError, match="not authorized"):
        resolve_account_profile("iq_default", bot_id="demo_portal", env_override=env)

    # Error scrubbing removes credentials
    scrubbed = sanitize_error_text(
        "Failed login for alice@example.com with AliceSuperSecretPassword!", creds_a
    )
    assert "alice@example.com" not in scrubbed
    assert "AliceSuperSecretPassword!" not in scrubbed
    assert "[REDACTED]" in scrubbed
