import hashlib
import ipaddress
import logging
import math
import re
import socket
import time
from collections.abc import Callable
from contextlib import asynccontextmanager
from dataclasses import asdict
from pathlib import Path

from fastapi import FastAPI, HTTPException, Request
from fastapi.exceptions import RequestValidationError
from fastapi.responses import FileResponse, JSONResponse
from pydantic import BaseModel, Field, field_validator
from starlette.datastructures import MutableHeaders
from starlette.types import ASGIApp, Message, Receive, Scope, Send

from .config import Settings
from .limiter import (
    ALGORITHMS,
    Algorithm,
    Backend,
    BackendUnavailable,
    Decision,
    MemoryBackend,
    RedisBackend,
    Rule,
    TokenBucket,
)

log = logging.getLogger("ratelimiter")

STATIC_DIR = Path(__file__).parent / "static"
INSTANCE = socket.gethostname()
CLIENT_ID = re.compile(r"^[A-Za-z0-9_-]{1,64}$")


class CheckRequest(BaseModel):
    key: str = Field(min_length=1, max_length=128, pattern=r"^[A-Za-z0-9_.:\-]+$")
    algorithm: str
    # Capped because a sliding log stores one entry per request (about 130 bytes).
    limit: int = Field(ge=1, le=1_000)
    window: float = Field(ge=0.1, le=3_600)

    @field_validator("algorithm")
    @classmethod
    def known_algorithm(cls, v: str) -> str:
        if v not in ALGORITHMS:
            raise ValueError(f"must be one of {sorted(ALGORITHMS)}")
        return v


class ServedBy:
    """Lets the demo (and you) see which instance behind the load balancer answered.

    Plain ASGI: `@app.middleware("http")` is shorter, but costs more on every request.
    """

    def __init__(self, app: ASGIApp) -> None:
        self.app = app

    async def __call__(self, scope: Scope, receive: Receive, send: Send) -> None:
        async def send_named(message: Message) -> None:
            if message["type"] == "http.response.start":
                MutableHeaders(scope=message)["X-Served-By"] = INSTANCE
            await send(message)

        await self.app(scope, receive, send_named if scope["type"] == "http" else send)


class Guard:
    """Protects the demo itself: a cap on how many checks can reach Redis per hour.

    It is a token bucket in this process's memory, so refusing costs no Redis command.
    Several instances each allow this much; that is fine for a safety net.
    """

    def __init__(self, settings: Settings, clock: Callable[[], float]) -> None:
        def bucket(limit: int) -> TokenBucket | None:
            return TokenBucket(MemoryBackend(clock), Rule(limit, 3600), clock) if limit else None

        self._per_ip = bucket(settings.guard_per_ip)
        self._total = bucket(settings.guard_total)

    async def check(self, ip: str) -> None:
        for bucket, key in ((self._per_ip, ip), (self._total, "all")):
            if bucket is None:
                continue
            decision = await bucket.hit(key)
            if not decision.allowed:
                raise HTTPException(
                    429,
                    "This public demo has reached its own hourly limit",
                    {"Retry-After": str(math.ceil(decision.retry_after)), "X-Demo-Guard": "1"},
                )


def client_ip(request: Request, header: str | None) -> str:
    candidates = [request.headers.get(header, "")] if header else []
    candidates.append(request.client.host if request.client else "")
    for value in candidates:
        try:
            return str(ipaddress.ip_address(value.strip()))
        except ValueError:
            continue
    return "unknown"


def client_key(request: Request, ip: str, secret: str) -> str:
    """Identify the caller for the demo endpoints.

    The demo keys on IP plus a per-tab id so visitors sharing a network (office,
    campus, mobile carrier) don't eat each other's quota. A real API would key
    on the authenticated user or API key instead, because a client can rotate a
    self-chosen id at will. The address is hashed: Redis never sees it.
    """
    ip = hashlib.blake2b(ip.encode(), key=secret.encode()[:64], digest_size=8).hexdigest()
    client_id = request.headers.get("x-client-id", "")
    return f"{ip}:{client_id}" if CLIENT_ID.match(client_id) else ip


def rate_limit_headers(d: Decision) -> dict[str, str]:
    # The separate headers of the early IETF drafts (up to draft-06), which most APIs
    # and clients know. Later drafts merge them into `RateLimit` and `RateLimit-Policy`.
    headers = {
        "RateLimit-Limit": str(d.limit),
        "RateLimit-Remaining": str(d.remaining),
        "RateLimit-Reset": str(math.ceil(d.reset_after)),
    }
    if not d.allowed:
        headers["Retry-After"] = str(max(1, math.ceil(d.retry_after)))
    return headers


