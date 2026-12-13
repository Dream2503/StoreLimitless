"""Resolve public MediaFire file pages into temporary direct-download URLs.

The returned URL is ephemeral and must be used immediately. Never persist or log it.
"""
from __future__ import annotations

import re
from html import unescape
from urllib.parse import urljoin, urlsplit

from core.ingestion.public_http import get, validate_public_url

_MEDIAFIRE_HOSTS = {"mediafire.com", "www.mediafire.com", "mfi.re"}
_FILE_ID = re.compile(r"^[A-Za-z0-9_-]{6,64}$")
_LINK_PATTERNS = (
    re.compile(r'''(?:href|data-href)\s*=\s*["']([^"']+)["']''', re.IGNORECASE),
    re.compile(r'''(?:downloadUrl|download_url)\s*[:=]\s*["']([^"']+)["']''', re.IGNORECASE),
)


def is_mediafire_url(link: str) -> bool:
    """Return whether *link* is a MediaFire file host URL."""
    try:
        parsed = urlsplit(link)
        host = (parsed.hostname or "").lower().removeprefix("www.")
        return parsed.scheme.lower() in {"http", "https"} and host in {"mediafire.com", "mfi.re"}
    except ValueError:
        return False


def _validate_file_page(link: str) -> None:
    parsed = urlsplit(link)
    host = (parsed.hostname or "").lower()
    if parsed.scheme.lower() != "https" or host not in _MEDIAFIRE_HOSTS:
        raise ValueError("Expected a public HTTPS MediaFire file link")
    if parsed.username is not None or parsed.password is not None:
        raise ValueError("MediaFire links containing credentials are not supported")
    if not parsed.path.startswith(("/file/", "/?")) and not parsed.query:
        raise ValueError("Expected a MediaFire single-file share page")
    match = re.search(r"/file/([A-Za-z0-9_-]{6,64})(?:/|$)", parsed.path)
    if parsed.path.startswith("/file/") and (match is None or not _FILE_ID.fullmatch(match.group(1))):
        raise ValueError("Invalid MediaFire file identifier")
    validate_public_url(link)


def _candidate_links(page: str, base_url: str) -> list[str]:
    candidates: list[str] = []
    for pattern in _LINK_PATTERNS:
        for match in pattern.finditer(page):
            raw = unescape(match.group(1)).replace("\\/", "/").replace("&amp;", "&")
            if "download" not in raw.lower() and "mediafire" not in raw.lower():
                continue
            candidate = urljoin(base_url, raw)
            if candidate not in candidates:
                candidates.append(candidate)
    return candidates


def resolve_mediafire_download(link: str) -> tuple[str, str | None, int | None]:
    """Resolve a public MediaFire share page.

    Returns (temporary_download_url, filename, size). Raises a clear error when
    MediaFire presents a permission, CAPTCHA, or non-download page.
    """
    _validate_file_page(link)
    response = get(
        link,
        allow_redirects=True,
        stream=False,
        headers={"User-Agent": "Mozilla/5.0", "Accept": "text/html"},
        timeout=(15, 30),
    )
    try:
        if not response.ok:
            raise OSError(f"MediaFire returned HTTP {response.status_code}")
        content_type = response.headers.get("Content-Type", "").lower()
        if "text/html" not in content_type and not response.text.lstrip().lower().startswith(("<!doctype html", "<html")):
            return response.url, None, int(response.headers.get("Content-Length") or 0) or None

        body = response.text
        if re.search(r"(captcha|recaptcha|verify you are human)", body, re.IGNORECASE):
            raise PermissionError("MediaFire requires a CAPTCHA or human verification; this cannot be completed by StoreLimitless")
        if re.search(r"(login to|sign in to|private file|request access)", body, re.IGNORECASE):
            raise PermissionError("This MediaFire file is not publicly downloadable; sign-in or access is required")

        filename_match = re.search(r'<(?:meta|title)[^>]*(?:content=["\']([^"\']+)["\']|>(.*?)</title>)', body, re.IGNORECASE | re.DOTALL)
        filename = None
        if filename_match:
            filename = unescape(filename_match.group(1) or filename_match.group(2) or "").strip()
            filename = re.sub(r"\s*[|•-]\s*MediaFire.*$", "", filename, flags=re.IGNORECASE).strip() or None

        candidates = _candidate_links(body, response.url)
    finally:
        response.close()

    for candidate in candidates:
        try:
            validate_public_url(candidate)
        except (ValueError, OSError):
            continue
        parsed = urlsplit(candidate)
        candidate_host = (parsed.hostname or "").lower()
        if candidate_host not in {"mediafire.com", "www.mediafire.com"} and not candidate_host.endswith(".mediafire.com"):
            continue
        if "/download/" not in parsed.path and "download" not in parsed.query.lower():
            continue
        probe = get(
            candidate, stream=True, allow_redirects=True,
            headers={"User-Agent": "Mozilla/5.0", "Accept-Encoding": "identity"},
            timeout=(15, 30),
        )
        try:
            if not probe.ok:
                continue
            final_type = probe.headers.get("Content-Type", "").lower()
            if "text/html" in final_type:
                continue
            final_url = probe.url
            raw_size = probe.headers.get("Content-Length", "")
            size = int(raw_size) if raw_size.isdecimal() and int(raw_size) > 0 else None
            disposition = probe.headers.get("Content-Disposition", "")
            name_match = re.search(r'filename\*?=(?:UTF-8\'\'|")?([^";]+)', disposition, re.IGNORECASE)
            if name_match:
                filename = unescape(name_match.group(1).strip().strip('"')) or filename
            return final_url, filename, size
        finally:
            probe.close()

    raise ValueError("Could not resolve a public MediaFire download. The file may be unavailable, private, or require a browser verification step.")
