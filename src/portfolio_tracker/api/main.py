"""FastAPI app factory.

Run with:
    uvicorn portfolio_tracker.api.main:app --reload --port 8000
"""

from __future__ import annotations

import asyncio
import contextlib
import hashlib
import uuid
from collections.abc import Iterator
from dataclasses import dataclass
from datetime import date
from typing import cast

from fastapi import FastAPI, Request, Response
from fastapi.middleware.cors import CORSMiddleware
from fastapi.responses import JSONResponse
from sqlalchemy.orm import Session
from starlette.concurrency import run_in_threadpool
from starlette.exceptions import HTTPException as StarletteHTTPException
from starlette.types import ASGIApp, Message, Receive, Scope, Send

from portfolio_tracker.api.routes import (
    operations_v1,
    overrides,
    plaid,
    policy,
    portfolio,
    positions_v1,
    snaptrade,
    v1,
)
from portfolio_tracker.config import get_settings
from portfolio_tracker.db import bind_request_session, get_session, reset_request_session
from portfolio_tracker.provider_delivery import ProviderDeliveryError
from portfolio_tracker.services.market_day import current_market_day
from portfolio_tracker.services.revision import (
    CURRENT_LEDGER_CODE_FINGERPRINT,
    PortfolioRevision,
    compute_derived_state_watermark,
    get_portfolio_revision,
)
from portfolio_tracker.services.revision_cache import CachedHttpResponse, response_cache
from portfolio_tracker.services.v1_common import V1_SCHEMA_VERSION
from portfolio_tracker.services.v1_history import InvalidCursorError

# Legacy consumer endpoints superseded by /api/v1 (provider PRD Phase 2:
# deprecation metadata precedes removal). Responses gain `Deprecation: true`
# and a `Link: <successor>; rel="successor-version"` header; behavior is
# unchanged until the Phase 5 retirement gate.
DEPRECATED_PATHS: dict[str, str] = {
    "/api/portfolio/holdings": "/api/v1/portfolio-snapshot",
    "/api/portfolio/transactions": "/api/v1/transactions",
    "/api/portfolio/positioning": "/api/v1/analytics/positioning",
    "/api/portfolio/data-quality": "/api/v1/data-quality",
    "/api/plaid/items": "/api/v1/accounts",
}

_V1_UNCACHED_GET_PATHS: frozenset[str] = frozenset({"/api/v1/health"})
_V1_DERIVED_STATE_PATHS: frozenset[str] = frozenset(
    {"/api/v1/revision", "/api/v1/sync-runs", "/api/v1/bundle", "/api/v1/operations"}
)


def _needs_derived_watermark(path: str) -> bool:
    return path in _V1_DERIVED_STATE_PATHS or path.startswith("/api/v1/operations/")


def _etag_matches(header_value: str | None, etag: str) -> bool:
    if not header_value:
        return False
    target = etag.removeprefix("W/").strip()
    for raw_item in header_value.split(","):
        candidate = raw_item.strip()
        if candidate == "*":
            return True
        if candidate.removeprefix("W/").strip() == target:
            return True
    return False


def _header_value(scope: Scope, name_lower: bytes) -> str | None:
    raw_headers: list[tuple[bytes, bytes]] = list(scope.get("headers") or ())
    for key, val in raw_headers:
        if key.lower() == name_lower:
            return val.decode("latin-1")
    return None


def _close_gen(gen: Iterator[Session]) -> None:
    with contextlib.suppress(StopIteration, Exception):
        next(gen)


def _open_pinned_session_state(
    app: FastAPI, include_derived: bool
) -> tuple[Iterator[Session], Session, PortfolioRevision, str] | None:
    dep = app.dependency_overrides.get(get_session, get_session)
    gen: Iterator[Session] = dep()
    try:
        session = next(gen)
        rev = get_portfolio_revision(session)
        derived = compute_derived_state_watermark(session) if include_derived else ""
        return gen, session, rev, derived
    except Exception:
        _close_gen(gen)
        return None


def _peek_session_state(
    app: FastAPI, include_derived: bool
) -> tuple[PortfolioRevision, str] | None:
    opened = _open_pinned_session_state(app, include_derived)
    if opened is None:
        return None
    gen, _session, rev, derived = opened
    _close_gen(gen)
    return rev, derived


