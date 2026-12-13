from datetime import datetime, timezone
import json
import os
from pathlib import Path
from typing import Literal, Optional
from pydantic import BaseModel, NonNegativeFloat
from .agent import AgentInvestigationReport, RefundInvestigatorAgent
from .db import OpsDatabase
from .policy import build_idempotency_key
from .schemas import (
    AuditEntry,
    AuditRecord,
    ClaimType,
    DeliveryTelemetry,
    FaultTag,
    Order,
    OrderItem,
    OrderStatus,
    PhotoEvidence,
    PolicyDecision,
    ResolutionAction,
    RiskProfile,
    Ticket,
)
from .tools import (
    ActionResult,
    MockZomatoStore,
    analyze_photo_proof,
    get_delivery_telemetry,
    get_order_details,
    issue_refund,
    queue_hitl_review,
    request_customer_proof,
)

RESTAURANT_CATALOG: dict[str, dict[str, object]] = {
    "REST-201": {
        "name": "Spice Route Kitchen",
        "cuisine": "North Indian",
        "items": [
            {"item_id": "ITM-1", "name": "Paneer Butter Masala", "unit_price_inr": 280.0},
            {"item_id": "ITM-2", "name": "Butter Naan", "unit_price_inr": 60.0},
            {"item_id": "ITM-3", "name": "Dal Makhani", "unit_price_inr": 220.0},
        ],
    },
    "REST-202": {
        "name": "Biryani Darbar",
        "cuisine": "Hyderabadi",
        "items": [
            {"item_id": "ITM-10", "name": "Chicken Biryani Family Pack", "unit_price_inr": 650.0},
            {"item_id": "ITM-11", "name": "Hyderabadi Veg Dum Biryani", "unit_price_inr": 340.0},
            {"item_id": "ITM-12", "name": "Mirchi Ka Salan", "unit_price_inr": 90.0},
        ],
    },
    "REST-203": {
        "name": "Coastal Bowls",
        "cuisine": "Bowls & Rolls",
        "items": [
            {"item_id": "ITM-20", "name": "Malabar Prawn Rice Bowl", "unit_price_inr": 390.0},
            {"item_id": "ITM-21", "name": "Crispy Tofu Grain Bowl", "unit_price_inr": 290.0},
            {"item_id": "ITM-22", "name": "Kokum Cooler", "unit_price_inr": 80.0},
        ],
    },
}


class DisputeCaseState(BaseModel):
    ticket: Ticket
    order: Order
    telemetry: DeliveryTelemetry
    photo: PhotoEvidence
    customer_risk: RiskProfile
    status: str = "NEW"
    decision: Optional[PolicyDecision] = None
    agent_report: Optional[AgentInvestigationReport] = None
    last_action: Optional[ActionResult] = None
    restaurant_note: Optional[str] = None
    rider_note: Optional[str] = None
    hitl_note: Optional[str] = None
    version: int = 1
    audit: AuditRecord


