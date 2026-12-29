import threading
import time
import uuid
from contextlib import asynccontextmanager

from fastapi import FastAPI, Request
from fastapi.exceptions import RequestValidationError
from fastapi.responses import JSONResponse

from . import api, db, ingest, logs, worker


def _background(stop: threading.Event) -> None:
    """Migrate, then work the queue. Off the main thread, so /healthz answers even if the database is down."""
    while not stop.is_set():
        try:
            db.migrate()
            logs.event("migrations_done")
            ingest.reprocess_if_rules_changed()
            break
        except Exception as exc:
            logs.failure("startup_failed", exc)
            stop.wait(5)
    worker.run_forever(stop)


@asynccontextmanager
async def lifespan(app: FastAPI):
    logs.setup()
    stop = threading.Event()
    thread = threading.Thread(target=_background, args=(stop,), daemon=True)
    thread.start()
    yield
    stop.set()
    worker.wake.set()
    thread.join(timeout=10)
    db.close()


app = FastAPI(title="Magnolia Bay ingest and merge", version="1.0", lifespan=lifespan)
app.include_router(api.router)


@app.middleware("http")
async def log_requests(request: Request, call_next):
    request_id = uuid.uuid4().hex
    start = time.perf_counter()
    try:
        response = await call_next(request)
    except Exception as exc:
        logs.failure("request_failed", exc, request_id=request_id)
        response = JSONResponse({"detail": "internal error", "request_id": request_id}, status_code=500)
    route = request.scope.get("route")
    logs.event(
        "request",
        request_id=request_id,
        method=request.method,
        route=getattr(route, "path", "unmatched"),  # the template, never the real path
        status=response.status_code,
        ms=round((time.perf_counter() - start) * 1000, 1),
        tenant=getattr(request.state, "tenant", None),
        role=getattr(request.state, "role", None),
    )
    response.headers["X-Request-ID"] = request_id
    response.headers["Cache-Control"] = "no-store"
    return response


@app.exception_handler(RequestValidationError)
async def invalid_request(request: Request, exc: RequestValidationError):
    # The default handler echoes the caller's input, which may hold member data.
    errors = [{"where": list(e["loc"]), "problem": e["type"]} for e in exc.errors()]
    return JSONResponse({"detail": errors}, status_code=422)


@app.get("/healthz", tags=["ops"])
def healthz():
    return {"status": "ok"}


@app.get("/readyz", tags=["ops"])
def readyz():
    try:
        ok = db.ready()
        reason = None if ok else "migrations pending"
    except Exception as exc:
        logs.failure("readiness_failed", exc)
        ok, reason = False, "database unavailable"
    return JSONResponse({"status": "ready" if ok else "not ready", "reason": reason}, status_code=200 if ok else 503)
