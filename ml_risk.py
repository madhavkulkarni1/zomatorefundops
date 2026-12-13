import math
from typing import Any
from pydantic import BaseModel, Field
from .schemas import ClaimType, DeliveryTelemetry, Order, PhotoEvidence, RiskProfile, Ticket

try:
    from sklearn.ensemble import GradientBoostingClassifier, IsolationForest  # type: ignore[import-untyped]
    import numpy as np  # type: ignore[import-untyped]

    SKLEARN_AVAILABLE = True
except ImportError:
    SKLEARN_AVAILABLE = False


class MLRiskAssessment(BaseModel):
    fraud_risk_score: float = Field(ge=0.0, le=1.0)
    anomaly_score: float = Field(ge=0.0, le=1.0)
    risk_band: str
    model_backend: str
    top_drivers: list[str] = Field(default_factory=list)


def _extract_features(
    ticket: Ticket,
    order: Order,
    telemetry: DeliveryTelemetry,
    photo: PhotoEvidence,
    risk: RiskProfile,
) -> tuple[list[float], list[str]]:
    order_total = float(order.total_amount_inr)
    claim_ratio = (
        min(float(ticket.requested_amount_inr) / max(order_total, 1.0), 1.0)
        if ticket.requested_amount_inr
        else 1.0
    )
    high_value_flag = 1.0 if order_total > 500.0 else 0.0
    otp_conflict = 1.0 if (ticket.claim_type == ClaimType.NON_DELIVERY and telemetry.otp_verified) else 0.0
    missing_proof = 1.0 if (ticket.claim_type == ClaimType.SPILLAGE and not photo.uploaded) else 0.0
    short_drop = 1.0 if telemetry.drop_distance_meters <= 30.0 else 0.0
    low_order_history = 1.0 if risk.recent_orders_count <= 2 else 0.0

    features = [
        float(risk.refund_rate),
        min(float(risk.refunds_last_90_days) / 6.0, 1.0),
        float(risk.dispute_or_fault_rate),
        min(order_total / 1500.0, 1.0),
        claim_ratio,
        high_value_flag,
        otp_conflict,
        missing_proof,
        short_drop,
        low_order_history,
    ]
    names = [
        "refund_rate",
        "refunds_90d_norm",
        "dispute_fault_rate",
        "order_value_norm",
        "claim_to_order_ratio",
        "high_value_order",
        "otp_verified_non_delivery",
        "missing_spillage_photo",
        "gps_drop_at_doorstep",
        "low_order_tenure",
    ]
    return features, names


class FraudRiskScorer:
    """Hybrid ML Fraud & Anomaly Scorer (uses scikit-learn when available, calibrated logistic fallback otherwise)."""

    def __init__(self) -> None:
        self._clf = None
        self._iso = None
        if SKLEARN_AVAILABLE:
            self._train_synthetic_baseline()

    def _train_synthetic_baseline(self) -> None:
        # Synthetic training matrix matching the 10 engineered dispute features
        X = np.array(
            [
                [0.05, 0.00, 0.05, 0.20, 0.30, 0.0, 0.0, 0.0, 1.0, 0.0],
                [0.10, 0.16, 0.08, 0.25, 0.40, 0.0, 0.0, 0.0, 1.0, 0.0],
                [0.15, 0.16, 0.10, 0.35, 0.50, 0.0, 0.0, 1.0, 1.0, 0.0],
                [0.25, 0.33, 0.15, 0.45, 0.80, 1.0, 0.0, 0.0, 1.0, 0.0],
                [0.30, 0.50, 0.20, 0.60, 1.00, 1.0, 1.0, 0.0, 1.0, 0.0],
                [0.50, 0.66, 0.25, 0.55, 1.00, 1.0, 0.0, 0.0, 1.0, 0.0],
                [0.62, 0.83, 0.30, 0.70, 1.00, 1.0, 1.0, 0.0, 1.0, 0.0],
                [0.75, 1.00, 0.40, 0.85, 1.00, 1.0, 1.0, 1.0, 1.0, 1.0],
                [0.00, 0.00, 0.00, 0.18, 0.25, 0.0, 0.0, 0.0, 0.0, 0.0],
                [0.45, 0.83, 0.22, 0.40, 1.00, 0.0, 0.0, 0.0, 1.0, 0.0],
            ],
            dtype=float,
        )
        y = np.array([0, 0, 0, 1, 1, 1, 1, 1, 0, 1], dtype=int)
        self._clf = GradientBoostingClassifier(random_state=42, n_estimators=40, max_depth=2)
        self._clf.fit(X, y)
        self._iso = IsolationForest(random_state=42, contamination=0.2)
        self._iso.fit(X)

    def score(
        self,
        ticket: Ticket,
        order: Order,
        telemetry: DeliveryTelemetry,
        photo: PhotoEvidence,
        risk: RiskProfile,
    ) -> MLRiskAssessment:
        feats, names = _extract_features(ticket, order, telemetry, photo, risk)

        if SKLEARN_AVAILABLE and self._clf is not None and self._iso is not None:
            row = np.array([feats], dtype=float)
            fraud_prob = float(self._clf.predict_proba(row)[0][1])
            raw_anom = float(-self._iso.decision_function(row)[0])
            anomaly_prob = round(min(max((raw_anom + 0.3) / 0.8, 0.0), 1.0), 4)
            backend = "scikit-learn (GradientBoosting + IsolationForest)"
        else:
            weights = [2.6, 1.8, 1.1, 0.7, 0.5, 0.6, 1.9, 0.9, 0.3, 0.6]
            logit = -2.4 + sum(w * x for w, x in zip(weights, feats))
            fraud_prob = 1.0 / (1.0 + math.exp(-logit))
            anomaly_prob = round(min(max((feats[0] * 0.6) + (feats[6] * 0.3) + (feats[5] * 0.2), 0.0), 1.0), 4)
            backend = "calibrated-logistic-fallback"

        fraud_prob = round(min(max(fraud_prob, 0.0), 1.0), 4)
        ranked_drivers = sorted(
            zip(names, feats),
            key=lambda item: item[1],
            reverse=True,
        )
        top_drivers = [f"{name}={val:.2f}" for name, val in ranked_drivers[:3] if val > 0]

        if fraud_prob >= 0.75:
            band = "HIGH_FRAUD_RISK"
        elif fraud_prob >= 0.45:
            band = "ELEVATED_RISK"
        else:
            band = "LOW_RISK"

        return MLRiskAssessment(
            fraud_risk_score=fraud_prob,
            anomaly_score=anomaly_prob,
            risk_band=band,
            model_backend=backend,
            top_drivers=top_drivers,
        )


def serialize_ml_assessment(assessment: MLRiskAssessment) -> dict[str, Any]:
    return assessment.model_dump()