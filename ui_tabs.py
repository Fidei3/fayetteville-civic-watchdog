import re
import json
import base64
from pathlib import Path
from urllib.parse import quote

import pandas as pd
import plotly.express as px
import streamlit as st

from ai_analyzer import run_gemini_text
from db import (
    CIVIC_GLOSSARY,
    body_sql_filter,
    canonical_member_key,
    classify_meeting_doc_type,
    compute_attendance_summary_df,
    count_briefings_by_type_and_body,
    count_potential_splits,
    current_default_fy,
    delete_meeting,
    fy_sql_filter,
    get_all_available_fys,
    get_body_roster_map,
    load_body_spending_df,
    looks_like_guest_or_non_member,
    meeting_body_sql_filter,
    normalize_fy_label,
    spending_fy_sql_filter,
)

def build_deep_link(source_url: str, page_number: int, exact_quote: str) -> str:
    if not source_url:
        return ""
    base = source_url.split("#")[0]
    page_num = max(1, int(page_number or 1))
    low = base.lower()
    if ".pdf" in low or "viewfile" in low or "/fs/resource-manager/view/" in low or "finalsite.net" in low or "cms/" in low:
        return f"{base}#page={page_num}"
    if exact_quote:
        snippet = " ".join(exact_quote.strip().split()[:8])
        return f"{base}#:~:text={quote(snippet)}"
    return base

def render_local_pdf_at_page(pdf_path: str, page_number: int):
    data = Path(pdf_path).read_bytes()
    b64 = base64.b64encode(data).decode("utf-8")
    iframe = (
        f'<iframe src="data:application/pdf;base64,{b64}#page={max(1, int(page_number or 1))}" '
        f'width="100%" height="560px" style="border: 1px solid rgba(148, 163, 184, 0.3); '
        f'border-radius: 8px;"></iframe>'
    )
    st.markdown(iframe, unsafe_allow_html=True)

def get_reported_budget(ordered_meetings) -> tuple[float, str, str]:
    for m in ordered_meetings:
        amt = float(m["adopted_budget_usd"] or 0.0)
        if amt > 0:
            ctx = (m["budget_context"] or "").strip()
            src = f"{m['body_name']} ({m['meeting_date']})"
            return amt, ctx, src
    return 0.0, "", ""

def render_reported_budget_card(
    fy_suffix: str,
    actual_spent: float,
    reported_budget: float,
    budget_context: str,
    budget_source: str,
):
    with st.expander(f"Reported Budget vs. Actual Spending{fy_suffix}", expanded=False):
        if reported_budget > 0:
            remaining = reported_budget - actual_spent
            c1, c2, c3 = st.columns(3)
            c1.metric("Reported Budget", f"${reported_budget:,.2f}")
            c2.metric(f"Actual Spent{fy_suffix}", f"${actual_spent:,.2f}")
            if remaining >= 0:
                c3.metric("Remaining Budget", f"${remaining:,.2f}", delta="Under reported budget")
            else:
                c3.metric("Over Budget By", f"${abs(remaining):,.2f}", delta=f"-${abs(remaining):,.2f}", delta_color="inverse")

            pct_used = (actual_spent / reported_budget) * 100.0
            st.progress(min(1.0, max(0.0, actual_spent / reported_budget)))

            detail_bits = [f"**{pct_used:.1f}%** of reported budget used"]
            if remaining >= 0:
                detail_bits.append(f"**${remaining:,.2f}** remaining")
            else:
                detail_bits.append(f"**${abs(remaining):,.2f}** over reported budget")
            if budget_context:
                detail_bits.append(budget_context)
            if budget_source:
                detail_bits.append(f"Source: {budget_source}")
            st.caption(" • ".join(detail_bits))
        else:
            st.metric(f"Actual Spent{fy_suffix}", f"${actual_spent:,.2f}")
            st.caption("No budget figure has been extracted from the analyzed packets for this fiscal year yet.")

