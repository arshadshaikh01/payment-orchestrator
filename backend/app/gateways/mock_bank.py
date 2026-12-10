import random
import time
from dataclasses import dataclass, field

from app.gateways.base import GatewayResult
from app.models import Payment, PaymentMethod

RETRYABLE_ERRORS = ("TIMEOUT", "BANK_DOWN", "NETWORK_ERROR")
NON_RETRYABLE_ERRORS = ("INSUFFICIENT_FUNDS", "INVALID_ACCOUNT", "DO_NOT_HONOR")


@dataclass
class MockBankGateway:
    """Configurable mock downstream bank/PSP gateway."""

    name: str
    method: PaymentMethod
    success_rate: float
    min_latency_ms: int = 10
    max_latency_ms: int = 40
    forced_error_code: str | None = None
    default_success_rate: float = field(init=False)

    def __post_init__(self) -> None:
        self.default_success_rate = self.success_rate

    def configure(
        self,
        *,
        success_rate: float | None = None,
        min_latency_ms: int | None = None,
        max_latency_ms: int | None = None,
        forced_error_code: str | None = None,
        clear_forced_error: bool = False,
    ) -> None:
        if success_rate is not None:
            if not 0.0 <= success_rate <= 1.0:
                raise ValueError("success_rate must be between 0.0 and 1.0")
            self.success_rate = success_rate
        if min_latency_ms is not None:
            self.min_latency_ms = max(0, min_latency_ms)
        if max_latency_ms is not None:
            self.max_latency_ms = max(self.min_latency_ms, max_latency_ms)
        if clear_forced_error:
            self.forced_error_code = None
        elif forced_error_code is not None:
            self.forced_error_code = forced_error_code

    def reset(self) -> None:
        self.success_rate = self.default_success_rate
        self.forced_error_code = None

    def process(self, payment: Payment) -> GatewayResult:
        latency_ms = random.randint(self.min_latency_ms, self.max_latency_ms)
        if latency_ms > 0:
            time.sleep(latency_ms / 1000.0)

        if self.forced_error_code is not None:
            code = self.forced_error_code
            return GatewayResult(
                success=False,
                error_code=code,
                retryable=code in RETRYABLE_ERRORS,
                latency_ms=latency_ms,
            )

        if random.random() < self.success_rate:
            return GatewayResult(
                success=True,
                error_code=None,
                retryable=False,
                latency_ms=latency_ms,
            )

        # When outage is simulated (success_rate == 0.0), emit retryable infra failures
        # so fallback routing and circuit breaker can react as expected.
        if self.success_rate == 0.0:
            code = random.choice(RETRYABLE_ERRORS)
        else:
            # 80% retryable transient errors, 20% non-retryable bank declines
            if random.random() < 0.8:
                code = random.choice(RETRYABLE_ERRORS)
            else:
                code = random.choice(NON_RETRYABLE_ERRORS)

        return GatewayResult(
            success=False,
            error_code=code,
            retryable=code in RETRYABLE_ERRORS,
            latency_ms=latency_ms,
        )


GATEWAYS: dict[str, MockBankGateway] = {
    "upi_gw_a": MockBankGateway(name="upi_gw_a", method=PaymentMethod.UPI, success_rate=0.90),
    "upi_gw_b": MockBankGateway(name="upi_gw_b", method=PaymentMethod.UPI, success_rate=0.97),
    "card_gw_a": MockBankGateway(name="card_gw_a", method=PaymentMethod.CARD, success_rate=0.90),
    "card_gw_b": MockBankGateway(name="card_gw_b", method=PaymentMethod.CARD, success_rate=0.96),
    "wallet_gw_a": MockBankGateway(name="wallet_gw_a", method=PaymentMethod.WALLET, success_rate=0.92),
    "wallet_gw_b": MockBankGateway(name="wallet_gw_b", method=PaymentMethod.WALLET, success_rate=0.98),
}


def get_gateway(name: str) -> MockBankGateway:
    gw = GATEWAYS.get(name)
    if gw is None:
        raise KeyError(f"Unknown gateway: {name}")
    return gw


def get_gateways_for_method(method: PaymentMethod) -> list[MockBankGateway]:
    return [gw for gw in GATEWAYS.values() if gw.method == method]


def reset_all_gateways() -> None:
    for gw in GATEWAYS.values():
        gw.reset()
