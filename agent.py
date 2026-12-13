from typing import Callable, Optional
from pydantic import BaseModel, Field
from .ai_triage import AITriageResult, EvidenceTriageEngine
from .ml_risk import FraudRiskScorer, MLRiskAssessment
from .policy import evaluate_policy
from .schemas import (
    ClaimType,
    DeliveryTelemetry,
    Order,
    PhotoEvidence,
    PolicyDecision,
    ResolutionAction,
    RiskProfile,
    Ticket,
)
from .tools import (
    MockZomatoStore,
    analyze_photo_proof,
    get_customer_risk_profile,
    get_delivery_telemetry,
    get_order_details,
)


class AgentStepTrace(BaseModel):
    step: int
    thought: str
    tool_called: str
    observation: str


class AgentInvestigationReport(BaseModel):
    ticket_id: str
    steps: list[AgentStepTrace] = Field(default_factory=list)
    ml_risk: MLRiskAssessment
    ai_triage: AITriageResult
    decision: PolicyDecision
    agent_summary: str


def _sanitize_consumer_explanation(decision: PolicyDecision) -> str:
    if decision.action == ResolutionAction.AUTO_APPROVE:
        return (
            f"We've approved a refund of INR {decision.refund_amount_inr:.2f} for your order "
            f"(Ref: {decision.idempotency_key})."
        )
    if decision.action == ResolutionAction.PARTIAL_REFUND:
        return (
            f"We've issued a partial refund of INR {decision.refund_amount_inr:.2f} for the affected items "
            f"(Ref: {decision.idempotency_key})."
        )
    if decision.action == ResolutionAction.REQUEST_PROOF:
        return "Please share a quick photo of the item or packaging so we can complete your resolution."
    if decision.action == ResolutionAction.ESCALATE_HITL:
        return (
            f"Your request has been assigned to a support specialist for a quick check "
            f"(Ref: {decision.idempotency_key}). We'll update you shortly."
        )
    return (
        f"We aren't able to issue an automatic refund for this order under our current support guidelines "
        f"(Ref: {decision.idempotency_key}). You can request a specialist review if you'd like another look."
    )


