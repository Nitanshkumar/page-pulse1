# Page Pulse

A production-shaped URL audit service — built for the Digital Heroes SDE
qualification task (Task A). Given a URL, it fetches the page and returns a
structured audit: response time, status code, title/meta presence, heading
structure, and link counts, with pass/fail checks against basic on-page
standards.

Built for Digital Heroes Training Task — [digitalheroesco.com](https://digitalheroesco.com)

## Why it's built this way

- **In-memory cache + rate limiter, not Redis.** The task needs to run on a
  free-tier deploy with zero external infra. Both are behind small,
  swappable interfaces (`TTLCache`, `SlidingWindowRateLimiter`) — moving to
  Redis later is a one-file change, not a rewrite.
- **A global `asyncio.Semaphore` caps concurrent outbound fetches**, so a
  burst of audit requests can't exhaust the service's own outbound
  connections or hammer a single slow target.
- **Every request gets a request ID** (client-supplied via `X-Request-Id`,
  or generated), threaded through logs and error bodies via a contextvar,
  so a single log line or error can be traced back to one request without
  passing IDs through every function signature.
- **Errors are structured, not raised as stack traces.** Every non-2xx
  response is `{"error": {"code", "message"}, "request_id"}` so a caller
  can branch on `error.code` instead of parsing strings.

## Running locally

```bash
python -m venv venv
source venv/bin/activate   # venv\Scripts\activate on Windows
pip install -r requirements.txt

uvicorn app.main:app --reload
```

The API is now at `http://127.0.0.1:8000`. Interactive docs at
`http://127.0.0.1:8000/docs`.

## Running tests

```bash
pytest tests/ -v
```

All outbound HTTP is mocked with `respx` — tests never touch the network or
depend on a real target site being up.

## Running with Docker

```bash
docker build -t page-pulse .
docker run -p 8000:8000 page-pulse
```

## Configuration (environment variables)

| Variable                     | Default | Meaning                                   |
|-------------------------------|---------|--------------------------------------------|
| `CACHE_TTL_SECONDS`            | `300`   | How long an audit result is cached per URL |
| `MAX_CONCURRENT_AUDITS`        | `10`    | Max simultaneous outbound audit fetches    |
| `RATE_LIMIT_MAX_REQUESTS`      | `30`    | Requests allowed per client per window     |
| `RATE_LIMIT_WINDOW_SECONDS`    | `60`    | Rate limit window, in seconds              |

## API contract

### `GET /health`

Liveness check.

**Response `200`**
```json
{ "status": "ok" }
```

---

### `POST /audit`

Audits a single URL. Not idempotent in timing (subsequent calls within the
cache window return the cached result), but always safe to retry.

**Request**
```json
{ "url": "https://example.com" }
```

| Field | Type   | Required | Notes                                   |
|-------|--------|----------|------------------------------------------|
| `url` | string | yes      | Must start with `http://` or `https://`, max 2048 chars |

**Response `200`**
```json
{
  "url": "https://example.com/",
  "status_code": 200,
  "response_time_ms": 184.32,
  "title": "Example Domain",
  "meta_description": "An example page for testing.",
  "h1_count": 1,
  "word_count": 42,
  "internal_links": 3,
  "external_links": 1,
  "checks": [
    { "name": "response_time", "passed": true, "message": "Responded in 184.32ms" },
    { "name": "status_code", "passed": true, "message": "Status code 200" },
    { "name": "title_tag", "passed": true, "message": "Title present" },
    { "name": "meta_description", "passed": true, "message": "Meta description present" },
    { "name": "single_h1", "passed": true, "message": "Found 1 <h1> tag(s)" }
  ],
  "cached": false
}
```

**Response `422`** — validation error (malformed/missing `url`), FastAPI's
default validation error shape.

**Response `429`** — rate limit exceeded. Includes a `Retry-After` header
(seconds) and body:
```json
{
  "error": { "code": "rate_limited", "message": "Rate limit exceeded. Retry after 42s." },
  "request_id": "a1b2c3d4-..."
}
```

**Response `502`** — the target URL could not be fetched (timeout, DNS
failure, connection refused):
```json
{
  "error": { "code": "upstream_unreachable", "message": "Request to https://... timed out after 8.0s" },
  "request_id": "a1b2c3d4-..."
}
```

### Response headers

Every response includes `X-Request-Id`. If the caller sends its own
`X-Request-Id` header, it is echoed back and used in logs instead of
generating a new one — useful for tracing a request across services.

## What I'd add next (out of scope for this task, noted for Task B)

- Redis-backed cache and rate limiter to support horizontal scaling
- A broken-link checker that crawls internal links up to a depth limit
  (deliberately left out here — it's a different latency/cost profile
  than a single-page synchronous audit)
- Per-API-key quotas and billing tiers, not just per-IP rate limiting

## AI usage disclosure

I used Claude to scaffold the initial FastAPI structure (cache, rate
limiter, logging middleware) and to write the first draft of the test
suite. I changed [fill this in with your actual edits before submitting —
e.g., "rewrote the link-counting logic because the first version counted
anchor-only hrefs as internal links," or "tightened the response_time
threshold after checking what Core Web Vitals considers a fast TTFB," or
whatever you genuinely changed]. Everything in this repo was reviewed,
run, and tested by me before submission.
