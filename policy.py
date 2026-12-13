from datetime import datetime, timezone
from typing import Optional
from .schemas import (
    ClaimType,
    DeliveryTelemetry,
    FaultAttribution,
    FaultTag,
    Order,
    PhotoEvidence,
    PolicyDecision,
    ResolutionAction,
    RiskProfile,
    Ticket,
)

MAX_AUTO_REFUND_INR = 500.0
HIGH_RISK_REFUND_RATE = 0.40
HIGH_RISK_REFUNDS_90D = 5
MODERATE_RISK_REFUND_RATE = 0.20
MODERATE_RISK_REFUNDS_90D = 3


def build_idempotency_key(ticket_id: str, action: ResolutionAction, amount_inr: float) -> str:
    return f"{ticket_id}:{action.value}:{round(float(amount_inr), 2):.2f}"


def _compute_candidate_amount(ticket: Ticket, order: Order) -> float:
    if ticket.claim_type in (ClaimType.MISSING_ITEM, ClaimType.WRONG_ITEM) and ticket.claimed_item_ids:
        item_map = {item.item_id: item for item in order.items}
        matched_total = sum(
            item_map[iid].unit_price_inr * item_map[iid].quantity
            for iid in ticket.claimed_item_ids
            if iid in item_map
        )
        if matched_total > 0:
            return min(float(matched_total), float(order.total_amount_inr))

    if ticket.requested_amount_inr is not None and ticket.requested_amount_inr > 0:
        return min(float(ticket.requested_amount_inr), float(order.total_amount_inr))

    return float(order.total_amount_inr)


def _infer_fault(ticket: Ticket, telemetry: DeliveryTelemetry, photo: PhotoEvidence) -> FaultAttribution:
    if ticket.claim_type in (ClaimType.MISSING_ITEM, ClaimType.WRONG_ITEM, ClaimType.FOOD_SAFETY):
        return FaultAttribution(
            primary_fault=FaultTag.RESTAURANT_FAULT,
            confidence=0.80,
            rationale="Claim relates to item preparation, packing completeness, or food quality.",
        )
    if ticket.claim_type in (ClaimType.SPILLAGE, ClaimType.NON_DELIVERY) and (
        photo.spillage_detected or not telemetry.otp_verified or telemetry.drop_distance_meters > 100
    ):
        return FaultAttribution(
            primary_fault=FaultTag.RIDER_FAULT,
            confidence=0.75,
            rationale="Delivery telemetry or photo evidence indicates transit handling or drop-off issue.",
        )
    return FaultAttribution(
        primary_fault=FaultTag.PLATFORM_FAULT,
        confidence=0.60,
        rationale="Default platform attribution pending further review.",
    )


