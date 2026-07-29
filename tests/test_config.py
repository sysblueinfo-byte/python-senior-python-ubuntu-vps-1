from pathlib import Path

import pytest

from config import Settings


def test_settings_accept_arabic_and_custom_selectors(monkeypatch, tmp_path: Path) -> None:
    values = {
        "TELEGRAM_API_ID": "123", "TELEGRAM_API_HASH": "hash",
        "TELEGRAM_SOURCE_CHANNEL": "@قناة", "FACEBOOK_STORAGE_STATE": "state.json",
        "FACEBOOK_DESTINATIONS": "https://facebook.example/page, https://facebook.example/group",
        "FACEBOOK_COMPOSER_SELECTORS": "textarea, div[contenteditable=true]",
    }
    for key, value in values.items():
        monkeypatch.setenv(key, value)
    settings = Settings.from_env()
    assert settings.telegram_source_channel == "@قناة"
    assert settings.composer_selectors[0] == "textarea"
    assert settings.facebook_destinations == ("https://facebook.example/page", "https://facebook.example/group")


def test_settings_reject_invalid_boolean(monkeypatch) -> None:
    values = {
        "TELEGRAM_API_ID": "123", "TELEGRAM_API_HASH": "hash",
        "TELEGRAM_SOURCE_CHANNEL": "@channel", "FACEBOOK_STORAGE_STATE": "state.json",
        "FACEBOOK_DESTINATIONS": "https://facebook.example/page",
        "HEADLESS": "sometimes",
    }
    for key, value in values.items():
        monkeypatch.setenv(key, value)
    with pytest.raises(ValueError, match="HEADLESS"):
        Settings.from_env()