def _revision_conflict_response(expected: str, current: str, path: str) -> JSONResponse:
    return JSONResponse(
        status_code=409,
        headers={
            "X-Portfolio-Revision": current,
            "Cache-Control": "private, no-cache",
        },
        content={
            "detail": f"Expected portfolio revision {expected!r}, current is {current!r}.",
            "error": {
                "code": "REVISION_CHANGED",
                "message": (
                    f"Portfolio revision changed (expected {expected}, current {current})."
                ),
                "request_id": str(uuid.uuid4()),
                "resource": path,
                "retryable": True,
                "recovery": "Refresh /api/v1/revision and retry the read with the new revision.",
            },
        },
    )


async def _empty_get_receive() -> Message:
    return {"type": "http.request", "body": b"", "more_body": False}


class _DeprecationHeadersASGI:
    """Pure ASGI middleware adding Deprecation/Link headers to superseded routes."""

    def __init__(self, app: ASGIApp) -> None:
        self.app = app

    async def __call__(self, scope: Scope, receive: Receive, send: Send) -> None:
        if scope["type"] != "http":
            await self.app(scope, receive, send)
            return
        successor = DEPRECATED_PATHS.get(str(scope.get("path", "")))
        if successor is None:
            await self.app(scope, receive, send)
            return

        async def send_with_deprecation(message: Message) -> None:
            if message["type"] == "http.response.start":
                headers: list[tuple[bytes, bytes]] = list(message.get("headers") or ())
                headers.append((b"deprecation", b"true"))
                headers.append(
                    (b"link", f'<{successor}>; rel="successor-version"'.encode("latin-1"))
                )
                message = {**message, "headers": headers}
            await send(message)

        await self.app(scope, receive, send_with_deprecation)


@dataclass
class _InflightLock:
    lock: asyncio.Lock
    waiters: int = 0


