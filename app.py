"""Streamlit UI for the Business Intelligence Generation Platform."""
from __future__ import annotations

import os
from typing import Any

import httpx
import streamlit as st

API_BASE_URL = os.getenv("API_BASE_URL", "http://127.0.0.1:8000").rstrip("/")


def api_get(path: str, params: dict[str, Any] | None = None, timeout: float = 15.0) -> tuple[bool, Any]:
    try:
        resp = httpx.get(f"{API_BASE_URL}{path}", params=params, timeout=timeout)
        if resp.status_code >= 400:
            return False, resp.json().get("detail", resp.text)
        return True, resp.json()
    except Exception as exc:
        return False, f"API unreachable at {API_BASE_URL}: {exc}"


def api_post(
    path: str,
    json_body: dict[str, Any] | None = None,
    files: dict[str, Any] | None = None,
    timeout: float = 180.0,
) -> tuple[bool, Any]:
    try:
        resp = httpx.post(f"{API_BASE_URL}{path}", json=json_body, files=files, timeout=timeout)
        if resp.status_code >= 400:
            try:
                detail = resp.json().get("detail", resp.text)
            except Exception:
                detail = resp.text
            return False, detail
        return True, resp.json()
    except Exception as exc:
        return False, f"API request failed: {exc}"


def api_download(path: str, timeout: float = 30.0) -> tuple[bool, bytes | str]:
    try:
        resp = httpx.get(f"{API_BASE_URL}{path}", timeout=timeout)
        if resp.status_code >= 400:
            try:
                payload = resp.json()
                detail = payload.get("detail", payload.get("error", resp.text))
            except ValueError:
                detail = resp.text
            return False, str(detail)
        return True, resp.content
    except httpx.HTTPError as exc:
        return False, f"API request failed: {exc}"


