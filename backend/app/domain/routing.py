import enum
import threading
import time
from collections import deque
from dataclasses import dataclass
from datetime import datetime, timedelta
from typing import Callable

from sqlalchemy import case, func, select
from sqlalchemy.orm import Session

from app.gateways import get_adapter
from app.gateways.base import GatewayResult
from app.gateways.mock_bank import GATEWAYS, get_gateways_for_method
from app.models import AttemptStatus, Payment, PaymentAttempt, PaymentMethod, utc_now


class BreakerState(str, enum.Enum):
    CLOSED = "CLOSED"
    OPEN = "OPEN"
    HALF_OPEN = "HALF_OPEN"


@dataclass(frozen=True)
class GatewayWindowStats:
    name: str
    method: PaymentMethod
    configured_success_rate: float
    total_attempts: int
    successful_attempts: int
    forced_error_code: str | None = None


@dataclass(frozen=True)
class BreakerSnapshot:
    state: BreakerState
    opened_at_monotonic: float | None = None


@dataclass(frozen=True)
class RankedGateway:
    name: str
    score: float
    breaker_state: BreakerState


@dataclass(frozen=True)
class RoutingOutcome:
    success: bool
    chosen_gateway: str | None
    error_code: str | None
    attempts_recorded: int


class CircuitBreakerRegistry:
    """Thread-safe per-gateway circuit breaker tracking the last 20 attempts."""

    def __init__(
        self,
        *,
        window_size: int = 20,
        min_samples_to_trip: int = 10,
        failure_threshold: float = 0.50,
        open_duration_seconds: float = 30.0,
        clock: Callable[[], float] = time.monotonic,
    ) -> None:
        self.window_size = window_size
        self.min_samples_to_trip = min_samples_to_trip
        self.failure_threshold = failure_threshold
        self.open_duration_seconds = open_duration_seconds
        self._clock = clock
        self._lock = threading.Lock()
        self._outcomes: dict[str, deque[bool]] = {}
        self._states: dict[str, BreakerState] = {}
        self._opened_at: dict[str, float | None] = {}

    def snapshot(self, gateway_name: str) -> BreakerSnapshot:
        with self._lock:
            state = self._states.get(gateway_name, BreakerState.CLOSED)
            opened_at = self._opened_at.get(gateway_name)
            if state == BreakerState.OPEN and opened_at is not None:
                if (self._clock() - opened_at) >= self.open_duration_seconds:
                    state = BreakerState.HALF_OPEN
                    self._states[gateway_name] = BreakerState.HALF_OPEN
            return BreakerSnapshot(state=state, opened_at_monotonic=opened_at)

    def record_outcome(self, gateway_name: str, success: bool) -> BreakerState:
        with self._lock:
            state = self._states.get(gateway_name, BreakerState.CLOSED)
            opened_at = self._opened_at.get(gateway_name)
            if state == BreakerState.OPEN and opened_at is not None:
                if (self._clock() - opened_at) >= self.open_duration_seconds:
                    state = BreakerState.HALF_OPEN

            history = self._outcomes.setdefault(gateway_name, deque(maxlen=self.window_size))

            if state == BreakerState.HALF_OPEN:
                if success:
                    history.clear()
                    history.append(True)
                    self._states[gateway_name] = BreakerState.CLOSED
                    self._opened_at[gateway_name] = None
                    return BreakerState.CLOSED
                else:
                    self._states[gateway_name] = BreakerState.OPEN
                    self._opened_at[gateway_name] = self._clock()
                    return BreakerState.OPEN

            history.append(success)
            if len(history) >= self.min_samples_to_trip:
                rate = sum(history) / len(history)
                if rate < self.failure_threshold:
                    self._states[gateway_name] = BreakerState.OPEN
                    self._opened_at[gateway_name] = self._clock()
                    return BreakerState.OPEN

            self._states[gateway_name] = BreakerState.CLOSED
            return BreakerState.CLOSED

    def reset_all(self) -> None:
        with self._lock:
            self._outcomes.clear()
            self._states.clear()
            self._opened_at.clear()


breaker_registry = CircuitBreakerRegistry()


def compute_rolling_score(
    successful_attempts: int,
    total_attempts: int,
    *,
    prior_weight: int = 20,
    prior_rate: float = 0.90,
) -> float:
    """
    Pure Bayesian-smoothed success rate.

    When a gateway has fewer than `prior_weight` attempts in the 5-minute window,
    it is smoothed toward `prior_rate` so new or idle gateways still receive traffic.
    """
    if total_attempts >= prior_weight:
        return successful_attempts / total_attempts
    missing = prior_weight - total_attempts
    return (successful_attempts + missing * prior_rate) / prior_weight


