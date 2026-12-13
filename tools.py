from datetime import datetime, timezone
from typing import Optional
from pydantic import BaseModel, Field, NonNegativeFloat
from .policy import build_idempotency_key
from .schemas import (
    DeliveryTelemetry,
    Order,
    PhotoEvidence,
    PolicyDecision,
    ResolutionAction,
    RiskProfile,
    Ticket,
)
from .seed_data import get_seed_scenarios


class ToolError(RuntimeError):
    pass


class ActionResult(BaseModel):
    idempotency_key: str
    ticket_id: str
    order_id: str
    action_type: str
    status: str
    amount_inr: NonNegativeFloat = 0.0
    reference_id: str
    message: str
    executed_at: datetime
    is_replay: bool = False
    payload: dict[str, object] = Field(default_factory=dict)


class MockZomatoStore:
    def __init__(self) -> None:
        self.tickets: dict[str, Ticket] = {}
        self.orders: dict[str, Order] = {}
        self.telemetry: dict[str, DeliveryTelemetry] = {}
        self.photos: dict[str, PhotoEvidence] = {}
        self.customer_risks: dict[str, RiskProfile] = {}
        self.actions_by_key: dict[str, ActionResult] = {}
        self.hitl_queue: list[dict[str, object]] = []
        self.simulate_timeout: bool = False
        self.load_seed_data()

    def load_seed_data(self) -> None:
        self.tickets.clear()
        self.orders.clear()
        self.telemetry.clear()
        self.photos.clear()
        self.customer_risks.clear()
        for scenario in get_seed_scenarios():
            ticket: Ticket = scenario["ticket"]  # type: ignore[assignment]
            order: Order = scenario["order"]  # type: ignore[assignment]
            telemetry: DeliveryTelemetry = scenario["telemetry"]  # type: ignore[assignment]
            photo: PhotoEvidence = scenario["photo"]  # type: ignore[assignment]
            risk: RiskProfile = scenario["customer_risk"]  # type: ignore[assignment]

            self.tickets[ticket.ticket_id] = ticket
            self.orders[order.order_id] = order
            self.telemetry[order.order_id] = telemetry
            self.photos[ticket.ticket_id] = photo
            self.customer_risks[risk.entity_id] = risk

    def _check_transient_failure(self, operation: str) -> None:
        if self.simulate_timeout:
            raise ToolError(f"Simulated timeout during {operation}")


def get_order_details(store: MockZomatoStore, order_id: str) -> Order:
    store._check_transient_failure("get_order_details")
    if order_id not in store.orders:
        raise KeyError(f"Order not found: {order_id}")
    return store.orders[order_id]


def get_delivery_telemetry(store: MockZomatoStore, order_id: str) -> DeliveryTelemetry:
    store._check_transient_failure("get_delivery_telemetry")
    if order_id not in store.telemetry:
        raise KeyError(f"Telemetry not found for order: {order_id}")
    return store.telemetry[order_id]


def get_customer_risk_profile(store: MockZomatoStore, customer_id: str) -> RiskProfile:
    store._check_transient_failure("get_customer_risk_profile")
    if customer_id not in store.customer_risks:
        raise KeyError(f"Customer risk profile not found: {customer_id}")
    return store.customer_risks[customer_id]


def analyze_photo_proof(store: MockZomatoStore, ticket_id: str) -> PhotoEvidence:
    store._check_transient_failure("analyze_photo_proof")
    return store.photos.get(ticket_id, PhotoEvidence(uploaded=False))


def _record_or_replay(
    store: MockZomatoStore,
    idempotency_key: str,
    ticket_id: str,
    order_id: str,
    action_type: str,
    status: str,
    amount_inr: float,
    reference_prefix: str,
    message: str,
    payload: Optional[dict[str, object]] = None,
) -> ActionResult:
    store._check_transient_failure(action_type)
    existing = store.actions_by_key.get(idempotency_key)
    if existing is not None:
        return existing.model_copy(update={"is_replay": True})

    seq = len(store.actions_by_key) + 1
    result = ActionResult(
        idempotency_key=idempotency_key,
        ticket_id=ticket_id,
        order_id=order_id,
        action_type=action_type,
        status=status,
        amount_inr=round(float(amount_inr), 2),
        reference_id=f"{reference_prefix}-{seq:04d}",
        message=message,
        executed_at=datetime.now(timezone.utc),
        is_replay=False,
        payload=payload or {},
    )
    store.actions_by_key[idempotency_key] = result
    return result


def issue_refund(
    store: MockZomatoStore,
    ticket_id: str,
    order_id: str,
    amount_inr: float,
    idempotency_key: Optional[str] = None,
    reason: str = "Approved refund",
) -> ActionResult:
    key = idempotency_key or build_idempotency_key(ticket_id, ResolutionAction.AUTO_APPROVE, amount_inr)
    return _record_or_replay(
        store=store,
        idempotency_key=key,
        ticket_id=ticket_id,
        order_id=order_id,
        action_type="ISSUE_REFUND",
        status="REFUNDED",
        amount_inr=amount_inr,
        reference_prefix="RFD",
        message=reason,
    )


def issue_credits(
    store: MockZomatoStore,
    ticket_id: str,
    order_id: str,
    amount_inr: float,
    idempotency_key: Optional[str] = None,
    reason: str = "Zomato credits issued",
) -> ActionResult:
    key = idempotency_key or f"{ticket_id}:CREDITS:{amount_inr:.2f}"
    return _record_or_replay(
        store=store,
        idempotency_key=key,
        ticket_id=ticket_id,
        order_id=order_id,
        action_type="ISSUE_CREDITS",
        status="CREDITED",
        amount_inr=amount_inr,
        reference_prefix="CRD",
        message=reason,
    )


def request_customer_proof(
    store: MockZomatoStore,
    ticket_id: str,
    order_id: str,
    prompt_message: str,
    idempotency_key: Optional[str] = None,
) -> ActionResult:
    key = idempotency_key or build_idempotency_key(ticket_id, ResolutionAction.REQUEST_PROOF, 0.0)
    return _record_or_replay(
        store=store,
        idempotency_key=key,
        ticket_id=ticket_id,
        order_id=order_id,
        action_type="REQUEST_PROOF",
        status="AWAITING_PROOF",
        amount_inr=0.0,
        reference_prefix="PRF",
        message=prompt_message,
    )


def queue_hitl_review(
    store: MockZomatoStore,
    decision: PolicyDecision,
    reviewer_note: Optional[str] = None,
) -> ActionResult:
    key = decision.idempotency_key
    already_queued = any(item.get("idempotency_key") == key for item in store.hitl_queue)
    result = _record_or_replay(
        store=store,
        idempotency_key=key,
        ticket_id=decision.ticket_id,
        order_id=decision.order_id,
        action_type="QUEUE_HITL",
        status="AWAITING_HITL",
        amount_inr=decision.refund_amount_inr,
        reference_prefix="HITL",
        message="; ".join(decision.hitl_reasons) or "Escalated to HITL reviewer.",
        payload={
            "fault": decision.fault.model_dump(),
            "triggered_rules": decision.triggered_rules,
            "reviewer_note": reviewer_note,
        },
    )
    if not already_queued:
        store.hitl_queue.append(
            {
                "ticket_id": decision.ticket_id,
                "order_id": decision.order_id,
                "idempotency_key": key,
                "reference_id": result.reference_id,
                "proposed_refund_inr": decision.refund_amount_inr,
                "fault": decision.fault.model_dump(),
                "hitl_reasons": decision.hitl_reasons,
                "status": "PENDING",
            }
        )
    return result