class RefundInvestigatorAgent:
    """Bounded tool-calling agent that dynamically selects investigation tools before guardrail policy execution."""

    MAX_STEPS = 6

    def __init__(
        self,
        scorer: Optional[FraudRiskScorer] = None,
        triage: Optional[EvidenceTriageEngine] = None,
    ) -> None:
        self.scorer = scorer or FraudRiskScorer()
        self.triage = triage or EvidenceTriageEngine()

    def investigate(
        self,
        store: MockZomatoStore,
        ticket: Ticket,
        on_step: Optional[Callable[[str], None]] = None,
    ) -> AgentInvestigationReport:
        steps: list[AgentStepTrace] = []
        order: Optional[Order] = None
        telemetry: Optional[DeliveryTelemetry] = None
        photo: Optional[PhotoEvidence] = None
        risk: Optional[RiskProfile] = None

        def record(thought: str, tool_name: str, obs: str) -> None:
            idx = len(steps) + 1
            steps.append(AgentStepTrace(step=idx, thought=thought, tool_called=tool_name, observation=obs))
            if on_step:
                on_step(f"[Agent Step {idx}] Thought: {thought} | Tool: {tool_name} -> {obs}")

        for _ in range(self.MAX_STEPS):
            if order is None:
                order = get_order_details(store, ticket.order_id)
                record(
                    "Need order line items and total value to verify claim scope.",
                    "get_order_details",
                    f"Loaded {order.order_id} with {len(order.items)} items (INR {order.total_amount_inr:.2f}).",
                )
                continue

            if risk is None:
                risk = get_customer_risk_profile(store, ticket.customer_id)
                record(
                    "Evaluate customer historical refund velocity before inspecting claim specifics.",
                    "get_customer_risk_profile",
                    f"refund_rate={risk.refund_rate:.0%}, refunds_90d={risk.refunds_last_90_days}/{risk.recent_orders_count}.",
                )
                continue

            if ticket.claim_type in (ClaimType.NON_DELIVERY, ClaimType.SPILLAGE) and telemetry is None:
                telemetry = get_delivery_telemetry(store, ticket.order_id)
                record(
                    f"Claim type {ticket.claim_type.value} requires rider GPS & OTP verification.",
                    "get_delivery_telemetry",
                    f"otp_verified={telemetry.otp_verified}, drop_distance={telemetry.drop_distance_meters}m.",
                )
                continue

            if ticket.claim_type in (ClaimType.SPILLAGE, ClaimType.FOOD_SAFETY, ClaimType.WRONG_ITEM) and photo is None:
                photo = analyze_photo_proof(store, ticket.ticket_id)
                record(
                    f"Checking visual proof status for {ticket.claim_type.value} claim.",
                    "analyze_photo_proof",
                    f"uploaded={photo.uploaded}, spillage_detected={photo.spillage_detected}.",
                )
                continue

            if telemetry is None:
                telemetry = get_delivery_telemetry(store, ticket.order_id)
                record(
                    "Completing baseline delivery telemetry check.",
                    "get_delivery_telemetry",
                    f"otp_verified={telemetry.otp_verified}, drop_distance={telemetry.drop_distance_meters}m.",
                )
                continue

            if photo is None:
                photo = analyze_photo_proof(store, ticket.ticket_id)
                record(
                    "Checking whether customer attached optional photo proof.",
                    "analyze_photo_proof",
                    f"uploaded={photo.uploaded}.",
                )
                continue

            break

        assert order is not None and telemetry is not None and photo is not None and risk is not None

        ai_triage = self.triage.analyze(ticket, order, photo)
        if not ticket.claimed_item_ids and ai_triage.matched_item_ids:
            ticket.claimed_item_ids = ai_triage.matched_item_ids
        record(
            "Synthesizing complaint text, item mentions, and contradiction/injection signals.",
            f"ai_triage ({ai_triage.provider})",
            f"matched_items={ai_triage.matched_item_ids}, contradictions={len(ai_triage.contradiction_flags)}.",
        )

        ml_risk = self.scorer.score(ticket, order, telemetry, photo, risk)
        record(
            "Running ML fraud & anomaly model across order, telemetry, and customer history.",
            f"ml_risk ({ml_risk.model_backend})",
            f"fraud_score={ml_risk.fraud_risk_score:.2f} ({ml_risk.risk_band}), anomaly={ml_risk.anomaly_score:.2f}.",
        )

        decision = evaluate_policy(ticket, order, telemetry, photo, risk)

        if ai_triage.prompt_injection_detected and decision.action in (
            ResolutionAction.AUTO_APPROVE,
            ResolutionAction.PARTIAL_REFUND,
        ):
            decision.triggered_rules.append("GUARDRAIL_PROMPT_INJECTION_ESCALATE")
            decision.hitl_reasons.append("Prompt-injection attempt detected in complaint text.")
            decision.action = ResolutionAction.ESCALATE_HITL

        if ml_risk.fraud_risk_score >= 0.75 and decision.action in (
            ResolutionAction.AUTO_APPROVE,
            ResolutionAction.PARTIAL_REFUND,
        ):
            decision.triggered_rules.append("ML_HIGH_FRAUD_ESCALATE")
            decision.hitl_reasons.append(
                f"ML fraud risk score {ml_risk.fraud_risk_score:.2f} exceeded auto-approval threshold (0.75)."
            )
            decision.action = ResolutionAction.ESCALATE_HITL

        decision.customer_explanation = _sanitize_consumer_explanation(decision)

        summary = (
            f"Agent completed {len(steps)} investigation steps -> ML Risk: {ml_risk.fraud_risk_score:.2f} "
            f"({ml_risk.risk_band}) | Final Guardrail Action: {decision.action.value}."
        )
        return AgentInvestigationReport(
            ticket_id=ticket.ticket_id,
            steps=steps,
            ml_risk=ml_risk,
            ai_triage=ai_triage,
            decision=decision,
            agent_summary=summary,
        )