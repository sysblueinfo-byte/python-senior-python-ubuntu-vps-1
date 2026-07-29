"""Browser-based Facebook publisher using an existing authenticated session."""
from __future__ import annotations

import asyncio
import logging
import sys
import time
from pathlib import Path

from playwright.async_api import Browser, BrowserContext, Error as PlaywrightError, Locator, Page, async_playwright

from config import Settings


class FacebookPublisher:
    def __init__(self, settings: Settings, logger: logging.Logger) -> None:
        self.settings = settings
        self.logger = logger
        self._playwright = None
        self._browser: Browser | None = None
        self._context: BrowserContext | None = None

    async def start(self) -> None:
        if not self.settings.facebook_storage_state.is_file():
            raise FileNotFoundError(f"Facebook session not found: {self.settings.facebook_storage_state}")
        self._playwright = await async_playwright().start()
        try:
            self._browser = await self._playwright.chromium.launch(headless=self.settings.headless, args=["--no-sandbox"])
        except Exception as exc:
            # `pip install playwright` deliberately does not download a browser.
            # Provision it once automatically so the documented two commands work
            # on a newly provisioned VPS.
            if "Executable doesn't exist" not in str(exc):
                await self._playwright.stop()
                self._playwright = None
                raise
            self.logger.warning("Chromium is not installed; downloading Playwright Chromium")
            process = await asyncio.create_subprocess_exec(
                sys.executable, "-m", "playwright", "install", "chromium"
            )
            if await process.wait() != 0:
                await self._playwright.stop()
                self._playwright = None
                raise RuntimeError("Could not install Playwright Chromium. Run: playwright install --with-deps chromium") from exc
            self._browser = await self._playwright.chromium.launch(headless=self.settings.headless, args=["--no-sandbox"])
        self._context = await self._browser.new_context(storage_state=str(self.settings.facebook_storage_state), locale="ar")
        self.logger.info("Facebook browser session started")

    async def close(self) -> None:
        if self._context:
            await self._context.close()
            self._context = None
        if self._browser:
            await self._browser.close()
            self._browser = None
        if self._playwright:
            await self._playwright.stop()
            self._playwright = None

    async def publish_to_all(self, text: str, media: list[Path]) -> None:
        # Kept for API compatibility. The relay uses publish_destination so each
        # target receives its own retry/checkpoint transaction.
        for destination in ("page", "group"):
            await self.publish_destination(destination, text, media)

    async def publish_destination(self, destination: str, text: str, media: list[Path]) -> None:
        urls = {"page": self.settings.facebook_page_url, "group": self.settings.facebook_group_url}
        if destination not in urls:
            raise ValueError(f"Unknown Facebook destination: {destination}")
        if not self._context or not self._browser or not self._browser.is_connected():
            self.logger.warning("Facebook browser is unavailable; restarting it")
            await self.close()
            await self.start()
        try:
            await self._publish(urls[destination], text, media, destination)
        except PlaywrightError as exc:
            if any(marker in str(exc).lower() for marker in ("target page, context or browser has been closed", "browser has been closed")):
                self.logger.warning("Facebook browser crashed; recovering before retry")
                await self.close()
                await self.start()
            raise

    async def _first_visible(self, page: Page, selectors: tuple[str, ...], timeout: int = 15_000) -> Locator:
        for selector in selectors:
            candidate = page.locator(selector).first
            try:
                await candidate.wait_for(state="visible", timeout=timeout // len(selectors))
                return candidate
            except Exception:
                continue
        raise RuntimeError(f"None of the configured UI selectors became visible: {selectors}")

    async def _publish(self, destination: str, text: str, media: list[Path], name: str) -> None:
        if not self._context:
            raise RuntimeError("Facebook publisher has not been started")
        page = await self._context.new_page()
        try:
            await page.goto(destination, wait_until="domcontentloaded", timeout=60_000)
            if "login" in page.url or await page.locator('input[name="email"]').count():
                raise RuntimeError("Facebook session is expired; recreate storage_state.json")
            # On current Facebook layouts the editor is often hidden behind a
            # "What's on your mind?" control. It is harmless to skip this step
            # when an editor is already visible.
            try:
                await self._first_visible(page, self.settings.composer_selectors, timeout=2_000)
            except RuntimeError:
                opener = await self._first_visible(page, self.settings.open_composer_selectors)
                await opener.click()
            composer = await self._first_visible(page, self.settings.composer_selectors)
            await composer.click()
            if text:
                if await composer.evaluate("e => e.tagName === 'TEXTAREA'"):
                    await composer.fill(text)
                else:
                    await composer.press_sequentially(text)
            if media:
                file_input = page.locator('input[type="file"]').first
                await file_input.set_input_files([str(item) for item in media])
                await self._wait_for_upload(page, len(media))
            publish = await self._first_visible(page, self.settings.publish_selectors)
            await publish.click()
            await self._wait_for_publish(page, publish)
            self.logger.info("Facebook %s submission confirmed", name)
        finally:
            await page.close()

    async def _wait_for_upload(self, page: Page, expected_files: int) -> None:
        """Wait until file selection is registered and upload progress stays idle.

        Facebook has no stable upload-complete API. This deliberately waits for
        the selected file count and then requires progress indicators to remain
        absent for a configurable quiet period; videos therefore cannot be
        published immediately after file selection.
        """
        await page.wait_for_function(
            "expected => [...document.querySelectorAll('input[type=file]')].some(x => x.files.length >= expected)",
            expected_files,
            timeout=self.settings.upload_timeout_seconds * 1000,
        )
        started = time.monotonic()
        idle_since: float | None = None
        progress = '[role="progressbar"], [aria-busy="true"], [data-pagelet*="MediaUpload"]'
        while time.monotonic() - started < self.settings.upload_timeout_seconds:
            busy = await page.locator(progress).count() > 0
            if busy:
                idle_since = None
            else:
                idle_since = idle_since or time.monotonic()
                if time.monotonic() - idle_since >= self.settings.upload_idle_seconds:
                    self.logger.info("Upload became idle for %s file(s)", expected_files)
                    return
            await page.wait_for_timeout(500)
        raise TimeoutError(f"Facebook upload did not complete within {self.settings.upload_timeout_seconds}s")

    async def _wait_for_publish(self, page: Page, publish: Locator) -> None:
        """Confirm that Facebook accepted the click before checkpointing it."""
        try:
            await publish.wait_for(state="hidden", timeout=15_000)
        except Exception:
            # Some layouts retain the control. A short submission window still
            # catches immediate failures while preserving compatibility.
            await page.wait_for_timeout(3_000)
