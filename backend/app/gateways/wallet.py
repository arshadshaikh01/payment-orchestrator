import re
from typing import Any

from app.gateways.base import GatewayResult, PaymentMethodAdapter, ValidationError
from app.gateways.mock_bank import get_gateway
from app.models import Payment

WALLET_ID_PATTERN = re.compile(r"^[a-zA-Z0-9._-]{3,64}$")

# Mock wallet balances in minor units (paise) for simulator validation.
DEFAULT_WALLET_BALANCE_MINOR = 10_000_000  # ₹100,000
MOCK_WALLET_BALANCES: dict[str, int] = {
    "wallet_low": 1_000,       # ₹10.00
    "wallet_empty": 0,         # ₹0.00
    "wallet_demo": 5_000_000,  # ₹50,000.00
}


class WalletAdapter(PaymentMethodAdapter):
    """Payment method adapter for digital wallets."""

    def validate(self, payload: dict[str, Any]) -> None:
        wallet_id = payload.get("wallet_id")
        if not isinstance(wallet_id, str) or not WALLET_ID_PATTERN.match(wallet_id.strip()):
            raise ValidationError("Invalid wallet_id format", code="INVALID_WALLET_ID")

        amount_minor = payload.get("amount_minor")
        if not isinstance(amount_minor, int) or amount_minor <= 0:
            raise ValidationError("amount_minor must be a positive integer", code="INVALID_AMOUNT")

        balance = MOCK_WALLET_BALANCES.get(wallet_id.strip(), DEFAULT_WALLET_BALANCE_MINOR)
        if balance < amount_minor:
            raise ValidationError("Insufficient wallet balance", code="INSUFFICIENT_WALLET_BALANCE")

    def extract_safe_metadata(self, payload: dict[str, Any]) -> dict[str, Any]:
        return {"wallet_id": str(payload["wallet_id"]).strip()}

    def charge(self, payment: Payment, gateway_name: str) -> GatewayResult:
        gateway = get_gateway(gateway_name)
        return gateway.process(payment)
