"""Create and validate a Playwright storage-state file after Facebook login.

Run this only on a trusted machine: python scripts/create_facebook_session.py
The browser remains open while the user completes login; authentication is
detected automatically, so no manual confirmation can save a partial session.
"""
from __future__ import annotations

import asyncio
from pathlib import Path

from playwright.async_api import BrowserContext, Error as PlaywrightError, Page, async_playwright


LOGIN_TIMEOUT_SECONDS = 600
URL_SETTLE_SECONDS = 2.0

# Facebook changes its markup regularly and localizes aria labels. Any one of
# these controls is sufficient evidence that an authenticated home UI loaded.
AUTHENTICATED_SELECTORS = (
    '[aria-label*="Your profile"]', '[aria-label*="Your Profile"]', '[aria-label*="حسابك"]',
    '[aria-label*="Account"]', '[aria-label*="Messenger"]', '[aria-label*="مراسلة"]',
    '[aria-label*="Notifications"]', '[aria-label*="الإشعارات"]',
    'div[role="button"]:has-text("What’s on your mind")',
    'div[role="button"]:has-text("What\'s on your mind")',
    'div[role="button"]:has-text("بم تفكر")',
    '[aria-label="Create post"]', '[aria-label="إنشاء منشور"]',
)
COOKIE_DISMISS_SELECTORS = (
    'button:has-text("Allow all cookies")', 'button:has-text("Allow essential cookies")',
    'button:has-text("Only allow essential cookies")', 'button:has-text("قبول الكل")',
    'button:has-text("السماح بملفات تعريف الارتباط الأساسية")',
    '[data-cookiebanner="accept_button"]',
)
LOGIN_FAILURE_SELECTORS = (
    '[role="alert"]:has-text("incorrect")', '[role="alert"]:has-text("try again")',
    '[role="alert"]:has-text("غير صحيحة")', '[role="alert"]:has-text("حاول مرة أخرى")',
)


async def _visible(page: Page, selector: str, timeout: int = 250) -> bool:
    try:
        return await page.locator(selector).first.is_visible(timeout=timeout)
    except PlaywrightError:
        return False


async def _any_visible(page: Page, selectors: tuple[str, ...]) -> bool:
    for selector in selectors:
        if await _visible(page, selector):
            return True
    return False


async def _dismiss_cookies(page: Page) -> None:
    for selector in COOKIE_DISMISS_SELECTORS:
        if await _visible(page, selector):
            try:
                await page.locator(selector).first.click(timeout=1_000)
            except PlaywrightError:
                pass
            return


async def _authenticated(page: Page) -> bool:
    return await _any_visible(page, AUTHENTICATED_SELECTORS)


async def _wait_for_login(page: Page, timeout_seconds: int = LOGIN_TIMEOUT_SECONDS) -> None:
    """Wait for Facebook's post-login UI and reject known failure states."""
    loop = asyncio.get_running_loop()
    deadline = loop.time() + timeout_seconds
    current_url = page.url
    settled_since = loop.time()
    while loop.time() < deadline:
        await _dismiss_cookies(page)
        url = page.url.lower()
        if "checkpoint" in url:
            raise RuntimeError("Facebook checkpoint detected; complete the checkpoint in the browser and try again")
        if await _any_visible(page, LOGIN_FAILURE_SELECTORS):
            raise RuntimeError("Facebook login failed; check the account credentials or verification prompt")
        if page.url != current_url:
            current_url = page.url
            settled_since = loop.time()
        if loop.time() - settled_since >= URL_SETTLE_SECONDS and await _authenticated(page):
            return
        await page.wait_for_timeout(500)
    raise TimeoutError("Facebook login did not complete before the timeout; storage_state.json was not saved")


async def _validate_storage_state(playwright, state_path: Path) -> None:
    """Prove a newly saved state authenticates in an independent context."""
    context: BrowserContext | None = None
    browser = await playwright.chromium.launch(headless=True)
    try:
        context = await browser.new_context(storage_state=str(state_path), locale="ar")
        page = await context.new_page()
        await page.goto("https://www.facebook.com/", wait_until="domcontentloaded", timeout=60_000)
        await _wait_for_login(page, timeout_seconds=30)
    finally:
        if context is not None:
            await context.close()
        await browser.close()


async def main() -> None:
    root = Path(__file__).resolve().parents[1]
    destination = root / "storage_state.json"
    temporary = root / f".{destination.name}.tmp"
    temporary.unlink(missing_ok=True)
    try:
        async with async_playwright() as playwright:
            browser = await playwright.chromium.launch(headless=False)
            context: BrowserContext | None = None
            try:
                context = await browser.new_context()
                page = await context.new_page()
                await page.goto("https://www.facebook.com/", wait_until="domcontentloaded", timeout=60_000)
                print("Complete Facebook login in the browser. The session will be detected automatically.")
                await _wait_for_login(page)
                await context.storage_state(path=str(temporary))
            finally:
                if context is not None:
                    await context.close()
                await browser.close()

            await _validate_storage_state(playwright, temporary)
            temporary.replace(destination)
            destination.chmod(0o600)
    except Exception:
        temporary.unlink(missing_ok=True)
        raise

    print("Facebook session successfully created.")
    print("Saved storage_state.json was validated in a new browser context.")


if __name__ == "__main__":
    try:
        asyncio.run(main())
    except (PlaywrightError, RuntimeError, TimeoutError) as exc:
        print(f"Facebook session creation failed: {exc}")
        raise SystemExit(2) from exc
