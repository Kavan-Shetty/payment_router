"""
streamlit_app.py
----------------
Self-contained Streamlit dashboard for the Payment Gateway Router.

Single command — no separate API server needed:
    streamlit run streamlit_app.py

The API server boots automatically in a background thread the first time
the app loads. st.cache_resource makes sure it only starts once.

Install deps:
    pip install streamlit plotly pandas
"""

import json
import time
import uuid
import threading
import urllib.request
import urllib.error
from collections import Counter

import pandas as pd
import streamlit as st

# ── Page config ───────────────────────────────────────────────────────────────
st.set_page_config(
    page_title="Payment Router",
    page_icon="⬡",
    layout="wide",
    initial_sidebar_state="expanded",
)

# ── Config ────────────────────────────────────────────────────────────────────
API_BASE   = "http://127.0.0.1:8000"
METHODS    = ["upi", "card", "netbanking"]
GW_COLOURS = {
    "razorpay": "#0EA5E9",
    "stripe":   "#6366F1",
    "cashfree": "#10B981",
    "payu":     "#F59E0B",
}


# ═══════════════════════════════════════════════════════════════════════════════
# AUTO-START: spin up the API server inside the same process, once.
# ═══════════════════════════════════════════════════════════════════════════════

@st.cache_resource(show_spinner="Starting API server…")
def _start_api_server():
    import sys, os
    sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))

    from db.models import init_db
    from api.server import create_server

    init_db()
    server = create_server(host="127.0.0.1", port=8000)
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()

    # Poll until the server accepts connections (max 4 s)
    for _ in range(20):
        try:
            urllib.request.urlopen(f"{API_BASE}/health", timeout=0.5)
            return server          # healthy
        except Exception:
            time.sleep(0.2)

    return server                  # return anyway; health badge will show status


_start_api_server()


# ═══════════════════════════════════════════════════════════════════════════════
# HTTP HELPERS
# ═══════════════════════════════════════════════════════════════════════════════

def api_get(path: str):
    try:
        with urllib.request.urlopen(f"{API_BASE}{path}", timeout=6) as r:
            return json.loads(r.read())
    except Exception:
        return None


def api_post(path: str, body: dict) -> tuple[int, dict]:
    data = json.dumps(body).encode()
    req  = urllib.request.Request(
        f"{API_BASE}{path}", data=data, method="POST",
        headers={"Content-Type": "application/json"},
    )
    try:
        with urllib.request.urlopen(req, timeout=12) as r:
            return r.status, json.loads(r.read())
    except urllib.error.HTTPError as e:
        try:    return e.code, json.loads(e.read())
        except: return e.code, {"error": str(e)}
    except Exception as e:
        return 0, {"error": str(e)}


# ═══════════════════════════════════════════════════════════════════════════════
# SIDEBAR
# ═══════════════════════════════════════════════════════════════════════════════

with st.sidebar:
    st.title("⬡ Payment Router")
    st.caption("Intelligent gateway routing engine")
    st.divider()

    health = api_get("/health")
    if health:
        st.success(f"API running · {health.get('transactions', 0)} transactions")
    else:
        st.error("API not responding")

    st.divider()
    auto_refresh = st.toggle("Auto-refresh dashboard", value=False)
    refresh_sec  = st.slider("Interval (s)", 2, 30, 5, disabled=not auto_refresh)
    st.divider()
    st.caption("All tabs use the embedded API.\nNo external server needed.")


# ═══════════════════════════════════════════════════════════════════════════════
# TABS
# ═══════════════════════════════════════════════════════════════════════════════

tab_dash, tab_sim, tab_inspect, tab_ctrl = st.tabs([
    "📊 Dashboard", "⚡ Simulate", "🔍 Decision Inspector", "⚙️ Controls",
])


# ═══════════════════════════════════════════════════════════════════════════════
# TAB 1 — DASHBOARD
# ═══════════════════════════════════════════════════════════════════════════════

