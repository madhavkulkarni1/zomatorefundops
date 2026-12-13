from pathlib import Path
import sys
import time
import streamlit as st
import streamlit.components.v1 as components

PACKAGE_PARENT = str(Path(__file__).resolve().parent.parent)
if PACKAGE_PARENT not in sys.path:
    sys.path.insert(0, PACKAGE_PARENT)

from zomato_refund_ops.schemas import ClaimType, FaultTag  # noqa: E402
from zomato_refund_ops.workflow import RESTAURANT_CATALOG, DisputeWorkflowEngine  # noqa: E402

st.set_page_config(page_title="Zomato Support & Dispute Ops", layout="wide")


@st.cache_resource
def get_engine() -> DisputeWorkflowEngine:
    return DisputeWorkflowEngine()


engine = get_engine()

if "cart" not in st.session_state:
    st.session_state.cart = {}
if "shown_decision_seq" not in st.session_state:
    st.session_state.shown_decision_seq = engine.agent_decision_seq
if "decision_toast_until" not in st.session_state:
    st.session_state.decision_toast_until = 0.0

if engine.agent_decision_seq > st.session_state.shown_decision_seq and engine.last_agent_decision:
    st.session_state.shown_decision_seq = engine.agent_decision_seq
    st.session_state.decision_toast_until = time.time() + 5.0

remaining_sec = max(0.0, st.session_state.decision_toast_until - time.time())
show_top_left_decision = bool(engine.last_agent_decision) and remaining_sec > 0.0

# Minimalist styling
st.markdown(
    """
    <style>
    .block-container {
        padding-top: 2.2rem;
        padding-bottom: 2.5rem;
        max-width: 1080px;
    }
    .role-badge {
        display: inline-block;
        padding: 4px 12px;
        border-radius: 999px;
        font-size: 0.78rem;
        font-weight: 600;
        letter-spacing: 0.03em;
        background: rgba(226, 55, 68, 0.12);
        color: #e23744;
        border: 1px solid rgba(226, 55, 68, 0.35);
        margin-bottom: 0.4rem;
    }
    .minimal-card {
        border: 1px solid rgba(128, 128, 128, 0.22);
        border-radius: 12px;
        padding: 1rem 1.2rem;
        margin-bottom: 0.9rem;
        background: rgba(255, 255, 255, 0.02);
    }
    .agent-decision-topleft {
        position: fixed;
        top: 3.5rem;
        left: 1rem;
        z-index: 1000;
        max-width: 360px;
        background: #10241a;
        border: 1px solid #2e7d5b;
        border-left: 4px solid #22c55e;
        border-radius: 10px;
        padding: 10px 14px;
        color: #ecfdf5;
        font-size: 0.84rem;
        box-shadow: 0 8px 20px rgba(0, 0, 0, 0.28);
    }
    </style>
    """,
    unsafe_allow_html=True,
)

# Top-left 5s agent decision popup (only shown to Zomato HITL)
if show_top_left_decision:
    st.markdown(
        f"""
        <div id="agent-decision-banner" class="agent-decision-topleft">
            <strong>Agent Decision</strong><br/>
            {engine.last_agent_decision}
        </div>
        """,
        unsafe_allow_html=True,
    )
    delay_ms = int(remaining_sec * 1000)
    components.html(
        f"""
        <script>
        setTimeout(function() {{
            const doc = window.parent.document;
            const el = doc.getElementById("agent-decision-banner");
            if (el) el.style.display = "none";
        }}, {delay_ms});
        </script>
        """,
        height=0,
        width=0,
    )

# Sidebar: Role Switcher & Scoped Context
st.sidebar.markdown("### Workspace")
pov = st.sidebar.radio("Role", ["Customer", "Zomato HITL", "Restaurant", "Rider"])

# Scope visible tickets by active POV
all_cases = list(engine.cases.values())
selected_cust = None
selected_rest = None

if pov == "Customer":
    cust_ids = sorted(engine.customer_risks.keys())
    selected_cust = st.sidebar.selectbox("Signed in as", cust_ids, index=0)
    visible_cases = [c for c in all_cases if c.ticket.customer_id == selected_cust]