def evaluate_policy(
    ticket: Ticket,
    order: Order,
    telemetry: DeliveryTelemetry,
    photo: PhotoEvidence,
    customer_risk: RiskProfile,
    now: Optional[datetime] = None,
) -> PolicyDecision:
    _ = now or datetime.now(timezone.utc)
    candidate_amount = round(_compute_candidate_amount(ticket, order), 2)
    fault = _infer_fault(ticket, telemetry, photo)
    triggered_rules: list[str] = []
    hitl_reasons: list[str] = []

    is_high_risk = (
        customer_risk.refund_rate >= HIGH_RISK_REFUND_RATE
        or customer_risk.refunds_last_90_days >= HIGH_RISK_REFUNDS_90D
    )
    is_moderate_risk = (
        customer_risk.refund_rate > MODERATE_RISK_REFUND_RATE
        or customer_risk.refunds_last_90_days >= MODERATE_RISK_REFUNDS_90D
    )

    if is_high_risk and ticket.claim_type != ClaimType.FOOD_SAFETY:
        triggered_rules.append("RULE_HIGH_RISK_AUTO_DENY")
        action = ResolutionAction.AUTO_DENY
        refund_inr = 0.0
        explanation = (
            f"Auto-denied due to elevated customer refund risk "
            f"(refund rate {customer_risk.refund_rate:.0%}, {customer_risk.refunds_last_90_days} refunds in 90 days)."
        )
        return PolicyDecision(
            ticket_id=ticket.ticket_id,
            order_id=order.order_id,
            action=action,
            refund_amount_inr=refund_inr,
            fault=fault,
            triggered_rules=triggered_rules,
            hitl_reasons=hitl_reasons,
            customer_explanation=explanation,
            idempotency_key=build_idempotency_key(ticket.ticket_id, action, refund_inr),
        )

    if is_moderate_risk:
        triggered_rules.append("HITL_CUSTOMER_RISK")
        hitl_reasons.append(
            f"Moderate risk profile: refund_rate={customer_risk.refund_rate:.0%}, "
            f"refunds_last_90_days={customer_risk.refunds_last_90_days}."
        )

    if ticket.claim_type == ClaimType.FOOD_SAFETY:
        triggered_rules.append("HITL_FOOD_SAFETY")
        hitl_reasons.append("Food safety claim requires human safety/ops review.")

    if ticket.claim_type == ClaimType.SPILLAGE and not photo.uploaded:
        triggered_rules.append("RULE_SPILLAGE_PROOF_REQUIRED")
        action = ResolutionAction.REQUEST_PROOF
        return PolicyDecision(
            ticket_id=ticket.ticket_id,
            order_id=order.order_id,
            action=action,
            refund_amount_inr=0.0,
            fault=fault,
            triggered_rules=triggered_rules,
            hitl_reasons=[],
            customer_explanation="Please upload a photo of the spilled item so we can process your claim.",
            idempotency_key=build_idempotency_key(ticket.ticket_id, action, 0.0),
        )

    if ticket.claim_type == ClaimType.SPILLAGE and photo.uploaded:
        triggered_rules.append("HITL_SPILLAGE_REVIEW")
        hitl_reasons.append("Spillage claim with photo proof queued for HITL verification.")

    if ticket.claim_type == ClaimType.NON_DELIVERY and telemetry.otp_verified:
        triggered_rules.append("HITL_DELIVERY_CONFLICT")
        hitl_reasons.append("Non-delivery reported despite verified delivery OTP.")

    if candidate_amount > MAX_AUTO_REFUND_INR:
        triggered_rules.append("HITL_PAYOUT_CAP")
        hitl_reasons.append(f"Requested refund INR {candidate_amount:.2f} exceeds auto cap INR {MAX_AUTO_REFUND_INR:.2f}.")

    if hitl_reasons:
        action = ResolutionAction.ESCALATE_HITL
        return PolicyDecision(
            ticket_id=ticket.ticket_id,
            order_id=order.order_id,
            action=action,
            refund_amount_inr=candidate_amount,
            fault=fault,
            triggered_rules=triggered_rules,
            hitl_reasons=hitl_reasons,
            customer_explanation="Your claim has been escalated to a Zomato specialist for review.",
            idempotency_key=build_idempotency_key(ticket.ticket_id, action, candidate_amount),
        )

    if ticket.claim_type in (ClaimType.MISSING_ITEM, ClaimType.WRONG_ITEM) and candidate_amount < order.total_amount_inr:
        action = ResolutionAction.PARTIAL_REFUND
        triggered_rules.append("RULE_PARTIAL_ITEM_REFUND")
        explanation = f"Partial refund of INR {candidate_amount:.2f} approved for affected order items."
    else:
        action = ResolutionAction.AUTO_APPROVE
        triggered_rules.append("RULE_AUTO_REFUND")
        explanation = f"Refund of INR {candidate_amount:.2f} approved automatically."

    return PolicyDecision(
        ticket_id=ticket.ticket_id,
        order_id=order.order_id,
        action=action,
        refund_amount_inr=candidate_amount,
        fault=fault,
        triggered_rules=triggered_rules,
        hitl_reasons=[],
        customer_explanation=explanation,
        idempotency_key=build_idempotency_key(ticket.ticket_id, action, candidate_amount),
    )