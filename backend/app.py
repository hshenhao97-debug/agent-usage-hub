"""FastAPI application: query APIs, SSE stream, external ingest, calibration, and SPA hosting."""
from __future__ import annotations

import asyncio
import gzip
import hmac
import os
import re
import secrets
import threading
import time
import uuid
from contextlib import asynccontextmanager
from datetime import datetime, timezone
from pathlib import Path
from typing import Any
from urllib.parse import quote, urlsplit

from fastapi import Depends, FastAPI, Header, HTTPException, Query, Request, Response
from fastapi.middleware.cors import CORSMiddleware
from fastapi.responses import FileResponse, HTMLResponse, JSONResponse, PlainTextResponse, RedirectResponse, StreamingResponse
from fastapi.staticfiles import StaticFiles
from starlette.datastructures import MutableHeaders


class SafeGZipMiddleware:
    """ASGI GZip middleware that compresses static/JSON payloads while never buffering SSE streams."""

    def __init__(self, app, minimum_size: int = 500):
        self.app = app
        self.minimum_size = minimum_size

    async def __call__(self, scope, receive, send):
        if scope["type"] != "http":
            await self.app(scope, receive, send)
            return
        path = scope.get("path") or ""
        if path == "/api/v1/stream":
            await self.app(scope, receive, send)
            return
        accept_enc = ""
        for k, v in scope.get("headers") or []:
            if k.lower() == b"accept-encoding":
                accept_enc = v.decode("latin-1", errors="ignore").lower()
                break
        if "gzip" not in accept_enc:
            await self.app(scope, receive, send)
            return

        start_message = None
        passthrough = False
        body_chunks: list[bytes] = []

        async def send_wrapper(message):
            nonlocal start_message, passthrough
            if message["type"] == "http.response.start":
                headers = MutableHeaders(raw=list(message.get("headers") or []))
                ctype = (headers.get("content-type") or "").lower()
                cenc = (headers.get("content-encoding") or "").lower()
                if "text/event-stream" in ctype or cenc:
                    passthrough = True
                    await send(message)
                else:
                    start_message = message
                return
            if message["type"] == "http.response.body":
                if passthrough:
                    await send(message)
                    return
                body_chunks.append(message.get("body") or b"")
                if message.get("more_body"):
                    return
                full_body = b"".join(body_chunks)
                assert start_message is not None
                headers = MutableHeaders(raw=list(start_message.get("headers") or []))
                if len(full_body) >= self.minimum_size:
                    compressed = gzip.compress(full_body, compresslevel=5)
                    if len(compressed) < len(full_body):
                        full_body = compressed
                        headers["Content-Encoding"] = "gzip"
                        headers.add_vary_header("Accept-Encoding")
                        headers["Content-Length"] = str(len(full_body))
                start_message = {**start_message, "headers": headers.raw}
                await send(start_message)
                await send({"type": "http.response.body", "body": full_body, "more_body": False})
                return
            await send(message)

        await self.app(scope, receive, send_wrapper)


class ImmutableStaticFiles(StaticFiles):
    """StaticFiles mount with immutable long-term caching for Vite content-hashed /assets."""

    async def get_response(self, path: str, scope):
        resp = await super().get_response(path, scope)
        if resp.status_code == 200:
            resp.headers["Cache-Control"] = "public, max-age=31536000, immutable"
        return resp

from .adapters.codex import CodexAdapter
from .aggregator import UsageAggregator
from .config import APP_ROOT, format_utc, get_zone, load_config, parse_iso_utc, save_config
from .db import UsageDatabase
from .diagnostics import DiagnosticsEngine
from .models import (
    AuthLoginRequest,
    CodexBackfillRequest,
    ExternalIngestBatchRequest,
    IngestBatchRequest,
    PricingRecomputeRequest,
    PricingScanRequest,
    PricingUpdateRequest,
    QuotaCalibrationRequest,
    QuotaSnapshotIn,
    SubscriptionPlansUpdateRequest,
    TaskBundleAnalyzeRequest,
    TaskBundleCreateRequest,
    TaskBundleUpdateRequest,
)
from .pricing import PricingEngine, validate_pricing_models
from .pricing_scanner import build_pricing_audit, list_scan_reports, run_pricing_scan
from .provider_directory import export_provider_directory_summary
from .quota_advice import build_quota_advice
from .runtime_logging import build_uvicorn_log_config, log_event, log_exception, setup_runtime_logging
from .sse import SSEBroadcaster
from .work_ledger import WorkLedgerService, create_work_ledger_router


def _parse_raw_usage_calibration(raw_text: str) -> tuple[float | None, str | None]:
    """Extract remaining/used percentage and optional reset hint from CLI /usage output."""
    if not raw_text:
        return None, None
    txt = raw_text.strip()
    used_pct = None
    # Match patterns like "65% remaining" / "剩余 65%" / "used 35%" / "已用 35%"
    m_rem = re.search(r"(?:remaining|left|剩余)\s*[:：]?\s*(\d+(?:\.\d+)?)\s*%", txt, re.I)
    if not m_rem:
        m_rem = re.search(r"(\d+(?:\.\d+)?)\s*%\s*(?:remaining|left|剩余)", txt, re.I)
    if m_rem:
        used_pct = round(max(0.0, min(100.0, 100.0 - float(m_rem.group(1)))), 2)
    else:
        m_used = re.search(r"(?:used|已用|usage)\s*[:：]?\s*(\d+(?:\.\d+)?)\s*%", txt, re.I)
        if not m_used:
            m_used = re.search(r"(\d+(?:\.\d+)?)\s*%\s*(?:used|已用)", txt, re.I)
        if m_used:
            used_pct = round(max(0.0, min(100.0, float(m_used.group(1)))), 2)
    return used_pct, None