class _RevisionETagCacheASGI:
    """Pure ASGI middleware for /api/v1 GET revision pinning, ETag/304, and single-flight caching.

    * In production (no custom ``get_session`` override), opens ONE SQLite
      session, pins its WAL read snapshot via ``get_portfolio_revision``, and
      binds it into ``db.REQUEST_SESSION`` so middleware checks and route
      handlers execute inside the exact same WAL transaction.
    * When a test overrides ``app.dependency_overrides[get_session]``, verifies
      post-handler revision consistency, returning ``409 REVISION_CHANGED`` for
      pinned reads and cleanly retrying once in pure ASGI for unpinned reads.
    """

    def __init__(self, app: ASGIApp, *, fastapi_app: FastAPI) -> None:
        self.app = app
        self.fastapi_app = fastapi_app
        # Reference-counted per-key single-flight locks.
        self.inflight_locks: dict[tuple[object, ...], _InflightLock] = {}

    async def _capture_inner(
        self, scope: Scope, receive: Receive
    ) -> tuple[int, list[tuple[bytes, bytes]], bytes]:
        status_code = 500
        raw_headers: list[tuple[bytes, bytes]] = []
        body_chunks: list[bytes] = []

        async def capture_send(message: Message) -> None:
            nonlocal status_code, raw_headers
            if message["type"] == "http.response.start":
                status_code = int(message["status"])
                raw_headers = list(message.get("headers") or ())
            elif message["type"] == "http.response.body":
                chunk = message.get("body", b"")
                if chunk:
                    body_chunks.append(bytes(chunk))

        await self.app(scope, receive, capture_send)
        return status_code, raw_headers, b"".join(body_chunks)

    async def __call__(self, scope: Scope, receive: Receive, send: Send) -> None:
        if scope["type"] != "http":
            await self.app(scope, receive, send)
            return
        method = str(scope.get("method", "")).upper()
        path = str(scope.get("path", ""))
        if method != "GET" or not path.startswith("/api/v1/"):
            await self.app(scope, receive, send)
            return

        include_derived = _needs_derived_watermark(path)
        has_custom_override = get_session in self.fastapi_app.dependency_overrides
        gen: Iterator[Session] | None = None
        session: Session | None = None
        if has_custom_override:
            peeked = await run_in_threadpool(_peek_session_state, self.fastapi_app, include_derived)
            if peeked is None:
                await self.app(scope, receive, send)
                return
            rev, derived = peeked
        else:
            opened = await run_in_threadpool(
                _open_pinned_session_state, self.fastapi_app, include_derived
            )
            if opened is None:
                await self.app(scope, receive, send)
                return
            gen, session, rev, derived = opened

        try:
            expected_hdr = _header_value(scope, b"x-expected-portfolio-revision")
            expected_rev = expected_hdr.strip() if expected_hdr else None
            if expected_rev and expected_rev != rev.short_revision:
                conflict = _revision_conflict_response(expected_rev, rev.short_revision, path)
                await conflict(scope, receive, send)
                return

            if path in _V1_UNCACHED_GET_PATHS:

                async def send_health(message: Message) -> None:
                    if message["type"] == "http.response.start":
                        headers: list[tuple[bytes, bytes]] = list(message.get("headers") or ())
                        headers.append(
                            (b"x-portfolio-revision", rev.short_revision.encode("latin-1"))
                        )
                        headers.append((b"cache-control", b"private, no-cache"))
                        message = {**message, "headers": headers}
                    await send(message)

                if not has_custom_override and session is not None:
                    token = bind_request_session(session)
                    try:
                        await self.app(scope, receive, send_health)
                    finally:
                        reset_request_session(token)
                else:
                    await self.app(scope, receive, send_health)
                return

            today_key = date.today().isoformat()
            mkt_day_key = current_market_day().isoformat()
            query_bytes: bytes = scope.get("query_string") or b""
            query_str = query_bytes.decode("latin-1")

            def _make_etag_and_key(
                r: PortfolioRevision, d_mark: str
            ) -> tuple[str, tuple[object, ...]]:
                digest = hashlib.sha256(
                    f"{V1_SCHEMA_VERSION}|{CURRENT_LEDGER_CODE_FINGERPRINT}|{r.input_fingerprint_sha256}|{d_mark}|{path}|{query_str}|{today_key}|{mkt_day_key}".encode()
                ).hexdigest()[:24]
                et = f'"{digest}"'
                ck: tuple[object, ...] = (
                    "http_v1_get",
                    V1_SCHEMA_VERSION,
                    CURRENT_LEDGER_CODE_FINGERPRINT,
                    r.engine_id,
                    r.input_fingerprint_sha256,
                    d_mark,
                    today_key,
                    mkt_day_key,
                    path,
                    query_str,
                )
                return et, ck

            etag, cache_key = _make_etag_and_key(rev, derived)
            if_none_match = _header_value(scope, b"if-none-match")

            hit, cached_obj = response_cache.get(cache_key)
            if hit and isinstance(cached_obj, CachedHttpResponse):
                if _etag_matches(if_none_match, cached_obj.etag):
                    not_mod = Response(
                        status_code=304,
                        headers={
                            "ETag": cached_obj.etag,
                            "X-Portfolio-Revision": cached_obj.revision,
                            "Cache-Control": "private, no-cache",
                        },
                    )
                    await not_mod(scope, receive, send)
                    return
                cached_resp = Response(
                    content=cached_obj.body,
                    status_code=cached_obj.status_code,
                    media_type=cached_obj.media_type,
                    headers={
                        "ETag": cached_obj.etag,
                        "X-Portfolio-Revision": cached_obj.revision,
                        "Cache-Control": "private, no-cache",
                        "X-Portfolio-Cache": "hit",
                    },
                )
                await cached_resp(scope, receive, send)
                return

            lock_entry = self.inflight_locks.get(cache_key)
            if lock_entry is None:
                lock_entry = _InflightLock(lock=asyncio.Lock(), waiters=0)
                self.inflight_locks[cache_key] = lock_entry
            lock = lock_entry.lock
            lock_entry.waiters += 1
            try:
                async with lock:
                    hit2, cached_obj2 = response_cache.get(cache_key)
                    if hit2 and isinstance(cached_obj2, CachedHttpResponse):
                        if _etag_matches(if_none_match, cached_obj2.etag):
                            not_mod2 = Response(
                                status_code=304,
                                headers={
                                    "ETag": cached_obj2.etag,
                                    "X-Portfolio-Revision": cached_obj2.revision,
                                    "Cache-Control": "private, no-cache",
                                },
                            )
                            await not_mod2(scope, receive, send)
                            return
                        cached_resp2 = Response(
                            content=cached_obj2.body,
                            status_code=cached_obj2.status_code,
                            media_type=cached_obj2.media_type,
                            headers={
                                "ETag": cached_obj2.etag,
                                "X-Portfolio-Revision": cached_obj2.revision,
                                "Cache-Control": "private, no-cache",
                                "X-Portfolio-Cache": "hit",
                            },
                        )
                        await cached_resp2(scope, receive, send)
                        return

                    cur_rev, cur_derived = rev, derived
                    cur_etag, cur_key = etag, cache_key
                    for attempt in range(2):
                        call_recv = receive if attempt == 0 else _empty_get_receive
                        if not has_custom_override and session is not None:
                            # Same pinned WAL snapshot: zero mid-request drift possible.
                            token = bind_request_session(session)
                            try:
                                status_code, raw_headers, body = await self._capture_inner(
                                    scope, call_recv
                                )
                            finally:
                                reset_request_session(token)
                            rev_changed = False
                            derived_changed = False
                            rev_after = cur_rev
                            derived_after = cur_derived
                        else:
                            status_code, raw_headers, body = await self._capture_inner(
                                scope, call_recv
                            )
                            after_state = await run_in_threadpool(
                                _peek_session_state, self.fastapi_app, include_derived
                            )
                            if after_state is None:
                                rev_changed = False
                                derived_changed = False
                                rev_after, derived_after = cur_rev, cur_derived
                            else:
                                rev_after, derived_after = after_state
                                rev_changed = (
                                    rev_after.input_fingerprint_sha256
                                    != cur_rev.input_fingerprint_sha256
                                )
                                derived_changed = derived_after != cur_derived

                        if rev_changed:
                            if expected_rev is not None:
                                conflict = _revision_conflict_response(
                                    expected_rev, rev_after.short_revision, path
                                )
                                await conflict(scope, receive, send)
                                return
                            if attempt == 0:
                                cur_rev, cur_derived = rev_after, derived_after
                                cur_etag, cur_key = _make_etag_and_key(cur_rev, cur_derived)
                                continue
                            # Second concurrent write during retry: emit latest without ETag/cache.
                            final_headers = [
                                (k, v) for k, v in raw_headers if k.lower() != b"content-length"
                            ]
                            final_headers.append(
                                (
                                    b"x-portfolio-revision",
                                    rev_after.short_revision.encode("latin-1"),
                                )
                            )
                            final_headers.append((b"cache-control", b"private, no-cache"))
                            final_headers.append(
                                (b"content-length", str(len(body)).encode("latin-1"))
                            )
                            await send(
                                {
                                    "type": "http.response.start",
                                    "status": status_code,
                                    "headers": final_headers,
                                }
                            )
                            await send({"type": "http.response.body", "body": body})
                            return

                        if derived_changed and attempt == 0:
                            cur_rev, cur_derived = rev_after, derived_after
                            cur_etag, cur_key = _make_etag_and_key(cur_rev, cur_derived)
                            continue

                        media_type = "application/json"
                        for k, v in raw_headers:
                            if k.lower() == b"content-type":
                                media_type = v.decode("latin-1").split(";", 1)[0].strip()
                                break

                        if status_code == 200 and not derived_changed:
                            response_cache.put(
                                cur_key,
                                CachedHttpResponse(
                                    status_code=status_code,
                                    body=body,
                                    media_type=media_type,
                                    etag=cur_etag,
                                    revision=cur_rev.short_revision,
                                ),
                            )
                            if _etag_matches(if_none_match, cur_etag):
                                not_mod_miss = Response(
                                    status_code=304,
                                    headers={
                                        "ETag": cur_etag,
                                        "X-Portfolio-Revision": cur_rev.short_revision,
                                        "Cache-Control": "private, no-cache",
                                    },
                                )
                                await not_mod_miss(scope, receive, send)
                                return

                        final_headers = [
                            (k, v)
                            for k, v in raw_headers
                            if k.lower()
                            not in {
                                b"content-length",
                                b"etag",
                                b"x-portfolio-revision",
                                b"cache-control",
                                b"x-portfolio-cache",
                            }
                        ]
                        if status_code == 200 and not derived_changed:
                            final_headers.append((b"etag", cur_etag.encode("latin-1")))
                        final_headers.append(
                            (b"x-portfolio-revision", cur_rev.short_revision.encode("latin-1"))
                        )
                        final_headers.append((b"cache-control", b"private, no-cache"))
                        final_headers.append((b"x-portfolio-cache", b"miss"))
                        final_headers.append((b"content-length", str(len(body)).encode("latin-1")))
                        await send(
                            {
                                "type": "http.response.start",
                                "status": status_code,
                                "headers": final_headers,
                            }
                        )
                        await send({"type": "http.response.body", "body": body})
                        return
            finally:
                lock_entry.waiters -= 1
                if lock_entry.waiters <= 0 and self.inflight_locks.get(cache_key) is lock_entry:
                    self.inflight_locks.pop(cache_key, None)
        finally:
            if gen is not None:
                await run_in_threadpool(_close_gen, gen)


