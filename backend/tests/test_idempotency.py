from concurrent.futures import ThreadPoolExecutor
from datetime import timedelta
import threading
import time
import uuid

from sqlalchemy import func, select

from app.domain.idempotency import reconcile_stuck_payments
from app.gateways.base import GatewayResult
from app.gateways.mock_bank import GATEWAYS
from app.models import AttemptStatus, Payment, PaymentAttempt, PaymentStatus, utc_now
from tests.conftest import TestSessionLocal


def test_sequential_duplicate_returns_original_without_recharging(client, monkeypatch) -> None:
    charge_calls = 0
    original_process = GATEWAYS["upi_gw_a"].process

    def counted_process(payment):
        nonlocal charge_calls
        charge_calls += 1
        return GatewayResult(success=True, error_code=None, retryable=False, latency_ms=5)

    for gw in (GATEWAYS["upi_gw_a"], GATEWAYS["upi_gw_b"]):
        monkeypatch.setattr(gw, "process", counted_process)

    payload = {
        "amount_minor": 49900,
        "currency": "INR",
        "method": "UPI",
        "customer_ref": "cust_seq",
        "vpa": "seq@okicici",
    }
    headers = {"X-Merchant-Id": "m_seq", "Idempotency-Key": "idem-seq-1"}

    r1 = client.post("/v1/payments", headers=headers, json=payload)
    r2 = client.post("/v1/payments", headers=headers, json=payload)

    assert r1.status_code == 201
    assert r2.status_code == 200
    assert r1.json()["id"] == r2.json()["id"]
    assert charge_calls == 1


def test_same_key_different_body_returns_422(client) -> None:
    GATEWAYS["upi_gw_a"].configure(success_rate=1.0)
    GATEWAYS["upi_gw_b"].configure(success_rate=1.0)
    headers = {"X-Merchant-Id": "m_diff", "Idempotency-Key": "idem-diff-1"}

    r1 = client.post(
        "/v1/payments",
        headers=headers,
        json={"amount_minor": 10000, "currency": "INR", "method": "UPI", "customer_ref": "c1", "vpa": "user1@okaxis"},
    )
    assert r1.status_code == 201

    r2 = client.post(
        "/v1/payments",
        headers=headers,
        json={"amount_minor": 20000, "currency": "INR", "method": "UPI", "customer_ref": "c1", "vpa": "user1@okaxis"},
    )
    assert r2.status_code == 422


def test_50_concurrent_requests_same_key_single_charge(client, monkeypatch) -> None:
    charge_lock = threading.Lock()
    charge_calls = 0

    def slow_single_charge(payment):
        nonlocal charge_calls
        time.sleep(0.08)
        with charge_lock:
            charge_calls += 1
        return GatewayResult(success=True, error_code=None, retryable=False, latency_ms=80)

    for gw in (GATEWAYS["upi_gw_a"], GATEWAYS["upi_gw_b"]):
        monkeypatch.setattr(gw, "process", slow_single_charge)

    payload = {
        "amount_minor": 75000,
        "currency": "INR",
        "method": "UPI",
        "customer_ref": "cust_50",
        "vpa": "race@okhdfcbank",
    }
    headers = {"X-Merchant-Id": "m_race", "Idempotency-Key": "idem-race-50"}
    barrier = threading.Barrier(50)

    def send_one(_: int):
        barrier.wait(timeout=10)
        return client.post("/v1/payments", headers=headers, json=payload)

    with ThreadPoolExecutor(max_workers=50) as pool:
        responses = list(pool.map(send_one, range(50)))

    observed_ids = set()
    status_codes = [r.status_code for r in responses]
    for r in responses:
        assert r.status_code in (200, 201, 409)
        data = r.json()
        if r.status_code == 409:
            observed_ids.add(data["detail"]["payment_id"])
        else:
            observed_ids.add(data["id"])

    assert status_codes.count(201) == 1
    assert len(observed_ids) == 1
    assert charge_calls == 1

    with TestSessionLocal() as session:
        count = session.execute(
            select(func.count(Payment.id)).where(
                Payment.merchant_id == "m_race",
                Payment.idempotency_key == "idem-race-50",
            )
        ).scalar_one()
        assert count == 1


def test_reconcile_stuck_payments() -> None:
    old_time = utc_now() - timedelta(minutes=10)
    pid_no_success = uuid.uuid4()
    pid_with_success = uuid.uuid4()

    with TestSessionLocal() as session:
        session.add_all(
            [
                Payment(
                    id=pid_no_success,
                    merchant_id="m_rec",
                    amount_minor=1000,
                    currency="INR",
                    method="UPI",
                    status=PaymentStatus.PROCESSING.value,
                    idempotency_key="rec-1",
                    request_hash="h1",
                    customer_ref="c_rec",
                    created_at=old_time,
                    updated_at=old_time,
                ),
                Payment(
                    id=pid_with_success,
                    merchant_id="m_rec",
                    amount_minor=2000,
                    currency="INR",
                    method="UPI",
                    status=PaymentStatus.PROCESSING.value,
                    idempotency_key="rec-2",
                    request_hash="h2",
                    customer_ref="c_rec",
                    created_at=old_time,
                    updated_at=old_time,
                ),
            ]
        )
        session.flush()
        session.add(
            PaymentAttempt(
                payment_id=pid_with_success,
                gateway="upi_gw_b",
                status=AttemptStatus.SUCCESS.value,
                error_code=None,
                retryable=False,
                latency_ms=12,
                created_at=old_time,
            )
        )
        session.commit()

        reconciled = reconcile_stuck_payments(session, older_than_minutes=5)
        assert set(reconciled) == {pid_no_success, pid_with_success}

        p1 = session.execute(select(Payment).where(Payment.id == pid_no_success)).scalar_one()
        p2 = session.execute(select(Payment).where(Payment.id == pid_with_success)).scalar_one()
        assert p1.status == PaymentStatus.FAILED.value
        assert p1.failure_code == "RECONCILE_TIMEOUT"
        assert p2.status == PaymentStatus.SUCCESS.value
        assert p2.gateway == "upi_gw_b"