with tab_dash:
    summary  = api_get("/metrics/gateways") or {}
    gw_stats = summary.get("gateways", {})

    total   = summary.get("total_transactions", 0)
    success = summary.get("success_count", 0)
    failed  = summary.get("failed_count", 0)
    fovers  = summary.get("failover_count", 0)
    rate    = summary.get("overall_success_rate", 0.0)

    k1, k2, k3, k4, k5 = st.columns(5)
    k1.metric("Total Payments",  f"{total:,}")
    k2.metric("Successful",      f"{success:,}",
              delta=f"{rate*100:.1f}%")
    k3.metric("Failed",          f"{failed:,}",
              delta=f"-{failed/max(total,1)*100:.1f}%",
              delta_color="inverse")
    k4.metric("Failovers",       f"{fovers:,}")
    k5.metric("Success Rate",    f"{rate*100:.1f}%")

    st.divider()

    if gw_stats:
        rows = [
            {
                "Gateway":        gw_id.capitalize(),
                "Success Rate %": round(s.get("success_rate", 0) * 100, 1),
                "P95 Latency ms": int(round(s.get("p95_latency_ms", 0))),
                "Avg Cost ₹":     round(s.get("avg_cost", 0), 2),
                "Samples":        s.get("sample_size", 0),
            }
            for gw_id, s in gw_stats.items()
        ]
        df_gw = pd.DataFrame(rows)

        col_tbl, col_pie = st.columns([3, 2])

        with col_tbl:
            st.subheader("Gateway Performance")
            st.dataframe(
                df_gw,
                use_container_width=True,
                hide_index=True,
                column_config={
                    "Success Rate %": st.column_config.ProgressColumn(
                        "Success Rate", min_value=0, max_value=100, format="%.1f%%"),
                    "P95 Latency ms": st.column_config.NumberColumn(
                        "P95 Latency", format="%d ms"),
                    "Avg Cost ₹": st.column_config.NumberColumn(
                        "Avg Cost", format="₹%.2f"),
                },
            )

        with col_pie:
            st.subheader("Routing Share")
            samples = {r["Gateway"]: r["Samples"] for r in rows}
            if any(v > 0 for v in samples.values()):
                try:
                    import plotly.express as px
                    fig = px.pie(
                        pd.DataFrame([{"Gateway": k, "Transactions": v}
                                      for k, v in samples.items()]),
                        values="Transactions", names="Gateway", hole=0.5,
                        color="Gateway",
                        color_discrete_map={g.capitalize(): c
                                            for g, c in GW_COLOURS.items()},
                    )
                    fig.update_layout(margin=dict(t=0,b=0,l=0,r=0), height=260)
                    st.plotly_chart(fig, use_container_width=True)
                except ImportError:
                    st.bar_chart(pd.DataFrame(
                        [{"Gateway": k, "Count": v} for k, v in samples.items()]
                    ).set_index("Gateway"))
            else:
                st.info("Simulate some payments to see routing share.")

        st.divider()
        ch1, ch2, ch3 = st.columns(3)
        idx = [r["Gateway"] for r in rows]
        with ch1:
            st.markdown("**Success Rate %**")
            st.bar_chart(pd.DataFrame({"Rate": [r["Success Rate %"] for r in rows]},
                                      index=idx), color="#10B981")
        with ch2:
            st.markdown("**P95 Latency (ms)**")
            st.bar_chart(pd.DataFrame({"ms": [r["P95 Latency ms"] for r in rows]},
                                      index=idx), color="#6366F1")
        with ch3:
            st.markdown("**Avg Cost (₹)**")
            st.bar_chart(pd.DataFrame({"₹": [r["Avg Cost ₹"] for r in rows]},
                                      index=idx), color="#F59E0B")

    st.divider()
    st.subheader("Recent Transactions")
    hist = st.session_state.get("tx_history", [])
    if hist:
        show_rows = [
            {
                "TX ID":    r.get("tx_id", "")[:12] + "…",
                "Method":   r.get("method", ""),
                "Amount":   r.get("amount", 0),
                "Gateway":  r.get("gateway_used", ""),
                "Status":   r.get("status", ""),
                "Latency":  r.get("latency_ms", 0),
                "Cost ₹":   r.get("cost", 0),
                "Failover": r.get("failover", False),
                "Attempts": r.get("attempt_no", 1),
            }
            for r in reversed(hist[-25:])
        ]
        st.dataframe(
            pd.DataFrame(show_rows),
            use_container_width=True,
            hide_index=True,
            column_config={
                "Amount":   st.column_config.NumberColumn(format="₹%.2f"),
                "Cost ₹":   st.column_config.NumberColumn(format="₹%.2f"),
                "Latency":  st.column_config.NumberColumn(format="%d ms"),
                "Failover": st.column_config.CheckboxColumn(),
            },
        )
    else:
        st.info("No transactions yet — go to ⚡ Simulate.")

    if auto_refresh:
        time.sleep(refresh_sec)
        st.rerun()