def render_attendance_section(conn, body_key: str, section_label: str, selected_fy: str, fy_suffix: str, host_unlocked: bool = False):
    df_att, total_meetings = compute_attendance_summary_df(conn, body_key, selected_fy)
    roster_map = get_body_roster_map(conn, body_key)
    roster_note = "Filtered to official board/alderman roster (special guests excluded)." if roster_map else "Special guests & non-members excluded."

    with st.expander(f"Member Attendance % ({len(df_att)} members){fy_suffix}", expanded=False):
        st.caption(
            f"Based on {total_meetings} tracked {section_label} meeting(s){fy_suffix}. "
            f"{roster_note} Post-election members are scored only on meetings on or after their term start date."
        )
        if not df_att.empty:
            st.dataframe(
                df_att,
                use_container_width=True,
                hide_index=True,
                column_config={"Attendance %": st.column_config.NumberColumn("Attendance %", format="%.1f%%")},
            )
        else:
            st.info(f"No board/alderman attendance records found for {section_label}{fy_suffix} yet.")

        if host_unlocked and body_key in ("bma", "school"):
            st.divider()
            st.markdown("**Official Board / Alderman Roster (Excludes Special Guests)**")
            r_col1, r_col2, r_col3 = st.columns([2.1, 1.4, 1.0])
            new_mem_name = r_col1.text_input(
                "Add / Update Official Member",
                placeholder="e.g., Alderman Jane Doe or Board Member John Smith",
                key=f"roster_name_{body_key}",
            )
            new_mem_start = r_col2.text_input(
                "Term Start (optional YYYY-MM-DD)",
                placeholder="e.g., 2026-11-10",
                key=f"roster_start_{body_key}",
            )
            if r_col3.button("Add Member", key=f"roster_add_{body_key}", use_container_width=True):
                clean_m = " ".join((new_mem_name or "").strip().split())
                t_dt = new_mem_start.strip()
                if not clean_m:
                    st.warning("Enter an official member's name.")
                elif t_dt and not re.fullmatch(r"20\d{2}-\d{2}-\d{2}", t_dt):
                    st.warning("Term start date must be YYYY-MM-DD or left blank.")
                else:
                    conn.execute(
                        """INSERT INTO official_roster (body_key, official_name, term_start_date, active)
                           VALUES (?, ?, ?, 1)
                           ON CONFLICT(body_key, official_name) DO UPDATE SET term_start_date = excluded.term_start_date, active = 1""",
                        (body_key, clean_m, t_dt),
                    )
                    if t_dt:
                        conn.execute(
                            """INSERT INTO official_terms (official_name, body_key, term_start_date)
                               VALUES (?, ?, ?)
                               ON CONFLICT(official_name) DO UPDATE SET body_key = excluded.body_key, term_start_date = excluded.term_start_date""",
                            (clean_m, body_key, t_dt),
                        )
                    conn.commit()
                    st.success(f"Added {clean_m} to {section_label} roster.")
                    st.rerun()

def build_spending_pie_figure(df_spending: pd.DataFrame, chart_title: str, group_choice: str = "Vendor", top_n: int = 7, as_donut: bool = True):
    grouped = df_spending.groupby(group_choice, dropna=False)["Amount"].sum().reset_index()
    grouped[group_choice] = grouped[group_choice].fillna("Unspecified").astype(str)
    grouped = grouped[grouped["Amount"] > 0].sort_values("Amount", ascending=False)

    if len(grouped) > top_n:
        head_df = grouped.iloc[:top_n].copy()
        other_sum = float(grouped.iloc[top_n:]["Amount"].sum())
        chart_df = pd.concat(
            [head_df, pd.DataFrame([{group_choice: "Other", "Amount": other_sum}])],
            ignore_index=True,
        )
    else:
        chart_df = grouped

    fig = px.pie(
        chart_df,
        names=group_choice,
        values="Amount",
        hole=0.42 if as_donut else 0.0,
        title=chart_title,
        color_discrete_sequence=px.colors.qualitative.Safe,
    )
    fig.update_traces(
        textposition="inside",
        textinfo="percent+label",
        hovertemplate="<b>%{label}</b><br>Amount: $%{value:,.2f}<br>Share: %{percent}<extra></extra>",
    )
    fig.update_layout(
        margin=dict(t=44, b=16, l=8, r=8),
        height=350,
        paper_bgcolor="rgba(0,0,0,0)",
        plot_bgcolor="rgba(0,0,0,0)",
    )
    return fig

