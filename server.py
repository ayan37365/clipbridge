"""Minimal local-first FastAPI backend for Android-to-macOS clipboard/link bridge."""

from __future__ import annotations

import hmac
import logging
import os
import sqlite3
import threading
import time
from collections import deque
from contextlib import asynccontextmanager
from dataclasses import dataclass
from datetime import datetime, timezone
from typing import Any
from urllib.parse import urlparse

try:
    from dotenv import load_dotenv

    load_dotenv(override=False)
except ImportError:
    pass

from fastapi import Depends, FastAPI, HTTPException, Query, Request, Response, status
from fastapi.middleware.cors import CORSMiddleware
from fastapi.security import APIKeyHeader
from pydantic import BaseModel, ConfigDict, Field

logger = logging.getLogger("clipbridge")
if not logger.handlers:
    handler = logging.StreamHandler()
    handler.setFormatter(logging.Formatter("%(asctime)s %(levelname)s %(name)s: %(message)s"))
    logger.addHandler(handler)
logger.setLevel(os.getenv("LOG_LEVEL", "INFO").upper())

TOKEN_HEADER_NAME = "X-Clip-Token"
api_key_header = APIKeyHeader(name=TOKEN_HEADER_NAME, auto_error=False)


def _parse_int(name: str, default: int, *, minimum: int = 0) -> int:
    raw = os.getenv(name)
    if raw is None or raw.strip() == "":
        return default
    try:
        value = int(raw)
    except ValueError as exc:
        raise ValueError(f"Environment variable {name} must be an integer") from exc
    if value < minimum:
        raise ValueError(f"Environment variable {name} must be >= {minimum}")
    return value


def _parse_origins(raw: str | None) -> tuple[str, ...]:
    if raw is None:
        return ("http://localhost:8000", "http://127.0.0.1:8000")
    origins = tuple(item.strip().rstrip("/") for item in raw.split(",") if item.strip())
    if "*" in origins:
        raise ValueError("Wildcard '*' is not allowed in ALLOWED_ORIGINS; list explicit local origins.")
    return origins


@dataclass(frozen=True)
class Settings:
    host: str = "0.0.0.0"
    port: int = 8000
    clip_token: str = ""
    db_path: str = "./clips.db"
    max_clips: int = 50
    max_clip_length: int = 4096
    max_source_length: int = 64
    clip_ttl_seconds: int = 86400
    rate_limit_per_minute: int = 60
    allowed_origins: tuple[str, ...] = ("http://localhost:8000", "http://127.0.0.1:8000")

    @classmethod
    def from_env(cls) -> "Settings":
        return cls(
            host=os.getenv("HOST", "0.0.0.0").strip() or "0.0.0.0",
            port=_parse_int("PORT", 8000, minimum=1),
            clip_token=os.getenv("CLIP_TOKEN", ""),
            db_path=os.getenv("CLIP_DB_PATH", "./clips.db").strip() or "./clips.db",
            max_clips=_parse_int("MAX_CLIPS", 50, minimum=1),
            max_clip_length=_parse_int("MAX_CLIP_LENGTH", 4096, minimum=1),
            max_source_length=_parse_int("MAX_SOURCE_LENGTH", 64, minimum=1),
            clip_ttl_seconds=_parse_int("CLIP_TTL_SECONDS", 86400, minimum=0),
            rate_limit_per_minute=_parse_int("RATE_LIMIT_PER_MINUTE", 60, minimum=1),
            allowed_origins=_parse_origins(os.getenv("ALLOWED_ORIGINS")),
        )


def is_http_url(text: str) -> bool:
    """Return True only for single-token http/https URLs with a host."""
    candidate = text.strip()
    if not candidate or any(ch.isspace() for ch in candidate):
        return False
    parsed = urlparse(candidate)
    return parsed.scheme in ("http", "https") and bool(parsed.netloc)


class ClipCreate(BaseModel):
    model_config = ConfigDict(extra="forbid")
    text: str = Field(..., description="Non-empty URL or short text snippet")
    source: str | None = Field(default=None, description="Optional sender label (e.g. android)")


class ClipResponse(BaseModel):
    id: int
    text: str
    source: str | None
    is_url: bool
    created_at: str


class ClipsListResponse(BaseModel):
    clips: list[ClipResponse]
    latest_id: int


def _format_timestamp(ts: float) -> str:
    return datetime.fromtimestamp(ts, tz=timezone.utc).isoformat().replace("+00:00", "Z")


