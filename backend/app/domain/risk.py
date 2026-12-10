import enum
from abc import ABC, abstractmethod
from dataclasses import dataclass
from datetime import timedelta

from sqlalchemy import func, select
from sqlalchemy.orm import Session

from app.config import Settings, get_settings
from app.models import Payment, PaymentStatus, utc_now


class RiskDecision(str, enum.Enum):
    ALLOW = "ALLOW"
    REJECT = "REJECT"


@dataclass(frozen=True)
class RiskResult:
    score: int
    reasons: list[str]
    decision: RiskDecision


@dataclass(frozen=True)
class RiskFeatures:
    """Observable features extracted at authorization time (compatible with future ML models)."""

    amount_minor: int
    recent_payment_count: int
    recent_failure_count: int
    historical_avg_amount_minor: float | None
    historical_success_count: int


class RiskScorer(ABC):
    """Pluggable risk engine interface (rule-based or ML-backed)."""

    @abstractmethod
    def score_features(self, features: RiskFeatures) -> RiskResult:
        """Compute risk score (0-100), reasons, and ALLOW/REJECT decision."""


def evaluate_risk_rules(
    features: RiskFeatures,
    *,
    amount_threshold_minor: int,
    velocity_max_count: int,
    failure_max_count: int,
) -> RiskResult:
    """Pure explainable rule-engine evaluation."""
    total_score = 0
    reasons: list[str] = []

    if features.recent_payment_count >= velocity_max_count:
        total_score += 60
        reasons.append(
            f"VELOCITY_LIMIT_EXCEEDED: {features.recent_payment_count} recent payments in window"
        )

    if features.amount_minor > amount_threshold_minor:
        total_score += 55
        reasons.append(
            f"HIGH_AMOUNT: {features.amount_minor} minor units exceeds threshold {amount_threshold_minor}"
        )

    if features.recent_failure_count >= failure_max_count:
        total_score += 55
        reasons.append(
            f"REPEATED_FAILURES: {features.recent_failure_count} failed payments in window"
        )

    if (
        features.historical_avg_amount_minor is not None
        and features.historical_success_count >= 3
        and features.historical_avg_amount_minor > 0
    ):
        ratio = features.amount_minor / features.historical_avg_amount_minor
        if ratio >= 10.0:
            total_score += 55
            reasons.append(f"AMOUNT_SPIKE_ANOMALY: {ratio:.1f}x customer average")
        elif ratio >= 5.0:
            total_score += 35
            reasons.append(f"ELEVATED_AMOUNT_VS_AVG: {ratio:.1f}x customer average")

    clamped = min(100, total_score)
    decision = RiskDecision.REJECT if clamped >= 50 else RiskDecision.ALLOW
    return RiskResult(score=clamped, reasons=reasons, decision=decision)


class RuleBasedRiskScorer(RiskScorer):
    def __init__(self, settings: Settings | None = None) -> None:
        self.settings = settings or get_settings()

    def score_features(self, features: RiskFeatures) -> RiskResult:
        return evaluate_risk_rules(
            features,
            amount_threshold_minor=self.settings.risk_amount_threshold_minor,
            velocity_max_count=self.settings.risk_velocity_max_count,
            failure_max_count=self.settings.risk_failure_max_count,
        )


def extract_risk_features(
    session: Session,
    payment: Payment,
    *,
    window_minutes: int,
) -> RiskFeatures:
    """Aggregate customer velocity, failure counts, and historical spend from DB."""
    cutoff = utc_now() - timedelta(minutes=window_minutes)

    recent_payment_count = session.execute(
        select(func.count(Payment.id)).where(
            Payment.customer_ref == payment.customer_ref,
            Payment.id != payment.id,
            Payment.created_at >= cutoff,
        )
    ).scalar_one()

    recent_failure_count = session.execute(
        select(func.count(Payment.id)).where(
            Payment.customer_ref == payment.customer_ref,
            Payment.id != payment.id,
            Payment.status == PaymentStatus.FAILED.value,
            Payment.created_at >= cutoff,
        )
    ).scalar_one()

    avg_amount, success_count = session.execute(
        select(func.avg(Payment.amount_minor), func.count(Payment.id)).where(
            Payment.customer_ref == payment.customer_ref,
            Payment.id != payment.id,
            Payment.status == PaymentStatus.SUCCESS.value,
        )
    ).one()

    return RiskFeatures(
        amount_minor=payment.amount_minor,
        recent_payment_count=int(recent_payment_count or 0),
        recent_failure_count=int(recent_failure_count or 0),
        historical_avg_amount_minor=float(avg_amount) if avg_amount is not None else None,
        historical_success_count=int(success_count or 0),
    )


def score(
    payment: Payment,
    session: Session,
    *,
    scorer: RiskScorer | None = None,
    settings: Settings | None = None,
) -> RiskResult:
    """Evaluate pre-authorization risk for a payment before any gateway call."""
    cfg = settings or get_settings()
    engine = scorer or RuleBasedRiskScorer(cfg)
    features = extract_risk_features(
        session,
        payment,
        window_minutes=cfg.risk_velocity_window_minutes,
    )
    return engine.score_features(features)