def create_app(
    settings: Settings | None = None,
    backend: Backend | None = None,
    clock: Callable[[], float] = time.time,
) -> FastAPI:
    settings = settings or Settings.from_env()
    if backend is None:
        backend = (
            RedisBackend.from_url(settings.redis_url) if settings.redis_url else MemoryBackend()
        )
        if not settings.redis_url:
            log.warning("REDIS_URL is not set: limits are per process, not shared")
    default_rule = Rule(settings.default_limit, settings.default_window)
    limiters: dict[str, Algorithm] = {
        name: cls(backend, default_rule, clock) for name, cls in ALGORITHMS.items()
    }
    guard = Guard(settings, clock)
    last_ping = (-math.inf, False)

    @asynccontextmanager
    async def lifespan(app: FastAPI):
        log.info("backend=%s rule=%s fail_open=%s", backend.name, default_rule, settings.fail_open)
        yield
        await backend.close()

    app = FastAPI(
        title="Rate Limiter Lab",
        description="Four rate-limiting algorithms backed by atomic Redis Lua scripts.",
        version="1.1.0",
        lifespan=lifespan,
    )

    app.add_middleware(ServedBy)

    @app.exception_handler(RequestValidationError)
    async def invalid(request: Request, e: RequestValidationError) -> JSONResponse:
        # The default handler echoes the input, and fails on one JSON can't hold (NaN).
        errors = [{k: err[k] for k in ("type", "loc", "msg")} for err in e.errors()]
        return JSONResponse({"detail": errors}, status_code=422)

    async def decide(limiter: Algorithm, key: str) -> Decision | None:
        """Run the limiter; None means the backend is down and we failed open."""
        try:
            return await limiter.hit(key)
        except BackendUnavailable as e:
            log.warning("backend unavailable: %s", e)
            if settings.fail_open:
                return None
            raise HTTPException(
                503, "Rate limiter backend unavailable", {"Retry-After": "1"}
            ) from e

    @app.get("/", include_in_schema=False)
    async def index() -> FileResponse:
        return FileResponse(STATIC_DIR / "index.html")

    @app.get("/health/live")
    async def live() -> dict:
        """Is this process up? For restarts and load balancers: Redis plays no part."""
        return {"status": "ok"}

    @app.get("/health")
    async def health() -> JSONResponse:
        """Is the backend reachable? 503 when it isn't, although the API may still answer."""
        nonlocal last_ping
        if time.monotonic() - last_ping[0] > 2:  # so that polling this can't flood Redis
            ok = await backend.ping()
            last_ping = (time.monotonic(), ok)
        ok = last_ping[1]
        return JSONResponse(
            {"status": "ok" if ok else "degraded", "backend": backend.name, "instance": INSTANCE},
            status_code=200 if ok else 503,
        )

    @app.get("/api/algorithms")
    async def algorithms() -> dict:
        return {
            "server_time": clock(),
            "limit": default_rule.limit,
            "window": default_rule.window,
            "backend": backend.name,
            "algorithms": [
                {"name": cls.name, "title": cls.title, "description": cls.description}
                for cls in ALGORITHMS.values()
            ],
        }

    @app.get("/api/demo/{algorithm}")
    async def demo(algorithm: str, request: Request) -> JSONResponse:
        """A sample endpoint protected by the chosen algorithm (default rule)."""
        limiter = limiters.get(algorithm)
        if limiter is None:
            raise HTTPException(404, f"Unknown algorithm {algorithm!r}")
        ip = client_ip(request, settings.client_ip_header)
        await guard.check(ip)
        key = client_key(request, ip, settings.redis_url or "")
        decision = await decide(limiter, f"demo:{algorithm}:{key}")
        if decision is None:
            return JSONResponse(
                {"ok": True, "degraded": True}, headers={"X-RateLimit-Degraded": "1"}
            )
        body = {"ok": decision.allowed, "server_time": clock(), **asdict(decision)}
        return JSONResponse(
            body, status_code=200 if decision.allowed else 429, headers=rate_limit_headers(decision)
        )

    @app.post("/v1/check")
    async def check(req: CheckRequest, request: Request) -> JSONResponse:
        """Rate limiting as a service: other backends ask "may `key` proceed?".

        Always 200; the answer is in `allowed`. The rule is part of the storage
        key so callers using different rules for the same key don't collide.
        """
        await guard.check(client_ip(request, settings.client_ip_header))
        limiter = ALGORITHMS[req.algorithm](backend, Rule(req.limit, req.window), clock)
        key = f"svc:{req.algorithm}:{req.limit}:{req.window!r}:{req.key}"
        decision = await decide(limiter, key)
        if decision is None:
            return JSONResponse(
                {"allowed": True, "degraded": True}, headers={"X-RateLimit-Degraded": "1"}
            )
        return JSONResponse(asdict(decision), headers=rate_limit_headers(decision))

    return app


logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(name)s %(message)s")
app = create_app()