class DisputeWorkflowEngine:
    def __init__(
        self,
        state_path: Optional[Path] = None,
        db_path: Optional[Path] = None,
    ) -> None:
        env_data_dir = os.getenv("DATA_DIR", "").strip()
        base_dir = Path(env_data_dir) if env_data_dir else Path(__file__).resolve().parent
        base_dir.mkdir(parents=True, exist_ok=True)
        self.store = MockZomatoStore()
        self.agent = RefundInvestigatorAgent()
        self.state_path = state_path or base_dir / "ops_state.json"
        self.db = OpsDatabase(db_path or base_dir / "ops_records.db")
        self.cases: dict[str, DisputeCaseState] = {}
        self.orders: dict[str, Order] = {}
        self.customer_risks: dict[str, RiskProfile] = {}
        self.activity_log: list[str] = []
        self.completed_actions_count: int = 0
        self.last_completed_action: str = "None"
        self.last_agent_decision: str = ""
        self.agent_decision_seq: int = 0
        self._load_or_init_state()

    def _now(self) -> datetime:
        return datetime.now(timezone.utc)

    def _log_bg(self, message: str) -> None:
        self.db.append_activity_log(message)
        self.activity_log = self.db.get_activity_lines()

    def record_completed_action(self, action_label: str) -> None:
        self.completed_actions_count += 1
        self.last_completed_action = action_label
        self._log_bg(f"[Action #{self.completed_actions_count}] {action_label}")
        self.save()

    def _append_audit(
        self,
        case: DisputeCaseState,
        actor: str,
        event: str,
        details: Optional[dict[str, object]] = None,
    ) -> None:
        case.audit.entries.append(
            AuditEntry(
                timestamp=self._now(),
                actor=actor,
                event=event,
                details=details or {},
            )
        )
        case.version += 1

    def _sync_store(self) -> None:
        for order_id, order in self.orders.items():
            self.store.orders[order_id] = order
            if order_id not in self.store.telemetry:
                self.store.telemetry[order_id] = DeliveryTelemetry(
                    order_id=order_id,
                    rider_id=order.rider_id,
                    drop_distance_meters=15.0,
                    otp_verified=True,
                    delivery_photo_present=True,
                    call_attempts=0,
                    rider_note="Instant delivery completed.",
                )
        for cust_id, risk in self.customer_risks.items():
            self.store.customer_risks[cust_id] = risk
        for tid, case in self.cases.items():
            self.store.tickets[tid] = case.ticket
            self.store.orders[case.order.order_id] = case.order
            self.store.telemetry[case.order.order_id] = case.telemetry
            self.store.photos[tid] = case.photo
            self.store.customer_risks[case.customer_risk.entity_id] = case.customer_risk
            if case.last_action is not None:
                self.store.actions_by_key[case.last_action.idempotency_key] = case.last_action

    def _persist_all_to_db(self) -> None:
        for risk in self.customer_risks.values():
            self.db.upsert_customer(risk)
        for order in self.orders.values():
            self.db.upsert_order(order)
        for case in self.cases.values():
            self.db.upsert_order(case.order)
            self.db.upsert_customer(case.customer_risk)
            self.db.upsert_ticket(
                ticket_id=case.ticket.ticket_id,
                order_id=case.order.order_id,
                customer_id=case.customer_risk.entity_id,
                claim_type=case.ticket.claim_type.value,
                status=case.status,
                action=case.decision.action.value if case.decision else None,
                refund_amount_inr=case.last_action.amount_inr if case.last_action else 0.0,
                fault_tag=case.decision.fault.primary_fault.value if case.decision else None,
                message=case.ticket.message,
            )
            if case.agent_report is not None:
                rep = case.agent_report
                self.db.upsert_ai_assessment(
                    ticket_id=case.ticket.ticket_id,
                    fraud_risk_score=rep.ml_risk.fraud_risk_score,
                    anomaly_score=rep.ml_risk.anomaly_score,
                    risk_band=rep.ml_risk.risk_band,
                    ml_backend=rep.ml_risk.model_backend,
                    ai_provider=rep.ai_triage.provider,
                    prompt_injection=rep.ai_triage.prompt_injection_detected,
                    hitl_brief=rep.ai_triage.hitl_brief,
                    steps_count=len(rep.steps),
                )
            if case.last_action is not None:
                self.db.upsert_action(case.last_action)

    def _load_or_init_state(self) -> None:
        self.customer_risks = dict(self.store.customer_risks)
        if "CUST-503" not in self.customer_risks:
            self.customer_risks["CUST-503"] = RiskProfile(
                entity_id="CUST-503",
                entity_type="CUSTOMER",
                recent_orders_count=8,
                refunds_last_90_days=5,
                refund_rate=0.625,
                dispute_or_fault_rate=0.25,
            )
        self.orders = dict(self.store.orders)

        if self.state_path.exists():
            raw = json.loads(self.state_path.read_text(encoding="utf-8"))
            self.completed_actions_count = int(raw.get("completed_actions_count", 0))
            self.last_completed_action = str(raw.get("last_completed_action", "None"))
            self.last_agent_decision = str(raw.get("last_agent_decision", ""))
            self.agent_decision_seq = int(raw.get("agent_decision_seq", 0))
            for tid, payload in raw.get("cases", {}).items():
                self.cases[tid] = DisputeCaseState.model_validate(payload)
            for oid, opayload in raw.get("orders", {}).items():
                self.orders[oid] = Order.model_validate(opayload)
            for cid, rpayload in raw.get("customer_risks", {}).items():
                self.customer_risks[cid] = RiskProfile.model_validate(rpayload)
            self._sync_store()
            self._persist_all_to_db()
            self.activity_log = self.db.get_activity_lines()
            return

        for ticket_id, ticket in self.store.tickets.items():
            order = get_order_details(self.store, ticket.order_id)
            telemetry = get_delivery_telemetry(self.store, ticket.order_id)
            photo = analyze_photo_proof(self.store, ticket.ticket_id)
            risk = self.customer_risks[ticket.customer_id]
            audit = AuditRecord(
                ticket_id=ticket.ticket_id,
                order_id=order.order_id,
                idempotency_key=f"{ticket.ticket_id}:INIT",
                final_status="NEW",
                entries=[
                    AuditEntry(
                        timestamp=self._now(),
                        actor="SYSTEM",
                        event="CASE_INITIALIZED",
                        details={"claim_type": ticket.claim_type.value},
                    )
                ],
            )
            self.cases[ticket_id] = DisputeCaseState(
                ticket=ticket,
                order=order,
                telemetry=telemetry,
                photo=photo,
                customer_risk=risk,
                status="NEW",
                audit=audit,
            )

        self._sync_store()
        self._persist_all_to_db()
        self._log_bg("Initialized Agentic AI + ML Risk workflow engine and SQLite database.")
        self.save()

    def save(self) -> None:
        self._sync_store()
        self._persist_all_to_db()
        serialized = {
            "completed_actions_count": self.completed_actions_count,
            "last_completed_action": self.last_completed_action,
            "last_agent_decision": self.last_agent_decision,
            "agent_decision_seq": self.agent_decision_seq,
            "cases": {tid: c.model_dump(mode="json") for tid, c in self.cases.items()},
            "orders": {oid: o.model_dump(mode="json") for oid, o in self.orders.items()},
            "customer_risks": {cid: r.model_dump(mode="json") for cid, r in self.customer_risks.items()},
        }
        self.state_path.write_text(json.dumps(serialized, indent=2), encoding="utf-8")

    def place_instant_order(
        self,
        customer_id: str,
        restaurant_id: str,
        selected_quantities: dict[str, int],
        skip_delivery_wait: bool = True,
    ) -> Order:
        catalog_entry = RESTAURANT_CATALOG[restaurant_id]
        catalog_items = {item["item_id"]: item for item in catalog_entry["items"]}  # type: ignore[index]

        order_items: list[OrderItem] = []
        total = 0.0
        for item_id, qty in selected_quantities.items():
            if qty > 0 and item_id in catalog_items:
                meta = catalog_items[item_id]
                price = float(meta["unit_price_inr"])
                order_items.append(
                    OrderItem(
                        item_id=str(item_id),
                        name=str(meta["name"]),
                        quantity=int(qty),
                        unit_price_inr=price,
                    )
                )
                total += price * int(qty)

        if not order_items:
            raise ValueError("Add at least one item to cart before placing order.")

        now = self._now()
        order_id = f"ORD-{1000 + len(self.orders) + 1}"
        rider_id = f"RIDER-{800 + len(self.orders) + 1}"
        order = Order(
            order_id=order_id,
            customer_id=customer_id,
            restaurant_id=restaurant_id,
            rider_id=rider_id,
            items=order_items,
            total_amount_inr=round(total, 2),
            status=OrderStatus.DELIVERED,
            placed_at=now,
            prepared_at=now,
            picked_up_at=now,
            delivered_at=now,
        )
        self.orders[order_id] = order
        self.store.orders[order_id] = order
        self.store.telemetry[order_id] = DeliveryTelemetry(
            order_id=order_id,
            rider_id=rider_id,
            drop_distance_meters=12.0,
            otp_verified=True,
            delivery_photo_present=True,
            call_attempts=0,
            rider_note="Instant delivery completed; delivery timer skipped.",
        )

        risk = self.customer_risks.get(
            customer_id,
            RiskProfile(
                entity_id=customer_id,
                entity_type="CUSTOMER",
                recent_orders_count=0,
                refunds_last_90_days=0,
                refund_rate=0.0,
                dispute_or_fault_rate=0.0,
            ),
        )
        risk.recent_orders_count += 1
        risk.refund_rate = round(risk.refunds_last_90_days / max(risk.recent_orders_count, 1), 4)
        self.customer_risks[customer_id] = risk

        self._log_bg(
            f"Customer {customer_id} ordered {order_id} from {catalog_entry['name']} "
            f"(INR {order.total_amount_inr:.2f}); skip_delivery_wait={skip_delivery_wait} -> DELIVERED."
        )
        self.completed_actions_count += 1
        self.last_completed_action = f"Order {order_id} delivered (INR {order.total_amount_inr:.2f})"
        self.save()
        return order

    def _record_refund_on_risk(self, customer_id: str, amount_inr: float) -> None:
        if amount_inr <= 0:
            return
        risk = self.customer_risks[customer_id]
        risk.refunds_last_90_days += 1
        risk.recent_orders_count = max(risk.recent_orders_count, risk.refunds_last_90_days)
        risk.refund_rate = round(risk.refunds_last_90_days / max(risk.recent_orders_count, 1), 4)
        self._log_bg(
            f"Refund INR {amount_inr:.2f} updated {customer_id} risk -> refund_rate={risk.refund_rate:.0%} "
            f"({risk.refunds_last_90_days}/{risk.recent_orders_count})."
        )

    def submit_ticket(
        self,
        ticket_id: str,
        order_id: str,
        claim_type: ClaimType,
        message: str,
        claimed_item_ids: Optional[list[str]] = None,
        requested_amount_inr: Optional[float] = None,
        photo_uploaded: bool = False,
        spillage_detected: bool = False,
    ) -> DisputeCaseState:
        order = self.orders[order_id]
        telemetry = get_delivery_telemetry(self.store, order_id)
        risk = self.customer_risks[order.customer_id]
        photo = PhotoEvidence(
            photo_id=f"PHO-{ticket_id}" if photo_uploaded else None,
            uploaded=photo_uploaded,
            spillage_detected=spillage_detected,
        )
        ticket = Ticket(
            ticket_id=ticket_id,
            order_id=order_id,
            customer_id=order.customer_id,
            claim_type=claim_type,
            message=message,
            claimed_item_ids=claimed_item_ids or [],
            requested_amount_inr=requested_amount_inr,
            created_at=self._now(),
        )
        self.store.tickets[ticket_id] = ticket
        self.store.photos[ticket_id] = photo

        case = DisputeCaseState(
            ticket=ticket,
            order=order,
            telemetry=telemetry,
            photo=photo,
            customer_risk=risk,
            status="NEW",
            audit=AuditRecord(
                ticket_id=ticket_id,
                order_id=order_id,
                idempotency_key=f"{ticket_id}:SUBMITTED",
                final_status="NEW",
                entries=[
                    AuditEntry(
                        timestamp=self._now(),
                        actor="CUSTOMER",
                        event="TICKET_SUBMITTED",
                        details={"claim_type": claim_type.value, "message": message},
                    )
                ],
            ),
        )
        self.cases[ticket_id] = case
        self._log_bg(f"Ticket {ticket_id} raised for {order_id} ({claim_type.value}) by {order.customer_id}.")
        return self.run_agent(ticket_id)

    def submit_customer_proof(
        self,
        ticket_id: str,
        spillage_detected: bool = True,
        note: str = "Customer uploaded evidence photo.",
    ) -> DisputeCaseState:
        case = self.cases[ticket_id]
        case.photo = PhotoEvidence(
            photo_id=f"PHO-{ticket_id}-PROOF",
            uploaded=True,
            spillage_detected=spillage_detected,
        )
        self.store.photos[ticket_id] = case.photo
        self._append_audit(case, "CUSTOMER", "PROOF_UPLOADED", {"spillage_detected": spillage_detected, "note": note})
        self._log_bg(f"Customer uploaded proof for {ticket_id}; re-running investigator agent.")
        return self.run_agent(ticket_id)

    def run_agent(self, ticket_id: str) -> DisputeCaseState:
        self._sync_store()
        case = self.cases[ticket_id]
        report = self.agent.investigate(
            self.store,
            case.ticket,
            on_step=lambda line: self._log_bg(f"[{ticket_id}] {line}"),
        )

        case.agent_report = report
        case.decision = report.decision
        case.order = self.store.orders[case.ticket.order_id]
        case.telemetry = self.store.telemetry[case.ticket.order_id]
        case.photo = self.store.photos[ticket_id]
        case.customer_risk = self.store.customer_risks[case.ticket.customer_id]

        decision = report.decision
        self._append_audit(
            case,
            "INVESTIGATOR_AGENT",
            "AGENT_INVESTIGATION_COMPLETE",
            {
                "steps": len(report.steps),
                "ml_fraud_score": report.ml_risk.fraud_risk_score,
                "ml_risk_band": report.ml_risk.risk_band,
                "action": decision.action.value,
                "rules": decision.triggered_rules,
            },
        )

        if decision.action == ResolutionAction.ESCALATE_HITL:
            action_res = queue_hitl_review(self.store, decision, reviewer_note=report.ai_triage.hitl_brief)
            case.last_action = action_res
            case.status = "AWAITING_HITL"
            case.audit.idempotency_key = decision.idempotency_key
            case.audit.final_status = "AWAITING_HITL"
            self._append_audit(case, "GUARDRAIL", "PAUSED_AWAITING_HITL", {"idempotency_key": decision.idempotency_key})
        elif decision.action == ResolutionAction.REQUEST_PROOF:
            action_res = request_customer_proof(
                self.store,
                ticket_id=ticket_id,
                order_id=case.order.order_id,
                prompt_message=decision.customer_explanation,
                idempotency_key=decision.idempotency_key,
            )
            case.last_action = action_res
            case.status = "AWAITING_PROOF"
            case.audit.idempotency_key = decision.idempotency_key
            case.audit.final_status = "AWAITING_PROOF"
            self._append_audit(case, "GUARDRAIL", "REQUESTED_PROOF", {"idempotency_key": decision.idempotency_key})
        elif decision.action in (ResolutionAction.AUTO_APPROVE, ResolutionAction.PARTIAL_REFUND):
            action_res = issue_refund(
                self.store,
                ticket_id=ticket_id,
                order_id=case.order.order_id,
                amount_inr=decision.refund_amount_inr,
                idempotency_key=decision.idempotency_key,
                reason=decision.customer_explanation,
            )
            case.last_action = action_res
            case.status = "RESOLVED"
            case.audit.idempotency_key = decision.idempotency_key
            case.audit.final_status = "RESOLVED"
            if not action_res.is_replay:
                self._record_refund_on_risk(case.customer_risk.entity_id, decision.refund_amount_inr)
            self._append_audit(
                case,
                "GUARDRAIL",
                "REFUND_ISSUED",
                {"amount_inr": decision.refund_amount_inr, "ref_id": action_res.reference_id},
            )
        else:
            case.status = "RESOLVED"
            case.audit.idempotency_key = decision.idempotency_key
            case.audit.final_status = "DENIED"
            self._append_audit(case, "GUARDRAIL", "CLAIM_DENIED", {"reason": decision.customer_explanation})

        self.agent_decision_seq += 1
        self.last_agent_decision = (
            f"Agent Decision ({ticket_id}): {decision.action.value} — INR {decision.refund_amount_inr:.2f}"
        )
        self.completed_actions_count += 1
        self.last_completed_action = f"Ticket {ticket_id} -> {decision.action.value}"
        self.save()
        return case

    def resolve_hitl(
        self,
        ticket_id: str,
        outcome: Literal["APPROVE", "ADJUST", "REJECT"],
        final_amount_inr: NonNegativeFloat,
        fault_tag: FaultTag,
        reviewer_note: str,
    ) -> DisputeCaseState:
        case = self.cases[ticket_id]
        case.hitl_note = reviewer_note
        if case.decision:
            case.decision.fault.primary_fault = fault_tag

        if outcome in ("APPROVE", "ADJUST") and final_amount_inr > 0:
            idem_key = build_idempotency_key(ticket_id, ResolutionAction.AUTO_APPROVE, float(final_amount_inr))
            action_res = issue_refund(
                self.store,
                ticket_id=ticket_id,
                order_id=case.order.order_id,
                amount_inr=float(final_amount_inr),
                idempotency_key=idem_key,
                reason=f"Zomato HITL {outcome}: {reviewer_note}",
            )
            case.last_action = action_res
            case.audit.idempotency_key = idem_key
            case.status = "RESOLVED"
            case.audit.final_status = "RESOLVED"
            if not action_res.is_replay:
                self._record_refund_on_risk(case.customer_risk.entity_id, float(final_amount_inr))
            self._append_audit(
                case,
                "HITL_REVIEWER",
                f"HITL_{outcome}",
                {"final_amount_inr": float(final_amount_inr), "ref_id": action_res.reference_id},
            )
        else:
            case.status = "RESOLVED"
            case.audit.final_status = "REJECTED_BY_HITL"
            self._append_audit(
                case,
                "HITL_REVIEWER",
                "HITL_REJECT",
                {"fault_tag": fault_tag.value, "note": reviewer_note},
            )

        self.completed_actions_count += 1
        self.last_completed_action = f"HITL {outcome} on {ticket_id}"
        self.save()
        return case

    def add_partner_note(self, ticket_id: str, role: Literal["RESTAURANT", "RIDER"], note: str) -> DisputeCaseState:
        case = self.cases[ticket_id]
        if role == "RESTAURANT":
            case.restaurant_note = note
        else:
            case.rider_note = note
            case.telemetry.rider_note = note
        self._append_audit(case, role, f"{role}_NOTE_ADDED", {"note": note})
        self.completed_actions_count += 1
        self.last_completed_action = f"{role} note saved on {ticket_id}"
        self.save()
        return case