import uuid
from datetime import datetime
from typing import Any

from pydantic import BaseModel, ConfigDict, Field, field_validator

from app.models import PaymentMethod


class CreatePaymentRequest(BaseModel):
    amount_minor: int = Field(..., gt=0, description="Payment amount in minor units (paise)")
    currency: str = Field(default="INR", min_length=3, max_length=3)
    method: PaymentMethod
    customer_ref: str = Field(..., min_length=1, max_length=128)

    # Method-specific fields (optional at schema level; validated by the method adapter)
    vpa: str | None = None
    card_number: str | None = None
    exp_month: int | None = None
    exp_year: int | None = None
    cvv: str | None = None
    wallet_id: str | None = None

    @field_validator("currency")
    @classmethod
    def validate_currency_inr(cls, value: str) -> str:
        upper = value.strip().upper()
        if upper != "INR":
            raise ValueError("Only INR currency is supported")
        return upper

    @field_validator("customer_ref")
    @classmethod
    def strip_customer_ref(cls, value: str) -> str:
        stripped = value.strip()
        if not stripped:
            raise ValueError("customer_ref cannot be blank")
        return stripped


class AttemptResponse(BaseModel):
    model_config = ConfigDict(from_attributes=True)

    id: int
    payment_id: uuid.UUID
    gateway: str
    status: str
    error_code: str | None
    retryable: bool
    latency_ms: int
    created_at: datetime


class PaymentEventResponse(BaseModel):
    model_config = ConfigDict(from_attributes=True)

    id: int
    payment_id: uuid.UUID
    from_status: str | None
    to_status: str
    created_at: datetime


class PaymentResponse(BaseModel):
    model_config = ConfigDict(from_attributes=True)

    id: uuid.UUID
    merchant_id: str
    amount_minor: int
    currency: str
    method: str
    status: str
    gateway: str | None
    idempotency_key: str
    failure_code: str | None
    customer_ref: str
    method_meta: dict[str, Any] | None
    created_at: datetime
    updated_at: datetime
    attempts: list[AttemptResponse] = []


class AdminGatewayUpdateRequest(BaseModel):
    success_rate: float | None = Field(default=None, ge=0.0, le=1.0)
    min_latency_ms: int | None = Field(default=None, ge=0, le=10000)
    max_latency_ms: int | None = Field(default=None, ge=0, le=10000)
    forced_error_code: str | None = None
    clear_forced_error: bool = False


class GatewayHealthResponse(BaseModel):
    name: str
    method: str
    configured_success_rate: float
    rolling_success_rate: float
    attempts_in_window: int
    breaker_state: str
    forced_error_code: str | None = None