elif pov == "Restaurant":
    rest_ids = list(RESTAURANT_CATALOG.keys())
    selected_rest = st.sidebar.selectbox(
        "Restaurant",
        rest_ids,
        format_func=lambda rid: f"{RESTAURANT_CATALOG[rid]['name']} ({rid})",
    )
    visible_cases = [c for c in all_cases if c.order.restaurant_id == selected_rest]
elif pov == "Rider":
    visible_cases = all_cases
else:
    visible_cases = all_cases

case = None
if visible_cases:
    ticket_map = {f"{c.ticket.ticket_id} · {c.status}": c.ticket.ticket_id for c in visible_cases}
    labels = list(ticket_map.keys())
    chosen_label = st.sidebar.selectbox("Active Ticket", labels, index=len(labels) - 1)
    case = engine.cases[ticket_map[chosen_label]]
    st.sidebar.caption(f"Order `{case.order.order_id}` · Status `{case.status}`")
else:
    st.sidebar.caption("No tickets in this view.")

# Header
st.markdown(f'<div class="role-badge">{pov.upper()} PORTAL</div>', unsafe_allow_html=True)

# ==============================================================================
# 1. CUSTOMER POV (Strictly consumer-authorized data only)
# ==============================================================================
if pov == "Customer":
    st.title("Order & Support")
    tab_order, tab_help = st.tabs(["Order Food", "Help & Tickets"])

    with tab_order:
        rest_ids = list(RESTAURANT_CATALOG.keys())
        order_rest = st.selectbox(
            "Restaurant",
            rest_ids,
            format_func=lambda rid: f"{RESTAURANT_CATALOG[rid]['name']} · {RESTAURANT_CATALOG[rid]['cuisine']}",
        )
        menu_items = RESTAURANT_CATALOG[order_rest]["items"]  # type: ignore[index]
        cols = st.columns(len(menu_items))
        cart_total = 0.0
        for idx, dish in enumerate(menu_items):
            item_id = str(dish["item_id"])
            dish_name = str(dish["name"])
            dish_price = float(dish["unit_price_inr"])
            curr_qty = int(st.session_state.cart.get(item_id, 0))
            cart_total += dish_price * curr_qty
            with cols[idx]:
                st.markdown(f"**{dish_name}**")
                st.caption(f"₹{dish_price:.0f} · Qty: {curr_qty}")
                b1, b2 = st.columns(2)
                with b1:
                    if st.button("＋", key=f"add_{order_rest}_{item_id}", use_container_width=True):
                        st.session_state.cart[item_id] = curr_qty + 1
                        engine.record_completed_action(f"Added {dish_name}")
                        st.rerun()
                with b2:
                    if st.button("－", key=f"rem_{order_rest}_{item_id}", use_container_width=True):
                        if curr_qty > 0:
                            if curr_qty == 1:
                                st.session_state.cart.pop(item_id, None)
                            else:
                                st.session_state.cart[item_id] = curr_qty - 1
                            engine.record_completed_action(f"Removed {dish_name}")
                            st.rerun()

        st.markdown("---")
        c_tot, c_btn = st.columns([2, 1])
        with c_tot:
            st.write(f"**Cart Total:** ₹{cart_total:.2f}")
        with c_btn:
            if st.button("Place Instant Order", type="primary", use_container_width=True):
                try:
                    placed = engine.place_instant_order(
                        customer_id=str(selected_cust),
                        restaurant_id=order_rest,
                        selected_quantities=dict(st.session_state.cart),
                        skip_delivery_wait=True,
                    )
                    st.session_state.cart = {}
                    st.success(f"Order {placed.order_id} delivered (₹{placed.total_amount_inr:.2f}).")
                    st.rerun()
                except ValueError as exc:
                    st.error(str(exc))

    with tab_help:
        cust_orders = [o for o in engine.orders.values() if o.customer_id == selected_cust]
        if not cust_orders:
            st.info("Place an order first to raise a support request.")
        else:
            order_choices = {
                f"{o.order_id} · ₹{o.total_amount_inr:.0f} ({', '.join(i.name for i in o.items)})": o.order_id
                for o in cust_orders
            }
            chosen_order_label = st.selectbox("Select Your Order", list(order_choices.keys()), index=len(order_choices) - 1)
            target_order_id = order_choices[chosen_order_label]
            target_order = engine.orders[target_order_id]

            with st.form("customer_ticket_form"):
                new_tid = f"TCK-{9000 + len(engine.cases) + 1}"
                claim_type = st.selectbox("Issue Type", [c.value for c in ClaimType])
                item_map = {f"{i.name} (₹{i.unit_price_inr:.0f})": i.item_id for i in target_order.items}
                affected_labels = st.multiselect("Affected Items", list(item_map.keys()))
                photo_uploaded = st.checkbox("Attach Photo Proof", value=False)
                spillage = st.checkbox("Spillage Visible in Photo", value=False)
                message = st.text_area("Describe what went wrong", placeholder="Tell us what happened with your order...")
                submitted = st.form_submit_button("Submit Request", type="primary")
                if submitted:
                    created = engine.submit_ticket(
                        ticket_id=new_tid,
                        order_id=target_order_id,
                        claim_type=ClaimType(claim_type),
                        message=message or f"Reported {claim_type} issue.",
                        claimed_item_ids=[item_map[lbl] for lbl in affected_labels],
                        photo_uploaded=photo_uploaded,
                        spillage_detected=spillage,
                    )
                    st.success(f"Request {created.ticket.ticket_id} submitted.")
                    st.rerun()

        if case is not None and case.decision is not None:
            st.markdown("---")
            st.subheader("Your Latest Support Update")
            st.markdown(
                f"""
                <div class="minimal-card">
                    <strong>Ticket {case.ticket.ticket_id}</strong> · Order {case.order.order_id}<br/>
                    <span>Status: <strong>{case.status}</strong></span>
                </div>
                """,
                unsafe_allow_html=True,
            )
            st.info(case.decision.customer_explanation)
            if case.status == "AWAITING_PROOF":
                if st.button("Upload Photo Proof"):
                    engine.submit_customer_proof(case.ticket.ticket_id, spillage_detected=True)
                    st.rerun()
            elif case.audit.final_status == "DENIED":
                if st.button("Request Specialist Review"):
                    case.status = "AWAITING_HITL"
                    case.audit.final_status = "AWAITING_HITL"
                    engine.record_completed_action(f"Requested specialist review for {case.ticket.ticket_id}")
                    st.rerun()

