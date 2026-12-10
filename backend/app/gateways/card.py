from datetime import datetime, timezone
from typing import Any

from app.gateways.base import GatewayResult, PaymentMethodAdapter, ValidationError
from app.gateways.mock_bank import get_gateway
from app.models import Payment


def luhn_check(card_number: str) -> bool:
    """Validate card number digits using the Luhn checksum algorithm."""
    digits = [int(ch) for ch in card_number if ch.isdigit()]
    if len(digits) < 12 or len(digits) > 19 or len(digits) != len(card_number):
        return False

    checksum = 0
    parity = len(digits) % 2
    for idx, digit in enumerate(digits):
        if idx % 2 == parity:
            digit *= 2
            if digit > 9:
                digit -= 9
        checksum += digit
    return checksum % 10 == 0


def detect_card_brand(card_number: str) -> str:
    """Detect card network brand from prefix without retaining the full PAN."""
    if card_number.startswith("4"):
        return "VISA"
    if len(card_number) >= 2 and (51 <= int(card_number[:2]) <= 55):
        return "MASTERCARD"
    if len(card_number) >= 4 and (2221 <= int(card_number[:4]) <= 2720):
        return "MASTERCARD"
    if card_number.startswith(("34", "37")):
        return "AMEX"
    if card_number.startswith(("60", "6521", "6522")):
        return "RUPAY"
    return "CARD"


class CardAdapter(PaymentMethodAdapter):
    """Payment method adapter for Card payments (PCI-safe: never persists PAN or CVV)."""

    def validate(self, payload: dict[str, Any]) -> None:
        raw_number = str(payload.get("card_number", "")).replace(" ", "").replace("-", "")
        if not raw_number.isdigit() or not luhn_check(raw_number):
            raise ValidationError("Invalid card number (failed Luhn check)", code="INVALID_CARD_NUMBER")

        exp_month = payload.get("exp_month")
        exp_year = payload.get("exp_year")
        if not isinstance(exp_month, int) or not 1 <= exp_month <= 12:
            raise ValidationError("Invalid expiry month (1-12)", code="INVALID_EXPIRY")
        if not isinstance(exp_year, int) or exp_year < 2000 or exp_year > 2100:
            raise ValidationError("Invalid expiry year", code="INVALID_EXPIRY")

        now = datetime.now(timezone.utc)
        if (exp_year, exp_month) < (now.year, now.month):
            raise ValidationError("Card has expired", code="CARD_EXPIRED")

        cvv = str(payload.get("cvv", ""))
        if not cvv.isdigit() or len(cvv) not in (3, 4):
            raise ValidationError("Invalid CVV (expected 3 or 4 digits)", code="INVALID_CVV")

    def extract_safe_metadata(self, payload: dict[str, Any]) -> dict[str, Any]:
        raw_number = str(payload["card_number"]).replace(" ", "").replace("-", "")
        return {
            "last4": raw_number[-4:],
            "brand": detect_card_brand(raw_number),
        }

    def charge(self, payment: Payment, gateway_name: str) -> GatewayResult:
        gateway = get_gateway(gateway_name)
        return gateway.process(payment)
