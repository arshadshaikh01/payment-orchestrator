import logging
import uuid
from typing import Annotated

from fastapi import APIRouter, Depends, Header, HTTPException, Response, status
from sqlalchemy import select
from sqlalchemy.orm import Session, selectinload

from app.db import get_db
from app.domain.idempotency import (
    IdempotencyInProgress,
    IdempotencyPayloadMismatch,
    acquire_idempotent_payment,
    compute_request_hash,
)
from app.domain.risk import RiskDecision, score as score_risk
from app.domain.routing import (
    breaker_registry,
    execute_routed_charge,
    fetch_gateway_window_stats,
)
from app.domain.state_machine import transition
from app.gateways import ValidationError, get_adapter
from app.gateways.mock_bank import GATEWAYS
from app.models import Payment, PaymentAttempt, PaymentStatus
from app.schemas import (
    AdminGatewayUpdateRequest,
    AttemptResponse,
    CreatePaymentRequest,
    GatewayHealthResponse,
    PaymentResponse,
)

logger = logging.getLogger(__name__)

v1_router = APIRouter(prefix="/v1", tags=["payments"])
admin_router = APIRouter(prefix="/admin", tags=["admin"])


def _load_payment_with_attempts(session: Session, payment_id: uuid.UUID) -> Payment | None:
    return session.execute(
        select(Payment)
        .options(selectinload(Payment.attempts))
        .where(Payment.id == payment_id)
    ).scalar_one_or_none()


@v1_router.post("/payments", response_model=PaymentResponse, status_code=status.HTTP_201_CREATED)
def create_payment(
    body: CreatePaymentRequest,
    response: Response,
    db: Session = Depends(get_db),
    x_merchant_id: Annotated[str | None, Header(alias="X-Merchant-Id")] = None,
    idempotency_key: Annotated[str | None, Header(alias="Idempotency-Key")] = None,
) -> PaymentResponse:
    """Create and process a payment with idempotency, risk check, smart routing, and state machine enforcement."""
    merchant_id = (x_merchant_id or "").strip()
    idem_key = (idempotency_key or "").strip()
    if not merchant_id:
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail={"code": "MISSING_MERCHANT_ID", "message": "X-Merchant-Id header is required"},
        )
    if not idem_key:
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail={"code": "MISSING_IDEMPOTENCY_KEY", "message": "Idempotency-Key header is required"},
        )

    raw_payload = body.model_dump(mode="json")
    adapter = get_adapter(body.method)
    try:
        adapter.validate(raw_payload)
    except ValidationError as exc:
        raise HTTPException(
            status_code=422,
            detail={"code": exc.code, "message": exc.message},
        ) from exc

    safe_meta = adapter.extract_safe_metadata(raw_payload)
    request_hash = compute_request_hash(raw_payload)

    try:
        acquired = acquire_idempotent_payment(
            db,
            merchant_id=merchant_id,
            idempotency_key=idem_key,
            request_hash=request_hash,
            amount_minor=body.amount_minor,
            currency=body.currency,
            method=body.method.value,
            customer_ref=body.customer_ref,
            method_meta=safe_meta,
        )
    except IdempotencyPayloadMismatch as exc:
        db.rollback()
        raise HTTPException(
            status_code=422,
            detail={"code": "IDEMPOTENCY_PAYLOAD_MISMATCH", "message": str(exc)},
        ) from exc
    except IdempotencyInProgress as exc:
        db.rollback()
        raise HTTPException(
            status_code=status.HTTP_409_CONFLICT,
            detail={
                "code": "REQUEST_IN_PROGRESS",
                "message": "Payment request with this Idempotency-Key is currently in progress",
                "payment_id": str(exc.payment_id),
            },
        ) from exc

    if not acquired.is_owner:
        existing = _load_payment_with_attempts(db, acquired.payment.id)
        response.status_code = status.HTTP_200_OK
        return PaymentResponse.model_validate(existing)

    payment = acquired.payment
    logger.info(
        "payment_created",
        extra={
            "payment_id": str(payment.id),
            "method": payment.method,
        },
    )

    # Pre-authorization risk check (before any gateway call)
    risk_result = score_risk(payment, db)
    if risk_result.decision == RiskDecision.REJECT:
        transition(
            db,
            payment.id,
            PaymentStatus.CREATED,
            PaymentStatus.FAILED,
            failure_code="RISK_REJECTED",
        )
        db.commit()
        logger.warning(
            "payment_risk_rejected",
            extra={"payment_id": str(payment.id), "method": payment.method},
        )
        final_payment = _load_payment_with_attempts(db, payment.id)
        return PaymentResponse.model_validate(final_payment)

    # Commit PROCESSING state so concurrent duplicates immediately observe in-progress (409)
    # without holding DB locks across simulated gateway latency.
    transition(db, payment.id, PaymentStatus.CREATED, PaymentStatus.PROCESSING)
    db.commit()

    outcome = execute_routed_charge(db, payment)

    if outcome.success:
        transition(
            db,
            payment.id,
            PaymentStatus.PROCESSING,
            PaymentStatus.SUCCESS,
            gateway=outcome.chosen_gateway,
        )
    else:
        transition(
            db,
            payment.id,
            PaymentStatus.PROCESSING,
            PaymentStatus.FAILED,
            gateway=outcome.chosen_gateway,
            failure_code=outcome.error_code or "GATEWAY_FAILURE",
        )

    db.commit()
    final_payment = _load_payment_with_attempts(db, payment.id)
    return PaymentResponse.model_validate(final_payment)


