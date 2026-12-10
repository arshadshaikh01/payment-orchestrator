import random
import uuid
from typing import Any

from locust import HttpUser, between, task


class PaymentUser(HttpUser):
    """Simulates merchants/customers creating UPI, Card, and Wallet payments (90% new, 10% duplicate keys)."""

    wait_time = between(0.05, 0.25)

    def on_start(self) -> None:
        self.merchant_id = f"merchant_{random.randint(1, 20)}"
        self.recent_requests: list[tuple[str, dict[str, Any]]] = []

    def _build_payload(self) -> dict[str, Any]:
        method = random.choice(["UPI", "CARD", "WALLET"])
        customer_ref = f"load_{uuid.uuid4().hex[:12]}"
        amount_minor = random.choice([19900, 49900, 99900, 149900, 249900])

        if method == "UPI":
            return {
                "amount_minor": amount_minor,
                "currency": "INR",
                "method": "UPI",
                "customer_ref": customer_ref,
                "vpa": f"user{random.randint(1, 1000)}@okaxis",
            }
        if method == "CARD":
            return {
                "amount_minor": amount_minor,
                "currency": "INR",
                "method": "CARD",
                "customer_ref": customer_ref,
                "card_number": "4111111111111111",
                "exp_month": 12,
                "exp_year": 2030,
                "cvv": "123",
            }
        return {
            "amount_minor": amount_minor,
            "currency": "INR",
            "method": "WALLET",
            "customer_ref": customer_ref,
            "wallet_id": "wallet_demo",
        }

    @task
    def create_payment(self) -> None:
        is_duplicate = bool(self.recent_requests) and random.random() < 0.10
        if is_duplicate:
            idem_key, payload = random.choice(self.recent_requests)
            name = "POST /v1/payments (duplicate)"
        else:
            idem_key = str(uuid.uuid4())
            payload = self._build_payload()
            name = "POST /v1/payments"

        headers = {
            "X-Merchant-Id": self.merchant_id,
            "Idempotency-Key": idem_key,
        }
        with self.client.post("/v1/payments", json=payload, headers=headers, name=name, catch_response=True) as resp:
            if resp.status_code in (200, 201, 409):
                resp.success()
                if not is_duplicate and resp.status_code == 201:
                    self.recent_requests.append((idem_key, payload))
                    if len(self.recent_requests) > 25:
                        self.recent_requests.pop(0)
            else:
                resp.failure(f"Unexpected status {resp.status_code}: {resp.text[:200]}")