# ==============================================================================
# 2. ZOMATO HITL POV (Full internal risk, AI triage, agent traces & DB)
# ==============================================================================
elif pov == "Zomato HITL":
    st.title("Dispute Operations & HITL")
    if case is None:
        st.info("No tickets available.")
    else:
        pending_count = sum(1 for c in all_cases if c.status == "AWAITING_HITL")
        m1, m2, m3, m4 = st.columns(4)
        m1.metric("Pending Queue", pending_count)
        m2.metric("Refund Rate (90d)", f"{case.customer_risk.refund_rate:.0%}")
        if case.agent_report:
            m3.metric("ML Fraud Risk", f"{case.agent_report.ml_risk.fraud_risk_score:.2f}", case.agent_report.ml_risk.risk_band)
            m4.metric("Anomaly Score", f"{case.agent_report.ml_risk.anomaly_score:.2f}")
        else:
            m3.metric("ML Fraud Risk", "N/A")
            m4.metric("Anomaly Score", "N/A")

        st.markdown("---")
        col_left, col_right = st.columns([1.2, 1])

        with col_left:
            st.subheader("Case Context")
            st.write(f"**Ticket:** `{case.ticket.ticket_id}` · **Order:** `{case.order.order_id}` (₹{case.order.total_amount_inr:.2f})")
            st.write(f"**Customer:** `{case.customer_risk.entity_id}` ({case.customer_risk.refunds_last_90_days}/{case.customer_risk.recent_orders_count} refunds)")
            st.write(f"**Claim:** `{case.ticket.claim_type.value}` — {case.ticket.message}")
            if case.agent_report:
                st.info(f"**AI Triage Brief:** {case.agent_report.ai_triage.hitl_brief}")
                if case.agent_report.ml_risk.top_drivers:
                    st.caption(f"Risk Drivers: `{', '.join(case.agent_report.ml_risk.top_drivers)}`")
            if case.restaurant_note:
                st.caption(f"Restaurant Note: {case.restaurant_note}")
            if case.rider_note:
                st.caption(f"Rider Note: {case.rider_note}")

        with col_right:
            st.subheader("Resolution")
            with st.form("hitl_resolve_form"):
                outcome = st.selectbox("Action", ["APPROVE", "ADJUST", "REJECT"])
                default_amt = float(case.decision.refund_amount_inr) if case.decision else 0.0
                final_amt = st.number_input("Refund Amount (₹)", min_value=0.0, value=default_amt, step=10.0)
                default_fault = case.decision.fault.primary_fault if case.decision else FaultTag.PLATFORM_FAULT
                fault_tag = st.selectbox(
                    "Fault Attribution",
                    [f.value for f in FaultTag],
                    index=[f.value for f in FaultTag].index(default_fault.value),
                )
                note = st.text_input("Internal Note", value=case.hitl_note or "Verified order telemetry and evidence.")
                if st.form_submit_button("Confirm Resolution", type="primary", use_container_width=True):
                    engine.resolve_hitl(
                        ticket_id=case.ticket.ticket_id,
                        outcome=outcome,  # type: ignore[arg-type]
                        final_amount_inr=final_amt,
                        fault_tag=FaultTag(fault_tag),
                        reviewer_note=note,
                    )
                    st.rerun()

        st.markdown("---")
        with st.expander("Database Records", expanded=False):
            main_table = st.selectbox(
                "Table",
                ["customers", "orders", "tickets", "ai_assessments", "actions"],
                key="hitl_db_table",
            )
            st.dataframe(engine.db.fetch_table_rows(main_table), use_container_width=True)

        # Sidebar internal observability (authorized for Zomato HITL only)
        st.sidebar.markdown("---")
        with st.sidebar.expander("Agent Tool-Calling Trace", expanded=False):
            if case.agent_report is not None:
                trace_lines = [
                    f"#{s.step} {s.tool_called} -> {s.observation}"
                    for s in case.agent_report.steps
                ]
                st.text("\n".join(trace_lines))
            else:
                st.text("No trace recorded.")

        with st.sidebar.expander("Background Activity", expanded=False):
            st.text("\n".join(engine.activity_log) if engine.activity_log else "No activity logged.")

