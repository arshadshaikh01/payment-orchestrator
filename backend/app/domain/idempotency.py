import hashlib
import json
import uuid
from dataclasses import dataclass
from datetime import timedelta
from typing import Any

from sqlalchemy import select
from sqlalchemy.dialects.postgresql import insert as pg_insert
from sqlalchemy.orm import Session

from app.domain.state_machine import transition
from app.models import AttemptStatus, Payment, PaymentAttempt, PaymentStatus, utc_now


class IdempotencyPayloadMismatch(Exception):
    """Raised when the same idempotency key is reused with a different request body."""


class IdempotencyInProgress(Exception):
    """Raised when an identical idempotent request is currently PROCESSING."""

    def __init__(self, payment_id: uuid.UUID) -> None:
        self.payment_id = payment_id
        super().__init__(f"Payment {payment_id} is currently in progress")


@dataclass(frozen=True)
class IdempotencyAcquireResult:
    payment: Payment
    is_owner: bool


def compute_request_hash(canonical_payload: dict[str, Any]) -> str:
    """Compute a deterministic SHA-256 hash of the canonical JSON request body."""
    serialized = json.dumps(canonical_payload, sort_keys=True, separators=(",", ":"))
    return hashlib.sha256(serialized.encode("utf-8")).hexdigest()


def acquire_idempotent_payment(
    session: Session,
    *,
    merchant_id: str,
    idempotency_key: str,
    request_hash: str,
    amount_minor: int,
    currency: str,
    method: str,
    customer_ref: str,
    method_meta: dict[str, Any],
) -> IdempotencyAcquireResult:
    """
    Atomically claim an idempotency key using PostgreSQL INSERT ... ON CONFLICT DO NOTHING.

    No Python locks are used. Concurrent callers race on the database UNIQUE(merchant_id,
    idempotency_key) constraint: exactly one caller inserts and receives RETURNING id;
    all others see 0 inserted rows and SELECT the existing row.
    """
    now = utc_now()
    new_id = uuid.uuid4()

    for _ in range(3):
        insert_stmt = (
            pg_insert(Payment)
            .values(
                id=new_id,
                merchant_id=merchant_id,
                amount_minor=amount_minor,
                currency=currency,
                method=method,
                status=PaymentStatus.CREATED.value,
                idempotency_key=idempotency_key,
                request_hash=request_hash,
                customer_ref=customer_ref,
                method_meta=method_meta,
                created_at=now,
                updated_at=now,
            )
            .on_conflict_do_nothing(
                index_elements=["merchant_id", "idempotency_key"],
            )
            .returning(Payment.id)
        )
        inserted_id = session.execute(insert_stmt).scalar_one_or_none()
        if inserted_id is not None:
            payment = session.execute(select(Payment).where(Payment.id == inserted_id)).scalar_one()
            return IdempotencyAcquireResult(payment=payment, is_owner=True)

        existing = session.execute(
            select(Payment).where(
                Payment.merchant_id == merchant_id,
                Payment.idempotency_key == idempotency_key,
            )
        ).scalar_one_or_none()

        if existing is not None:
            if existing.request_hash != request_hash:
                raise IdempotencyPayloadMismatch(
                    "Idempotency-Key already used with a different request payload"
                )
            if existing.status == PaymentStatus.PROCESSING.value:
                raise IdempotencyInProgress(existing.id)
            return IdempotencyAcquireResult(payment=existing, is_owner=False)

    raise RuntimeError("Failed to resolve idempotent payment after conflict")


def reconcile_stuck_payments(session: Session, *, older_than_minutes: int = 5) -> list[uuid.UUID]:
    """
    Find payments stuck in PROCESSING beyond `older_than_minutes` and resolve them.

    In production, this worker queries the gateway's transaction status API before
    transitioning so an already-debited payment is never retried blindly. Here we inspect
    persisted attempts and finalize to SUCCESS if a successful attempt exists, or FAILED
    with RECONCILE_TIMEOUT otherwise.
    """
    cutoff = utc_now() - timedelta(minutes=older_than_minutes)
    stuck_payments = (
        session.execute(
            select(Payment).where(
                Payment.status == PaymentStatus.PROCESSING.value,
                Payment.updated_at < cutoff,
            )
        )
        .scalars()
        .all()
    )

    reconciled_ids: list[uuid.UUID] = []
    for payment in stuck_payments:
        successful_attempt = session.execute(
            select(PaymentAttempt).where(
                PaymentAttempt.payment_id == payment.id,
                PaymentAttempt.status == AttemptStatus.SUCCESS.value,
            )
        ).scalar_one_or_none()

        if successful_attempt is not None:
            transition(
                session,
                payment.id,
                PaymentStatus.PROCESSING,
                PaymentStatus.SUCCESS,
                gateway=successful_attempt.gateway,
            )
        else:
            transition(
                session,
                payment.id,
                PaymentStatus.PROCESSING,
                PaymentStatus.FAILED,
                failure_code="RECONCILE_TIMEOUT",
            )
        reconciled_ids.append(payment.id)

    if reconciled_ids:
        session.commit()
    return reconciled_ids