def render_run_detail(run: dict[str, Any], key_prefix: str = "detail") -> None:
    st.subheader(f"Run `{run['run_id']}` — Status: `{run['status']}`")
    c1, c2, c3, c4 = st.columns(4)
    c1.metric("Status", run["status"])
    c2.metric("Duration (ms)", run.get("duration_ms") or "—")
    c3.metric("LLM Attempts", run.get("attempt_count", 0))
    c4.metric("Evidence Hits", len(run.get("evidence") or []))

    if run.get("duplicate"):
        st.info("Duplicate request detected — returned persisted run (enable 'Force re-run' to execute again).")
    if run.get("error_message"):
        st.error(f"Error: {run['error_message']}")

    st.markdown(f"**Question:** {run['question']}")
    if run.get("instructions"):
        st.markdown(f"**Instructions:** {run['instructions']}")

    findings_obj = run.get("findings") or {}
    if findings_obj:
        st.markdown("### Findings")
        st.write(findings_obj.get("summary", ""))
        if not findings_obj.get("answerable", True):
            st.warning("Marked as **insufficient evidence / not fully answerable** from the current corpus.")
        for i, f in enumerate(findings_obj.get("findings") or []):
            status = f.get("status", "uncertain")
            badge = {"supported": "SUPPORTED", "uncertain": "UNCERTAIN", "unsupported": "UNSUPPORTED"}.get(status, status.upper())
            sources = ", ".join(f"`{sid}`" for sid in (f.get("source_ids") or [])) or "_none_"
            msg = f"**[{badge}]** {f.get('claim', '')}  \nSources: {sources}"
            if f.get("note"):
                msg += f"  \n_Note: {f['note']}_"
            if status == "supported":
                st.success(msg)
            elif status == "uncertain":
                st.warning(msg)
            else:
                st.error(msg)
        if findings_obj.get("limitations"):
            st.caption("Limitations: " + " | ".join(findings_obj["limitations"]))

    metric_results = run.get("metric_results") or []
    if metric_results:
        st.markdown("### Computed Metrics (Python)")
        for metric in metric_results:
            st.markdown(f"**{metric['metric_id']}** — `{metric['result']['metric']}`")
            st.json(metric["result"])
            st.caption("Source rows: " + ", ".join(metric.get("source_ids") or []))
            st.dataframe(metric.get("source_rows") or [], use_container_width=True)

    for chart in run.get("charts") or []:
        st.markdown(f"### {chart['title']}")
        if chart["chart_type"] == "line":
            st.line_chart({label: float(value) for label, value in zip(chart["labels"], chart["values"])})
        elif chart["chart_type"] == "bar":
            st.bar_chart({label: float(value) for label, value in zip(chart["labels"], chart["values"])})
        else:
            st.dataframe(
                [{"group": label, "value": value} for label, value in zip(chart["labels"], chart["values"])],
                use_container_width=True,
            )

    review = run.get("review") or {}
    if review:
        st.markdown("### Reviewer Verdict")
        rc1, rc2, rc3, rc4 = st.columns(4)
        rc1.metric("Overall", review.get("overall_status", "—"))
        rc2.metric("Verified", review.get("verified_count", 0))
        rc3.metric("Flagged", review.get("flagged_count", 0))
        rc4.metric("Unsupported", review.get("unsupported_count", 0))
        if review.get("recommendation"):
            st.write(review["recommendation"])
        if review.get("conflicts"):
            st.error("Cross-document conflicts / omitted sources:")
            for c_msg in review["conflicts"]:
                st.write(f"- {c_msg}")
        if review.get("flags"):
            st.warning("Flags raised by Reviewer:")
            for fl in review["flags"]:
                st.write(f"- Claim #{fl['claim_index']} ({fl['severity']}): {fl['reason']} — sources: {fl.get('source_ids', [])}")

    with st.expander("Agent Steps (Persisted Decisions)", expanded=False):
        decisions = run.get("agent_decisions") or []
        if not decisions:
            st.write("No agent decision records found.")
        for d in decisions:
            st.markdown(f"**{d['agent_name'].upper()}** — `{d['decision']}` ({d['created_at']})")
            st.json(d["details"])

    with st.expander("Evidence Sources", expanded=False):
        for ev in run.get("evidence") or []:
            st.markdown(f"**`{ev['source_id']}`** ({ev['source_type']} | doc=`{ev['doc_id']}` | score={ev['score']})")
            st.code(ev["content"], language="markdown")

    if run["status"] in {"awaiting_approval", "approved", "rejected"}:
        st.markdown("### Human Review (Approve / Reject)")
        approvals = run.get("approvals") or []
        if approvals:
            st.caption(f"Latest decision: `{approvals[0]['decision']}` by **{approvals[0]['reviewer']}** at {approvals[0]['decided_at']}")
        with st.form(key=f"{key_prefix}_review_{run['run_id']}"):
            reviewer = st.text_input("Reviewer name", value="analyst")
            comment = st.text_input("Comment (optional)")
            b1, b2 = st.columns(2)
            approve_clicked = b1.form_submit_button("Approve", type="primary")
            reject_clicked = b2.form_submit_button("Reject")
            if approve_clicked or reject_clicked:
                decision = "approved" if approve_clicked else "rejected"
                ok, res = api_post(
                    f"/runs/{run['run_id']}/review",
                    json_body={"decision": decision, "reviewer": reviewer, "comment": comment},
                )
                if ok:
                    st.success(f"Run `{run['run_id']}` marked **{decision}** by {reviewer}.")
                    st.rerun()
                else:
                    st.error(res)
    elif run["status"] in {"failed", "interrupted"}:
        if st.button("Resume this run", key=f"{key_prefix}_resume_{run['run_id']}"):
            ok, result = api_post(f"/runs/{run['run_id']}/resume")
            if ok:
                st.success(f"Run `{run['run_id']}` resumed.")
                st.rerun()
            else:
                st.error(result)
    if run["status"] == "approved":
        ok, report = api_download(f"/runs/{run['run_id']}/export")
        if ok:
            st.download_button(
                "Download approved report",
                data=report,
                file_name=f"bi-report-{run['run_id']}.md",
                mime="text/markdown",
                key=f"{key_prefix}_export_{run['run_id']}",
            )
        else:
            st.error(f"Report export failed: {report}")


