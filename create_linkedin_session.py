#!/usr/bin/env python3
"""
Create the LinkedIn session file that enrich_linkedin.py needs.

Opens a browser, waits for you to log in by hand (including 2FA / CAPTCHA),
then saves the resulting cookies + storage state to linkedin_session.json.

    python3 create_linkedin_session.py

Do this once with a throwaway account. The session file is credentials in
plain text -- it is gitignored, keep it that way.
"""

from __future__ import annotations

import asyncio
import os

from yc_scrape import HERE, log

try:
    from linkedin_scraper import BrowserManager, wait_for_manual_login
except ImportError:
    raise SystemExit(
        "linkedin_scraper is not installed.\n"
        "  pip3 install -r requirements-linkedin.txt\n"
        "  playwright install chromium"
    )

SESSION = os.path.join(HERE, "linkedin_session.json")


async def create(timeout_ms: int = 300_000) -> None:
    async with BrowserManager(headless=False) as browser:
        await browser.page.goto("https://www.linkedin.com/login")
        log("[session] Log in in the browser window -- you have 5 minutes.")
        log("[session] Finish any 2FA/CAPTCHA and wait for the feed to load.")

        try:
            await wait_for_manual_login(browser.page, timeout=timeout_ms)
        except Exception as e:
            raise SystemExit(f"[session] login not detected: {e}")

        await browser.save_session(SESSION)
        log(f"[session] saved -> {SESSION}")
        log("[session] Now run: python3 enrich_linkedin.py --limit 5")


if __name__ == "__main__":
    asyncio.run(create())
