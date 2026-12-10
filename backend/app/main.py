import uuid
from fastapi import FastAPI, Request
from fastapi.middleware.cors import CORSMiddleware

from app.api.health import router as health_router
from app.api.payments import admin_router, v1_router
from app.config import get_settings
from app.logging_config import configure_logging, request_id_ctx

settings = get_settings()
configure_logging(settings.log_level)

app = FastAPI(
    title="Mini Payment Orchestrator",
    version="0.1.0",
    description="Unified payment orchestration API with idempotency, state machine, smart routing, circuit breaker, and risk checks.",
)

app.add_middleware(
    CORSMiddleware,
    allow_origins=settings.cors_origin_list,
    allow_credentials=True,
    allow_methods=["*"],
    allow_headers=["*"],
)


@app.middleware("http")
async def request_id_middleware(request: Request, call_next):
    req_id = request.headers.get("X-Request-Id") or str(uuid.uuid4())
    token = request_id_ctx.set(req_id)
    try:
        response = await call_next(request)
        response.headers["X-Request-Id"] = req_id
        return response
    finally:
        request_id_ctx.reset(token)


app.include_router(health_router)
app.include_router(v1_router)
app.include_router(admin_router)
