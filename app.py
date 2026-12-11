"""Paywise: Streamlit UI for the Acme Corp invoice agents.

    streamlit run app.py
"""
from __future__ import annotations

import contextlib
import io
import json
import re
import tempfile
from pathlib import Path

import pandas as pd
import streamlit as st

from invoice_agents.config import HIGH_VALUE_THRESHOLD, get_settings
from invoice_agents.db import Database
from invoice_agents.graph import ProcessResult, open_persistent_db, process_invoice
from invoice_agents.review import ReviewError, approve_and_pay, reject_item

ROOT = Path(__file__).resolve().parent
INVOICE_DIR = ROOT / "data" / "invoices"
EXPECTED = json.loads((ROOT / "data" / "expected_outcomes.json").read_text())

OUTCOME = {
    "paid": ("Paid", "✅", "green"),
    "rejected": ("Rejected", "⛔", "red"),
    "needs_review": ("Needs human review", "🟡", "orange"),
}
SEVERITY_ICON = {"hard_fail": "⛔", "warning": "⚠️", "info": "ℹ️"}

st.set_page_config(page_title="Paywise · Invoice Agents", page_icon="🧾", layout="wide")
settings = get_settings()


# --- helpers ----------------------------------------------------------------------------
def money(x) -> str:
    if x is None:
        return "—"
    return f"-${-x:,.2f}" if x < 0 else f"${x:,.2f}"


def run(path: Path, db: Database | None, use_llm: bool) -> tuple[ProcessResult, str]:
    buf = io.StringIO()
    with contextlib.redirect_stdout(buf):  # capture mock_payment's print
        result = process_invoice(path, db=db, llm="auto" if use_llm else None)
    return result, buf.getvalue().strip()


def outcome_banner(r: ProcessResult) -> None:
    label, icon, _ = OUTCOME[r.status]
    inv = r.invoice
    amount = money(inv.total if inv else None)
    text = f"{icon} **{label}** · {amount}" + (f" to **{inv.vendor}**" if inv and inv.vendor else "")
    {"paid": st.success, "rejected": st.error, "needs_review": st.warning}[r.status](text)


def pipeline_strip(r: ProcessResult) -> None:
    hard = sum(f.severity == "hard_fail" for f in r.findings)
    warn = sum(f.severity == "warning" for f in r.findings)
    agreed = r.critic_rounds[-1]["agree"] if r.critic_rounds else None
    steps = [
        ("1 · Reader", r.invoice.extraction_method if r.invoice else "failed",
         f"{r.ingest_attempts} attempt(s)"),
        ("2 · Auditor", f"{hard} fail · {warn} warn" if r.invoice else "—", f"{len(r.findings)} findings"),
        ("3 · Approver", r.draft["decision"] if r.draft else "—",
         f"policy: {r.draft['rule_decision']}" if r.draft else ""),
        ("Critic", f"{len(r.critic_rounds)} round(s)" if r.critic_rounds else "skipped",
         "" if agreed is None else ("agreed" if agreed else "disagreed")),
        ("4 · Cashier", OUTCOME[r.status][0], f"mode: {r.mode}"),
    ]
    for col, (title, value, sub) in zip(st.columns(5), steps):
        with col.container(border=True):
            st.caption(title)
            st.markdown(f"**{value}**  \n<small>{sub}</small>", unsafe_allow_html=True)


def show_invoice(r: ProcessResult) -> None:
    inv = r.invoice
    if inv is None:
        st.info("No invoice record was extracted.")
        return
    left, right = st.columns([1, 2])
    with left:
        fields = {
            "Invoice #": inv.invoice_number, "Vendor": inv.vendor,
            "Invoice date": inv.invoice_date, "Due date": inv.due_date,
            "Currency": inv.currency or "(not stated → USD)", "Payment terms": inv.payment_terms,
            "Subtotal": money(inv.subtotal), "Tax": money(inv.tax), "Shipping": money(inv.shipping),
            "Total": money(inv.total), "Revision": inv.revision, "Extraction": inv.extraction_method,
        }
        st.dataframe(pd.DataFrame(
            [{"Field": k, "Value": "(missing)" if v is None else str(v)} for k, v in fields.items()]),
            hide_index=True, use_container_width=True)
    with right:
        st.dataframe(pd.DataFrame([{
            "Item": li.item, "Qty": li.quantity, "Unit price": money(li.unit_price),
            "Line amount": money(li.amount) if li.amount is not None else "—", "Note": li.note or "",
        } for li in inv.line_items]), hide_index=True, use_container_width=True)
        if inv.notes:
            st.caption(f"Notes on invoice: {inv.notes}")
        if inv.ocr_repairs:
            st.caption("OCR repairs: " + "; ".join(inv.ocr_repairs))