class ClipStore:
    """Thread-safe SQLite store retaining the latest N non-expired clips."""

    def __init__(self, db_path: str, max_clips: int, ttl_seconds: int) -> None:
        self._db_path = db_path
        self._max_clips = max_clips
        self._ttl_seconds = ttl_seconds
        self._lock = threading.Lock()
        self._conn: sqlite3.Connection | None = None

    def _get_conn_locked(self) -> sqlite3.Connection:
        if self._conn is None:
            conn = sqlite3.connect(self._db_path, check_same_thread=False)
            conn.row_factory = sqlite3.Row
            if self._db_path != ":memory:":
                conn.execute("PRAGMA journal_mode=WAL")
            conn.execute(
                """
                CREATE TABLE IF NOT EXISTS clips (
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    text TEXT NOT NULL,
                    source TEXT,
                    is_url INTEGER NOT NULL DEFAULT 0,
                    created_at REAL NOT NULL
                )
                """
            )
            conn.commit()
            self._conn = conn
        return self._conn

    def _prune_locked(self, conn: sqlite3.Connection, now: float) -> None:
        if self._ttl_seconds > 0:
            cutoff = now - self._ttl_seconds
            conn.execute("DELETE FROM clips WHERE created_at < ?", (cutoff,))
        conn.execute(
            """
            DELETE FROM clips
            WHERE id NOT IN (
                SELECT id FROM clips ORDER BY id DESC LIMIT ?
            )
            """,
            (self._max_clips,),
        )

    def add(self, text: str, source: str | None, *, now: float | None = None) -> dict[str, Any]:
        ts = time.time() if now is None else now
        url_flag = 1 if is_http_url(text) else 0
        with self._lock:
            conn = self._get_conn_locked()
            cur = conn.execute(
                "INSERT INTO clips (text, source, is_url, created_at) VALUES (?, ?, ?, ?)",
                (text, source, url_flag, ts),
            )
            clip_id = int(cur.lastrowid)
            self._prune_locked(conn, ts)
            conn.commit()
        return {
            "id": clip_id,
            "text": text,
            "source": source,
            "is_url": bool(url_flag),
            "created_at": _format_timestamp(ts),
        }

    def list_since(
        self,
        since_id: int,
        *,
        limit: int | None = None,
        now: float | None = None,
    ) -> tuple[list[dict[str, Any]], int]:
        ts = time.time() if now is None else now
        effective_limit = self._max_clips if limit is None else min(limit, self._max_clips)
        with self._lock:
            conn = self._get_conn_locked()
            self._prune_locked(conn, ts)
            conn.commit()
            rows = conn.execute(
                """
                SELECT id, text, source, is_url, created_at
                FROM clips
                WHERE id > ?
                ORDER BY id ASC
                LIMIT ?
                """,
                (since_id, effective_limit),
            ).fetchall()
            latest_row = conn.execute("SELECT COALESCE(MAX(id), 0) AS latest_id FROM clips").fetchone()
            latest_id = int(latest_row["latest_id"]) if latest_row else 0

        clips = [
            {
                "id": int(row["id"]),
                "text": str(row["text"]),
                "source": row["source"],
                "is_url": bool(row["is_url"]),
                "created_at": _format_timestamp(float(row["created_at"])),
            }
            for row in rows
        ]
        return clips, latest_id

    def close(self) -> None:
        with self._lock:
            if self._conn is not None:
                self._conn.close()
                self._conn = None


class SlidingWindowRateLimiter:
    """In-memory per-client sliding-window rate limiter."""

    def __init__(self, max_requests: int, window_seconds: float = 60.0) -> None:
        self._max_requests = max_requests
        self._window_seconds = window_seconds
        self._lock = threading.Lock()
        self._hits: dict[str, deque[float]] = {}

    def check(self, key: str, *, now: float | None = None) -> tuple[bool, int]:
        ts = time.monotonic() if now is None else now
        cutoff = ts - self._window_seconds
        with self._lock:
            if len(self._hits) > 1024:
                stale_keys = [k for k, dq in self._hits.items() if not dq or dq[-1] <= cutoff]
                for stale in stale_keys:
                    del self._hits[stale]

            bucket = self._hits.setdefault(key, deque())
            while bucket and bucket[0] <= cutoff:
                bucket.popleft()

            if len(bucket) >= self._max_requests:
                retry_after = max(1, int(self._window_seconds - (ts - bucket[0])) + 1)
                return False, retry_after

            bucket.append(ts)
            return True, 0


