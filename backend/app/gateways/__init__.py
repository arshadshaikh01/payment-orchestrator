from app.gateways.base import GatewayResult, PaymentMethodAdapter, ValidationError
from app.gateways.card import CardAdapter
from app.gateways.upi import UPIAdapter
from app.gateways.wallet import WalletAdapter
from app.models import PaymentMethod

ADAPTERS: dict[PaymentMethod, PaymentMethodAdapter] = {
    PaymentMethod.UPI: UPIAdapter(),
    PaymentMethod.CARD: CardAdapter(),
    PaymentMethod.WALLET: WalletAdapter(),
}


def get_adapter(method: PaymentMethod) -> PaymentMethodAdapter:
    adapter = ADAPTERS.get(method)
    if adapter is None:
        raise ValidationError(f"Unsupported payment method: {method}", code="UNSUPPORTED_METHOD")
    return adapter


__all__ = [
    "ADAPTERS",
    "CardAdapter",
    "GatewayResult",
    "PaymentMethodAdapter",
    "UPIAdapter",
    "ValidationError",
    "WalletAdapter",
    "get_adapter",
]
