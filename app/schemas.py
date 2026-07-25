"""Pydantic models: request/response contracts for the Page Pulse API."""
from __future__ import annotations

from typing import List, Optional

from pydantic import BaseModel, Field, field_validator


class AuditRequest(BaseModel):
    url: str = Field(..., description="Absolute URL to audit, must be http(s).")

    @field_validator("url")
    @classmethod
    def must_be_http_url(cls, v: str) -> str:
        v = v.strip()
        if not (v.startswith("http://") or v.startswith("https://")):
            raise ValueError("url must start with http:// or https://")
        if len(v) > 2048:
            raise ValueError("url is too long (max 2048 chars)")
        return v


class CheckResult(BaseModel):
    name: str
    passed: bool
    message: str


class AuditResult(BaseModel):
    url: str
    status_code: Optional[int] = None
    response_time_ms: Optional[float] = None
    title: Optional[str] = None
    meta_description: Optional[str] = None
    h1_count: Optional[int] = None
    word_count: Optional[int] = None
    internal_links: Optional[int] = None
    external_links: Optional[int] = None
    checks: List[CheckResult] = Field(default_factory=list)
    cached: bool = False


class ErrorDetail(BaseModel):
    code: str
    message: str


class ErrorResponse(BaseModel):
    error: ErrorDetail
    request_id: str