def create_app(
    data_dir: Path | None = None,
    enable_collectors: bool = True,
    work_ledger_sources: dict[str, Path] | None = None,
) -> FastAPI:
    cfg = load_config(data_dir)
    server_cfg = cfg.get("server") or {}
    collector_cfg = cfg.get("collector") or {}
    tz_name = str(server_cfg.get("timezone") or "Asia/Shanghai")
    access_token = str(server_cfg.get("access_token") or "").strip()
    ingest_token = str(server_cfg.get("ingest_token") or "").strip()
    evidence_token = str(server_cfg.get("evidence_token") or "").strip()
    allow_l4_evidence = bool(server_cfg.get("allow_l4_evidence", True))

    pricing_cfg = cfg.get("pricing") or {}
    pricing = PricingEngine(data_dir)
    # P0-2 frozen startup order: load & sync accounts BEFORE startup migrations/recompute
    db = UsageDatabase(
        data_dir=data_dir,
        timezone_name=tz_name,
        pricing=pricing,
        accounts_cfg=cfg.get("accounts") if "accounts" in cfg else None,
        auto_recompute_on_pricing_change=bool(pricing_cfg.get("auto_recompute_on_pricing_change", False)),
    )
    aggregator = UsageAggregator(
        db,
        idle_timeout_seconds=int(collector_cfg.get("idle_timeout_seconds") or 300),
        codex_state_backfill_enabled=bool(collector_cfg.get("codex_state_backfill_enabled", False)),
    )
    diagnostics_engine = DiagnosticsEngine(db, aggregator)
    broadcaster = SSEBroadcaster()

    collector_manager_holder: dict[str, Any] = {"mgr": None}
    _wl_lock = threading.Lock()
    _wl_holder: dict[str, WorkLedgerService | None] = {"svc": None}

    def _get_work_ledger() -> WorkLedgerService:
        svc = _wl_holder["svc"]
        if svc is not None:
            return svc
        with _wl_lock:
            if _wl_holder["svc"] is None:
                _wl_holder["svc"] = WorkLedgerService(
                    data_dir=data_dir,
                    db=db,
                    main_db_path=db.db_path,
                    sources=work_ledger_sources,
                    on_published=lambda run_id, rev: broadcaster.publish(
                        "update",
                        {
                            "kind": "ledger_published",
                            "run_id": run_id,
                            "revision": rev,
                            "ts": format_utc(datetime.now(timezone.utc)),
                        },
                    ),
                )
            return _wl_holder["svc"]

    class _LazyWorkLedgerProxy:
        def __getattr__(self, name: str):
            return getattr(_get_work_ledger(), name)

    @asynccontextmanager
    async def lifespan(_app: FastAPI):
        loop = asyncio.get_running_loop()
        broadcaster.bind_loop(loop)

        def _loop_exception_handler(_loop, context: dict[str, Any]) -> None:
            exc = context.get("exception")
            msg = str(context.get("message") or "Unhandled asyncio loop exception")
            if exc is not None:
                log_exception(f"[asyncio] {msg}", exc)
            else:
                log_event(f"[asyncio] {msg}", level=40)

        loop.set_exception_handler(_loop_exception_handler)
        if enable_collectors:
            try:
                _get_work_ledger()
            except Exception as exc:
                log_exception("[agent-usage-hub] work_ledger init warning", exc)
            try:
                from .collector_manager import CollectorManager

                mgr = CollectorManager(db=db, cfg=cfg, broadcaster=broadcaster, aggregator=aggregator)
                mgr.start()
                collector_manager_holder["mgr"] = mgr
            except Exception as exc:
                log_exception("[agent-usage-hub] collector start warning", exc)
        try:
            yield
        finally:
            log_event(f"[agent-usage-hub] shutdown starting (pid={os.getpid()})")
            mgr = collector_manager_holder.get("mgr")
            if mgr is not None:
                mgr.stop()
            wl_svc = _wl_holder.get("svc")
            if wl_svc is not None:
                try:
                    wl_svc.close()
                finally:
                    _wl_holder["svc"] = None
            db.close()

    app = FastAPI(title="Agent Usage Hub", version="2.0.0", lifespan=lifespan)
    app.state.db = db
    app.state.aggregator = aggregator
    app.state.pricing = pricing
    app.state.broadcaster = broadcaster
    app.state.config = cfg
    app.state.collector_holder = collector_manager_holder
    app.state.get_work_ledger = _get_work_ledger

    srv_host = str(server_cfg.get("host") or "127.0.0.1").strip().lower()
    srv_port = int(server_cfg.get("port") or 8787)
    dev_mode = bool(server_cfg.get("dev_mode", False)) or os.environ.get("AGENT_USAGE_HUB_DEV") == "1"
    extra_hosts = {str(h).strip().lower() for h in (server_cfg.get("trusted_hosts") or []) if str(h).strip()}
    allowed_hosts: set[str] = {
        "127.0.0.1",
        "localhost",
        "testserver",
        f"127.0.0.1:{srv_port}",
        f"localhost:{srv_port}",
        srv_host,
        f"{srv_host}:{srv_port}",
        *extra_hosts,
    }
    allowed_origins: set[str] = {
        f"http://127.0.0.1:{srv_port}",
        f"http://localhost:{srv_port}",
        f"http://{srv_host}:{srv_port}",
    }
    for h in extra_hosts:
        if h.startswith(("http://", "https://")):
            allowed_origins.add(h.rstrip("/"))
        else:
            allowed_origins.add(f"http://{h}")
            allowed_origins.add(f"https://{h}")
    if dev_mode:
        allowed_hosts.update({"127.0.0.1:5173", "localhost:5173"})
        allowed_origins.update({"http://127.0.0.1:5173", "http://localhost:5173"})

    app.add_middleware(SafeGZipMiddleware, minimum_size=500)
    app.add_middleware(
        CORSMiddleware,
        allow_origins=sorted(allowed_origins),
        allow_credentials=True,
        allow_methods=["*"],
        allow_headers=["*"],
    )

    @app.exception_handler(ValueError)
    async def value_error_handler(_request: Request, exc: ValueError):
        return JSONResponse(status_code=422, content={"detail": str(exc)})

    # P0-3: Short-lived revocable HttpOnly sessions + 60s single-use MCP bootstrap codes (never expose long-lived token to browser/URL)
    SESSION_COOKIE_NAME = "usage_hub_session"
    SESSION_TTL_SECONDS = 12 * 3600
    BOOTSTRAP_TTL_SECONDS = 60
    _auth_lock = threading.Lock()
    _sessions: dict[str, float] = {}
    _bootstrap_codes: dict[str, float] = {}

    def _prune_auth_stores(now_ts: float) -> None:
        expired_s = [k for k, exp in _sessions.items() if exp <= now_ts]
        for k in expired_s:
            _sessions.pop(k, None)
        expired_b = [k for k, exp in _bootstrap_codes.items() if exp <= now_ts]
        for k in expired_b:
            _bootstrap_codes.pop(k, None)

    def _mint_session() -> str:
        now_ts = time.time()
        sid = secrets.token_urlsafe(32)
        with _auth_lock:
            _prune_auth_stores(now_ts)
            _sessions[sid] = now_ts + SESSION_TTL_SECONDS
        return sid

    def _is_valid_session(sid: str | None) -> bool:
        if not sid:
            return False
        now_ts = time.time()
        with _auth_lock:
            exp = _sessions.get(sid)
            if exp is None:
                return False
            if exp <= now_ts:
                _sessions.pop(sid, None)
                return False
            return True

    def _revoke_session(sid: str | None) -> None:
        if not sid:
            return
        with _auth_lock:
            _sessions.pop(sid, None)

    def _mint_bootstrap_code() -> str:
        now_ts = time.time()
        code = secrets.token_urlsafe(32)
        with _auth_lock:
            _prune_auth_stores(now_ts)
            _bootstrap_codes[code] = now_ts + BOOTSTRAP_TTL_SECONDS
        return code

    def _consume_bootstrap_code(code: str | None) -> bool:
        if not code:
            return False
        now_ts = time.time()
        with _auth_lock:
            exp = _bootstrap_codes.pop(code, None)
        return exp is not None and exp > now_ts

    def _extract_bearer(authorization: str | None) -> str:
        if authorization and authorization.lower().startswith("bearer "):
            return authorization[7:].strip()
        return ""

    def _is_authenticated_request(request: Request, authorization: str | None = None) -> bool:
        if not access_token:
            return True
        sid = request.cookies.get(SESSION_COOKIE_NAME)
        if _is_valid_session(sid):
            return True
        bearer = _extract_bearer(authorization or request.headers.get("authorization"))
        return bool(bearer) and hmac.compare_digest(bearer, access_token)

    def verify_read_auth(
        request: Request,
        authorization: str | None = Header(default=None),
    ) -> None:
        if not _is_authenticated_request(request, authorization=authorization):
            raise HTTPException(status_code=401, detail="Unauthorized")

    def verify_evidence_auth(request: Request) -> None:
        """Independent L4 evidence authorization (separates standard read access from prompt-snippet access)."""
        if not allow_l4_evidence:
            raise HTTPException(status_code=403, detail="L4 evidence access disabled")
        if not _is_authenticated_request(request):
            raise HTTPException(status_code=401, detail="Unauthorized")
        if evidence_token:
            supplied_ev = (request.headers.get("x-evidence-token") or "").strip()
            if not supplied_ev:
                supplied_ev = _extract_bearer(request.headers.get("authorization"))
            if not supplied_ev or not hmac.compare_digest(supplied_ev, evidence_token):
                raise HTTPException(status_code=403, detail="Independent L4 evidence authorization required")
            return
        opt_in = (request.headers.get("x-work-ledger-evidence") or "").strip().lower()
        if opt_in not in ("1", "true", "yes"):
            raise HTTPException(status_code=403, detail="Explicit L4 evidence opt-in header required")

    def verify_write_csrf(request: Request) -> None:
        """Reject untrusted Host and cross-origin / cross-site browser write requests (P0-3 CSRF defense)."""
        req_host = (request.headers.get("host") or "").strip().lower()
        if req_host and req_host not in allowed_hosts:
            raise HTTPException(status_code=403, detail="Host not allowed")

        # Non-browser clients presenting explicit Bearer auth without browser Origin/cookie bypass CSRF
        has_bearer = bool(_extract_bearer(request.headers.get("authorization")))
        has_session_cookie = bool(request.cookies.get(SESSION_COOKIE_NAME))

        sec_fetch_site = (request.headers.get("sec-fetch-site") or "").strip().lower()
        if sec_fetch_site == "cross-site":
            raise HTTPException(status_code=403, detail="Cross-site request blocked")

        origin = (request.headers.get("origin") or "").strip()
        if origin:
            if origin.lower() == "null":
                raise HTTPException(status_code=403, detail="Null origin not allowed")
            try:
                parsed = urlsplit(origin)
            except ValueError as exc:
                raise HTTPException(status_code=403, detail="Invalid origin header") from exc
            if parsed.scheme.lower() not in ("http", "https") or not parsed.netloc:
                raise HTTPException(status_code=403, detail="Invalid origin header")
            norm_origin = f"{parsed.scheme.lower()}://{parsed.netloc.lower()}"
            if norm_origin not in allowed_origins:
                raise HTTPException(status_code=403, detail="Origin not allowed")
            return

        referer = (request.headers.get("referer") or "").strip()
        if referer:
            try:
                rp = urlsplit(referer)
            except ValueError as exc:
                raise HTTPException(status_code=403, detail="Invalid referer header") from exc
            norm_ref = f"{rp.scheme.lower()}://{rp.netloc.lower()}" if rp.scheme and rp.netloc else ""
            if norm_ref not in allowed_origins:
                raise HTTPException(status_code=403, detail="Referer not allowed")
            return

        sec_fetch_mode = (request.headers.get("sec-fetch-mode") or "").strip().lower()
        if has_session_cookie and not has_bearer and sec_fetch_mode and sec_fetch_site != "same-origin":
            raise HTTPException(status_code=403, detail="Missing origin on cookie-authenticated browser write")

    def verify_ingest_auth(
        authorization: str | None = Header(default=None),
        x_ingest_token: str | None = Header(default=None),
    ) -> None:
        required = ingest_token or access_token
        if not required:
            return
        supplied = (x_ingest_token or "").strip() or _extract_bearer(authorization)
        if not supplied or not hmac.compare_digest(supplied, required):
            raise HTTPException(status_code=401, detail="Unauthorized ingest token")

    @app.get("/api/v1/health")
    async def health() -> dict[str, Any]:
        # Strictly non-blocking event-loop handler: zero SQLite I/O, zero external CLI calls.
        # Unauthenticated endpoint: never expose raw external error prose (include_error_detail=False).
        mgr = collector_manager_holder.get("mgr")
        collector_alive = mgr.is_collector_alive() if (mgr is not None and hasattr(mgr, "is_collector_alive")) else None
        probe_status = {}
        if mgr is not None and hasattr(mgr, "get_quota_probe_status"):
            try:
                probe_status = mgr.get_quota_probe_status(include_error_detail=False)
            except TypeError:
                probe_status = mgr.get_quota_probe_status()
        return {
            "ok": True,
            "server_time": format_utc(datetime.now(timezone.utc)),
            "sse_clients": broadcaster.subscriber_count(),
            "auth_required": bool(access_token),
            "data_version": db.data_version,
            "collector_alive": collector_alive,
            "quota_probe_status": probe_status,
        }

    @app.get("/api/v1/auth/status")
    def auth_status(
        request: Request,
        authorization: str | None = Header(default=None),
    ) -> dict[str, Any]:
        cfg_ver = str((db._config_hashes or {}).get("billing_hash") or "v1")[:12]
        if not access_token:
            return {"auth_required": False, "authenticated": True, "config_version": cfg_ver}
        ok = _is_authenticated_request(request, authorization=authorization)
        return {"auth_required": True, "authenticated": ok, "config_version": cfg_ver}

    @app.post("/api/v1/auth/login", dependencies=[Depends(verify_write_csrf)])
    def auth_login(payload: AuthLoginRequest, response: Response) -> dict[str, Any]:
        if not access_token:
            return {"ok": True, "auth_required": False}
        supplied = (payload.token or "").strip()
        if not supplied or not hmac.compare_digest(supplied, access_token):
            raise HTTPException(status_code=401, detail="Invalid access token")
        sid = _mint_session()
        response.set_cookie(
            key=SESSION_COOKIE_NAME,
            value=sid,
            httponly=True,
            samesite="lax",
            path="/",
            max_age=SESSION_TTL_SECONDS,
        )
        return {"ok": True, "auth_required": True}

    @app.post("/api/v1/auth/logout", dependencies=[Depends(verify_write_csrf)])
    def auth_logout(request: Request, response: Response) -> dict[str, Any]:
        _revoke_session(request.cookies.get(SESSION_COOKIE_NAME))
        response.delete_cookie(key=SESSION_COOKIE_NAME, path="/")
        return {"ok": True}

    @app.post("/api/v1/auth/bootstrap")
    def issue_bootstrap_code(authorization: str | None = Header(default=None)) -> dict[str, Any]:
        """Issue a 60s single-use bootstrap code for trusted local MCP App iframe mounting (never leaks long-lived token)."""
        if not access_token:
            return {"ok": True, "auth_required": False, "bootstrap_code": None}
        bearer = _extract_bearer(authorization)
        if not bearer or not hmac.compare_digest(bearer, access_token):
            raise HTTPException(status_code=401, detail="Unauthorized")
        return {
            "ok": True,
            "auth_required": True,
            "bootstrap_code": _mint_bootstrap_code(),
            "expires_in_seconds": BOOTSTRAP_TTL_SECONDS,
        }

    @app.get("/api/v1/auth/bootstrap")
    def exchange_bootstrap_code(
        code: str = Query(default=""),
        theme: str = Query(default="dark"),
    ) -> RedirectResponse:
        """Consume single-use bootstrap code, mint HttpOnly session cookie, and redirect cleanly without secret in URL."""
        safe_theme = "light" if str(theme or "").lower() == "light" else "dark"
        if access_token:
            if not _consume_bootstrap_code(code.strip()):
                raise HTTPException(status_code=401, detail="Invalid or expired bootstrap code")
            sid = _mint_session()
            resp = RedirectResponse(url=f"/?hana-theme={quote(safe_theme)}", status_code=303)
            resp.set_cookie(
                key=SESSION_COOKIE_NAME,
                value=sid,
                httponly=True,
                samesite="lax",
                path="/",
                max_age=SESSION_TTL_SECONDS,
            )
            return resp
        return RedirectResponse(url=f"/?hana-theme={quote(safe_theme)}", status_code=303)

    @app.get("/api/v1/provider-directory", dependencies=[Depends(verify_read_auth)])
    def provider_directory() -> dict[str, Any]:
        return export_provider_directory_summary()

    @app.get("/api/v1/freshness", dependencies=[Depends(verify_read_auth)])
    def freshness() -> dict[str, Any]:
        return aggregator.get_freshness()

    @app.post("/api/v1/ingest/batch", dependencies=[Depends(verify_ingest_auth)])
    def ingest_batch(payload: ExternalIngestBatchRequest) -> dict[str, Any]:
        # P0-3: External HTTP callers use restricted schema (no internal cursors, no official quota spoofing)
        internal_batch = IngestBatchRequest(
            agents=payload.agents,
            tasks=payload.tasks,
            events=payload.events,
            quotas=[QuotaSnapshotIn(**q.model_dump()) for q in payload.quotas],
            heartbeats=payload.heartbeats,
            cursors={},
        )
        stats = db.ingest_batch(internal_batch)
        if stats["inserted_events"] > 0 or stats["upserted_tasks"] > 0 or stats["inserted_quotas"] > 0:
            broadcaster.publish(
                "update",
                {
                    "kind": "ingest",
                    "ts": format_utc(datetime.now(timezone.utc)),
                    **stats,
                },
            )
        return {"ok": True, **stats}

    @app.get("/api/v1/overview", dependencies=[Depends(verify_read_auth)])
    def overview(
        start_date: str | None = Query(default=None),
        end_date: str | None = Query(default=None),
        agent: str | None = Query(default=None),
        heatmap_days: int = Query(default=182, ge=28, le=371),
        include_diagnostics: bool = Query(default=True),
    ) -> dict[str, Any]:
        ov = aggregator.get_overview(
            start_date=start_date,
            end_date=end_date,
            agent_filter=agent,
            heatmap_days=heatmap_days,
        )
        if include_diagnostics:
            diag = diagnostics_engine.analyze(
                start_date=start_date,
                end_date=end_date,
                agent=agent,
                quotas=ov["quotas"],
            )
            ov = {
                **ov,
                "diagnostics_summary": {
                    "health_score": diag["health_score"],
                    "grade": diag["grade"],
                    "summary": diag["summary"],
                    "radar_scores": diag["radar_scores"],
                    "top_findings": diag["findings"][:4],
                    "unpriced_models": diag.get("unpriced_models", [])[:6],
                },
            }
        return ov

    @app.get("/api/v1/diagnostics", dependencies=[Depends(verify_read_auth)])
    def diagnostics(
        start_date: str | None = Query(default=None),
        end_date: str | None = Query(default=None),
        agent: str | None = Query(default=None),
    ) -> dict[str, Any]:
        return diagnostics_engine.analyze(start_date=start_date, end_date=end_date, agent=agent)

    @app.get("/api/v1/tasks", dependencies=[Depends(verify_read_auth)])
    def tasks(
        start_date: str | None = Query(default=None),
        end_date: str | None = Query(default=None),
        agent: str | None = Query(default=None),
        sub_agent: str | None = Query(default=None),
        trigger_source: str | None = Query(default=None),
        model: str | None = Query(default=None),
        project: str | None = Query(default=None),
        status: str | None = Query(default=None),
        billing_type: str | None = Query(default=None),
        search: str | None = Query(default=None),
        collapse_subagents: bool = Query(default=True),
        sort_by: str = Query(default="last_active"),
        sort_dir: str = Query(default="desc"),
        limit: int = Query(default=100, ge=1, le=500),
        offset: int = Query(default=0, ge=0),
    ) -> dict[str, Any]:
        return aggregator.list_tasks(
            start_date=start_date,
            end_date=end_date,
            agent=agent,
            sub_agent=sub_agent,
            trigger_source=trigger_source,
            model=model,
            project=project,
            status=status,
            billing_type=billing_type,
            search=search,
            collapse_subagents=collapse_subagents,
            sort_by=sort_by,
            sort_dir=sort_dir,
            limit=limit,
            offset=offset,
        )

    @app.get("/api/v1/cost-breakdown", dependencies=[Depends(verify_read_auth)])
    def cost_breakdown(
        start_date: str | None = Query(default=None),
        end_date: str | None = Query(default=None),
        agent: str | None = Query(default=None),
        limit: int = Query(default=80, ge=1, le=300),
    ) -> dict[str, Any]:
        return aggregator.get_cost_breakdown(
            start_date=start_date,
            end_date=end_date,
            agent=agent,
            limit=limit,
        )

    @app.get("/api/v1/errors", dependencies=[Depends(verify_read_auth)])
    def error_events(
        start_date: str | None = Query(default=None),
        end_date: str | None = Query(default=None),
        agent: str | None = Query(default=None),
        status: str | None = Query(default=None),
        limit: int = Query(default=150, ge=1, le=500),
    ) -> dict[str, Any]:
        return aggregator.list_error_events(
            start_date=start_date,
            end_date=end_date,
            agent=agent,
            status=status,
            limit=limit,
        )

    @app.get("/api/v1/tasks/{task_id:path}", dependencies=[Depends(verify_read_auth)])
    def task_detail(
        task_id: str,
        include_children: bool = Query(default=True),
        turn_limit: int | None = Query(default=None, ge=1, le=2000),
        turn_offset: int = Query(default=0, ge=0),
    ) -> dict[str, Any]:
        detail = aggregator.get_task_detail(
            task_id,
            include_children=include_children,
            turn_limit=turn_limit,
            turn_offset=turn_offset,
        )
        if detail is None:
            raise HTTPException(status_code=404, detail="Task not found")
        return detail

    @app.get("/api/v1/bundles", dependencies=[Depends(verify_read_auth)])
    def list_bundles(include_stats: bool = Query(default=True)) -> dict[str, Any]:
        return {
            "exchange_rate_cny_per_usd": pricing.fx,
            "bundles": aggregator.list_bundles_with_stats(include_stats=include_stats),
        }

    @app.post("/api/v1/bundles", dependencies=[Depends(verify_read_auth), Depends(verify_write_csrf)])
    def create_bundle(req: TaskBundleCreateRequest) -> dict[str, Any]:
        if not req.task_ids and not (req.keyword_query or "").strip():
            raise HTTPException(status_code=400, detail="请至少勾选 1 个任务或填写关键词规则")
        bid = f"bundle_{uuid.uuid4().hex[:10]}"
        try:
            saved = db.upsert_task_bundle(
                bid,
                req.name,
                req.description,
                req.task_ids,
                req.keyword_query,
                exclude_task_ids=req.exclude_task_ids,
                task_time_windows=req.task_time_windows,
            )
        except ValueError as exc:
            raise HTTPException(status_code=400, detail=str(exc)) from exc
        broadcaster.publish("update", {"kind": "bundle_updated", "bundle_id": bid, "ts": format_utc(datetime.now(timezone.utc))})
        return {"ok": True, "bundle": saved}

    @app.put("/api/v1/bundles/{bundle_id}", dependencies=[Depends(verify_read_auth), Depends(verify_write_csrf)])
    def update_bundle(bundle_id: str, req: TaskBundleUpdateRequest) -> dict[str, Any]:
        existing = db.get_task_bundle(bundle_id)
        if not existing:
            raise HTTPException(status_code=404, detail="Task bundle not found")
        name = req.name if req.name is not None else existing["name"]
        desc = req.description if req.description is not None else existing["description"]
        tids = req.task_ids if req.task_ids is not None else existing["task_ids"]
        kw = req.keyword_query if req.keyword_query is not None else existing["keyword_query"]
        excl = req.exclude_task_ids if req.exclude_task_ids is not None else existing.get("exclude_task_ids", [])
        wins = req.task_time_windows if req.task_time_windows is not None else existing.get("task_time_windows", {})
        try:
            saved = db.upsert_task_bundle(
                bundle_id,
                name,
                desc,
                tids,
                kw,
                exclude_task_ids=excl,
                task_time_windows=wins,
            )
        except ValueError as exc:
            raise HTTPException(status_code=400, detail=str(exc)) from exc
        broadcaster.publish("update", {"kind": "bundle_updated", "bundle_id": bundle_id, "ts": format_utc(datetime.now(timezone.utc))})
        return {"ok": True, "bundle": saved}

    @app.delete("/api/v1/bundles/{bundle_id}", dependencies=[Depends(verify_read_auth), Depends(verify_write_csrf)])
    def delete_bundle(bundle_id: str) -> dict[str, Any]:
        deleted = db.delete_task_bundle(bundle_id)
        if not deleted:
            raise HTTPException(status_code=404, detail="Task bundle not found")
        broadcaster.publish("update", {"kind": "bundle_updated", "bundle_id": bundle_id, "ts": format_utc(datetime.now(timezone.utc))})
        return {"ok": True, "bundle_id": bundle_id}

    @app.post("/api/v1/bundles/analyze", dependencies=[Depends(verify_read_auth), Depends(verify_write_csrf)])
    def analyze_bundle(req: TaskBundleAnalyzeRequest) -> dict[str, Any]:
        bundle_meta: dict[str, Any] | None = None
        tids = list(req.task_ids or [])
        kw = (req.keyword_query or "").strip()
        excl = req.exclude_task_ids
        wins = req.task_time_windows
        if req.bundle_id:
            bundle_meta = db.get_task_bundle(req.bundle_id)
            if not bundle_meta:
                raise HTTPException(status_code=404, detail="Task bundle not found")
            # Omitted fields inherit the saved bundle. Empty values clear it for this preview.
            if "task_ids" not in req.model_fields_set:
                tids = list(bundle_meta["task_ids"])
            if "keyword_query" not in req.model_fields_set:
                kw = bundle_meta["keyword_query"]
            if excl is None:
                excl = bundle_meta.get("exclude_task_ids")
            if wins is None:
                wins = bundle_meta.get("task_time_windows")
        elif req.name:
            bundle_meta = {
                "name": req.name,
                "description": "",
                "task_ids": tids,
                "keyword_query": kw,
                "exclude_task_ids": excl or [],
                "task_time_windows": wins or {},
            }
        try:
            return aggregator.analyze_task_bundle(
                task_ids=tids,
                keyword_query=kw,
                start_date=req.start_date,
                end_date=req.end_date,
                include_children=req.include_children,
                bundle_meta=bundle_meta,
                exclude_task_ids=excl,
                task_time_windows=wins,
                include_historical_backfill=req.include_historical_backfill,
            )
        except ValueError as exc:
            raise HTTPException(status_code=400, detail=str(exc)) from exc

    @app.get("/api/v1/models", dependencies=[Depends(verify_read_auth)])
    def models(
        start_date: str | None = Query(default=None),
        end_date: str | None = Query(default=None),
        agent: str | None = Query(default=None),
    ) -> dict[str, Any]:
        return aggregator.list_models(start_date=start_date, end_date=end_date, agent=agent)

    @app.get("/api/v1/models/{model_name:path}", dependencies=[Depends(verify_read_auth)])
    def model_detail(
        model_name: str,
        start_date: str | None = Query(default=None),
        end_date: str | None = Query(default=None),
    ) -> dict[str, Any]:
        return aggregator.get_model_detail(model_name, start_date=start_date, end_date=end_date)

    @app.get("/api/v1/projects", dependencies=[Depends(verify_read_auth)])
    def projects(
        start_date: str | None = Query(default=None),
        end_date: str | None = Query(default=None),
        agent: str | None = Query(default=None),
    ) -> dict[str, Any]:
        return aggregator.list_projects(start_date=start_date, end_date=end_date, agent=agent)

    @app.get("/api/v1/quotas", dependencies=[Depends(verify_read_auth)])
    def quotas_and_costs(
        start_date: str | None = Query(default=None),
        end_date: str | None = Query(default=None),
    ) -> dict[str, Any]:
        payload = aggregator.get_quotas_and_costs(start_date=start_date, end_date=end_date)
        mgr = collector_manager_holder.get("mgr")
        if mgr is not None and hasattr(mgr, "get_quota_probe_status"):
            try:
                probe = mgr.get_quota_probe_status(include_error_detail=True)
            except TypeError:
                probe = mgr.get_quota_probe_status()
            payload = {**payload, "external_cli_status": probe}
        return payload

    @app.get("/api/v1/quotas/advice", dependencies=[Depends(verify_read_auth)])
    def quotas_advice(
        task_kind: str = Query(default="general"),
    ) -> dict[str, Any]:
        return build_quota_advice(db, aggregator, task_kind=task_kind)

    app.include_router(
        create_work_ledger_router(
            _LazyWorkLedgerProxy(),
            verify_read_auth=verify_read_auth,
            verify_write_csrf=verify_write_csrf,
            verify_evidence_auth=verify_evidence_auth,
        )
    )

    @app.post("/api/v1/quotas/calibrate", dependencies=[Depends(verify_read_auth), Depends(verify_write_csrf)])
    def calibrate_quota(req: QuotaCalibrationRequest) -> dict[str, Any]:
        used_pct = req.used_percent
        if used_pct is None and req.remaining_percent is not None:
            used_pct = round(max(0.0, min(100.0, 100.0 - float(req.remaining_percent))), 2)
        if used_pct is None and req.raw_usage_text:
            parsed_used, _ = _parse_raw_usage_calibration(req.raw_usage_text)
            used_pct = parsed_used
        if used_pct is None:
            raise HTTPException(status_code=400, detail="请提供已用百分比、剩余百分比或有效的 /usage 文本")

        now_s = format_utc(datetime.now(timezone.utc))
        snap = QuotaSnapshotIn(
            account_id=req.account_id,
            window_name=req.window_name,
            used_value=used_pct,
            limit_value=100.0,
            remaining_value=round(max(0.0, 100.0 - used_pct), 2),
            unit="percent",
            resets_at=format_utc(parse_iso_utc(req.resets_at)) if req.resets_at else None,
            source_kind="cli_calibrated",
            observed_at=now_s,
            extra={"calibrated_manually": True},
        )
        stats = db.ingest_batch(IngestBatchRequest(quotas=[snap]))
        broadcaster.publish("update", {"kind": "quota_calibrated", "account_id": req.account_id, "ts": now_s})
        return {"ok": True, **stats}

    @app.get("/api/v1/pricing/audit", dependencies=[Depends(verify_read_auth)])
    def pricing_audit(
        lookahead_days: int = Query(default=45, ge=1, le=365),
        active_lookback_days: int = Query(default=30, ge=1, le=3650),
    ) -> dict[str, Any]:
        return build_pricing_audit(
            db,
            pricing,
            data_dir,
            lookahead_days=lookahead_days,
            active_lookback_days=active_lookback_days,
        )

    @app.get("/api/v1/pricing/scans", dependencies=[Depends(verify_read_auth)])
    def pricing_scans(limit: int = Query(default=20, ge=1, le=100)) -> dict[str, Any]:
        return list_scan_reports(data_dir, limit=limit)

    @app.post("/api/v1/pricing/scan", dependencies=[Depends(verify_read_auth), Depends(verify_write_csrf)])
    def trigger_pricing_scan(req: PricingScanRequest) -> dict[str, Any]:
        report = run_pricing_scan(
            db,
            pricing,
            data_dir,
            vendors=req.vendors,
            lookahead_days=req.lookahead_days,
            timeout_seconds=req.timeout_seconds,
            save_report=req.save_report,
        )
        return {"ok": True, **report}

    @app.post("/api/v1/pricing/recompute", dependencies=[Depends(verify_read_auth), Depends(verify_write_csrf)])
    def recompute_pricing(req: PricingRecomputeRequest) -> dict[str, Any]:
        if req.dry_run:
            preview = db.preview_recompute_costs(
                start_utc=req.start_utc,
                end_utc=req.end_utc,
                models=req.models,
                accounts=req.accounts,
            )
            return {"ok": True, "dry_run": True, **preview}
        result = db.recompute_costs(
            start_utc=req.start_utc,
            end_utc=req.end_utc,
            models=req.models,
            accounts=req.accounts,
            only_changed=req.only_changed,
            update_pricing_hash=True,
        )
        broadcaster.publish("update", {"kind": "pricing_recomputed", "ts": format_utc(datetime.now(timezone.utc))})
        return {"ok": True, "dry_run": False, **result}

    @app.post("/api/v1/pricing", dependencies=[Depends(verify_read_auth), Depends(verify_write_csrf)])
    def update_pricing(req: PricingUpdateRequest) -> dict[str, Any]:
        validation_errors = validate_pricing_models(req.models)
        if validation_errors:
            raise HTTPException(status_code=400, detail="费率配置校验失败: " + "; ".join(validation_errors[:5]))
        with db._write_lock:
            backup_text = pricing.pricing_path.read_text(encoding="utf-8") if pricing.pricing_path.exists() else None
            if req.dry_run:
                try:
                    pricing.save(req.models, exchange_rate=req.exchange_rate_cny_per_usd)
                    preview = db.preview_recompute_costs(start_utc=req.start_utc, end_utc=req.end_utc)
                finally:
                    if backup_text is not None:
                        pricing.pricing_path.write_text(backup_text, encoding="utf-8")
                        pricing.reload()
                return {"ok": True, "dry_run": True, "recomputed_events": 0, "preview": preview}
            try:
                pricing.save(req.models, exchange_rate=req.exchange_rate_cny_per_usd)
                if not req.recompute_history:
                    recomputed = 0
                elif req.start_utc or req.end_utc or req.only_changed:
                    res = db.recompute_costs(
                        start_utc=req.start_utc,
                        end_utc=req.end_utc,
                        only_changed=req.only_changed,
                        update_pricing_hash=(not req.start_utc and not req.end_utc),
                    )
                    recomputed = int(res["updated_events"])
                else:
                    recomputed = db.recompute_all_costs()
            except Exception as exc:
                if backup_text is not None:
                    pricing.pricing_path.write_text(backup_text, encoding="utf-8")
                    pricing.reload()
                raise HTTPException(status_code=500, detail=f"费率重算失败已回滚原配置: {exc}") from exc
        broadcaster.publish("update", {"kind": "pricing_updated", "ts": format_utc(datetime.now(timezone.utc))})
        return {"ok": True, "recomputed_events": recomputed}

    @app.post("/api/v1/accounts/subscriptions", dependencies=[Depends(verify_read_auth), Depends(verify_write_csrf)])
    def update_subscription_plans(req: SubscriptionPlansUpdateRequest) -> dict[str, Any]:
        cur_cfg = load_config(data_dir)
        accounts = cur_cfg.get("accounts") or []
        by_id = {str(a.get("account_id")): a for a in accounts if isinstance(a, dict)}
        updated_ids: list[str] = []
        today_str = datetime.now(get_zone(db.timezone_name)).strftime("%Y-%m-%d")
        for p in req.plans:
            target = by_id.get(p.account_id)
            if not target:
                continue
            old_fee = float(target.get("monthly_fee") or 0.0)
            old_cur = str(target.get("fee_currency") or target.get("currency") or "USD").upper()
            old_from = target.get("active_from")
            old_to = target.get("active_to")

            new_fee = max(0.0, float(p.monthly_fee or 0.0))
            new_cur = str(p.fee_currency or old_cur).upper()
            new_from = p.active_from.strip() if p.active_from and p.active_from.strip() else None
            new_to = p.active_to.strip() if p.active_to and p.active_to.strip() else None

            target["monthly_fee"] = new_fee
            target["fee_currency"] = new_cur
            # P1-2: Never silently disable fee_configured when an active/latest billing_period carries positive total_net
            existing_periods = target.get("billing_periods")
            has_pos_total_net = isinstance(existing_periods, list) and any(
                isinstance(bp, dict) and bp.get("total_net") is not None and float(bp.get("total_net") or 0.0) > 0
                for bp in existing_periods
            )
            explicit_zero_net = p.total_net is not None and float(p.total_net) == 0.0
            if not p.fee_configured and new_fee <= 0 and has_pos_total_net and not explicit_zero_net:
                target["fee_configured"] = bool(target.get("fee_configured", True))
            else:
                target["fee_configured"] = bool(p.fee_configured)
            target["active_from"] = new_from
            target["active_to"] = new_to
            if p.subscription_status is not None:
                target["subscription_status"] = p.subscription_status
            if p.billing_note is not None:
                target["billing_note"] = p.billing_note

            # Sync edits into the active/latest billing_periods entry so UI changes are never shadowed
            periods = target.get("billing_periods")
            if isinstance(periods, list) and periods:
                active_bp: dict[str, Any] | None = None
                for bp in reversed(periods):
                    if not isinstance(bp, dict):
                        continue
                    bp_s = str(bp.get("start") or "")
                    bp_e = bp.get("end")
                    if bp_e in (None, "") or (bp_s <= today_str <= str(bp_e)):
                        active_bp = bp
                        break
                if active_bp is None:
                    for bp in reversed(periods):
                        if isinstance(bp, dict):
                            active_bp = bp
                            break
                fee_changed = abs(new_fee - old_fee) > 1e-6
                cur_changed = new_cur != old_cur
                from_changed = new_from != old_from
                to_changed = new_to != old_to
                old_total_net = active_bp.get("total_net") if active_bp is not None else None
                total_net_changed = (
                    p.total_net is not None
                    and p.total_net >= 0
                    and (old_total_net is None or abs(float(p.total_net) - float(old_total_net)) > 1e-6)
                )
                if active_bp is not None and (fee_changed or cur_changed or from_changed or to_changed or total_net_changed):
                    if p.total_net is not None and p.total_net >= 0:
                        active_bp["total_net"] = float(p.total_net)
                        active_bp["currency"] = new_cur
                        active_bp.pop("monthly_fee", None)
                    elif fee_changed or cur_changed:
                        # P0-2: Never silently destroy an explicit exact-period total_net; update only monthly_fee periods
                        if active_bp.get("total_net") is None:
                            active_bp["monthly_fee"] = new_fee
                            active_bp["currency"] = new_cur
                        elif cur_changed:
                            active_bp["currency"] = new_cur
                    if to_changed:
                        active_bp["end"] = new_to
                    if from_changed and (len(periods) == 1 or active_bp.get("start") == old_from):
                        if new_from:
                            active_bp["start"] = new_from
            updated_ids.append(p.account_id)
        save_config(cur_cfg, data_dir)
        db.sync_accounts_from_config(accounts)
        app.state.config = cur_cfg
        broadcaster.publish("update", {"kind": "subscriptions_updated", "ts": format_utc(datetime.now(timezone.utc))})
        return {"ok": True, "updated": updated_ids}

    @app.post("/api/v1/sync/now", dependencies=[Depends(verify_read_auth), Depends(verify_write_csrf)])
    def trigger_sync_now() -> dict[str, Any]:
        mgr = collector_manager_holder.get("mgr")
        if mgr is None:
            return {"ok": False, "message": "Collector manager not running"}
        summary = mgr.sync_once(include_quotas=False)
        started_quota = mgr.trigger_quota_poll_async() if hasattr(mgr, "trigger_quota_poll_async") else False
        summary["quota_poll_scheduled"] = started_quota
        if hasattr(mgr, "get_quota_probe_status"):
            try:
                summary["quota_probe_status"] = mgr.get_quota_probe_status(include_error_detail=True)
            except TypeError:
                summary["quota_probe_status"] = mgr.get_quota_probe_status()
        else:
            summary["quota_probe_status"] = {}
        return {"ok": True, "summary": summary}

    @app.post("/api/v1/sync/backfill_all", dependencies=[Depends(verify_read_auth), Depends(verify_write_csrf)])
    def trigger_backfill_all() -> dict[str, Any]:
        mgr = collector_manager_holder.get("mgr")
        if mgr is None:
            return {"ok": False, "message": "Collector manager not running"}
        return {"ok": True, **mgr.trigger_full_backfill(days=3650)}

    @app.get("/api/v1/sync/backfill_status", dependencies=[Depends(verify_read_auth)])
    def backfill_status() -> dict[str, Any]:
        mgr = collector_manager_holder.get("mgr")
        if mgr is None:
            return {"running": False}
        return mgr.get_backfill_status()

    @app.get("/api/v1/backfills/codex", dependencies=[Depends(verify_read_auth)])
    def get_codex_state_backfill(
        preview: bool = Query(default=False),
        limit: int = Query(default=100, ge=1, le=500),
    ) -> dict[str, Any]:
        persisted = db.list_historical_backfills(agent_id="codex", limit=limit)
        cur_cfg = load_config(data_dir)
        out: dict[str, Any] = {
            **persisted,
            "enabled": bool(cur_cfg.get("collector", {}).get("codex_state_backfill_enabled", False)),
            "preview": None,
        }
        if preview:
            dry = CodexAdapter().collect_state_backfills(db)
            out["preview"] = {**{k: v for k, v in dry.items() if k != "items"}, "items": dry["items"][:limit]}
        return out

    @app.post("/api/v1/backfills/codex", dependencies=[Depends(verify_read_auth), Depends(verify_write_csrf)])
    def run_codex_state_backfill(req: CodexBackfillRequest) -> dict[str, Any]:
        adapter = CodexAdapter()
        if not req.apply:
            dry = adapter.collect_state_backfills(db)
            return {
                "ok": True,
                "applied": False,
                "preview": {**{k: v for k, v in dry.items() if k != "items"}, "items": dry["items"][:100]},
            }
        stats = adapter.sync_state_backfills(db)
        cur_cfg = load_config(data_dir)
        cur_cfg.setdefault("collector", {})["codex_state_backfill_enabled"] = True
        save_config(cur_cfg, data_dir)
        app.state.config = cur_cfg
        aggregator.codex_state_backfill_enabled = True
        mgr = collector_manager_holder.get("mgr")
        if mgr is not None:
            mgr.cfg = cur_cfg
        broadcaster.publish("update", {"kind": "codex_backfill_updated", "ts": format_utc(datetime.now(timezone.utc))})
        return {
            "ok": True,
            "applied": True,
            "stats": stats,
            "backfill": db.list_historical_backfills(agent_id="codex", limit=100),
        }

    @app.delete("/api/v1/backfills/codex", dependencies=[Depends(verify_read_auth), Depends(verify_write_csrf)])
    def clear_codex_state_backfill() -> dict[str, Any]:
        deleted = db.clear_historical_backfills(agent_id="codex")
        cur_cfg = load_config(data_dir)
        cur_cfg.setdefault("collector", {})["codex_state_backfill_enabled"] = False
        save_config(cur_cfg, data_dir)
        app.state.config = cur_cfg
        aggregator.codex_state_backfill_enabled = False
        mgr = collector_manager_holder.get("mgr")
        if mgr is not None:
            mgr.cfg = cur_cfg
        broadcaster.publish("update", {"kind": "codex_backfill_updated", "ts": format_utc(datetime.now(timezone.utc))})
        return {"ok": True, "deleted": deleted}

    @app.get("/api/v1/backfills/skydive", dependencies=[Depends(verify_read_auth)])
    def get_skydive_observations(
        limit_windows: int = Query(default=50, ge=1, le=200),
        limit_tasks: int = Query(default=200, ge=1, le=1000),
    ) -> dict[str, Any]:
        from .adapters.codex_skydive import CodexSkydiveObserver

        observer = CodexSkydiveObserver()
        db_paths = observer.discover_databases()
        obs = db.list_skydive_observations(limit_windows=limit_windows, limit_tasks=limit_tasks)
        return {
            "available": bool(db_paths),
            "database_count": len(db_paths),
            **obs,
        }

    @app.post("/api/v1/backfills/skydive/sync", dependencies=[Depends(verify_read_auth), Depends(verify_write_csrf)])
    def sync_skydive_observations() -> dict[str, Any]:
        from .adapters.codex_skydive import CodexSkydiveObserver

        observer = CodexSkydiveObserver()
        stats = observer.sync(db, force=True)
        broadcaster.publish("update", {"kind": "skydive_updated", "ts": format_utc(datetime.now(timezone.utc))})
        return {
            "ok": True,
            "stats": stats,
            "skydive": db.list_skydive_observations(limit_windows=50, limit_tasks=200),
        }

    @app.post("/api/v1/diagnostics/cleanup-ag-duplicates", dependencies=[Depends(verify_read_auth), Depends(verify_write_csrf)])
    def cleanup_ag_duplicates() -> dict[str, Any]:
        stats = db.cleanup_antigravity_fork_duplicates()
        broadcaster.publish("update", {"kind": "ag_duplicates_cleaned", "ts": format_utc(datetime.now(timezone.utc))})
        return {"ok": True, **stats}

    @app.get("/api/v1/live", dependencies=[Depends(verify_read_auth)])
    def live_events(
        limit: int = Query(default=80, ge=1, le=500),
        agent: str | None = Query(default=None),
        model: str | None = Query(default=None),
        category: str | None = Query(default=None),
        status: str | None = Query(default=None),
        since: str | None = Query(default=None),
    ) -> dict[str, Any]:
        return {
            "server_time": format_utc(datetime.now(timezone.utc)),
            "events": aggregator.list_live_events(
                limit=limit, agent=agent, model=model, category=category, status=status, since=since
            ),
        }

    @app.get("/api/v1/export/csv", dependencies=[Depends(verify_read_auth)])
    def export_csv(
        start_date: str | None = Query(default=None),
        end_date: str | None = Query(default=None),
    ) -> PlainTextResponse:
        csv_text = aggregator.export_csv(start_date=start_date, end_date=end_date)
        filename = f"agent-usage-{start_date or 'today'}-{end_date or 'today'}.csv"
        return PlainTextResponse(
            content="\ufeff" + csv_text,
            media_type="text/csv; charset=utf-8",
            headers={"Content-Disposition": f'attachment; filename="{filename}"'},
        )

    @app.get("/api/v1/stream", dependencies=[Depends(verify_read_auth)])
    async def sse_stream(request: Request) -> StreamingResponse:
        queue = broadcaster.subscribe()

        async def event_generator():
            try:
                yield f"event: connected\ndata: {{\"ts\": \"{format_utc(datetime.now(timezone.utc))}\"}}\n\n"
                while True:
                    if await request.is_disconnected():
                        break
                    try:
                        msg = await asyncio.wait_for(queue.get(), timeout=15.0)
                        yield msg
                    except asyncio.TimeoutError:
                        yield broadcaster.heartbeat_frame()
            finally:
                broadcaster.unsubscribe(queue)

        return StreamingResponse(
            event_generator(),
            media_type="text/event-stream",
            headers={
                "Cache-Control": "no-cache",
                "Connection": "keep-alive",
                "X-Accel-Buffering": "no",
            },
        )

    # Static frontend hosting (when built into frontend/dist)
    dist_dir = APP_ROOT / "frontend" / "dist"
    assets_dir = dist_dir / "assets"
    if assets_dir.is_dir():
        app.mount("/assets", ImmutableStaticFiles(directory=str(assets_dir)), name="assets")

    @app.get("/{full_path:path}")
    def spa_fallback(full_path: str, request: Request):
        if full_path.startswith("api/"):
            return JSONResponse({"detail": "Not Found"}, status_code=404)
        candidate = (dist_dir / full_path).resolve()
        if full_path and candidate.is_file() and str(candidate).startswith(str(dist_dir.resolve())):
            return FileResponse(str(candidate))
        index_html = dist_dir / "index.html"
        if index_html.is_file():
            return FileResponse(str(index_html), headers={"Cache-Control": "no-cache, must-revalidate"})
        accept = (request.headers.get("accept") or "").lower()
        if "text/html" in accept:
            return HTMLResponse(
                """<!doctype html>
<html lang="en">
<head>
  <meta charset="utf-8" />
  <meta name="viewport" content="width=device-width, initial-scale=1" />
  <title>Agent Usage Hub — Build Frontend</title>
  <style>
    body { margin: 0; font-family: system-ui, -apple-system, sans-serif; background: #0b1020; color: #e2e8f0; display: grid; place-items: center; min-height: 100vh; padding: 24px; }
    main { max-width: 600px; width: 100%; background: #131a2e; border: 1px solid #26324d; border-radius: 14px; padding: 24px 28px; }
    h1 { margin: 0 0 8px; font-size: 20px; }
    p { margin: 8px 0 14px; color: #94a3b8; line-height: 1.6; }
    pre { background: #090d1a; border: 1px solid #24304a; border-radius: 10px; padding: 12px 14px; overflow-x: auto; color: #7dd3fc; }
    a { color: #93c5fd; }
  </style>
</head>
<body>
  <main>
    <h1>Agent Usage Hub API is running</h1>
    <p>The backend is ready, but <code>frontend/dist</code> has not been built yet. Run the commands below once, then refresh this page:</p>
    <pre>cd frontend
npm ci
npm run build</pre>
    <p>Health endpoint: <a href="/api/v1/health">/api/v1/health</a></p>
  </main>
</body>
</html>""",
                status_code=200,
            )
        return JSONResponse({"status": "Agent Usage Hub API running", "hint": "Frontend not built yet."})

    return app


