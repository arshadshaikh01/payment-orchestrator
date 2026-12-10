from sqlalchemy import select

from app.gateways.mock_bank import GATEWAYS
from app.models import Payment, PaymentEvent
from tests.conftest import TestSessionLocal


def test_health_endpoint(client) -> None:
    resp = client.get("/health")
    assert resp.status_code == 200
    assert resp.json() == {"status": "ok", "db": "ok"}


def test_payment_happy_path_upi_and_audit_trail(client) -> None:
    GATEWAYS["upi_gw_a"].configure(success_rate=1.0)
    GATEWAYS["upi_gw_b"].configure(success_rate=1.0)

    resp = client.post(
        "/v1/payments",
        headers={"X-Merchant-Id": "merchant_1", "Idempotency-Key": "key-upi-1"},
        json={
            "amount_minor": 25000,
            "currency": "INR",
            "method": "UPI",
            "customer_ref": "cust_happy",
            "vpa": "arshad@okaxis",
        },
    )
    assert resp.status_code == 201
    body = resp.json()
    assert body["status"] == "SUCCESS"
    assert body["amount_minor"] == 25000
    assert body["gateway"] in ("upi_gw_a", "upi_gw_b")
    assert len(body["attempts"]) == 1

    pid = body["id"]
    get_resp = client.get(f"/v1/payments/{pid}")
    assert get_resp.status_code == 200
    assert get_resp.json()["id"] == pid

    attempts_resp = client.get(f"/v1/payments/{pid}/attempts")
    assert attempts_resp.status_code == 200
    assert len(attempts_resp.json()) == 1

    with TestSessionLocal() as session:
        events = (
            session.execute(
                select(PaymentEvent)
                .where(PaymentEvent.payment_id == pid)
                .order_by(PaymentEvent.id.asc())
            )
            .scalars()
            .all()
        )
        assert [(e.from_status, e.to_status) for e in events] == [
            ("CREATED", "PROCESSING"),
            ("PROCESSING", "SUCCESS"),
        ]


def test_card_never_stores_pan_or_cvv(client) -> None:
    GATEWAYS["card_gw_a"].configure(success_rate=1.0)
    GATEWAYS["card_gw_b"].configure(success_rate=1.0)

    resp = client.post(
        "/v1/payments",
        headers={"X-Merchant-Id": "merchant_1", "Idempotency-Key": "key-card-1"},
        json={
            "amount_minor": 150000,
            "currency": "INR",
            "method": "CARD",
            "customer_ref": "cust_card",
            "card_number": "4242424242424242",
            "exp_month": 12,
            "exp_year": 2030,
            "cvv": "999",
        },
    )
    assert resp.status_code == 201
    body = resp.json()
    assert body["method_meta"] == {"last4": "4242", "brand": "VISA"}
    serialized = str(body)
    assert "4242424242424242" not in serialized
    assert "999" not in serialized

    with TestSessionLocal() as session:
        row = session.execute(select(Payment).where(Payment.id == body["id"])).scalar_one()
        assert row.method_meta == {"last4": "4242", "brand": "VISA"}


def test_validation_and_missing_headers(client) -> None:
    # Missing headers -> 400
    resp_missing = client.post(
        "/v1/payments",
        json={"amount_minor": 1000, "currency": "INR", "method": "UPI", "customer_ref": "c1", "vpa": "a@okicici"},
    )
    assert resp_missing.status_code == 400

    # Invalid VPA -> 422
    resp_bad_vpa = client.post(
        "/v1/payments",
        headers={"X-Merchant-Id": "m1", "Idempotency-Key": "k-bad-vpa"},
        json={"amount_minor": 1000, "currency": "INR", "method": "UPI", "customer_ref": "c1", "vpa": "bad_vpa"},
    )
    assert resp_bad_vpa.status_code == 422


def test_gateway_failure_records_failed_status(client) -> None:
    GATEWAYS["upi_gw_a"].configure(success_rate=0.0, forced_error_code="BANK_DOWN")
    GATEWAYS["upi_gw_b"].configure(success_rate=0.0, forced_error_code="TIMEOUT")

    resp = client.post(
        "/v1/payments",
        headers={"X-Merchant-Id": "m1", "Idempotency-Key": "k-fail-1"},
        json={"amount_minor": 5000, "currency": "INR", "method": "UPI", "customer_ref": "c_fail", "vpa": "test@ybl"},
    )
    assert resp.status_code == 201
    body = resp.json()
    assert body["status"] == "FAILED"
    assert body["failure_code"] in ("BANK_DOWN", "TIMEOUT")
    assert len(body["attempts"]) == 3
