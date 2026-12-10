from abc import ABC, abstractmethod
from dataclasses import dataclass
from typing import Any

from app.models import Payment


class ValidationError(Exception):
    """Raised when payment-method-specific validation fails."""

    def __init__(self, message: str, code: str = "VALIDATION_ERROR") -> None:
        self.message = message
        self.code = code
        super().__init__(message)


@dataclass(frozen=True)
class GatewayResult:
    """Outcome of a single gateway charge attempt."""

    success: bool
    error_code: str | None
    retryable: bool
    latency_ms: int


class PaymentMethodAdapter(ABC):
    """Unified interface for all payment methods (UPI, Card, Wallet, etc.)."""

    @abstractmethod
    def validate(self, payload: dict[str, Any]) -> None:
        """Validate method-specific fields. Raise ValidationError if invalid."""

    @abstractmethod
    def extract_safe_metadata(self, payload: dict[str, Any]) -> dict[str, Any]:
        """Extract non-sensitive metadata safe for persistence and logs."""

    @abstractmethod
    def charge(self, payment: Payment, gateway_name: str) -> GatewayResult:
        """Execute a charge against the chosen gateway."""