def build_multi_fy_spending_figure(conn, fy_options: list[str]) -> px.bar:
    records = []
    for fy in sorted(fy_options):
        df_b = load_body_spending_df(conn, "bma", fy)
        df_s = load_body_spending_df(conn, "school", fy)
        records.append({"Fiscal Year": fy, "Governing Body": "BMA", "Spending ($)": float(df_b["Amount"].sum()) if not df_b.empty else 0.0})
        records.append({"Fiscal Year": fy, "Governing Body": "School Board (FCS)", "Spending ($)": float(df_s["Amount"].sum()) if not df_s.empty else 0.0})

    fig = px.bar(
        pd.DataFrame(records),
        x="Fiscal Year",
        y="Spending ($)",
        color="Governing Body",
        barmode="group",
        title="Tracked Spending Across Fiscal Years (Jul 1 – Jun 30)",
        color_discrete_sequence=px.colors.qualitative.Safe,
    )
    fig.update_traces(
        hovertemplate="<b>%{x}</b> — %{fullData.name}<br>Tracked Spending: $%{y:,.2f}<extra></extra>",
    )
    fig.update_layout(
        margin=dict(t=44, b=16, l=8, r=8),
        height=340,
        paper_bgcolor="rgba(0,0,0,0)",
        plot_bgcolor="rgba(0,0,0,0)",
    )
    return fig

def render_spending_pie_chart(df_spending: pd.DataFrame, section_label: str, fy_suffix: str, key_prefix: str):
    if df_spending.empty or df_spending["Amount"].sum() <= 0:
        st.info(f"No spending items with dollar amounts to chart for {section_label}{fy_suffix}.")
        return

    with st.expander(f"Spending Breakdown Chart{fy_suffix}", expanded=False):
        c_dim, c_top, c_donut = st.columns([1.8, 1.4, 1.2])
        group_choice = c_dim.selectbox("Group slices by", ["Vendor", "Fund", "Date"], key=f"pie_grp_{key_prefix}")
        top_n = c_top.slider("Top slices (rest -> Other)", min_value=3, max_value=12, value=7, key=f"pie_top_{key_prefix}")
        as_donut = c_donut.checkbox("Donut hole", value=True, key=f"pie_donut_{key_prefix}")
        st.plotly_chart(
            build_spending_pie_figure(
                df_spending,
                chart_title=f"{section_label}{fy_suffix} Spending by {group_choice}",
                group_choice=group_choice,
                top_n=top_n,
                as_donut=as_donut,
            ),
            use_container_width=True,
            key=f"plotly_chart_{key_prefix}",
        )

def render_inline_jargon_helper(api_key: str, town: str, state: str, key_prefix: str, allow_custom_ai: bool):
    with st.expander("Quick Term Explainer", expanded=False):
        preset = st.selectbox("Common civic & budget terms", ["-- Select a term --"] + list(CIVIC_GLOSSARY.keys()), key=f"{key_prefix}_preset")
        if preset != "-- Select a term --":
            st.info(f"**{preset}:** {CIVIC_GLOSSARY[preset]}")

        if allow_custom_ai and api_key:
            custom_q = st.text_input(
                "Or ask about a phrase from a packet",
                placeholder="e.g., What does 'R-2 zoning' or 'Title I carryover' mean?",
                key=f"{key_prefix}_custom_q",
            )
            ans_key = f"{key_prefix}_custom_ans"
            if st.button("Explain Term", key=f"{key_prefix}_btn"):
                if not custom_q.strip():
                    st.warning("Type a term or phrase above.")
                else:
                    with st.spinner("Looking up civic definition..."):
                        exp = run_gemini_text(
                            api_key=api_key,
                            contents=(
                                f"Explain the municipal/school-board term or phrase '{custom_q}' in clear, plain English "
                                f"for a resident in {town}, {state}. Keep it practical, accurate, and easy to scan."
                            ),
                        )
                        st.session_state[ans_key] = exp.text
            if st.session_state.get(ans_key):
                st.markdown(st.session_state[ans_key])