def create_app() -> FastAPI:
    settings = get_settings()
    app = FastAPI(title="Portfolio Tracker", version="0.1.0")
    # Starlette wraps middleware LIFO: add inner middlewares first so
    # CORSMiddleware sits outermost and decorates 304/409 responses too.
    app.add_middleware(_DeprecationHeadersASGI)
    app.add_middleware(_RevisionETagCacheASGI, fastapi_app=app)
    app.add_middleware(
        CORSMiddleware,
        allow_origins=settings.cors_origins_list,
        allow_credentials=True,
        allow_methods=["*"],
        allow_headers=["*"],
    )
    app.include_router(plaid.router)
    app.include_router(snaptrade.router)
    app.include_router(portfolio.router)
    app.include_router(positions_v1.router)
    app.include_router(operations_v1.router)
    app.include_router(v1.router)
    app.include_router(overrides.router)
    app.include_router(policy.router)

    @app.get("/api/health")
    def health() -> dict[str, str]:  # pyright: ignore[reportUnusedFunction]
        return {"status": "ok"}

    @app.exception_handler(InvalidCursorError)
    def invalid_cursor_handler(  # pyright: ignore[reportUnusedFunction]
        request: Request, exc: InvalidCursorError
    ) -> JSONResponse:
        """The v1 structured error shape (PRD §7.6): stable code, sanitized
        message, request id, retryability, recovery guidance."""
        return JSONResponse(
            status_code=400,
            content={
                "error": {
                    "code": "INVALID_CURSOR",
                    "message": str(exc),
                    "request_id": str(uuid.uuid4()),
                    "resource": request.url.path,
                    "retryable": False,
                    "recovery": "Restart pagination from the first page (omit `cursor`).",
                }
            },
        )

    @app.exception_handler(StarletteHTTPException)
    def http_exception_handler(  # pyright: ignore[reportUnusedFunction]
        request: Request, exc: StarletteHTTPException
    ) -> JSONResponse:
        if not request.url.path.startswith("/api/v1/"):
            return JSONResponse(
                status_code=exc.status_code,
                content={"detail": exc.detail},
                headers=exc.headers,
            )
        detail = exc.detail
        code = f"HTTP_{exc.status_code}"
        message = str(detail)
        recovery = "Inspect the request parameters and retry if appropriate."
        if isinstance(detail, dict):
            detail_map = cast(dict[str, object], detail)
            code = str(detail_map.get("code") or code)
            message = str(detail_map.get("message") or message)
            recovery = str(detail_map.get("recovery") or recovery)
        return JSONResponse(
            status_code=exc.status_code,
            headers=exc.headers,
            content={
                "detail": detail,
                "error": {
                    "code": code,
                    "message": message,
                    "request_id": str(uuid.uuid4()),
                    "resource": request.url.path,
                    "retryable": exc.status_code >= 500,
                    "recovery": recovery,
                },
            },
        )

    @app.exception_handler(ProviderDeliveryError)
    def provider_delivery_error_handler(  # pyright: ignore[reportUnusedFunction]
        _request: Request, exc: ProviderDeliveryError
    ) -> JSONResponse:
        return JSONResponse(status_code=502, content={"detail": str(exc)})

    return app


app = create_app()