# ═══════════════════════════════════════════════════════════════════════════════
# TAB 2 — SIMULATE
# ═══════════════════════════════════════════════════════════════════════════════

with tab_sim:
    st.subheader("⚡ Simulate Payment")
    st.caption(
        "Fire payments through the routing engine. The router scores every "
        "eligible gateway using the active weights and picks the best one."
    )

    with st.form("sim_form", clear_on_submit=False):
        c1, c2, c3 = st.columns(3)
        amount      = c1.number_input("Amount (₹)", min_value=1.0, value=999.0, step=100.0)
        method      = c2.selectbox("Payment Method", METHODS)
        merchant_id = c3.text_input("Merchant ID", value="merchant_01")

        c4, c5 = st.columns(2)
        idem_key    = c4.text_input("Idempotency Key", value=str(uuid.uuid4()),
                                    help="Same key = cached result, no duplicate TX")
        batch_count = int(c5.number_input(
            "Batch size",
            min_value=1,
            value=10,
            step=1,
            key="sim_batch_size",
            help="Simulate N payments in one go",
        ))

        submitted = st.form_submit_button(
            "🚀 Simulate", use_container_width=True, type="primary"
        )

    if submitted:
        results = []
        errors  = []
        bar     = st.progress(0, text="Routing payments…")

        for i in range(int(batch_count)):
            key = idem_key if batch_count == 1 else f"{idem_key}-{i}"
            code, body = api_post("/payments/simulate", {
                "amount":          float(amount),
                "method":          method,
                "merchant_id":     merchant_id,
                "idempotency_key": key,
            })
            if code == 200:
                body["amount"] = float(amount)
                body["method"] = method
                results.append(body)
            else:
                errors.append(body.get("error", f"HTTP {code}"))
            bar.progress((i + 1) / int(batch_count),
                         text=f"Payment {i+1} of {int(batch_count)}…")

        bar.empty()

        if "tx_history" not in st.session_state:
            st.session_state.tx_history = []
        st.session_state.tx_history.extend(results)

        for e in errors:
            st.error(f"Error: {e}")

        if results:
            ok = sum(1 for r in results if r.get("status") == "success")
            ng = len(results) - ok
            if ng == 0:
                st.success(f"✅ All {ok} payments succeeded")
            elif ok > 0:
                st.warning(f"⚠️ {ok} succeeded · {ng} failed")
            else:
                st.error(f"❌ All {ng} payments failed")

            # ── Last payment detail ──────────────────────────────────────────
            last = results[-1]
            st.divider()
            st.subheader("Routing Decision — Last Payment")

            m1, m2, m3, m4, m5 = st.columns(5)
            m1.metric("Gateway",  last.get("gateway_used", "—").capitalize())
            m2.metric("Status",   last.get("status", "—").upper())
            m3.metric("Latency",  f"{last.get('latency_ms', 0)}ms")
            m4.metric("Cost",     f"₹{last.get('cost', 0):.2f}")
            m5.metric("Attempts", last.get("attempt_no", 1))

            st.markdown(f"**TX ID:** `{last.get('tx_id', '—')}`")
            st.info(f"💡 **Reason:** {last.get('reason', '—')}")

            if last.get("failover"):
                st.warning("⚠️ Routed via **failover** — primary gateway failed twice")
            if last.get("cached"):
                st.info("♻️ Returned from **idempotency cache** — no new attempt made")

            ranked = last.get("ranked_gateways", [])
            if ranked:
                st.markdown("**Gateway Scores**")
                df_rank = pd.DataFrame(ranked)
                df_rank["Gateway"] = df_rank["id"].str.capitalize()
                df_rank["Score"]   = df_rank["score"].round(4)
                st.dataframe(
                    df_rank[["Gateway", "Score"]],
                    use_container_width=True,
                    hide_index=True,
                    column_config={
                        "Score": st.column_config.ProgressColumn(
                            "Score (higher = better)",
                            min_value=0, max_value=1, format="%.4f",
                        )
                    },
                )

            # ── Batch summary ────────────────────────────────────────────────
            if int(batch_count) > 1:
                st.divider()
                st.subheader(f"Batch Summary — {len(results)} payments")
                b1, b2, b3, b4 = st.columns(4)
                avg_lat  = sum(r.get("latency_ms", 0) for r in results) / len(results)
                avg_cost = sum(r.get("cost", 0)       for r in results) / len(results)
                b1.metric("Success Rate", f"{ok/len(results)*100:.1f}%")
                b2.metric("Avg Latency",  f"{avg_lat:.0f}ms")
                b3.metric("Avg Cost",     f"₹{avg_cost:.2f}")
                b4.metric("Failovers",    sum(1 for r in results if r.get("failover")))

                gw_dist = Counter(r.get("gateway_used", "unknown") for r in results)
                st.dataframe(
                    pd.DataFrame([
                        {"Gateway": k.capitalize(), "Count": v,
                         "Share %": round(v / len(results) * 100, 1)}
                        for k, v in gw_dist.most_common()
                    ]),
                    use_container_width=True, hide_index=True,
                )


