"""FastAPI application entrypoint for Crosstalk."""

from __future__ import annotations

import os
from contextlib import asynccontextmanager

import uvicorn
from fastapi import FastAPI, Request
from fastapi.responses import JSONResponse

from app import db
from app.deps import run_db
from app.hub import hub
from app.routers.api import router as api_router
from app.routers.events import router as events_router
from app.routers.ui import router as ui_router


@asynccontextmanager
async def lifespan(_: FastAPI):
    hub.reset_shutdown()
    await run_db(db.init_db)
    try:
        yield
    finally:
        hub.begin_shutdown()
        await run_db(db.close_db)


app = FastAPI(title="Crosstalk", version="0.1.0", lifespan=lifespan)

# ---------------------------------------------------------------------------
# Local trust boundary (threat model: no auth, localhost-only by default)
# ---------------------------------------------------------------------------

_LOCAL_HOSTNAMES = {"localhost", "127.0.0.1", "::1"}
_UNSAFE_METHODS = {"POST", "PUT", "PATCH", "DELETE"}


def _allowed_hostnames() -> set[str]:
    """Hostnames permitted in Host/Origin headers.

    Defaults to loopback names; extend via CROSSTALK_ALLOWED_HOSTS (comma-separated)
    or CROSSTALK_HOST when explicitly binding a LAN interface.
    """
    allowed = set(_LOCAL_HOSTNAMES)
    for env_name in ("CROSSTALK_HOST", "CROSSTALK_ALLOWED_HOSTS"):
        for raw in os.environ.get(env_name, "").split(","):
            item = raw.strip().lower()
            if item:
                allowed.add(item.strip("[]"))
    return allowed


def _header_hostname(host_header: str) -> str:
    value = (host_header or "").strip().lower()
    if not value:
        return ""
    if value.startswith("["):
        end = value.find("]")
        return value[1:end] if end != -1 else value
    return value.rsplit(":", 1)[0] if ":" in value else value


def _origin_hostname(origin: str) -> str | None:
    from urllib.parse import urlsplit

    try:
        parsed = urlsplit(origin)
    except ValueError:
        return None
    if parsed.scheme not in ("http", "https") or not parsed.hostname:
        return None
    return parsed.hostname.lower()


@app.middleware("http")
async def local_trust_boundary(request: Request, call_next):
    """Reject DNS-rebinding hosts and cross-origin browser writes.

    Blocks non-allowlisted Host headers (DNS rebinding) and state-changing
    requests whose Origin/Sec-Fetch-Site indicates a cross-site page (CSRF),
    while allowing local tools (no Origin header) and same-origin browser use.
    """
    allowed = _allowed_hostnames()
    hostname = _header_hostname(request.headers.get("host", ""))
    if hostname and hostname not in allowed:
        return JSONResponse(status_code=400, content={"detail": f"Host not allowed: {hostname}"})

    if request.method in _UNSAFE_METHODS:
        origin = request.headers.get("origin")
        if origin is not None:
            origin_host = _origin_hostname(origin)
            if origin_host is None or origin_host not in allowed:
                return JSONResponse(status_code=403, content={"detail": "Cross-origin request blocked"})
        fetch_site = (request.headers.get("sec-fetch-site") or "").strip().lower()
        if fetch_site and fetch_site not in ("same-origin", "same-site", "none"):
            return JSONResponse(status_code=403, content={"detail": "Cross-site request blocked"})

    return await call_next(request)


app.include_router(ui_router)
app.include_router(api_router)
app.include_router(events_router)


def run() -> None:
    import argparse

    parser = argparse.ArgumentParser(description="Run the Crosstalk server")
    parser.add_argument("--host", default=os.environ.get("CROSSTALK_HOST", "127.0.0.1"))
    parser.add_argument("--port", type=int, default=int(os.environ.get("CROSSTALK_PORT", "8000")))
    parser.add_argument("--db", default=os.environ.get("CROSSTALK_DB"))
    parser.add_argument("--reload", action="store_true")
    args = parser.parse_args()

    if args.db:
        os.environ["CROSSTALK_DB"] = args.db
    if args.host:
        os.environ["CROSSTALK_HOST"] = args.host
    uvicorn.run(
        "app.main:app",
        host=args.host,
        port=args.port,
        reload=args.reload,
        timeout_graceful_shutdown=5,
    )


if __name__ == "__main__":
    run()
