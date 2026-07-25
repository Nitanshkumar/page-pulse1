"""Page Pulse: a production-shaped URL audit service.

Design choices (see README for the full write-up):
- In-memory cache + rate limiter, so the service runs with zero
  external infra on a free-tier deploy. Both are isolated behind small
  interfaces so swapping to Redis later is a one-file change.
- A global asyncio.Semaphore caps concurrent outbound audits so one
  burst of requests can't exhaust our own outbound connections.
- Every request gets a request_id (from the client, or generated) that
  is threaded through logs and error responses for traceability.
"""
from __future__ import annotations

import asyncio
import os
import time
import uuid
from contextlib import asynccontextmanager
from pathlib import Path

import httpx
from fastapi import FastAPI, Request, Response
from fastapi.responses import HTMLResponse, JSONResponse

STATIC_DIR = Path(__file__).parent / "static"
_INDEX_HTML = (STATIC_DIR / "index.html").read_text(encoding="utf-8")

from app.audit import UpstreamFetchError, fetch_and_audit
from app.cache import TTLCache
from app.logging_config import logger, request_id_ctx_var
from app.rate_limit import SlidingWindowRateLimiter
from app.schemas import AuditRequest, AuditResult, ErrorDetail, ErrorResponse

# ---- Configuration (env-driven, sensible defaults) -------------------------
CACHE_TTL_SECONDS = float(os.getenv("CACHE_TTL_SECONDS", "300"))
MAX_CONCURRENT_AUDITS = int(os.getenv("MAX_CONCURRENT_AUDITS", "10"))
RATE_LIMIT_MAX_REQUESTS = int(os.getenv("RATE_LIMIT_MAX_REQUESTS", "30"))
RATE_LIMIT_WINDOW_SECONDS = float(os.getenv("RATE_LIMIT_WINDOW_SECONDS", "60"))

cache = TTLCache(ttl_seconds=CACHE_TTL_SECONDS)
rate_limiter = SlidingWindowRateLimiter(
    max_requests=RATE_LIMIT_MAX_REQUESTS, window_seconds=RATE_LIMIT_WINDOW_SECONDS
)
audit_semaphore = asyncio.Semaphore(MAX_CONCURRENT_AUDITS)


@asynccontextmanager
async def lifespan(app: FastAPI):
    app.state.http_client = httpx.AsyncClient()
    logger.info("page_pulse_startup", extra={"cache_ttl": CACHE_TTL_SECONDS})
    yield
    await app.state.http_client.aclose()


app = FastAPI(
    title="Page Pulse",
    description="Production-shaped URL audit service — Digital Heroes SDE task.",
    version="1.0.0",
    lifespan=lifespan,
)


def _client_id(request: Request) -> str:
    """Identify the caller for rate limiting.

    Prefers an API key header if present (so authenticated clients get
    their own bucket), falls back to the connecting IP.
    """
    api_key = request.headers.get("x-api-key")
    if api_key:
        return f"key:{api_key}"
    if request.client:
        return f"ip:{request.client.host}"
    return "unknown"


@app.middleware("http")
async def request_context_middleware(request: Request, call_next):
    """Attach a request_id to every request/response and log timing."""
    incoming_id = request.headers.get("x-request-id")
    request_id = incoming_id or str(uuid.uuid4())
    token = request_id_ctx_var.set(request_id)
    start = time.perf_counter()
    try:
        response: Response = await call_next(request)
    finally:
        request_id_ctx_var.reset(token)
    duration_ms = round((time.perf_counter() - start) * 1000, 2)
    response.headers["x-request-id"] = request_id
    logger.info(
        "request_completed",
        extra={
            "path": request.url.path,
            "method": request.method,
            "status_code": response.status_code,
            "duration_ms": duration_ms,
        },
    )
    return response


def _error_response(status_code: int, code: str, message: str, request_id: str) -> JSONResponse:
    body = ErrorResponse(error=ErrorDetail(code=code, message=message), request_id=request_id)
    return JSONResponse(status_code=status_code, content=body.model_dump())


@app.get("/", response_class=HTMLResponse, include_in_schema=False)
async def landing_page() -> HTMLResponse:
    return HTMLResponse(content=_INDEX_HTML)


@app.get("/health")
async def health() -> dict:
    return {"status": "ok"}


@app.post(
    "/audit",
    response_model=AuditResult,
    responses={
        400: {"model": ErrorResponse},
        429: {"model": ErrorResponse},
        502: {"model": ErrorResponse},
    },
)
async def audit_url(payload: AuditRequest, request: Request):
    request_id = request_id_ctx_var.get()

    allowed, retry_after = rate_limiter.allow(_client_id(request))
    if not allowed:
        response = _error_response(
            429,
            "rate_limited",
            f"Rate limit exceeded. Retry after {retry_after}s.",
            request_id,
        )
        response.headers["Retry-After"] = str(retry_after)
        return response

    cached_result = cache.get(payload.url)
    if cached_result is not None:
        logger.info("cache_hit", extra={"url": payload.url})
        result = cached_result.model_copy(update={"cached": True})
        return result

    try:
        async with audit_semaphore:
            client: httpx.AsyncClient = request.app.state.http_client
            result = await fetch_and_audit(payload.url, client)
    except UpstreamFetchError as exc:
        logger.warning("upstream_fetch_failed", extra={"url": payload.url, "reason": exc.message})
        return _error_response(502, "upstream_unreachable", exc.message, request_id)

    cache.set(payload.url, result)
    return result