# ═══════════════════════════════════════════════════════════════════════════════
# TAB 3 — DECISION INSPECTOR
# ═══════════════════════════════════════════════════════════════════════════════

with tab_inspect:
    st.subheader("🔍 Routing Decision Inspector")
    st.caption(
        "Select a recent transaction or paste a TX ID to see every attempt, "
        "all gateway scores, and the exact reason the router chose that gateway."
    )

    hist = st.session_state.get("tx_history", [])

    # Dropdown of recent transactions
    if hist:
        recent = list(reversed(hist[-15:]))
        options_labels = ["— pick a transaction —"] + [
            f"{r['tx_id'][:14]}…  |  {r.get('method','')}  |  "
            f"{r.get('gateway_used','').capitalize()}  |  {r.get('status','')}"
            for r in recent
        ]
        options_ids = [""] + [r["tx_id"] for r in recent]
        picked = st.selectbox("Recent transactions (this session)",
                              range(len(options_labels)),
                              format_func=lambda i: options_labels[i])
        preselected = options_ids[picked]
    else:
        preselected = ""
        st.info("No session transactions yet — simulate some payments first.")

    manual = st.text_input("Or paste any TX ID", value="",
                           placeholder="xxxxxxxx-xxxx-xxxx-xxxx-xxxxxxxxxxxx")
    tx_id  = manual.strip() or preselected

    if tx_id:
        st.divider()
        col_tx, col_dec = st.columns(2)

        # ── Transaction + attempts ───────────────────────────────────────────
        with col_tx:
            st.markdown("#### Transaction & Attempts")
            tx_data = api_get(f"/payments/{tx_id}")
            if not tx_data:
                st.error("Transaction not found")
            else:
                tx   = tx_data.get("transaction", {})
                icon = "🟢" if tx.get("status") == "success" else "🔴"
                st.markdown(
                    f"{icon} **{tx.get('status','').upper()}** · "
                    f"{tx.get('method','').upper()} · ₹{tx.get('amount',0):.2f}"
                )
                st.markdown(f"**Gateway:** {(tx.get('selected_gateway') or '—').capitalize()}")
                st.markdown(f"**Latency:** {tx.get('latency_ms','—')}ms")
                if tx.get("error_code"):
                    st.markdown(f"**Error:** `{tx['error_code']}`")
                st.caption(f"Created: {tx.get('created_at','')[:19]}")

                attempts = tx_data.get("attempts", [])
                if attempts:
                    st.markdown("**All Attempts**")
                    df_att = pd.DataFrame(attempts)
                    cols   = [c for c in ["attempt_no","gateway_id","status",
                                          "latency_ms","response_code"]
                              if c in df_att.columns]
                    st.dataframe(
                        df_att[cols], use_container_width=True, hide_index=True,
                        column_config={
                            "attempt_no": st.column_config.NumberColumn("Attempt #"),
                            "latency_ms": st.column_config.NumberColumn(
                                "Latency", format="%d ms"),
                        },
                    )

        # ── Routing decision trace ───────────────────────────────────────────
        with col_dec:
            st.markdown("#### Routing Decision Trace")
            dec = api_get(f"/router/decision/{tx_id}")
            if not dec:
                st.error("Decision record not found")
            else:
                st.markdown("**Why this gateway?**")
                st.info(dec.get("chosen_reason", "—"))

                weights = dec.get("weights", {})
                if weights:
                    st.markdown("**Weights at decision time**")
                    st.dataframe(
                        pd.DataFrame([{"Dimension": k.capitalize(), "Weight": v}
                                      for k, v in weights.items()]),
                        use_container_width=True, hide_index=True,
                        column_config={
                            "Weight": st.column_config.ProgressColumn(
                                min_value=0, max_value=1, format="%.2f")
                        },
                    )

                ranked = dec.get("ranked_gateways", [])
                if ranked:
                    st.markdown("**All Gateway Scores**")
                    df_r = pd.DataFrame(ranked)
                    if "id" in df_r.columns:
                        df_r["Gateway"] = df_r["id"].str.capitalize()
                    if "score" in df_r.columns:
                        df_r["Score"] = df_r["score"].round(4)
                    display_cols = [c for c in ["Gateway","Score","breakdown"]
                                    if c in df_r.columns]
                    st.dataframe(
                        df_r[display_cols], use_container_width=True, hide_index=True,
                        column_config={
                            "Score": st.column_config.ProgressColumn(
                                "Score (higher = better)",
                                min_value=0, max_value=1, format="%.4f",
                            )
                        },
                    )

                    try:
                        import plotly.graph_objects as go
                        labels  = [r.get("id","").capitalize() for r in ranked]
                        scores  = [r.get("score", 0)           for r in ranked]
                        colours = [GW_COLOURS.get(r.get("id",""), "#888") for r in ranked]
                        fig = go.Figure(go.Bar(
                            x=labels, y=scores,
                            marker_color=colours,
                            text=[f"{s:.4f}" for s in scores],
                            textposition="outside",
                        ))
                        fig.update_layout(
                            yaxis_range=[0, 1.05],
                            yaxis_title="Score",
                            margin=dict(t=20,b=0,l=0,r=0),
                            height=260,
                        )
                        st.plotly_chart(fig, use_container_width=True)
                    except ImportError:
                        pass


