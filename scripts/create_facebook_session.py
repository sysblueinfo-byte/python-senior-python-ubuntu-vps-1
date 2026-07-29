"""Create a Playwright storage-state file after an interactive Facebook login.

Run this only on a trusted machine: python scripts/create_facebook_session.py
"""
from __future__ import annotations

import asyncio
from pathlib import Path

from playwright.async_api import async_playwright


async def main() -> None:
    root = Path(__file__).resolve().parents[1]
    destination = root / "storage_state.json"
    async with async_playwright() as playwright:
        browser = await playwright.chromium.launch(headless=False)
        context = await browser.new_context()
        page = await context.new_page()
        await page.goto("https://www.facebook.com/", wait_until="domcontentloaded")
        input("Log in to Facebook, then press Enter to save the session... ")
        await context.storage_state(path=str(destination))
        await browser.close()
    print(f"Saved {destination}")


if __name__ == "__main__":
    asyncio.run(main())
