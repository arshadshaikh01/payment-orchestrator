import re
from typing import Any

from app.gateways.base import GatewayResult, PaymentMethodAdapter, ValidationError
from app.gateways.mock_bank import get_gateway
from app.models import Payment

VPA_PATTERN = re.compile(r"^[a-zA-Z0-9._-]{2,64}@[a-zA-Z0-9]{2,32}$")


class UPIAdapter(PaymentMethodAdapter):
    """Payment method adapter for UPI (Virtual Payment Address)."""

    def validate(self, payload: dict[str, Any]) -> None:
        vpa = payload.get("vpa")
        if not isinstance(vpa, str) or not VPA_PATTERN.match(vpa.strip()):
            raise ValidationError("Invalid UPI VPA format (expected name@handle)", code="INVALID_VPA")

    def extract_safe_metadata(self, payload: dict[str, Any]) -> dict[str, Any]:
        return {"vpa": str(payload["vpa"]).strip().lower()}

    def charge(self, payment: Payment, gateway_name: str) -> GatewayResult:
        gateway = get_gateway(gateway_name)
        return gateway.process(payment)
