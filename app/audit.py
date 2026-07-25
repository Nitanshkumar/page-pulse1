"""Core audit logic: fetch a URL and run a set of checks against it."""
from __future__ import annotations

import time
from urllib.parse import urlparse

import httpx
from bs4 import BeautifulSoup

from app.schemas import AuditResult, CheckResult

REQUEST_TIMEOUT_SECONDS = 8.0


class UpstreamFetchError(Exception):
    """Raised when the target URL cannot be fetched (timeout, DNS, refused, etc.)."""

    def __init__(self, message: str) -> None:
        super().__init__(message)
        self.message = message


async def fetch_and_audit(url: str, client: httpx.AsyncClient) -> AuditResult:
    start = time.perf_counter()
    try:
        response = await client.get(
            url,
            timeout=REQUEST_TIMEOUT_SECONDS,
            follow_redirects=True,
            headers={"User-Agent": "PagePulse-Audit/1.0"},
        )
    except httpx.TimeoutException as exc:
        raise UpstreamFetchError(f"Request to {url} timed out after {REQUEST_TIMEOUT_SECONDS}s") from exc
    except httpx.RequestError as exc:
        raise UpstreamFetchError(f"Could not reach {url}: {exc}") from exc

    elapsed_ms = round((time.perf_counter() - start) * 1000, 2)

    checks: list[CheckResult] = []
    checks.append(
        CheckResult(
            name="response_time",
            passed=elapsed_ms < 2000,
            message=f"Responded in {elapsed_ms}ms"
            + ("" if elapsed_ms < 2000 else " (slower than 2000ms budget)"),
        )
    )
    checks.append(
        CheckResult(
            name="status_code",
            passed=response.status_code < 400,
            message=f"Status code {response.status_code}",
        )
    )

    title = None
    meta_description = None
    h1_count = None
    word_count = None
    internal_links = None
    external_links = None

    content_type = response.headers.get("content-type", "")
    if "text/html" in content_type:
        soup = BeautifulSoup(response.text, "html.parser")

        title_tag = soup.find("title")
        title = title_tag.get_text(strip=True) if title_tag else None
        checks.append(
            CheckResult(
                name="title_tag",
                passed=bool(title),
                message="Title present" if title else "Missing <title> tag",
            )
        )

        meta_tag = soup.find("meta", attrs={"name": "description"})
        meta_description = meta_tag.get("content", "").strip() if meta_tag else None
        checks.append(
            CheckResult(
                name="meta_description",
                passed=bool(meta_description),
                message="Meta description present"
                if meta_description
                else "Missing meta description",
            )
        )

        h1_tags = soup.find_all("h1")
        h1_count = len(h1_tags)
        checks.append(
            CheckResult(
                name="single_h1",
                passed=h1_count == 1,
                message=f"Found {h1_count} <h1> tag(s)"
                + ("" if h1_count == 1 else " (expected exactly 1)"),
            )
        )

        word_count = len(soup.get_text(separator=" ").split())

        parsed_target = urlparse(str(response.url))
        internal_links = 0
        external_links = 0
        for a in soup.find_all("a", href=True):
            href = a["href"]
            if href.startswith("#") or href.startswith("mailto:") or href.startswith("tel:"):
                continue
            parsed_href = urlparse(href)
            if not parsed_href.netloc or parsed_href.netloc == parsed_target.netloc:
                internal_links += 1
            else:
                external_links += 1

    return AuditResult(
        url=str(response.url),
        status_code=response.status_code,
        response_time_ms=elapsed_ms,
        title=title,
        meta_description=meta_description,
        h1_count=h1_count,
        word_count=word_count,
        internal_links=internal_links,
        external_links=external_links,
        checks=checks,
        cached=False,
    )
