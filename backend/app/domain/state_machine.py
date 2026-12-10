import logging
import uuid
from typing import Mapping

from sqlalchemy import select, update
from sqlalchemy.orm import Session

from app.models import Payment, PaymentEvent, PaymentStatus, utc_now

logger = logging.getLogger(__name__)


class InvalidTransition(Exception):
    """Raised when a payment status transition violates the state machine or concurrency invariant."""

    def __init__(self, from_status: str, to_status: str, reason: str | None = None) -> None:
        self.from_status = from_status
        self.to_status = to_status
        msg = f"Illegal payment transition: {from_status} -> {to_status}"
        if reason:
            msg = f"{msg} ({reason})"
        super().__init__(msg)


ALLOWED_TRANSITIONS: Mapping[PaymentStatus, frozenset[PaymentStatus]] = {
    PaymentStatus.CREATED: frozenset({PaymentStatus.PROCESSING, PaymentStatus.FAILED}),
    PaymentStatus.PROCESSING: frozenset({PaymentStatus.SUCCESS, PaymentStatus.FAILED}),
    PaymentStatus.SUCCESS: frozenset(),
    PaymentStatus.FAILED: frozenset(),
}


def can_transition(from_status: PaymentStatus, to_status: PaymentStatus) -> bool:
    """Pure predicate checking whether a state transition is permitted."""
    return to_status in ALLOWED_TRANSITIONS.get(from_status, frozenset())


def validate_transition(from_status: PaymentStatus, to_status: PaymentStatus) -> PaymentStatus:
    """Pure validator returning the target status or raising InvalidTransition."""
    if not can_transition(from_status, to_status):
        raise InvalidTransition(from_status.value, to_status.value)
    return to_status


def transition(
    session: Session,
    payment_id: uuid.UUID,
    expected: PaymentStatus,
    new: PaymentStatus,
    *,
    gateway: str | None = None,
    failure_code: str | None = None,
) -> Payment:
    """
    Atomically transition a payment from `expected` to `new` using a conditional UPDATE.

    Concurrency safety is enforced by PostgreSQL (`WHERE id = :id AND status = :expected`):
    if two workers race, only one row update affects rowcount == 1; the loser sees 0 rows
    and raises InvalidTransition without emitting a duplicate audit event.
    """
    validate_transition(expected, new)

    now = utc_now()
    values: dict[str, object] = {
        "status": new.value,
        "updated_at": now,
    }
    if gateway is not None:
        values["gateway"] = gateway
    if failure_code is not None:
        values["failure_code"] = failure_code

    stmt = (
        update(Payment)
        .where(Payment.id == payment_id, Payment.status == expected.value)
        .values(**values)
    )
    result = session.execute(stmt)
    if result.rowcount != 1:
        raise InvalidTransition(
            expected.value,
            new.value,
            reason="concurrent modification or unexpected current status",
        )

    event = PaymentEvent(
        payment_id=payment_id,
        from_status=expected.value,
        to_status=new.value,
        created_at=now,
    )
    session.add(event)
    session.flush()

    logger.info(
        "payment_status_transition",
        extra={
            "payment_id": str(payment_id),
            "from_status": expected.value,
            "to_status": new.value,
            "gateway": gateway,
        },
    )

    payment = session.execute(select(Payment).where(Payment.id == payment_id)).scalar_one()
    return payment
