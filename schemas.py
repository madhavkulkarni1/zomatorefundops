from datetime import datetime
from enum import Enum
from typing import Literal, Optional
from pydantic import BaseModel, Field, NonNegativeFloat


class ClaimType(str, Enum):
    MISSING_ITEM = "MISSING_ITEM"
    WRONG_ITEM = "WRONG_ITEM"
    SPILLAGE = "SPILLAGE"
    NON_DELIVERY = "NON_DELIVERY"
    FOOD_SAFETY = "FOOD_SAFETY"
    LATE_CANCEL = "LATE_CANCEL"


class OrderStatus(str, Enum):
    PLACED = "PLACED"
    PREPARING = "PREPARING"
    READY = "READY"
    PICKED_UP = "PICKED_UP"
    DELIVERED = "DELIVERED"
    CANCELLED = "CANCELLED"


class FaultTag(str, Enum):
    RESTAURANT_FAULT = "RESTAURANT_FAULT"
    RIDER_FAULT = "RIDER_FAULT"
    CUSTOMER_FAULT = "CUSTOMER_FAULT"
    PLATFORM_FAULT = "PLATFORM_FAULT"


class ResolutionAction(str, Enum):
    AUTO_APPROVE = "AUTO_APPROVE"
    PARTIAL_REFUND = "PARTIAL_REFUND"
    REQUEST_PROOF = "REQUEST_PROOF"
    AUTO_DENY = "AUTO_DENY"
    ESCALATE_HITL = "ESCALATE_HITL"


class OrderItem(BaseModel):
    item_id: str
    name: str
    quantity: int = Field(ge=1)
    unit_price_inr: NonNegativeFloat


class Order(BaseModel):
    order_id: str
    customer_id: str
    restaurant_id: str
    rider_id: str
    items: list[OrderItem]
    total_amount_inr: NonNegativeFloat
    status: OrderStatus
    placed_at: datetime
    prepared_at: Optional[datetime] = None
    picked_up_at: Optional[datetime] = None
    delivered_at: Optional[datetime] = None


class DeliveryTelemetry(BaseModel):
    order_id: str
    rider_id: str
    drop_distance_meters: NonNegativeFloat
    otp_verified: bool = False
    delivery_photo_present: bool = False
    call_attempts: int = Field(ge=0)
    rider_note: Optional[str] = None


class PhotoEvidence(BaseModel):
    photo_id: Optional[str] = None
    uploaded: bool = False
    spillage_detected: bool = False
    wrong_item_detected: bool = False
    stock_or_unverified: bool = False


class RiskProfile(BaseModel):
    entity_id: str
    entity_type: Literal["CUSTOMER", "RESTAURANT", "RIDER"]
    recent_orders_count: int = Field(ge=0)
    refunds_last_90_days: int = Field(ge=0)
    refund_rate: float = Field(ge=0.0, le=1.0)
    dispute_or_fault_rate: float = Field(ge=0.0, le=1.0)


class Ticket(BaseModel):
    ticket_id: str
    order_id: str
    customer_id: str
    claim_type: ClaimType
    message: str
    claimed_item_ids: list[str] = Field(default_factory=list)
    requested_amount_inr: Optional[NonNegativeFloat] = None
    created_at: datetime


class FaultAttribution(BaseModel):
    primary_fault: FaultTag
    secondary_fault: Optional[FaultTag] = None
    rationale: str


class PolicyDecision(BaseModel):
    ticket_id: str
    order_id: str
    action: ResolutionAction
    refund_amount_inr: NonNegativeFloat = 0.0
    credit_amount_inr: NonNegativeFloat = 0.0
    fault: FaultAttribution
    triggered_rules: list[str] = Field(default_factory=list)
    hitl_reasons: list[str] = Field(default_factory=list)
    idempotency_key: str
    customer_explanation: str


class AuditEntry(BaseModel):
    timestamp: datetime
    actor: str
    event: str
    details: dict[str, object] = Field(default_factory=dict)


class AuditRecord(BaseModel):
    ticket_id: str
    order_id: str
    idempotency_key: str
    final_status: str
    entries: list[AuditEntry] = Field(default_factory=list)