def main(argv: list[str] | None = None) -> None:
    import argparse
    import shutil
    import socket
    import sys
    import tempfile
    import uvicorn

    parser = argparse.ArgumentParser(description="Run Agent Usage Hub local server")
    parser.add_argument(
        "--demo",
        action="store_true",
        help="Start in isolated demo mode with synthetic multi-agent data (never touches real logs or ~/.agent-usage-hub)",
    )
    parser.add_argument("--host", default="", help="Override listen host (default: config server.host or 127.0.0.1)")
    parser.add_argument("--port", type=int, default=0, help="Override listen port (default: config server.port or 8787)")
    args = parser.parse_args(argv)

    if args.demo:
        from .demo_seed import seed_demo_app, write_demo_config

        demo_dir = Path(tempfile.mkdtemp(prefix="agent-usage-hub-demo-"))
        app = None
        try:
            write_demo_config(demo_dir)
            app = create_app(data_dir=demo_dir, enable_collectors=False, work_ledger_sources={})
            stats = seed_demo_app(app)
            host = args.host or "127.0.0.1"
            port = args.port or 8787
            if not args.port:
                with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as probe:
                    probe.settimeout(0.3)
                    if probe.connect_ex((host, port)) == 0:
                        with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as free_sock:
                            free_sock.bind((host, 0))
                            port = int(free_sock.getsockname()[1])
            if sys.stdout is not None:
                print(
                    f"[agent-usage-hub] Demo mode ready ({stats['tasks']} synthetic tasks, "
                    f"{stats['events']} events; real logs untouched) -> http://{host}:{port}/",
                    flush=True,
                )
            use_colors = bool(sys.stdout is not None and hasattr(sys.stdout, "isatty") and sys.stdout.isatty())
            uvicorn.run(
                app,
                host=host,
                port=port,
                log_level="info",
                use_colors=use_colors,
            )
        finally:
            if app is not None:
                try:
                    app.state.db.close()
                except Exception:
                    pass
            shutil.rmtree(demo_dir, ignore_errors=True)
        return

    cfg = load_config()
    srv = cfg.get("server") or {}
    host = args.host or str(srv.get("host") or "127.0.0.1")
    port = args.port or int(srv.get("port") or 8787)

    # Check duplicate instance BEFORE opening rotating log files to avoid Windows handle contention.
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as s:
        s.settimeout(0.5)
        if s.connect_ex((host, port)) == 0:
            if sys.stdout is not None:
                print(f"[agent-usage-hub] Already listening on {host}:{port}; skipping duplicate start.")
            return

    # Configure external rotating runtime/crash/fault logs before any startup work.
    log_status = setup_runtime_logging(component="app.main", redirect_stdio=True)
    use_colors = bool(not log_status.get("stdio_redirected") and sys.stdout is not None and sys.stdout.isatty())

    log_event(f"[agent-usage-hub] Starting server host={host} port={port} pid={os.getpid()} log_dir={log_status.get('log_dir')}")
    try:
        uvicorn.run(
            create_app(enable_collectors=True),
            host=host,
            port=port,
            log_level="info",
            log_config=build_uvicorn_log_config(use_colors=use_colors),
            use_colors=use_colors,
        )
    except BaseException as exc:
        if not isinstance(exc, (KeyboardInterrupt, SystemExit)):
            log_exception("[agent-usage-hub] Fatal server crash", exc)
        raise
    finally:
        log_event(f"[agent-usage-hub] Server main() returned (pid={os.getpid()})")


if __name__ == "__main__":
    main()
