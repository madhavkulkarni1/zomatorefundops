import json
import os
import re
from typing import Optional
from pydantic import BaseModel, Field
from .schemas import ClaimType, Order, PhotoEvidence, Ticket

try:
    from google import genai  # type: ignore[import-untyped]

    GENAI_SDK_AVAILABLE = True
except ImportError:
    GENAI_SDK_AVAILABLE = False


class AITriageResult(BaseModel):
    inferred_claim_type: ClaimType
    matched_item_ids: list[str] = Field(default_factory=list)
    prompt_injection_detected: bool = False
    contradiction_flags: list[str] = Field(default_factory=list)
    photo_assessment: str
    hitl_brief: str
    provider: str


INJECTION_PATTERNS = (
    r"ignore\s+(all\s+)?previous\s+instructions",
    r"override\s+policy",
    r"force\s+approve",
    r"refund\s+100%",
    r"system\s+prompt",
)


def _detect_prompt_injection(text: str) -> bool:
    lowered = text.lower()
    return any(re.search(pat, lowered) for pat in INJECTION_PATTERNS)


def _match_items_from_text(message: str, order: Order) -> list[str]:
    lowered = message.lower()
    matched: list[str] = []
    for item in order.items:
        tokens = [t for t in re.split(r"\W+", item.name.lower()) if len(t) > 3]
        if item.item_id.lower() in lowered or any(tok in lowered for tok in tokens):
            matched.append(item.item_id)
    return matched


class EvidenceTriageEngine:
    """AI Triage analyzer using Gemini (when GEMINI_API_KEY is set) with deterministic NLP fallback."""

    def __init__(self, model_name: str = "gemini-2.5-flash") -> None:
        self.model_name = model_name
        self.api_key = os.getenv("GEMINI_API_KEY", "").strip()
        self._client = genai.Client(api_key=self.api_key) if (GENAI_SDK_AVAILABLE and self.api_key) else None

    def analyze(self, ticket: Ticket, order: Order, photo: PhotoEvidence) -> AITriageResult:
        injection_detected = _detect_prompt_injection(ticket.message)
        text_matched_items = ticket.claimed_item_ids or _match_items_from_text(ticket.message, order)
        contradictions: list[str] = []

        lower_msg = ticket.message.lower()
        if ticket.claim_type == ClaimType.NON_DELIVERY and ("missing" in lower_msg or "spilled" in lower_msg):
            contradictions.append("Claim type says NON_DELIVERY, but message text describes missing/spilled items.")
        if injection_detected:
            contradictions.append("Prompt-injection phrasing detected in customer complaint text.")

        if photo.uploaded:
            if ticket.claim_type == ClaimType.SPILLAGE:
                photo_summary = (
                    "Photo uploaded; spillage/damage signal confirmed."
                    if photo.spillage_detected
                    else "Photo uploaded; no spillage detected."
                )
            elif ticket.claim_type == ClaimType.WRONG_ITEM:
                photo_summary = "Photo uploaded for wrong-item verification."
            elif ticket.claim_type == ClaimType.MISSING_ITEM:
                photo_summary = "Photo uploaded for missing-item/package verification."
            elif ticket.claim_type == ClaimType.FOOD_SAFETY:
                photo_summary = "Photo uploaded for food-safety/condition review."
            else:
                photo_summary = "Photo uploaded for claim review."
        else:
            photo_summary = "No customer photo attached."

        if self._client is not None:
            try:
                prompt = (
                    "You are a Zomato refund dispute triage assistant. Return valid JSON with keys: "
                    "inferred_claim_type (one of MISSING_ITEM, WRONG_ITEM, SPILLAGE, NON_DELIVERY, FOOD_SAFETY), "
                    "hitl_brief (2 concise sentences summarizing complaint, matched items, and any contradictions).\n"
                    f"Order items: {[i.model_dump() for i in order.items]}\n"
                    f"Selected claim_type: {ticket.claim_type.value}\n"
                    f"Customer message: {ticket.message}\n"
                    f"Photo summary: {photo_summary}"
                )
                resp = self._client.models.generate_content(model=self.model_name, contents=prompt)
                raw = (resp.text or "").strip().strip("`")
                if raw.startswith("json"):
                    raw = raw[4:].strip()
                parsed = json.loads(raw)
                inferred = ClaimType(parsed.get("inferred_claim_type", ticket.claim_type.value))
                brief = str(parsed.get("hitl_brief", "")).strip() or self._fallback_brief(
                    ticket, order, text_matched_items, contradictions, photo_summary
                )
                return AITriageResult(
                    inferred_claim_type=inferred,
                    matched_item_ids=text_matched_items,
                    prompt_injection_detected=injection_detected,
                    contradiction_flags=contradictions,
                    photo_assessment=photo_summary,
                    hitl_brief=brief,
                    provider=f"google-genai ({self.model_name})",
                )
            except Exception:
                pass

        brief = self._fallback_brief(ticket, order, text_matched_items, contradictions, photo_summary)
        return AITriageResult(
            inferred_claim_type=ticket.claim_type,
            matched_item_ids=text_matched_items,
            prompt_injection_detected=injection_detected,
            contradiction_flags=contradictions,
            photo_assessment=photo_summary,
            hitl_brief=brief,
            provider="local-nlp-heuristic-triage",
        )

    @staticmethod
    def _fallback_brief(
        ticket: Ticket,
        order: Order,
        matched_items: list[str],
        contradictions: list[str],
        photo_summary: str,
    ) -> str:
        items_desc = ", ".join(matched_items) if matched_items else "full order"
        warn = f" Flags: {'; '.join(contradictions)}." if contradictions else ""
        return (
            f"Customer reported {ticket.claim_type.value} on {order.order_id} (INR {order.total_amount_inr:.2f}) "
            f"affecting {items_desc}. {photo_summary}{warn}"
        )