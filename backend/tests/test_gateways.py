import uuid
import pytest

from app.gateways.base import ValidationError
from app.gateways.card import CardAdapter, luhn_check
from app.gateways.mock_bank import GATEWAYS, MockBankGateway
from app.gateways.upi import UPIAdapter
from app.gateways.wallet import WalletAdapter
from app.models import Payment, PaymentMethod


def _dummy_payment(method: PaymentMethod = PaymentMethod.UPI, amount: int = 50000) -> Payment:
    return Payment(
        id=uuid.uuid4(),
        merchant_id="m_1",
        amount_minor=amount,
        currency="INR",
        method=method.value,
        status="PROCESSING",
        idempotency_key="k1",
        request_hash="h1",
        customer_ref="c1",
    )


def test_vpa_validation() -> None:
    adapter = UPIAdapter()
    adapter.validate({"vpa": "arshad.dev@okaxis"})

    for bad in ["", "invalid", "@okaxis", "arshad@", "a@b", "arshad@ok axis"]:
        with pytest.raises(ValidationError):
            adapter.validate({"vpa": bad})


def test_luhn_and_card_validation() -> None:
    assert luhn_check("4111111111111111") is True
    assert luhn_check("4111111111111112") is False

    adapter = CardAdapter()
    payload = {
        "card_number": "4111111111111111",
        "exp_month": 12,
        "exp_year": 2030,
        "cvv": "123",
    }
    adapter.validate(payload)
    meta = adapter.extract_safe_metadata(payload)
    assert meta == {"last4": "1111", "brand": "VISA"}

    # Failed Luhn
    with pytest.raises(ValidationError):
        adapter.validate({**payload, "card_number": "4111111111111112"})

    # Expired card
    with pytest.raises(ValidationError):
        adapter.validate({**payload, "exp_month": 1, "exp_year": 2020})

    # Bad CVV
    with pytest.raises(ValidationError):
        adapter.validate({**payload, "cvv": "12"})


def test_wallet_validation() -> None:
    adapter = WalletAdapter()
    adapter.validate({"wallet_id": "wallet_demo", "amount_minor": 5000})

    with pytest.raises(ValidationError):
        adapter.validate({"wallet_id": "wallet_low", "amount_minor": 50000})

    with pytest.raises(ValidationError):
        adapter.validate({"wallet_id": "x", "amount_minor": 5000})


def test_mock_gateway_success_and_failure_rates() -> None:
    payment = _dummy_payment()
    always_ok = MockBankGateway(name="ok_gw", method=PaymentMethod.UPI, success_rate=1.0, min_latency_ms=0, max_latency_ms=0)
    always_fail = MockBankGateway(name="fail_gw", method=PaymentMethod.UPI, success_rate=0.0, min_latency_ms=0, max_latency_ms=0)

    for _ in range(10):
        res_ok = always_ok.process(payment)
        assert res_ok.success is True
        assert res_ok.error_code is None

        res_fail = always_fail.process(payment)
        assert res_fail.success is False
        assert res_fail.error_code is not None
        assert res_fail.retryable is True


def test_admin_gateway_runtime_update(client) -> None:
    resp = client.post(
        "/admin/gateways/upi_gw_a",
        json={"success_rate": 0.0, "forced_error_code": "BANK_DOWN"},
    )
    assert resp.status_code == 200
    data = resp.json()
    assert data["configured_success_rate"] == 0.0
    assert data["forced_error_code"] == "BANK_DOWN"
    assert GATEWAYS["upi_gw_a"].success_rate == 0.0