@v1_router.get("/payments/{payment_id}", response_model=PaymentResponse)
def get_payment(payment_id: uuid.UUID, db: Session = Depends(get_db)) -> PaymentResponse:
    """Retrieve a single payment and its gateway attempts."""
    payment = _load_payment_with_attempts(db, payment_id)
    if payment is None:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail={"code": "PAYMENT_NOT_FOUND", "message": f"Payment {payment_id} not found"},
        )
    return PaymentResponse.model_validate(payment)


@v1_router.get("/payments/{payment_id}/attempts", response_model=list[AttemptResponse])
def get_payment_attempts(payment_id: uuid.UUID, db: Session = Depends(get_db)) -> list[AttemptResponse]:
    """Retrieve ordered gateway attempts for a payment."""
    exists = db.execute(select(Payment.id).where(Payment.id == payment_id)).scalar_one_or_none()
    if exists is None:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail={"code": "PAYMENT_NOT_FOUND", "message": f"Payment {payment_id} not found"},
        )
    attempts = (
        db.execute(
            select(PaymentAttempt)
            .where(PaymentAttempt.payment_id == payment_id)
            .order_by(PaymentAttempt.created_at.asc(), PaymentAttempt.id.asc())
        )
        .scalars()
        .all()
    )
    return [AttemptResponse.model_validate(a) for a in attempts]


@v1_router.get("/gateways/health", response_model=list[GatewayHealthResponse])
def get_gateways_health(db: Session = Depends(get_db)) -> list[GatewayHealthResponse]:
    """Return 5-minute rolling success rates and circuit breaker states for all gateways."""
    stats = fetch_gateway_window_stats(db)
    results: list[GatewayHealthResponse] = []
    for item in stats:
        snap = breaker_registry.snapshot(item.name)
        rolling_rate = (
            item.successful_attempts / item.total_attempts
            if item.total_attempts > 0
            else item.configured_success_rate
        )
        results.append(
            GatewayHealthResponse(
                name=item.name,
                method=item.method.value,
                configured_success_rate=item.configured_success_rate,
                rolling_success_rate=round(rolling_rate, 4),
                attempts_in_window=item.total_attempts,
                breaker_state=snap.state.value,
                forced_error_code=item.forced_error_code,
            )
        )
    return results


@admin_router.post("/gateways/{name}", response_model=GatewayHealthResponse)
def update_gateway_config(
    name: str,
    body: AdminGatewayUpdateRequest,
    db: Session = Depends(get_db),
) -> GatewayHealthResponse:
    """Adjust mock gateway success rate, latency, or forced error at runtime for outage demos."""
    gw = GATEWAYS.get(name)
    if gw is None:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail={"code": "GATEWAY_NOT_FOUND", "message": f"Unknown gateway: {name}"},
        )
    gw.configure(
        success_rate=body.success_rate,
        min_latency_ms=body.min_latency_ms,
        max_latency_ms=body.max_latency_ms,
        forced_error_code=body.forced_error_code,
        clear_forced_error=body.clear_forced_error,
    )
    stats = [s for s in fetch_gateway_window_stats(db, method=gw.method) if s.name == name][0]
    snap = breaker_registry.snapshot(name)
    rolling_rate = (
        stats.successful_attempts / stats.total_attempts
        if stats.total_attempts > 0
        else stats.configured_success_rate
    )
    return GatewayHealthResponse(
        name=gw.name,
        method=gw.method.value,
        configured_success_rate=gw.success_rate,
        rolling_success_rate=round(rolling_rate, 4),
        attempts_in_window=stats.total_attempts,
        breaker_state=snap.state.value,
        forced_error_code=gw.forced_error_code,
    )