def render_overview_tab(conn, town: str, state: str, bid_threshold: int):
    fy_options = get_all_available_fys(conn)
    top_l, top_r = st.columns([3.5, 1.3])
    top_l.subheader(f"{town} Fiscal Overview")
    top_l.caption(f"July 1 – June 30 fiscal year • {town}, {state}")
    selected_fy = top_r.selectbox("Fiscal Year", options=fy_options, index=0, label_visibility="collapsed", key="overview_fy_selector")

    fy_suffix = f" ({selected_fy})"
    df_bma = load_body_spending_df(conn, "bma", selected_fy)
    df_school = load_body_spending_df(conn, "school", selected_fy)

    bma_total = float(df_bma["Amount"].sum()) if not df_bma.empty else 0.0
    school_total = float(df_school["Amount"].sum()) if not df_school.empty else 0.0
    splits_total = count_potential_splits(df_bma, bid_threshold) + count_potential_splits(df_school, bid_threshold)

    k1, k2, k3, k4 = st.columns(4)
    k1.metric(f"Total FY Spending{fy_suffix}", f"${(bma_total + school_total):,.0f}")
    k2.metric(f"BMA Spending{fy_suffix}", f"${bma_total:,.0f}")
    k3.metric(f"School Board (FCS){fy_suffix}", f"${school_total:,.0f}")
    k4.metric(f"Potential Splits{fy_suffix}", splits_total)

    doc_counts = count_briefings_by_type_and_body(conn, selected_fy)
    b_col1, b_col2, b_col3 = st.columns(3)
    b_col1.metric(f"Briefings{fy_suffix}", doc_counts["total"])
    b_col2.metric(f"Minutes{fy_suffix}", doc_counts["minutes"], delta=f"BMA {doc_counts['bma_minutes']} • FCS {doc_counts['school_minutes']}", delta_color="off")
    b_col3.metric(f"Agendas{fy_suffix}", doc_counts["agendas"], delta=f"BMA {doc_counts['bma_agendas']} • FCS {doc_counts['school_agendas']}", delta_color="off")

    c_left, c_right = st.columns(2)
    with c_left:
        with st.container(border=True):
            if not df_bma.empty and bma_total > 0:
                st.plotly_chart(build_spending_pie_figure(df_bma, f"BMA{fy_suffix} Spending by Vendor"), use_container_width=True, key=f"ov_bma_{selected_fy}")
            else:
                st.info(f"No BMA spending items recorded{fy_suffix}.")
    with c_right:
        with st.container(border=True):
            if not df_school.empty and school_total > 0:
                st.plotly_chart(build_spending_pie_figure(df_school, f"School Board (FCS){fy_suffix} Spending by Vendor"), use_container_width=True, key=f"ov_sch_{selected_fy}")
            else:
                st.info(f"No School Board (FCS) spending items recorded{fy_suffix}.")

    with st.expander("Multi-FY Spending Comparison", expanded=False):
        st.plotly_chart(build_multi_fy_spending_figure(conn, fy_options), use_container_width=True, key="ov_multi_fy")

    with st.expander(f"Aldermen & Board Attendance %{fy_suffix}", expanded=False):
        df_bma_att, bma_mtgs = compute_attendance_summary_df(conn, "bma", selected_fy)
        df_sch_att, sch_mtgs = compute_attendance_summary_df(conn, "school", selected_fy)
        ac1, ac2 = st.columns(2)
        with ac1:
            st.markdown(f"**Aldermen (BMA) — {bma_mtgs} meeting(s)**")
            if not df_bma_att.empty:
                st.dataframe(df_bma_att, use_container_width=True, hide_index=True, column_config={"Attendance %": st.column_config.NumberColumn("Attendance %", format="%.1f%%")})
            else:
                st.info("No BMA member attendance records yet.")
        with ac2:
            st.markdown(f"**School Board (FCS) — {sch_mtgs} meeting(s)**")
            if not df_sch_att.empty:
                st.dataframe(df_sch_att, use_container_width=True, hide_index=True, column_config={"Attendance %": st.column_config.NumberColumn("Attendance %", format="%.1f%%")})
            else:
                st.info("No FCS board attendance records yet.")