def create_app(settings: Settings | None = None) -> FastAPI:
    cfg = settings if settings is not None else Settings.from_env()
    store = ClipStore(cfg.db_path, cfg.max_clips, cfg.clip_ttl_seconds)
    limiter = SlidingWindowRateLimiter(cfg.rate_limit_per_minute, window_seconds=60.0)

    @asynccontextmanager
    async def lifespan(_app: FastAPI):
        if not cfg.clip_token:
            logger.critical(
                "CLIP_TOKEN is not configured; all protected endpoints will reject requests with 401."
            )
        logger.info(
            "ClipBridge ready (host=%s port=%d max_clips=%d ttl=%ds rate_limit=%d/min origins=%s)",
            cfg.host,
            cfg.port,
            cfg.max_clips,
            cfg.clip_ttl_seconds,
            cfg.rate_limit_per_minute,
            list(cfg.allowed_origins),
        )
        try:
            yield
        finally:
            store.close()

    app = FastAPI(title="ClipBridge", version="0.1.0", lifespan=lifespan)
    app.state.settings = cfg
    app.state.store = store
    app.state.limiter = limiter

    if cfg.allowed_origins:
        app.add_middleware(
            CORSMiddleware,
            allow_origins=list(cfg.allowed_origins),
            allow_credentials=False,
            allow_methods=["GET", "POST", "OPTIONS"],
            allow_headers=["Content-Type", TOKEN_HEADER_NAME],
        )

    @app.middleware("http")
    async def add_security_headers(request: Request, call_next):
        response = await call_next(request)
        response.headers["X-Content-Type-Options"] = "nosniff"
        if request.url.path in ("/clip", "/clips"):
            response.headers["Cache-Control"] = "no-store"
        return response

    def enforce_rate_limit(request: Request) -> None:
        client_ip = request.client.host if request.client else "unknown"
        allowed, retry_after = limiter.check(client_ip)
        if not allowed:
            logger.warning("Rate limit exceeded for client=%s path=%s", client_ip, request.url.path)
            raise HTTPException(
                status_code=status.HTTP_429_TOO_MANY_REQUESTS,
                detail="Rate limit exceeded",
                headers={"Retry-After": str(retry_after)},
            )

    def require_token(
        request: Request,
        provided_token: str | None = Depends(api_key_header),
    ) -> None:
        expected = cfg.clip_token
        if not expected or not provided_token:
            client_ip = request.client.host if request.client else "unknown"
            logger.warning("Rejected unauthenticated request from client=%s path=%s", client_ip, request.url.path)
            raise HTTPException(
                status_code=status.HTTP_401_UNAUTHORIZED,
                detail="Missing or invalid token",
                headers={"WWW-Authenticate": TOKEN_HEADER_NAME},
            )
        if not hmac.compare_digest(provided_token.encode("utf-8"), expected.encode("utf-8")):
            client_ip = request.client.host if request.client else "unknown"
            logger.warning("Rejected invalid token from client=%s path=%s", client_ip, request.url.path)
            raise HTTPException(
                status_code=status.HTTP_401_UNAUTHORIZED,
                detail="Missing or invalid token",
                headers={"WWW-Authenticate": TOKEN_HEADER_NAME},
            )

    @app.get("/health")
    def health() -> dict[str, str]:
        return {"status": "ok"}

    @app.post(
        "/clip",
        response_model=ClipResponse,
        status_code=status.HTTP_201_CREATED,
        dependencies=[Depends(enforce_rate_limit), Depends(require_token)],
    )
    def create_clip(payload: ClipCreate, request: Request, response: Response) -> ClipResponse:
        if len(payload.text) > cfg.max_clip_length:
            raise HTTPException(
                status_code=422,
                detail=f"text exceeds maximum length of {cfg.max_clip_length} characters",
            )
        cleaned_text = payload.text.strip()
        if not cleaned_text:
            raise HTTPException(
                status_code=422,
                detail="text must be a non-empty string",
            )

        cleaned_source: str | None = None
        if payload.source is not None:
            if len(payload.source) > cfg.max_source_length:
                raise HTTPException(
                    status_code=422,
                    detail=f"source exceeds maximum length of {cfg.max_source_length} characters",
                )
            stripped_source = payload.source.strip()
            cleaned_source = stripped_source or None

        record = store.add(cleaned_text, cleaned_source)
        response.headers["Location"] = f"/clips?since={record['id'] - 1}"
        client_ip = request.client.host if request.client else "unknown"
        logger.info(
            "Stored clip id=%d len=%d is_url=%s source=%s client=%s",
            record["id"],
            len(cleaned_text),
            record["is_url"],
            cleaned_source or "-",
            client_ip,
        )
        return ClipResponse(**record)

    @app.get(
        "/clips",
        response_model=ClipsListResponse,
        dependencies=[Depends(enforce_rate_limit), Depends(require_token)],
    )
    def list_clips(
        since: int = Query(0, ge=0, description="Return clips with id strictly greater than this value"),
        limit: int | None = Query(None, ge=1, le=200, description="Optional maximum number of clips to return"),
    ) -> ClipsListResponse:
        clips, latest_id = store.list_since(since, limit=limit)
        return ClipsListResponse(clips=[ClipResponse(**c) for c in clips], latest_id=latest_id)

    return app


app = create_app()


def main() -> None:
    import uvicorn

    cfg = Settings.from_env()
    if not cfg.clip_token:
        raise SystemExit(
            "ERROR: CLIP_TOKEN environment variable is required. "
            "Copy .env.example to .env and set a strong random token."
        )
    uvicorn.run(
        "server:app",
        host=cfg.host,
        port=cfg.port,
        access_log=True,
    )


if __name__ == "__main__":
    main()