# ==============================================================================
# 3. RESTAURANT POV (Strictly kitchen items & packing notes for own orders)
# ==============================================================================
elif pov == "Restaurant":
    st.title("Kitchen & Packing Portal")
    if case is None:
        st.info("No dispute tickets for this restaurant.")
    else:
        st.write(f"**Order:** `{case.order.order_id}` · **Ticket:** `{case.ticket.ticket_id}` · **Claim:** `{case.ticket.claim_type.value}`")
        st.write(f"**Customer Report:** {case.ticket.message}")
        st.markdown("**Order Line Items**")
        for item in case.order.items:
            st.write(f"- {item.name} × {item.quantity}")

        with st.form("restaurant_note_form"):
            r_note = st.text_area("Kitchen / Packing Verification Note", value=case.restaurant_note or "")
            if st.form_submit_button("Submit Kitchen Note", type="primary"):
                engine.add_partner_note(case.ticket.ticket_id, "RESTAURANT", r_note)
                st.success("Kitchen note saved.")
                st.rerun()

# ==============================================================================
# 4. RIDER POV (Strictly delivery telemetry & drop-off confirmation)
# ==============================================================================
elif pov == "Rider":
    st.title("Delivery Partner Portal")
    if case is None:
        st.info("No active delivery disputes.")
    else:
        c1, c2, c3 = st.columns(3)
        c1.metric("Order", case.order.order_id)
        c2.metric("OTP Verified", "Yes" if case.telemetry.otp_verified else "No")
        c3.metric("Drop Distance", f"{case.telemetry.drop_distance_meters:.0f}m")

        st.write(f"**Issue Reported:** `{case.ticket.claim_type.value}`")
        with st.form("rider_note_form"):
            d_note = st.text_area("Drop-Off Confirmation Note", value=case.rider_note or case.telemetry.rider_note or "")
            if st.form_submit_button("Submit Drop-Off Note", type="primary"):
                engine.add_partner_note(case.ticket.ticket_id, "RIDER", d_note)
                st.success("Drop-off note saved.")
                st.rerun()