def render_body_workspace(conn, api_key: str, town: str, state: str, body_key: str, section_label: str, bid_threshold: int, host_unlocked: bool):
    m_b_clause, m_b_params = meeting_body_sql_filter(body_key, alias="m")
    s_b_clause, s_b_params = body_sql_filter(body_key, s_alias="s", m_alias="m")

    all_body_meetings = conn.execute(f"SELECT m.* FROM meetings m WHERE {m_b_clause} ORDER BY m.meeting_date DESC, m.id DESC", m_b_params).fetchall()
    spend_fy_rows = conn.execute(
        f"SELECT COALESCE(NULLIF(s.fiscal_year, ''), NULLIF(m.fiscal_year, '')) AS fy_val FROM spending s LEFT JOIN meetings m ON s.meeting_id = m.id WHERE {s_b_clause}",
        s_b_params,
    ).fetchall()

    fy_options = sorted(
        {normalize_fy_label(m["fiscal_year"], m["meeting_date"], m["source_title"]) for m in all_body_meetings}
        | {normalize_fy_label(r["fy_val"]) for r in spend_fy_rows if (r["fy_val"] or "").strip()},
        reverse=True,
    ) or [current_default_fy()]

    selected_fy = st.selectbox("Filter by Fiscal Year", options=fy_options, index=0, key=f"fy_filter_{body_key}")
    fy_suffix = f" ({selected_fy})"

    m_fy_clause, m_fy_params = fy_sql_filter(selected_fy, alias="m")
    s_fy_clause, s_fy_params = spending_fy_sql_filter(selected_fy, s_alias="s", m_alias="m")

    ordered_meetings = conn.execute(
        f"SELECT m.* FROM meetings m WHERE ({m_b_clause}) AND ({m_fy_clause}) ORDER BY m.meeting_date DESC, m.id DESC",
        list(m_b_params) + list(m_fy_params),
    ).fetchall()
    df_spending = load_body_spending_df(conn, body_key, selected_fy)
    actual_spent = float(df_spending["Amount"].sum()) if not df_spending.empty else 0.0
    reported_budget, budget_context, budget_source = get_reported_budget(ordered_meetings)
    splits_cnt = count_potential_splits(df_spending, bid_threshold)
    alerts_cnt = sum(len(json.loads(m["alerts_json"] or "[]")) for m in ordered_meetings)

    c1, c2, c3, c4 = st.columns(4)
    c1.metric(f"Briefings{fy_suffix}", len(ordered_meetings))
    c2.metric(f"Watchdog Alerts{fy_suffix}", alerts_cnt)
    c3.metric(f"FY Spending{fy_suffix}", f"${actual_spent:,.0f}")
    c4.metric(f"Potential Splits{fy_suffix}", splits_cnt)

    with st.expander(f"Meeting Briefings ({len(ordered_meetings)}){fy_suffix}", expanded=False):
        for m in ordered_meetings:
            doc_kind = classify_meeting_doc_type(m)
            m_fy = normalize_fy_label(m["fiscal_year"], m["meeting_date"], m["source_title"])
            with st.expander(f"[{m_fy}] [{doc_kind}] {m['meeting_date']} — {m['source_title']}", expanded=False):
                st.write(m["executive_summary"])
                if host_unlocked and st.button("Delete Briefing", key=f"del_{body_key}_{m['id']}"):
                    delete_meeting(conn, m["id"])
                    st.rerun()

    render_attendance_section(conn, body_key, section_label, selected_fy, fy_suffix, host_unlocked=host_unlocked)
    render_reported_budget_card(fy_suffix, actual_spent, reported_budget, budget_context, budget_source)
    render_spending_pie_chart(df_spending, section_label, fy_suffix, key_prefix=f"{body_key}_{selected_fy}")
    render_inline_jargon_helper(api_key, town, state, key_prefix=f"inline_{body_key}", allow_custom_ai=host_unlocked)