def show_findings(r: ProcessResult) -> None:
    if not r.findings:
        st.success("Every mandatory check passed: items in stock, totals reconcile, no duplicate, no risky text.")
        return
    order = {"hard_fail": 0, "warning": 1, "info": 2}
    for f in sorted(r.findings, key=lambda f: order[f.severity]):
        box = {"hard_fail": st.error, "warning": st.warning, "info": st.info}[f.severity]
        tag = " · needs a person" if f.requires_human else ""
        box(f"**{f.severity.replace('_', ' ').upper()}**{tag} · {f.message}  \n"
            f"`{f.code}` · checked by `{f.tool}`", icon=SEVERITY_ICON[f.severity])


def show_agents(r: ProcessResult) -> None:
    st.markdown("**Auditor** (validation)")
    st.write(r.validation_summary or "—")
    if r.draft:
        st.markdown(f"**Approver** · source: `{r.draft['source']}` · policy decision "
                    f"`{r.draft['rule_decision']}` → draft `{r.draft['decision']}`")
        st.write(r.draft["reasoning"])
    for cr in r.critic_rounds:
        verdict = "agrees ✅" if cr["agree"] else f"objects → `{cr['decision']}`"
        st.markdown(f"**Critic · round {cr['round']}** · source `{cr['source']}` · {verdict}")
        for o in cr["objections"] or cr.get("notes", []):
            st.markdown(f"- {o}")
    if not r.critic_rounds and r.draft:
        st.caption("Critic skipped: rejection under $10K is already the strictest outcome.")
    st.markdown("**Final reasons**")
    for reason in r.reasons:
        st.markdown(f"- {reason}")


def show_trace(r: ProcessResult) -> None:
    rows = []
    for e in r.trace:
        detail = {k: v for k, v in e.items() if k not in ("ts", "run_id", "agent", "event")}
        rows.append({"time": e["ts"][11:23], "agent": e["agent"], "event": e["event"],
                     "detail": json.dumps(detail, default=str)[:300]})
    st.dataframe(pd.DataFrame(rows), hide_index=True, use_container_width=True, height=420)
    st.caption(f"Run id `{r.run_id}` · full log in `{settings.log_dir.name}/` (JSON lines, no raw text or keys)")


def show_result(r: ProcessResult, printed: str) -> None:
    outcome_banner(r)
    pipeline_strip(r)
    if printed:
        st.code(printed, language=None)
    t1, t2, t3, t4 = st.tabs(["Reader: extracted fields", "Auditor: findings", "Approver & Critic", "Agent trace"])
    with t1:
        show_invoice(r)
    with t2:
        show_findings(r)
    with t3:
        show_agents(r)
    with t4:
        show_trace(r)


# --- sidebar ------------------------------------------------------------------------------
st.sidebar.title("🧾 Paywise")
st.sidebar.caption("Invoice agents for Acme Corp")
page = st.sidebar.radio("Page", ["Process invoice", "Batch run", "Review queue", "Ledger & inventory"],
                        label_visibility="collapsed")
st.sidebar.divider()
use_llm = st.sidebar.toggle("Use Grok", value=settings.online, disabled=not settings.online,
                            help="Needs XAI_API_KEY and XAI_MODEL in .env. Off = deterministic offline mode.")
st.sidebar.caption(f"Mode: **{'online · ' + settings.model if use_llm else 'offline (rules)'}**")
st.sidebar.caption(f"Policy: invoices over ${HIGH_VALUE_THRESHOLD:,.0f} always get the critic; "
                   "any warning above that goes to a human.")

db = open_persistent_db()
open_reviews = len(db.review_items())
if open_reviews:
    st.sidebar.warning(f"{open_reviews} invoice(s) waiting for review")


# --- pages --------------------------------------------------------------------------------
if page == "Process invoice":
    st.title("Process an invoice")
    st.caption("Reader → Auditor → Approver ⇄ Critic → Cashier, coordinated by a supervisor.")
    c1, c2 = st.columns([2, 1])
    with c1:
        source = st.radio("Source", ["Sample invoice", "Upload"], horizontal=True)
        path = None
        if source == "Sample invoice":
            samples = sorted(p.name for p in INVOICE_DIR.iterdir() if p.is_file())
            name = st.selectbox("Sample", samples, format_func=lambda n: f"{n}  ·  expected: {EXPECTED.get(n, '?')}")
            path = INVOICE_DIR / name
        else:
            up = st.file_uploader("Invoice file", type=["txt", "json", "csv", "xml", "pdf"])
            if up is not None:
                tmp = Path(tempfile.mkdtemp(prefix="invoice-upload-"))
                safe = re.sub(r"[^A-Za-z0-9._-]", "_", up.name)[:100] or "upload.txt"
                path = tmp / safe
                path.write_bytes(up.getvalue())
    with c2:
        ledger = st.radio("Ledger", ["Persistent (inventory.db)", "Isolated (fresh)"],
                          help="Persistent: duplicates across runs are caught and review items land in the "
                               "queue. Isolated: every run starts with an empty ledger.")
    if st.button("Run agents", type="primary", disabled=path is None):
        with st.spinner("Reader, Auditor, Approver, Critic and Cashier at work…"):
            run_db = db if ledger.startswith("Persistent") else None
            st.session_state["last"] = run(path, run_db, use_llm)
    if "last" in st.session_state:
        st.divider()
        show_result(*st.session_state["last"])