# ═══════════════════════════════════════════════════════════════════════════════
# TAB 4 — CONTROLS
# ═══════════════════════════════════════════════════════════════════════════════

with tab_ctrl:
    left, right = st.columns(2)

    # ── Routing weights ───────────────────────────────────────────────────────
    with left:
        st.subheader("⚖️ Routing Weights")
        st.caption("Changes apply instantly — no server restart needed.")

        PRESETS = {
            "Balanced (default)": {"success": 0.50, "latency": 0.30, "cost": 0.20},
            "Reliability first":  {"success": 0.80, "latency": 0.10, "cost": 0.10},
            "Speed first":        {"success": 0.20, "latency": 0.70, "cost": 0.10},
            "Cost first":         {"success": 0.10, "latency": 0.10, "cost": 0.80},
        }

        chosen = st.selectbox("Quick preset", list(PRESETS.keys()))
        if st.button("Load preset", use_container_width=True):
            p = PRESETS[chosen]
            st.session_state["w_success"] = p["success"]
            st.session_state["w_latency"] = p["latency"]
            st.session_state["w_cost"]    = p["cost"]
            st.rerun()

        w_success = st.slider("Success Rate weight", 0.0, 1.0,
                              st.session_state.get("w_success", 0.50), 0.05,
                              key="w_success")
        w_latency = st.slider("Latency weight", 0.0, 1.0,
                              st.session_state.get("w_latency", 0.30), 0.05,
                              key="w_latency")
        w_cost    = st.slider("Cost weight", 0.0, 1.0,
                              st.session_state.get("w_cost", 0.20), 0.05,
                              key="w_cost")

        total_w = round(w_success + w_latency + w_cost, 4)
        if abs(total_w - 1.0) > 0.01:
            st.warning(f"⚠️ Sum = **{total_w}** — must equal 1.0")
            ok_to_apply = False
        else:
            st.success(f"✅ Sum = {total_w}")
            ok_to_apply = True

        if st.button("Apply weights to router", type="primary",
                     use_container_width=True, disabled=not ok_to_apply):
            code, resp = api_post("/router/weights", {
                "success": w_success,
                "latency": w_latency,
                "cost":    w_cost,
            })
            if code == 200:
                st.success(f"✅ Weights updated → {resp.get('weights', {})}")
                st.caption("Next payments will use these weights. "
                           "Simulate a batch to see the routing shift.")
            else:
                st.error(f"Error {code}: {resp.get('error')}")

        st.divider()
        st.markdown("**What each weight does**")
        st.markdown("""
| Weight | Effect when increased |
|---|---|
| **Success Rate** | Routes to whichever gateway has fewest failures recently |
| **Latency** | Prefers the fastest gateway (lowest P95 latency) |
| **Cost** | Prefers the cheapest gateway (lowest fee per transaction) |
        """)

    # ── Gateway toggles ───────────────────────────────────────────────────────
    with right:
        st.subheader("🔌 Gateway Status")
        st.caption("Disable a gateway to exclude it from routing entirely.")

        gateways = api_get("/gateways") or []
        if not gateways:
            st.error("Cannot load gateways — is the API running?")
        else:
            for gw in gateways:
                gid    = gw["id"]
                active = bool(gw["active"])
                g1, g2, g3 = st.columns([2, 1, 1])
                g1.markdown(
                    f"**{gw['name']}**  \n"
                    f"`{gw['fee_percent']}% + ₹{gw['fixed_fee']} fixed`"
                )
                g2.markdown("🟢 Active" if active else "🔴 Off")
                if g3.button("Disable" if active else "Enable",
                             key=f"tog_{gid}", use_container_width=True):
                    code, resp = api_post(f"/gateways/{gid}/toggle", {})
                    if code == 200:
                        state = "enabled" if resp.get("active") else "disabled"
                        st.success(f"{gw['name']} {state}")
                        time.sleep(0.2)
                        st.rerun()
                    else:
                        st.error(resp.get("error", "Toggle failed"))
                st.divider()

            st.markdown("**Supported Methods**")
            st.dataframe(
                pd.DataFrame([
                    {
                        "Gateway":    gw["name"],
                        "UPI":        "✅" if gw["supports_upi"]       else "❌",
                        "Card":       "✅" if gw["supports_card"]      else "❌",
                        "Netbanking": "✅" if gw["supports_netbanking"] else "❌",
                        "Fee":        f"{gw['fee_percent']}% + ₹{gw['fixed_fee']}",
                    }
                    for gw in gateways
                ]),
                use_container_width=True,
                hide_index=True,
            )
