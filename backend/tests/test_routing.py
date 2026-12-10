from app.domain.routing import BreakerState, CircuitBreakerRegistry
from app.gateways.mock_bank import GATEWAYS


def test_failing_primary_falls_back_to_secondary(client) -> None:
    GATEWAYS["upi_gw_a"].configure(success_rate=0.0, forced_error_code="BANK_DOWN")
    GATEWAYS["upi_gw_b"].configure(success_rate=1.0)

    resp = client.post(
        "/v1/payments",
        headers={"X-Merchant-Id": "m_rt", "Idempotency-Key": "rt-fallback-1"},
        json={"amount_minor": 10000, "currency": "INR", "method": "UPI", "customer_ref": "c_rt1", "vpa": "user1@okaxis"},
    )
    assert resp.status_code == 201
    data = resp.json()
    assert data["status"] == "SUCCESS"
    assert data["gateway"] == "upi_gw_b"
    assert [a["gateway"] for a in data["attempts"]] == ["upi_gw_a", "upi_gw_b"]
    assert data["attempts"][0]["status"] == "FAILED"
    assert data["attempts"][1]["status"] == "SUCCESS"


def test_non_retryable_error_does_not_retry(client) -> None:
    GATEWAYS["upi_gw_a"].configure(success_rate=0.0, forced_error_code="INSUFFICIENT_FUNDS")
    GATEWAYS["upi_gw_b"].configure(success_rate=1.0)

    resp = client.post(
        "/v1/payments",
        headers={"X-Merchant-Id": "m_rt", "Idempotency-Key": "rt-noretry-1"},
        json={"amount_minor": 10000, "currency": "INR", "method": "UPI", "customer_ref": "c_rt2", "vpa": "user1@okaxis"},
    )
    assert resp.status_code == 201
    data = resp.json()
    assert data["status"] == "FAILED"
    assert data["failure_code"] == "INSUFFICIENT_FUNDS"
    assert len(data["attempts"]) == 1
    assert data["attempts"][0]["retryable"] is False


def test_circuit_breaker_opens_and_closes_on_recovery() -> None:
    now = 100.0
    registry = CircuitBreakerRegistry(
        window_size=20,
        min_samples_to_trip=10,
        failure_threshold=0.50,
        open_duration_seconds=30.0,
        clock=lambda: now,
    )

    # 10 consecutive failures -> OPEN
    for _ in range(10):
        state = registry.record_outcome("upi_gw_a", False)
    assert state == BreakerState.OPEN
    assert registry.snapshot("upi_gw_a").state == BreakerState.OPEN

    # Before 30s -> still OPEN
    now += 15.0
    assert registry.snapshot("upi_gw_a").state == BreakerState.OPEN

    # After 30s -> HALF_OPEN probe allowed
    now += 16.0
    assert registry.snapshot("upi_gw_a").state == BreakerState.HALF_OPEN

    # Probe succeeds -> CLOSED
    new_state = registry.record_outcome("upi_gw_a", True)
    assert new_state == BreakerState.CLOSED
    assert registry.snapshot("upi_gw_a").state == BreakerState.CLOSED


def test_routing_prefers_healthier_gateway_and_health_endpoint(client) -> None:
    from app.domain.routing import breaker_registry

    # Step 1: Primary upi_gw_a fails once, upi_gw_b succeeds -> routing immediately prefers upi_gw_b
    GATEWAYS["upi_gw_a"].configure(success_rate=0.0, forced_error_code="TIMEOUT")
    GATEWAYS["upi_gw_b"].configure(success_rate=1.0)

    for idx in range(5):
        r = client.post(
            "/v1/payments",
            headers={"X-Merchant-Id": "m_health", "Idempotency-Key": f"hlth-{idx}"},
            json={
                "amount_minor": 1000,
                "currency": "INR",
                "method": "UPI",
                "customer_ref": f"cust_hlth_{idx}",
                "vpa": "health@okicici",
            },
        )
        assert r.status_code == 201
        assert r.json()["status"] == "SUCCESS"

    # Subsequent payment goes directly to healthier upi_gw_b on first attempt
    r_pref = client.post(
        "/v1/payments",
        headers={"X-Merchant-Id": "m_health", "Idempotency-Key": "hlth-pref"},
        json={
            "amount_minor": 1000,
            "currency": "INR",
            "method": "UPI",
            "customer_ref": "cust_hlth_pref",
            "vpa": "health@okicici",
        },
    )
    assert r_pref.status_code == 201
    assert [a["gateway"] for a in r_pref.json()["attempts"]] == ["upi_gw_b"]

    # Step 2: When upi_gw_a accumulates repeated failures, /v1/gateways/health reports OPEN
    for _ in range(10):
        breaker_registry.record_outcome("upi_gw_a", False)

    health = client.get("/v1/gateways/health")
    assert health.status_code == 200
    by_name = {g["name"]: g for g in health.json()}
    assert by_name["upi_gw_a"]["breaker_state"] == "OPEN"
    assert by_name["upi_gw_b"]["breaker_state"] == "CLOSED"
    assert by_name["upi_gw_b"]["rolling_success_rate"] == 1.0
