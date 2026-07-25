"""Tests for the Page Pulse API.

Outbound HTTP is mocked with respx so tests are fast, deterministic,
and never depend on the network or a real target site.
"""
from __future__ import annotations

import httpx
import pytest
import respx
from fastapi.testclient import TestClient

from app.main import app, cache, rate_limiter

SAMPLE_HTML = """
<html>
  <head>
    <title>Example Domain</title>
    <meta name="description" content="An example page for testing.">
  </head>
  <body>
    <h1>Welcome</h1>
    <p>Some body copy with a handful of words in it.</p>
    <a href="/about">About</a>
    <a href="https://external.example/partner">Partner</a>
  </body>
</html>
"""


@pytest.fixture(autouse=True)
def _reset_state():
    """Every test starts with a clean cache and rate-limit bucket."""
    cache.clear()
    rate_limiter._hits.clear()
    yield


@pytest.fixture
def client():
    with TestClient(app) as c:
        yield c


def test_health_check(client):
    resp = client.get("/health")
    assert resp.status_code == 200
    assert resp.json() == {"status": "ok"}


def test_rejects_invalid_url(client):
    resp = client.post("/audit", json={"url": "not-a-url"})
    assert resp.status_code == 422  # FastAPI validation error


def test_rejects_missing_url(client):
    resp = client.post("/audit", json={})
    assert resp.status_code == 422


@respx.mock
def test_successful_audit_returns_parsed_fields(client):
    respx.get("https://example.com/").mock(
        return_value=httpx.Response(200, text=SAMPLE_HTML, headers={"content-type": "text/html"})
    )

    resp = client.post("/audit", json={"url": "https://example.com/"})
    assert resp.status_code == 200
    body = resp.json()

    assert body["status_code"] == 200
    assert body["title"] == "Example Domain"
    assert body["meta_description"] == "An example page for testing."
    assert body["h1_count"] == 1
    assert body["internal_links"] == 1
    assert body["external_links"] == 1
    assert body["cached"] is False
    assert "x-request-id" in resp.headers


@respx.mock
def test_second_request_is_served_from_cache(client):
    route = respx.get("https://example.com/").mock(
        return_value=httpx.Response(200, text=SAMPLE_HTML, headers={"content-type": "text/html"})
    )

    first = client.post("/audit", json={"url": "https://example.com/"})
    second = client.post("/audit", json={"url": "https://example.com/"})

    assert first.json()["cached"] is False
    assert second.json()["cached"] is True
    # The upstream site should only have been fetched once.
    assert route.call_count == 1


@respx.mock
def test_upstream_timeout_returns_structured_502(client):
    respx.get("https://slow.example/").mock(side_effect=httpx.TimeoutException("timed out"))

    resp = client.post("/audit", json={"url": "https://slow.example/"})
    assert resp.status_code == 502
    body = resp.json()
    assert body["error"]["code"] == "upstream_unreachable"
    assert "request_id" in body


@respx.mock
def test_upstream_connection_error_returns_structured_502(client):
    respx.get("https://unreachable.example/").mock(
        side_effect=httpx.ConnectError("connection refused")
    )

    resp = client.post("/audit", json={"url": "https://unreachable.example/"})
    assert resp.status_code == 502
    assert resp.json()["error"]["code"] == "upstream_unreachable"


@respx.mock
def test_rate_limit_returns_429_after_threshold(client, monkeypatch):
    # Tighten the limiter just for this test so we don't need 30 real calls.
    rate_limiter.max_requests = 2

    respx.get("https://example.com/").mock(
        return_value=httpx.Response(200, text=SAMPLE_HTML, headers={"content-type": "text/html"})
    )

    r1 = client.post("/audit", json={"url": "https://example.com/"})
    r2 = client.post("/audit", json={"url": "https://example.com/?v=2"})
    r3 = client.post("/audit", json={"url": "https://example.com/?v=3"})

    assert r1.status_code == 200
    assert r2.status_code == 200
    assert r3.status_code == 429
    assert "Retry-After" in r3.headers


@respx.mock
def test_missing_title_and_description_are_flagged(client):
    bare_html = "<html><body><h1>A</h1><h1>B</h1></body></html>"
    respx.get("https://bare.example/").mock(
        return_value=httpx.Response(200, text=bare_html, headers={"content-type": "text/html"})
    )

    resp = client.post("/audit", json={"url": "https://bare.example/"})
    body = resp.json()
    assert body["title"] is None
    assert body["meta_description"] is None
    assert body["h1_count"] == 2

    check_names = {c["name"]: c["passed"] for c in body["checks"]}
    assert check_names["title_tag"] is False
    assert check_names["meta_description"] is False
    assert check_names["single_h1"] is False
