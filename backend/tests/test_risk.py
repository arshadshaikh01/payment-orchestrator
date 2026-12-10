from app.domain.risk import RiskDecision, RiskFeatures, evaluate_risk_rules
from app.gateways.mock_bank import GATEWAYS


def test_pure_risk_rules_allow_and_reject() -> None:
    safe = evaluate_risk_rules(
        RiskFeatures(
            amount_minor=100_000,
            recent_payment_count=1,
            recent_failure_count=0,
            historical_avg_amount_minor=90_000.0,
            historical_success_count=5,
        ),
        amount_threshold_minor=5_000_000,
        velocity_max_count=5,
        failure_max_count=3,
    )
    assert safe.decision == RiskDecision.ALLOW
    assert safe.score < 50

    high_amt = evaluate_risk_rules(
        RiskFeatures(
            amount_minor=6_000_000,
            recent_payment_count=0,
            recent_failure_count=0,
            historical_avg_amount_minor=None,
            historical_success_count=0,
        ),
        amount_threshold_minor=5_000_000,
        velocity_max_count=5,
        failure_max_count=3,
    )
    assert high_amt.decision == RiskDecision.REJECT
    assert any("HIGH_AMOUNT" in r for r in high_amt.reasons)


def test_sixth_quick_payment_is_risk_rejected_without_gateway_call(client) -> None:
    GATEWAYS["upi_gw_a"].configure(success_rate=1.0)
    GATEWAYS["upi_gw_b"].configure(success_rate=1.0)

    for i in range(5):
        r = client.post(
            "/v1/payments",
            headers={"X-Merchant-Id": "m_risk", "Idempotency-Key": f"risk-vel-{i}"},
            json={
                "amount_minor": 10_000,
                "currency": "INR",
                "method": "UPI",
                "customer_ref": "cust_velocity",
                "vpa": "vel@okaxis",
            },
        )
        assert r.status_code == 201
        assert r.json()["status"] == "SUCCESS"

    # 6th quick payment must be rejected pre-authorization without calling any gateway
    r6 = client.post(
        "/v1/payments",
        headers={"X-Merchant-Id": "m_risk", "Idempotency-Key": "risk-vel-5"},
        json={
            "amount_minor": 10_000,
            "currency": "INR",
            "method": "UPI",
            "customer_ref": "cust_velocity",
            "vpa": "vel@okaxis",
        },
    )
    assert r6.status_code == 201
    body6 = r6.json()
    assert body6["status"] == "FAILED"
    assert body6["failure_code"] == "RISK_REJECTED"
    assert body6["attempts"] == []


def test_repeated_failures_trigger_risk_rejection(client) -> None:
    GATEWAYS["upi_gw_a"].configure(success_rate=0.0, forced_error_code="DO_NOT_HONOR")
    GATEWAYS["upi_gw_b"].configure(success_rate=0.0, forced_error_code="DO_NOT_HONOR")

    for i in range(3):
        r = client.post(
            "/v1/payments",
            headers={"X-Merchant-Id": "m_risk", "Idempotency-Key": f"risk-fail-{i}"},
            json={
                "amount_minor": 10_000,
                "currency": "INR",
                "method": "UPI",
                "customer_ref": "cust_repeat_fail",
                "vpa": "rf@okaxis",
            },
        )
        assert r.status_code == 201
        assert r.json()["status"] == "FAILED"
        assert r.json()["failure_code"] == "DO_NOT_HONOR"

    # 4th attempt should be stopped by risk engine before calling gateway
    r4 = client.post(
        "/v1/payments",
        headers={"X-Merchant-Id": "m_risk", "Idempotency-Key": "risk-fail-3"},
        json={
            "amount_minor": 10_000,
            "currency": "INR",
            "method": "UPI",
            "customer_ref": "cust_repeat_fail",
            "vpa": "rf@okaxis",
        },
    )
    assert r4.status_code == 201
    assert r4.json()["status"] == "FAILED"
    assert r4.json()["failure_code"] == "RISK_REJECTED"
    assert r4.json()["attempts"] == []
