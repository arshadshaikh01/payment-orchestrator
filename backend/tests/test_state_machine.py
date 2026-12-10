from concurrent.futures import ThreadPoolExecutor
import uuid

import pytest
from sqlalchemy import func, select

from app.domain.state_machine import InvalidTransition, transition
from app.models import Payment, PaymentEvent, PaymentStatus
from tests.conftest import TestSessionLocal


def _create_payment(status: PaymentStatus = PaymentStatus.CREATED) -> uuid.UUID:
    with TestSessionLocal() as session:
        payment = Payment(
            merchant_id="m_test",
            amount_minor=10000,
            currency="INR",
            method="UPI",
            status=status.value,
            idempotency_key=str(uuid.uuid4()),
            request_hash="hash_" + str(uuid.uuid4()),
            customer_ref="cust_1",
        )
        session.add(payment)
        session.commit()
        return payment.id


@pytest.mark.parametrize(
    "from_status,to_status",
    [
        (PaymentStatus.CREATED, PaymentStatus.PROCESSING),
        (PaymentStatus.CREATED, PaymentStatus.FAILED),
        (PaymentStatus.PROCESSING, PaymentStatus.SUCCESS),
        (PaymentStatus.PROCESSING, PaymentStatus.FAILED),
    ],
)
def test_legal_transitions(db_session, from_status: PaymentStatus, to_status: PaymentStatus) -> None:
    pid = _create_payment(from_status)
    updated = transition(db_session, pid, from_status, to_status)
    db_session.commit()

    assert updated.status == to_status.value
    events = (
        db_session.execute(select(PaymentEvent).where(PaymentEvent.payment_id == pid))
        .scalars()
        .all()
    )
    assert len(events) == 1
    assert events[0].from_status == from_status.value
    assert events[0].to_status == to_status.value


@pytest.mark.parametrize(
    "from_status,to_status",
    [
        (PaymentStatus.CREATED, PaymentStatus.SUCCESS),
        (PaymentStatus.CREATED, PaymentStatus.CREATED),
        (PaymentStatus.PROCESSING, PaymentStatus.CREATED),
        (PaymentStatus.PROCESSING, PaymentStatus.PROCESSING),
        (PaymentStatus.SUCCESS, PaymentStatus.FAILED),
        (PaymentStatus.SUCCESS, PaymentStatus.PROCESSING),
        (PaymentStatus.SUCCESS, PaymentStatus.CREATED),
        (PaymentStatus.FAILED, PaymentStatus.SUCCESS),
        (PaymentStatus.FAILED, PaymentStatus.PROCESSING),
        (PaymentStatus.FAILED, PaymentStatus.CREATED),
    ],
)
def test_illegal_transitions(db_session, from_status: PaymentStatus, to_status: PaymentStatus) -> None:
    pid = _create_payment(from_status)
    with pytest.raises(InvalidTransition):
        transition(db_session, pid, from_status, to_status)


def test_concurrent_transitions_exactly_one_succeeds() -> None:
    pid = _create_payment(PaymentStatus.CREATED)

    def attempt_transition(_: int) -> bool:
        with TestSessionLocal() as session:
            try:
                transition(session, pid, PaymentStatus.CREATED, PaymentStatus.PROCESSING)
                session.commit()
                return True
            except InvalidTransition:
                session.rollback()
                return False

    with ThreadPoolExecutor(max_workers=20) as pool:
        results = list(pool.map(attempt_transition, range(20)))

    assert results.count(True) == 1
    assert results.count(False) == 19

    with TestSessionLocal() as session:
        payment = session.execute(select(Payment).where(Payment.id == pid)).scalar_one()
        assert payment.status == PaymentStatus.PROCESSING.value
        event_count = session.execute(
            select(func.count(PaymentEvent.id)).where(PaymentEvent.payment_id == pid)
        ).scalar_one()
        assert event_count == 1