def rank_gateways(
    stats: list[GatewayWindowStats],
    breakers: dict[str, BreakerSnapshot],
) -> list[RankedGateway]:
    """
    Pure routing decision function: filter out OPEN breakers and rank remaining gateways
    by smoothed rolling success rate descending.
    """
    candidates: list[RankedGateway] = []
    for item in stats:
        snap = breakers.get(item.name, BreakerSnapshot(state=BreakerState.CLOSED))
        if snap.state == BreakerState.OPEN:
            continue
        score = compute_rolling_score(item.successful_attempts, item.total_attempts)
        candidates.append(RankedGateway(name=item.name, score=score, breaker_state=snap.state))

    # Deterministic tie-breaking: higher score first, then lexicographical gateway name
    candidates.sort(key=lambda g: (-g.score, g.name))
    return candidates


def fetch_gateway_window_stats(
    session: Session,
    *,
    method: PaymentMethod | None = None,
    window_minutes: int = 5,
) -> list[GatewayWindowStats]:
    """Query payment_attempts over the last `window_minutes` grouped by gateway."""
    cutoff = utc_now() - timedelta(minutes=window_minutes)
    gateways = get_gateways_for_method(method) if method else list(GATEWAYS.values())
    gateway_names = [gw.name for gw in gateways]

    rows = session.execute(
        select(
            PaymentAttempt.gateway,
            func.count(PaymentAttempt.id).label("total"),
            func.sum(
                case((PaymentAttempt.status == AttemptStatus.SUCCESS.value, 1), else_=0)
            ).label("successes"),
        )
        .where(
            PaymentAttempt.gateway.in_(gateway_names),
            PaymentAttempt.created_at >= cutoff,
        )
        .group_by(PaymentAttempt.gateway)
    ).all()

    counts_by_gw = {row.gateway: (int(row.successes or 0), int(row.total or 0)) for row in rows}
    result: list[GatewayWindowStats] = []
    for gw in gateways:
        successes, total = counts_by_gw.get(gw.name, (0, 0))
        result.append(
            GatewayWindowStats(
                name=gw.name,
                method=gw.method,
                configured_success_rate=gw.success_rate,
                total_attempts=total,
                successful_attempts=successes,
                forced_error_code=gw.forced_error_code,
            )
        )
    return result


def execute_routed_charge(
    session: Session,
    payment: Payment,
    *,
    max_attempts: int = 3,
    base_backoff_seconds: float = 0.02,
    registry: CircuitBreakerRegistry = breaker_registry,
) -> RoutingOutcome:
    """
    Route and execute a payment across eligible gateways with retry, fallback, and circuit breaking.
    Records every attempt in `payment_attempts`.
    """
    payment_id = payment.id
    method = PaymentMethod(payment.method)
    adapter = get_adapter(method)

    stats = fetch_gateway_window_stats(session, method=method)
    # Commit the read-only lookup to return the DB connection to the pool immediately
    # before gateway network I/O. (SessionLocal uses expire_on_commit=False, so `payment`
    # remains populated and will not fire lazy reload queries during the gateway loop.)
    session.commit()

    breakers = {item.name: registry.snapshot(item.name) for item in stats}
    ranked = rank_gateways(stats, breakers)

    if not ranked:
        return RoutingOutcome(
            success=False,
            chosen_gateway=None,
            error_code="ALL_GATEWAYS_OPEN",
            attempts_recorded=0,
        )

    # Build fallback cycle of up to `max_attempts` across eligible ranked gateways
    candidate_names = [g.name for g in ranked]
    pending_attempts: list[PaymentAttempt] = []
    chosen_gateway: str | None = None
    succeeded = False
    last_error_code = "GATEWAY_FAILURE"

    for attempt_idx in range(max_attempts):
        gw_name = candidate_names[attempt_idx % len(candidate_names)]
        # Re-check breaker if we wrap around to an already-tried gateway
        if attempt_idx > 0 and registry.snapshot(gw_name).state == BreakerState.OPEN:
            alt = next(
                (name for name in candidate_names if registry.snapshot(name).state != BreakerState.OPEN),
                None,
            )
            if alt is None:
                break
            gw_name = alt

        gw_result: GatewayResult = adapter.charge(payment, gw_name)
        pending_attempts.append(
            PaymentAttempt(
                payment_id=payment_id,
                gateway=gw_name,
                status=AttemptStatus.SUCCESS.value if gw_result.success else AttemptStatus.FAILED.value,
                error_code=gw_result.error_code,
                retryable=gw_result.retryable,
                latency_ms=gw_result.latency_ms,
                created_at=utc_now(),
            )
        )

        registry.record_outcome(gw_name, gw_result.success)

        if gw_result.success:
            chosen_gateway = gw_name
            succeeded = True
            break

        last_error_code = gw_result.error_code or "GATEWAY_FAILURE"
        if not gw_result.retryable:
            chosen_gateway = gw_name
            break

        if attempt_idx + 1 < max_attempts and base_backoff_seconds > 0:
            time.sleep(base_backoff_seconds * (2**attempt_idx))

    if pending_attempts:
        session.add_all(pending_attempts)
        session.flush()

    return RoutingOutcome(
        success=succeeded,
        chosen_gateway=chosen_gateway or (candidate_names[0] if candidate_names else None),
        error_code=None if succeeded else last_error_code,
        attempts_recorded=len(pending_attempts),
    )
