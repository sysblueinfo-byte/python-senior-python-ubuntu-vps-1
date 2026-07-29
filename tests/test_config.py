from pathlib import Path

from config import Settings


def test_settings_accept_arabic_and_custom_selectors(monkeypatch, tmp_path: Path) -> None:
    values = {
        "TELEGRAM_API_ID": "123", "TELEGRAM_API_HASH": "hash",
        "TELEGRAM_SOURCE_CHANNEL": "@قناة", "FACEBOOK_STORAGE_STATE": "state.json",
        "FACEBOOK_PAGE_URL": "https://facebook.example/page", "FACEBOOK_GROUP_URL": "https://facebook.example/group",
        "FACEBOOK_COMPOSER_SELECTORS": "textarea, div[contenteditable=true]",
    }
    for key, value in values.items():
        monkeypatch.setenv(key, value)
    settings = Settings.from_env()
    assert settings.telegram_source_channel == "@قناة"
    assert settings.composer_selectors[0] == "textarea"
