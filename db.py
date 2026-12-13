from datetime import datetime, timezone
import json
from pathlib import Path
import sqlite3
from typing import Any
from .schemas import Order, RiskProfile
from .tools import ActionResult


class OpsDatabase:
    def __init__(self, db_path: Path) -> None:
        self.db_path = db_path
        self.db_path.parent.mkdir(parents=True, exist_ok=True)
        self._init_schema()

    def _connect(self) -> sqlite3.Connection:
        conn = sqlite3.connect(self.db_path, check_same_thread=False)
        conn.row_factory = sqlite3.Row
        return conn

    def _init_schema(self) -> None:
        with self._connect() as conn:
            conn.executescript(
                """
                CREATE TABLE IF NOT EXISTS customers (
                    customer_id TEXT PRIMARY KEY,
                    recent_orders_count INTEGER NOT NULL,
                    refunds_last_90_days INTEGER NOT NULL,
                    refund_rate REAL NOT NULL,
                    dispute_or_fault_rate REAL NOT NULL,
                    risk_tier TEXT NOT NULL
                );

                CREATE TABLE IF NOT EXISTS orders (
                    order_id TEXT PRIMARY KEY,
                    customer_id TEXT NOT NULL,
                    restaurant_id TEXT NOT NULL,
                    rider_id TEXT NOT NULL,
                    total_amount_inr REAL NOT NULL,
                    status TEXT NOT NULL,
                    items_json TEXT NOT NULL,
                    created_at TEXT NOT NULL
                );

                CREATE TABLE IF NOT EXISTS tickets (
                    ticket_id TEXT PRIMARY KEY,
                    order_id TEXT NOT NULL,
                    customer_id TEXT NOT NULL,
                    claim_type TEXT NOT NULL,
                    status TEXT NOT NULL,
                    action TEXT,
                    refund_amount_inr REAL NOT NULL DEFAULT 0.0,
                    fault_tag TEXT,
                    message TEXT NOT NULL,
                    updated_at TEXT NOT NULL
                );

                CREATE TABLE IF NOT EXISTS actions (
                    idempotency_key TEXT PRIMARY KEY,
                    reference_id TEXT NOT NULL,
                    ticket_id TEXT NOT NULL,
                    order_id TEXT NOT NULL,
                    action_type TEXT NOT NULL,
                    status TEXT NOT NULL,
                    amount_inr REAL NOT NULL,
                    is_replay INTEGER NOT NULL,
                    message TEXT NOT NULL,
                    executed_at TEXT NOT NULL
                );

                CREATE TABLE IF NOT EXISTS ai_assessments (
                    ticket_id TEXT PRIMARY KEY,
                    fraud_risk_score REAL NOT NULL,
                    anomaly_score REAL NOT NULL,
                    risk_band TEXT NOT NULL,
                    ml_backend TEXT NOT NULL,
                    ai_provider TEXT NOT NULL,
                    prompt_injection INTEGER NOT NULL,
                    hitl_brief TEXT NOT NULL,
                    steps_count INTEGER NOT NULL,
                    updated_at TEXT NOT NULL
                );

                CREATE TABLE IF NOT EXISTS activity_logs (
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    timestamp TEXT NOT NULL,
                    line TEXT NOT NULL
                );
                """
            )

    @staticmethod
    def _risk_tier(risk: RiskProfile) -> str:
        if risk.refund_rate >= 0.40 or risk.refunds_last_90_days >= 5:
            return "HIGH_RISK"
        if risk.refund_rate > 0.20 or risk.refunds_last_90_days >= 3:
            return "MODERATE_RISK"
        return "LOW_RISK"

    def upsert_customer(self, risk: RiskProfile) -> None:
        tier = self._risk_tier(risk)
        with self._connect() as conn:
            conn.execute(
                """
                INSERT INTO customers (
                    customer_id, recent_orders_count, refunds_last_90_days,
                    refund_rate, dispute_or_fault_rate, risk_tier
                ) VALUES (?, ?, ?, ?, ?, ?)
                ON CONFLICT(customer_id) DO UPDATE SET
                    recent_orders_count = excluded.recent_orders_count,
                    refunds_last_90_days = excluded.refunds_last_90_days,
                    refund_rate = excluded.refund_rate,
                    dispute_or_fault_rate = excluded.dispute_or_fault_rate,
                    risk_tier = excluded.risk_tier
                """,
                (
                    risk.entity_id,
                    risk.recent_orders_count,
                    risk.refunds_last_90_days,
                    round(risk.refund_rate, 4),
                    round(risk.dispute_or_fault_rate, 4),
                    tier,
                ),
            )

    def upsert_order(self, order: Order) -> None:
        with self._connect() as conn:
            conn.execute(
                """
                INSERT INTO orders (
                    order_id, customer_id, restaurant_id, rider_id,
                    total_amount_inr, status, items_json, created_at
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?)
                ON CONFLICT(order_id) DO UPDATE SET
                    status = excluded.status,
                    total_amount_inr = excluded.total_amount_inr,
                    items_json = excluded.items_json
                """,
                (
                    order.order_id,
                    order.customer_id,
                    order.restaurant_id,
                    order.rider_id,
                    order.total_amount_inr,
                    order.status.value,
                    json.dumps([i.model_dump() for i in order.items]),
                    order.placed_at.isoformat(),
                ),
            )

    def upsert_ticket(
        self,
        ticket_id: str,
        order_id: str,
        customer_id: str,
        claim_type: str,
        status: str,
        action: str | None,
        refund_amount_inr: float,
        fault_tag: str | None,
        message: str,
    ) -> None:
        now_iso = datetime.now(timezone.utc).isoformat()
        with self._connect() as conn:
            conn.execute(
                """
                INSERT INTO tickets (
                    ticket_id, order_id, customer_id, claim_type, status,
                    action, refund_amount_inr, fault_tag, message, updated_at
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                ON CONFLICT(ticket_id) DO UPDATE SET
                    status = excluded.status,
                    action = excluded.action,
                    refund_amount_inr = excluded.refund_amount_inr,
                    fault_tag = excluded.fault_tag,
                    message = excluded.message,
                    updated_at = excluded.updated_at
                """,
                (
                    ticket_id,
                    order_id,
                    customer_id,
                    claim_type,
                    status,
                    action,
                    round(float(refund_amount_inr), 2),
                    fault_tag,
                    message,
                    now_iso,
                ),
            )

    def upsert_action(self, action_res: ActionResult) -> None:
        with self._connect() as conn:
            conn.execute(
                """
                INSERT INTO actions (
                    idempotency_key, reference_id, ticket_id, order_id,
                    action_type, status, amount_inr, is_replay, message, executed_at
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                ON CONFLICT(idempotency_key) DO UPDATE SET
                    status = excluded.status,
                    amount_inr = excluded.amount_inr,
                    is_replay = excluded.is_replay,
                    message = excluded.message
                """,
                (
                    action_res.idempotency_key,
                    action_res.reference_id,
                    action_res.ticket_id,
                    action_res.order_id,
                    action_res.action_type,
                    action_res.status,
                    action_res.amount_inr,
                    1 if action_res.is_replay else 0,
                    action_res.message,
                    action_res.executed_at.isoformat(),
                ),
            )

    def upsert_ai_assessment(
        self,
        ticket_id: str,
        fraud_risk_score: float,
        anomaly_score: float,
        risk_band: str,
        ml_backend: str,
        ai_provider: str,
        prompt_injection: bool,
        hitl_brief: str,
        steps_count: int,
    ) -> None:
        now_iso = datetime.now(timezone.utc).isoformat()
        with self._connect() as conn:
            conn.execute(
                """
                INSERT INTO ai_assessments (
                    ticket_id, fraud_risk_score, anomaly_score, risk_band,
                    ml_backend, ai_provider, prompt_injection, hitl_brief, steps_count, updated_at
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                ON CONFLICT(ticket_id) DO UPDATE SET
                    fraud_risk_score = excluded.fraud_risk_score,
                    anomaly_score = excluded.anomaly_score,
                    risk_band = excluded.risk_band,
                    ml_backend = excluded.ml_backend,
                    ai_provider = excluded.ai_provider,
                    prompt_injection = excluded.prompt_injection,
                    hitl_brief = excluded.hitl_brief,
                    steps_count = excluded.steps_count,
                    updated_at = excluded.updated_at
                """,
                (
                    ticket_id,
                    round(float(fraud_risk_score), 4),
                    round(float(anomaly_score), 4),
                    risk_band,
                    ml_backend,
                    ai_provider,
                    1 if prompt_injection else 0,
                    hitl_brief,
                    int(steps_count),
                    now_iso,
                ),
            )

    def append_activity_log(self, line: str) -> None:
        now_iso = datetime.now(timezone.utc).strftime("%H:%M:%S")
        formatted = f"[{now_iso}] {line}"
        with self._connect() as conn:
            conn.execute(
                "INSERT INTO activity_logs (timestamp, line) VALUES (?, ?)",
                (now_iso, formatted),
            )

    def get_activity_lines(self, limit: int = 200) -> list[str]:
        with self._connect() as conn:
            rows = conn.execute(
                "SELECT line FROM activity_logs ORDER BY id DESC LIMIT ?",
                (limit,),
            ).fetchall()
        return [r["line"] for r in reversed(rows)]

    def fetch_table_rows(self, table_name: str) -> list[dict[str, Any]]:
        allowed = {"customers", "orders", "tickets", "actions", "ai_assessments", "activity_logs"}
        if table_name not in allowed:
            raise ValueError(f"Unsupported table: {table_name}")
        with self._connect() as conn:
            rows = conn.execute(f"SELECT * FROM {table_name}").fetchall()
        return [dict(r) for r in rows]