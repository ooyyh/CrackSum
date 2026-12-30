"""统一鉴权：一个 key 管所有上游。"""
from __future__ import annotations

from typing import Optional

from fastapi import Request
from fastapi.responses import JSONResponse

from . import settings


def check(request: Request) -> Optional[JSONResponse]:
    if not settings.API_KEY:
        return None
    h = request.headers.get("authorization", "")
    key = h[7:].strip() if h.lower().startswith("bearer ") else ""
    if not key:
        key = (request.headers.get("x-api-key") or "").strip()
    if key == settings.API_KEY:
        return None
    return JSONResponse(status_code=401, content={
        "error": {"message": "invalid api key", "type": "invalid_request_error",
                  "code": "invalid_api_key"}})


def check_admin(request: Request) -> Optional[JSONResponse]:
    if not settings.ADMIN_KEY:
        return None
    if request.headers.get("x-admin-key") == settings.ADMIN_KEY:
        return None
    return JSONResponse(status_code=401, content={
        "error": {"message": "bad admin key", "type": "auth_error"}})