elif page == "Batch run":
    st.title("Batch run · all samples")
    shared = st.toggle("Shared ledger for the batch",
                       help="Off: each invoice gets a fresh ledger (matches expected outcomes). "
                            "On: one ledger, so the second format of 1011/1012/1013 and the 1004 revision "
                            "are caught as duplicates.")
    if st.button("Run all", type="primary"):
        files = sorted(p for p in INVOICE_DIR.iterdir() if p.is_file())
        batch_db = Database.fresh() if shared else None
        rows, results = [], []
        bar = st.progress(0.0)
        for i, p in enumerate(files, 1):
            r, _ = run(p, batch_db, use_llm)
            results.append(r)
            exp = EXPECTED.get(p.name)
            rows.append({
                "File": p.name, "Invoice": r.invoice.invoice_number if r.invoice else None,
                "Vendor": r.invoice.vendor if r.invoice else None,
                "Total": r.invoice.total if r.invoice else None,
                "Outcome": r.outcome, "Expected": exp if not shared else "",
                "Match": ("✅" if exp == r.outcome else "❌") if not shared and exp else "",
                "Key reason": (r.reasons or [""])[0],
            })
            bar.progress(i / len(files), text=p.name)
        st.session_state["batch"] = (rows, shared)
    if "batch" in st.session_state:
        rows, was_shared = st.session_state["batch"]
        df = pd.DataFrame(rows)
        m = st.columns(5)
        m[0].metric("Paid", int((df.Outcome == "pay").sum()))
        m[1].metric("Rejected", int((df.Outcome == "reject").sum()))
        m[2].metric("Human review", int((df.Outcome == "human_review").sum()))
        if not was_shared:
            wrong = int(((df.Outcome == "pay") & (df.Expected != "pay")).sum())
            m[3].metric("Decision accuracy", f"{(df.Outcome == df.Expected).mean():.0%}")
            m[4].metric("Wrong payments", wrong)
        else:
            st.caption("Shared ledger: the second copy of 1011/1012/1013 and the 1004 revision are caught "
                       "as duplicates, so expected outcomes don't apply.")

        def color(v):
            return {"pay": "color: #15803d", "reject": "color: #b91c1c",
                    "human_review": "color: #b45309"}.get(v, "")

        st.dataframe(df.style.map(color, subset=["Outcome", "Expected"]).format({"Total": money}),
                     hide_index=True, use_container_width=True, height=740)

elif page == "Review queue":
    st.title("Human review queue")
    items = db.review_items()
    if not items:
        st.success("Nothing waiting. Invoices routed to a human appear here (persistent ledger runs).")
    for it in items:
        with st.container(border=True):
            top = st.columns([3, 1, 1])
            top[0].markdown(f"**{it['invoice_number'] or '(no number)'}** · {it['vendor'] or '(no vendor)'} · "
                            f"{money(it['total'])} {it['currency'] or ''}  \n<small>{it['source_file']} · queued "
                            f"{it['created']}</small>", unsafe_allow_html=True)
            for reason in (it["reasons"] or "").split(" | "):
                st.markdown(f"- {reason}")
            note = st.text_input("Reviewer note", key=f"note{it['id']}", placeholder="e.g. confirmed with vendor")
            if top[1].button("Approve & pay", key=f"a{it['id']}", type="primary"):
                try:
                    buf = io.StringIO()
                    with contextlib.redirect_stdout(buf):
                        approve_and_pay(db, it["id"], note)
                    st.toast(buf.getvalue().strip() or "Paid")
                    st.rerun()
                except ReviewError as exc:
                    st.error(str(exc))
            if top[2].button("Reject", key=f"r{it['id']}"):
                reject_item(db, it["id"], note)
                st.rerun()
    done = db.review_items(status=None)
    closed = [d for d in done if d["status"] != "open"]
    if closed:
        st.subheader("Resolved")
        st.dataframe(pd.DataFrame(closed)[["invoice_number", "vendor", "total", "status", "resolution", "resolved"]],
                     hide_index=True, use_container_width=True)

else:
    st.title("Ledger & inventory")
    c1, c2 = st.columns([2, 1])
    with c1:
        st.subheader("Payment / audit ledger")
        rows = db.ledger_rows()
        if rows:
            st.dataframe(pd.DataFrame(rows).drop(columns=["content_hash"]).iloc[::-1], hide_index=True,
                         use_container_width=True)
        else:
            st.caption("Empty. Process an invoice with the persistent ledger.")
    with c2:
        st.subheader("Inventory")
        st.dataframe(pd.DataFrame([vars(r) for r in db.all_items()]), hide_index=True, use_container_width=True)
        if st.button("Reset ledger & review queue", help="Demo helper: clears payment history"):
            db.conn.execute("DELETE FROM ledger")
            db.conn.execute("DELETE FROM review_queue")
            db.conn.commit()
            st.session_state.pop("last", None)
            st.rerun()
