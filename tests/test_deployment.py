from pathlib import Path


ROOT = Path(__file__).resolve().parents[1]


def test_systemd_and_installer_share_accessible_playwright_browser_path() -> None:
    service = (ROOT / "deploy" / "telegram-facebook-relay.service").read_text(encoding="utf-8")
    validator = (ROOT / "scripts" / "validate-ubuntu.sh").read_text(encoding="utf-8")
    expected = "/opt/telegram-facebook-relay/.playwright-browsers"

    assert f"Environment=PLAYWRIGHT_BROWSERS_PATH={expected}" in service
    assert 'PLAYWRIGHT_BROWSERS_PATH="${PLAYWRIGHT_BROWSERS_PATH:-$PROJECT_ROOT/.playwright-browsers}"' in validator
    assert 'python3 -m playwright install --with-deps chromium' in validator


def test_sensitive_runtime_files_are_not_tracked() -> None:
    gitignore = (ROOT / ".gitignore").read_text(encoding="utf-8")
    assert ".env" in gitignore
    assert "*.session" in gitignore
    assert "storage_state.json" in gitignore
    assert ".playwright-browsers/" in gitignore
