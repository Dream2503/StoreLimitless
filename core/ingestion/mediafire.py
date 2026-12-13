Failed to create stream fd: Operation not permitted
Failed to create stream fd: Operation not permitted
Failed to create stream fd: Operation not permitted
"""Resolve MediaFire share pages through the server's Playwright browser."""

from __future__ import annotations

import asyncio
import os
from dataclasses import dataclass
from urllib.parse import urlsplit

from core.ingestion.browser import ensure_playwright_chromium
from core.ingestion.public_http import validate_public_url

MEDIAFIRE_HOST = "mediafire.com"


@dataclass(frozen=True, slots=True)
class MediaFireDownload:
    """The browser-resolved download URL and the session data it needs."""

    url: str
    filename: str
    cookie_header: str = ""
    referer: str = ""


def is_mediafire_url(link: str) -> bool:
    """Return true only for a credential-free MediaFire share-page URL."""

    try:
        parsed = urlsplit(str(link).strip())
    except ValueError:
        return False
    host = (parsed.hostname or "").lower().rstrip(".")
    return (
        parsed.scheme in {"http", "https"}
        and not parsed.username
        and not parsed.password
        and (host == MEDIAFIRE_HOST or host.endswith("." + MEDIAFIRE_HOST))
        and bool(parsed.path)
    )


async def resolve_mediafire_download(link: str) -> MediaFireDownload:
    """Open a MediaFire share page and capture its real browser download."""

    if not is_mediafire_url(link):
        raise ValueError("Expected a MediaFire share-page URL")
    # Validate before starting Chromium so a hostile DNS answer is rejected even
    # when the browser never gets as far as issuing its first request.
    validate_public_url(link)

    from playwright.async_api import TimeoutError as PlaywrightTimeoutError
    from playwright.async_api import async_playwright

    executable = await asyncio.to_thread(ensure_playwright_chromium)
    browser = None
    playwright = await async_playwright().start()
    try:
        args = ["--disable-dev-shm-usage", "--disable-background-networking"]
        if os.name != "nt" and hasattr(os, "geteuid") and os.geteuid() == 0:
            args.append("--no-sandbox")
        browser = await playwright.chromium.launch(
            headless=True, executable_path=str(executable), args=args,
        )
        context = await browser.new_context(
            accept_downloads=True, ignore_https_errors=False, service_workers="block",
        )

        async def filter_request(route):
            try:
                validate_public_url(route.request.url)
            except (ValueError, OSError):
                await route.abort()
            else:
                await route.continue_()

        await context.route("**/*", filter_request)
        page = await context.new_page()
        page.set_default_timeout(15000)
        page.set_default_navigation_timeout(60000)
        response = await page.goto(link, wait_until="domcontentloaded", timeout=60000)
        if response is not None and response.status >= 400:
            raise OSError(f"MediaFire page returned HTTP {response.status}")

        selectors = (
            "a#downloadButton", "a[id*='download' i]", "a[href*='/download/' i]",
            "button:has-text('Download')", "a:has-text('Download')",
        )
        download = None
        for selector in selectors:
            locator = page.locator(selector).first
            if await locator.count() == 0 or not await locator.is_visible():
                continue
            try:
                async with page.expect_download(timeout=30000) as event:
                    await locator.click()
                download = await event.value
                break
            except PlaywrightTimeoutError:
                continue
        if download is None:
            raise RuntimeError("MediaFire did not expose a browser download button")

        download_url = download.url
        validate_public_url(download_url)
        cookies = await context.cookies(download_url)
        cookie_header = "; ".join(
            f"{cookie['name']}={cookie['value']}"
            for cookie in cookies if cookie.get("name") and cookie.get("value") is not None
        )
        return MediaFireDownload(
            url=download_url,
            filename=download.suggested_filename or "MediaFire download",
            cookie_header=cookie_header,
            referer=page.url or link,
        )
    finally:
        if browser is not None:
            await browser.close()
        await playwright.stop()