def main() -> None:
    st.set_page_config(page_title="Business Intelligence Generation Platform", layout="wide")
    st.title("Business Intelligence Generation Platform")
    st.caption("Planner → Evidence + Python Metrics → Analyst → Reviewer → Human Approval → Export")

    ok_health, health = api_get("/health", timeout=5.0)
    if not ok_health:
        st.error(health)
        st.info("Start the API first: `uvicorn api:app --host 127.0.0.1 --port 8000`")
        return

    with st.sidebar:
        st.header("System Status")
        stats = health.get("stats") or {}
        st.write(f"API: `{health['status']}` | LLM configured: `{health['llm_configured']}`")
        s1, s2 = st.columns(2)
        s1.metric("Docs", stats.get("documents", 0))
        s2.metric("Chunks", stats.get("chunks", 0))
        s3, s4 = st.columns(2)
        s3.metric("CSV Rows", stats.get("records", 0))
        s4.metric("Runs", stats.get("runs", 0))

        st.divider()
        st.header("Upload Data")
        uploaded = st.file_uploader("Upload .md, .txt, or .csv", type=["md", "txt", "csv"])
        if uploaded is not None and st.button("Ingest Uploaded File"):
            ok, res = api_post(
                "/upload",
                files={"file": (uploaded.name, uploaded.getvalue(), "application/octet-stream")},
            )
            if ok:
                st.success(f"Result: {res}")
                st.rerun()
            else:
                st.error(res)

        if st.button("Load Sample Data"):
            ok, res = api_post("/seed")
            if ok:
                st.success("Sample data loaded (duplicates skipped).")
                st.rerun()
            else:
                st.error(res)

        with st.expander("Quick BM25 Search"):
            sq = st.text_input("Search query", key="sidebar_search")
            if st.button("Search", key="sidebar_search_btn") and sq.strip():
                ok, res = api_get("/search", params={"q": sq.strip(), "top_k": 5})
                if ok:
                    for h in res["hits"]:
                        st.markdown(f"**`{h['source_id']}`** (score={h['score']})")
                        st.caption(h["content"][:180])
                else:
                    st.error(res)

    tab_analysis, tab_history, tab_docs, tab_metrics = st.tabs(
        ["BI Analysis", "Run History", "Documents & Records", "Metrics & Audit"]
    )

    with tab_analysis:
        with st.form("bi_analysis_form"):
            question = st.text_area(
                "BI Analysis Request",
                placeholder="e.g., What is the default upstream timeout at the API Gateway and which service has an exception?",
                height=80,
            )
            instructions = st.text_input("Optional Instructions", placeholder="e.g., Cite both docs and CSV records.")
            force = st.checkbox("Force re-run (bypass duplicate cache)", value=False)
            submitted = st.form_submit_button("Run BI Analysis", type="primary")

        if submitted:
            if len(question.strip()) < 5:
                st.error("Question must be at least 5 characters.")
            else:
                with st.spinner("Running Planner → Retriever → Analyst → Reviewer..."):
                    ok, res = api_post(
                        "/runs",
                        json_body={"question": question.strip(), "instructions": instructions.strip(), "force": force, "actor": "ui"},
                        timeout=240.0,
                    )
                if ok:
                    st.session_state["active_run_id"] = res["run_id"]
                    st.session_state["active_run_dup"] = res.get("duplicate", False)
                else:
                    st.error(f"Run failed: {res}")

        active_id = st.session_state.get("active_run_id")
        if active_id:
            ok, detail = api_get(f"/runs/{active_id}")
            if ok:
                detail["duplicate"] = st.session_state.get("active_run_dup", False)
                render_run_detail(detail, key_prefix="active")
            else:
                st.error(detail)

    with tab_history:
        ok, hist = api_get("/runs", params={"limit": 100})
        if not ok:
            st.error(hist)
        else:
            runs = hist.get("runs") or []
            if not runs:
                st.info("No runs yet.")
            else:
                st.dataframe(runs, use_container_width=True)
                run_ids = [r["run_id"] for r in runs]
                selected_id = st.selectbox("Inspect Run", run_ids)
                if selected_id:
                    ok_d, detail = api_get(f"/runs/{selected_id}")
                    if ok_d:
                        render_run_detail(detail, key_prefix="history")
                    else:
                        st.error(detail)

    with tab_docs:
        st.markdown("### Indexed Documents")
        ok_docs, docs_res = api_get("/documents")
        if ok_docs:
            st.dataframe(docs_res.get("documents") or [], use_container_width=True)
        else:
            st.error(docs_res)

        st.markdown("### Structured CSV Records")
        ok_recs, recs_res = api_get("/records")
        if ok_recs:
            st.dataframe(recs_res.get("records") or [], use_container_width=True)
        else:
            st.error(recs_res)

    with tab_metrics:
        st.markdown("### Operational Metrics (`/metrics`)")
        ok_m, m_res = api_get("/metrics")
        if ok_m:
            mc1, mc2, mc3, mc4 = st.columns(4)
            mc1.metric("Total Runs", m_res["runs_total"])
            mc2.metric("Success Rate", f"{m_res['success_rate'] * 100:.1f}%")
            mc3.metric("Avg Latency (ms)", m_res["avg_duration_ms"])
            mc4.metric("p95 Latency (ms)", m_res["p95_duration_ms"])
            st.json(m_res)
        else:
            st.error(m_res)

        st.markdown("### Audit Logs (`/audit`)")
        run_filter = st.text_input("Filter by Run ID (optional)")
        params: dict[str, Any] = {"limit": 100}
        if run_filter.strip():
            params["run_id"] = run_filter.strip()
        ok_a, a_res = api_get("/audit", params=params)
        if ok_a:
            st.dataframe(a_res.get("audit_logs") or [], use_container_width=True)
        else:
            st.error(a_res)


if __name__ == "__main__":
    main()
