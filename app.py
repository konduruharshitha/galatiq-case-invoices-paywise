"""Paywise: a simple web app for checking and paying supplier invoices.

    streamlit run app.py
"""
from __future__ import annotations

import contextlib
import html
import io
import json
import re
import tempfile
from pathlib import Path

import pandas as pd
import streamlit as st

from invoice_agents.config import get_settings
from invoice_agents.db import Database
from invoice_agents.graph import ProcessResult, open_persistent_db, process_invoice
from invoice_agents.models import Finding
from invoice_agents.plain import (
    OUTCOME_LABEL, hold_explanation, sample_label, money, outcome_sentence, plain_finding, preview, timeline,
)
from invoice_agents.review import ReviewError, amount_due, approve_and_pay, reject_item

ROOT = Path(__file__).resolve().parent
SAMPLE_DIRS = [ROOT / "data" / "invoices", ROOT / "data" / "custom_invoices"]
PAGES = ["Home", "Process an invoice", "All results", "Needs a person"]
REMEMBER, FRESH = "Remember past invoices", "Start fresh"
GREEN, RED, AMBER, BLUE = "#16a34a", "#dc2626", "#f59e0b", "#2563eb"
POLICY = "Invoices over $10,000 get a second review. Anything uncertain goes to a person."

st.set_page_config(page_title="Paywise", page_icon="🧾", layout="wide")

CSS = """
<style>
.pw-sub {color:#4b5563; font-size:1.1rem; margin-top:-0.6rem;}
.pw-card {border:1px solid #e5e7eb; border-radius:12px; padding:16px 18px; background:#fff; min-height:150px;}
.pw-stats {display:flex; flex-wrap:wrap; gap:12px; margin:4px 0 8px 0;}
.pw-stat {flex:1 1 120px; border:1px solid #e5e7eb; border-radius:12px; padding:12px 16px; background:#fff;
          border-top:4px solid var(--c, #2563eb);}
.pw-stat .l {color:#6b7280; font-size:0.86rem;}
.pw-stat .v {font-size:1.4rem; font-weight:650; color:#111827; line-height:1.3;}
.pw-card h4 {margin:0 0 4px 0; font-size:1.02rem;}
.pw-card p {margin:0; color:#4b5563;}
.pw-num {display:inline-block; width:26px; height:26px; border-radius:50%; background:#2563eb; color:#fff;
         text-align:center; line-height:26px; font-weight:600; margin-right:8px; font-size:0.9rem;}
.pw-label {color:#6b7280; font-size:0.82rem; margin-bottom:2px;}
.pw-value {font-size:1.08rem; font-weight:600; color:#111827;}
.pw-pill {display:inline-block; padding:4px 14px; border-radius:999px; font-weight:600; font-size:0.92rem;}
.pw-paid {background:#e7f6ec; color:#166534;}
.pw-rejected {background:#fdecec; color:#991b1b;}
.pw-needs_review {background:#fff4e0; color:#92400e;}
.pw-finding {border-radius:10px; padding:10px 14px; margin:8px 0; border-left:5px solid;}
.pw-finding .t {font-weight:600; margin-bottom:2px; color:#111827;}
.pw-finding .s {color:#374151;}
.pw-serious {background:#fdf1f1; border-color:#dc2626;}
.pw-caution {background:#fff8eb; border-color:#f59e0b;}
.pw-note {background:#f5f7fa; border-color:#9ca3af;}
.pw-step {display:flex; gap:12px; align-items:flex-start; padding:7px 0;}
.pw-step.indent {margin-left:30px;}
.pw-dot {flex:0 0 14px; height:14px; border-radius:50%; margin-top:5px;}
.pw-done .pw-dot {background:#16a34a;} .pw-challenged .pw-dot {background:#f59e0b;}
.pw-stopped .pw-dot {background:#dc2626;} .pw-skipped .pw-dot {background:#d1d5db;}
.pw-step .t {font-weight:600; color:#111827;} .pw-step .s {color:#4b5563;}
.pw-bar {display:flex; height:16px; border-radius:999px; overflow:hidden; background:#f3f4f6; margin:6px 0 4px 0;}
.pw-bar div {height:100%;}
.pw-legend {color:#4b5563; font-size:0.9rem;}
.pw-legend span {display:inline-block; width:10px; height:10px; border-radius:2px; margin:0 5px 0 14px;}
</style>
"""
st.markdown(CSS, unsafe_allow_html=True)

settings = get_settings()
ss = st.session_state
ss.setdefault("page", "Home")
ss.setdefault("results", [])            # this session's checked invoices (newest last)
ss.setdefault("use_grok", settings.online)
ss.setdefault("ledger_mode", REMEMBER)
ss.setdefault("flash", None)

db = open_persistent_db()


# --- small helpers -----------------------------------------------------------------------------
def go(page: str) -> None:
    ss.page = page


def back_home() -> None:
    st.button("← Back to Home", on_click=go, args=("Home",), key=f"back_{ss.page}")


def esc(s) -> str:
    return html.escape(str(s))


def samples() -> dict[str, Path]:
    out: dict[str, Path] = {}
    for folder in SAMPLE_DIRS:
        for p in sorted(folder.iterdir()):
            if p.is_file() and not p.name.startswith("."):
                label = sample_label(p.name)
                out[label if label not in out else f"{label} ({p.name})"] = p
    return out


def record(r: ProcessResult, label: str) -> None:
    inv = r.invoice
    ss.results.append({
        "label": label, "file": r.file, "status": r.status,
        "invoice": (inv.invoice_number if inv else None) or "—",
        "supplier": (inv.vendor if inv else None) or "—",
        "total": inv.total if inv else None,
        "currency": (inv.currency or "USD") if inv else "USD",
        "paid": (r.payment or {}).get("amount"),
        "why": (lambda w: w[:1].upper() + w[1:])(outcome_sentence(r).split(": ", 1)[-1]),
    })


def run_invoice(path: Path, label: str, live: bool = True, use_grok: bool | None = None) -> ProcessResult:
    """Run the agents; show each step as the real graph events arrive."""
    remember = ss.ledger_mode == REMEMBER
    box = st.status("Checking the invoice…", expanded=True) if live else None
    shown: set[str] = set()

    def echo(rec: dict) -> None:
        if box is None:
            return
        ev, agent = rec["event"], rec["agent"]
        step = None
        if ev == "route" and rec.get("next") == "validate":
            step = "Read the invoice"
        elif ev == "route" and rec.get("next") == "approve":
            step = "Checked the facts"
        elif agent == "approval" and ev == "draft":
            step = "Approval review done"
        elif agent == "critic" and ev == "critique":
            step = f"Second opinion ({'agreed' if rec.get('agree') else 'challenged the decision'})"
            step += f" · round {rec.get('round')}" if rec.get("round", 1) > 1 else ""
        elif agent == "approval" and ev == "revised":
            step = "Approval review reconsidered"
        elif ev == "tool:mock_payment":
            step = "Payment sent"
        elif ev in ("rejected", "rejected_at_input"):
            step = "Finished: no payment"
        elif ev == "queued_for_human_review":
            step = "Finished: sent to a person"
        if step and step not in shown:
            shown.add(step)
            box.write(f"✓ {step}")

    run_db = db if remember else Database.fresh()
    with contextlib.redirect_stdout(io.StringIO()):
        grok = ss.use_grok if use_grok is None else use_grok
        result = process_invoice(path, db=run_db, llm="auto" if (grok and settings.online) else None,
                                 echo=echo)
    if not remember:
        db.absorb(run_db)   # keep history and held invoices visible, without changing this check's result
    if box is not None:
        box.update(label=f"Done: {OUTCOME_LABEL[result.status]}", state="complete", expanded=False)
    record(result, label)
    return result


# --- result rendering --------------------------------------------------------------------------
def stat_cards(items: list[tuple[str, object, str]]) -> None:
    """Row of small summary cards: (label, value, accent colour). Wraps instead of truncating."""
    st.markdown('<div class="pw-stats">' + "".join(
        f'<div class="pw-stat" style="--c:{c}"><div class="l">{esc(l)}</div><div class="v">{esc(v)}</div></div>'
        for l, v, c in items) + "</div>", unsafe_allow_html=True)


def history_note(row: dict, review_item: dict | None = None) -> str:
    """Plain note for a payment-history row; never the internal reasons text."""
    if row.get("plain_note"):
        return row["plain_note"]
    if review_item is not None:
        return ("Approved by a person." if review_item["status"] == "approved" else "Rejected by a person.")
    return {"paid": "Paid.", "rejected": "Rejected.", "pending_review": "Waiting for a person."}.get(
        row.get("status"), "No details recorded.")


def pill(status: str) -> str:
    return f'<span class="pw-pill pw-{status}">{OUTCOME_LABEL[status]}</span>'


def summary_card(r: ProcessResult) -> None:
    inv = r.invoice
    with st.container(border=True):
        cols = st.columns([1.2, 2, 1.3, 1.2, 0.8, 1.4])
        fields = [
            ("Invoice", (inv.invoice_number if inv else None) or "—"),
            ("Supplier", (inv.vendor if inv else None) or "—"),
            ("Total", money(inv.total, inv.currency) if inv and inv.total is not None else "—"),
            ("Due date", inv.due_date.strftime("%d %b %Y") if inv and inv.due_date else "—"),
            ("Items", len(inv.line_items) if inv else "—"),
        ]
        for col, (label, value) in zip(cols, fields):
            col.markdown(f'<div class="pw-label">{label}</div><div class="pw-value">{esc(value)}</div>',
                         unsafe_allow_html=True)
        cols[-1].markdown(f'<div class="pw-label">Result</div>{pill(r.status)}', unsafe_allow_html=True)


def outcome_banner(r: ProcessResult) -> None:
    text = outcome_sentence(r)
    {"paid": st.success, "rejected": st.error, "needs_review": st.warning}[r.status](text)


def findings_cards(findings: list[Finding]) -> None:
    order = {"hard_fail": 0, "warning": 1, "info": 2}
    shown = sorted(findings, key=lambda f: order[f.severity])
    if not [f for f in shown if f.severity != "info"]:
        st.markdown('<div class="pw-finding pw-note"><div class="t">Nothing to flag</div>'
                    '<div class="s">Prices, stock, totals and duplicates all checked out.</div></div>',
                    unsafe_allow_html=True)
    seen = set()
    for f in shown:
        p = plain_finding(f)
        key = (p["title"], p["sentence"])
        if key in seen:
            continue
        seen.add(key)
        st.markdown(f'<div class="pw-finding pw-{p["tone"]}"><div class="t">{esc(p["title"])}</div>'
                    f'<div class="s">{esc(p["sentence"])}.</div></div>', unsafe_allow_html=True)


def timeline_view(r: ProcessResult) -> None:
    rows = "".join(
        f'<div class="pw-step pw-{s.state}{" indent" if s.indent else ""}"><span class="pw-dot"></span>'
        f'<div><div class="t">{esc(s.title)}</div><div class="s">{esc(s.sentence)}</div></div></div>'
        for s in timeline(r))
    st.markdown(rows, unsafe_allow_html=True)


def what_we_read(r: ProcessResult) -> None:
    inv = r.invoice
    if inv is None:
        st.write("We couldn't read anything from this file.")
        return
    left, right = st.columns([1, 1.6])
    rows = [("Invoice number", inv.invoice_number), ("Supplier", inv.vendor),
            ("Invoice date", inv.invoice_date), ("Due date", inv.due_date),
            ("Currency", inv.currency or "Not stated (treated as US dollars)"),
            ("Payment terms", inv.payment_terms), ("Subtotal", money(inv.subtotal, inv.currency) if inv.subtotal is not None else None),
            ("Tax", money(inv.tax, inv.currency) if inv.tax is not None else None),
            ("Shipping", money(inv.shipping, inv.currency) if inv.shipping is not None else None),
            ("Total", money(inv.total, inv.currency) if inv.total is not None else None)]
    left.dataframe(pd.DataFrame([{"": k, "Value": "Not on the invoice" if v is None else str(v)} for k, v in rows]),
                   hide_index=True, width="stretch")
    right.dataframe(pd.DataFrame([{
        "Item": li.item, "Quantity": li.quantity, "Price each": money(li.unit_price, inv.currency),
        "Line total": money(li.amount, inv.currency) if li.amount is not None else "Not shown",
        "Note": li.note or ""} for li in inv.line_items]), hide_index=True, width="stretch")
    if inv.notes:
        right.caption(f"Notes on the invoice: {inv.notes}")


def engineer_details(r: ProcessResult | None) -> None:
    st.markdown("**Settings for the next check**")
    c1, c2 = st.columns(2)
    # Widget keys are dropped when a widget is not on the page, so the settings live in their own keys.
    c1.toggle("Use Grok", value=ss.use_grok, key="w_use_grok", disabled=not settings.online,
              on_change=lambda: ss.update(use_grok=ss.w_use_grok),
              help="Needs XAI_API_KEY and XAI_MODEL in .env. Off = deterministic offline rules.")
    c1.caption(f"Model: {settings.model}" if settings.online else "No API key found: offline rules only.")
    c2.radio("Ledger", [REMEMBER, FRESH], index=[REMEMBER, FRESH].index(ss.ledger_mode), key="w_ledger_mode",
             on_change=lambda: ss.update(ledger_mode=ss.w_ledger_mode),
             help="Remember: duplicates across checks are caught (stored in inventory.db). "
                  "Start fresh: each check uses an empty payment history.")
    if r is None:
        return
    st.markdown("**Run summary**")
    st.json(r.run_summary, expanded=True)
    st.markdown("**Findings (technical)**")
    st.dataframe(pd.DataFrame([{"code": f.code, "severity": f.severity, "needs person": f.requires_human,
                                "checked by": f.tool, "message": f.message} for f in r.findings]),
                 hide_index=True, width="stretch")
    if r.draft:
        st.markdown(f"**Approver** (`{r.draft['source']}`, policy decision `{r.draft['rule_decision']}`, "
                    f"final `{r.draft['decision']}`)")
        st.write(r.draft["reasoning"])
    for cr in r.critic_rounds:
        st.markdown(f"**Critic round {cr['round']}** (`{cr['source']}`): "
                    f"{'agrees' if cr['agree'] else 'objects → ' + cr['decision']}")
        for o in cr["objections"] or cr.get("notes", []):
            st.markdown(f"- {o}")
        for d in cr.get("discarded", []):
            st.markdown(f"- _discarded (ungrounded):_ {d['claim']} — {d['why']}")
    st.markdown("**Agent trace**")
    st.dataframe(pd.DataFrame([{
        "time": e["ts"][11:23], "agent": e["agent"], "event": e["event"],
        "detail": json.dumps({k: v for k, v in e.items() if k not in ("ts", "run_id", "agent", "event")},
                             default=str)[:300]} for e in r.trace]),
        hide_index=True, width="stretch", height=320)
    st.caption(f"Run id {r.run_id} · mode {r.mode} · logs in {settings.log_dir} (JSON lines, no keys or raw text)")


def show_result(r: ProcessResult) -> None:
    summary_card(r)
    outcome_banner(r)
    st.subheader("What we found")
    findings_cards(r.findings)
    st.subheader("What happened")
    timeline_view(r)
    with st.expander("What we read from the invoice"):
        what_we_read(r)


# --- sidebar ------------------------------------------------------------------------------------
with st.sidebar:
    st.markdown("## 🧾 Paywise")
    st.radio("Go to", PAGES, key="page", label_visibility="collapsed")
    st.divider()
    st.caption(POLICY)
    waiting = len(db.review_items())
    if waiting:
        st.warning(f"{waiting} invoice{'s' if waiting > 1 else ''} waiting for a person")

if ss.flash:
    st.toast(ss.flash)
    ss.flash = None


# --- pages --------------------------------------------------------------------------------------
def page_home() -> None:
    st.title("Paywise")
    st.markdown('<p class="pw-sub">Checks supplier invoices, flags problems, and pays the safe ones.</p>',
                unsafe_allow_html=True)
    st.write("")
    steps = [("1", "Pick an invoice", "Choose one of our samples or upload your own file."),
             ("2", "We check it", "Prices, stock, totals, duplicates and warning signs."),
             ("3", "It's paid, rejected, or sent to a person", "Safe invoices are paid. Anything uncertain waits for you.")]
    for col, (n, title, body) in zip(st.columns(3), steps):
        col.markdown(f'<div class="pw-card"><h4><span class="pw-num">{n}</span>{title}</h4><p>{body}</p></div>',
                     unsafe_allow_html=True)
    st.write("")
    st.button("Try a sample invoice", type="primary", on_click=go, args=("Process an invoice",), key="try")
    st.write("")
    res = ss.results
    st.caption("This session")
    left, _ = st.columns([3, 2])
    with left:
        stat_cards([("Paid", sum(r["status"] == "paid" for r in res), GREEN),
                    ("Rejected", sum(r["status"] == "rejected" for r in res), RED),
                    ("Needs a person", sum(r["status"] == "needs_review" for r in res), AMBER)])


def page_process() -> None:
    back_home()
    st.title("Check an invoice")
    source = st.radio("Invoice", ["Pick a sample", "Upload a file"], horizontal=True, label_visibility="collapsed")
    path, label = None, None
    if source == "Pick a sample":
        options = samples()
        label = st.selectbox("Sample invoice", list(options), key="sample")
        path = options[label]
    else:
        up = st.file_uploader("Invoice file (TXT, PDF, CSV, JSON or XML, up to 5 MB)",
                              type=["txt", "pdf", "csv", "json", "xml"])
        if up is not None:
            folder = Path(tempfile.mkdtemp(prefix="paywise-upload-"))
            path = folder / (re.sub(r"[^A-Za-z0-9._-]", "_", up.name)[:100] or "upload.txt")
            path.write_bytes(up.getvalue())
            label = f"Uploaded: {up.name}"
    if st.button("Check this invoice", type="primary", width="stretch", disabled=path is None, key="check"):
        ss.last = run_invoice(path, label)
    if "last" in ss:
        st.write("")
        show_result(ss.last)
    with st.expander("Details for engineers"):
        engineer_details(ss.get("last"))


def page_results() -> None:
    back_home()
    st.title("All results")
    c1, c2 = st.columns([1, 3])
    batch_grok = c2.checkbox("Use Grok (takes several minutes)", value=False, key="batch_grok",
                             disabled=not settings.online,
                             help="Off: fast offline checks (under a second). On: the live model checks each invoice."
                             if settings.online else "Needs an API key in .env.")
    if c1.button("Run all samples", type="primary", key="run_all"):
        files = list(samples().items())
        bar = st.progress(0.0, text="Checking invoices…")
        prev_mode, ss.ledger_mode = ss.ledger_mode, FRESH   # each sample checked as if seen for the first time
        try:
            for i, (label, path) in enumerate(files, 1):
                run_invoice(path, label, live=False, use_grok=batch_grok and settings.online)
                bar.progress(i / len(files), text=f"Checked {i} of {len(files)}")
        finally:
            ss.ledger_mode = prev_mode
        st.rerun()  # refresh the sidebar's waiting count
    c2.caption("Each sample is checked on its own, as if we'd never seen it before. "
               "Held invoices go to Needs a person.")

    res = ss.results
    paid = [r for r in res if r["status"] == "paid"]
    rejected = [r for r in res if r["status"] == "rejected"]
    held = [r for r in res if r["status"] == "needs_review"]
    usd = lambda rows, key: sum((r[key] or 0) for r in rows if r["currency"] == "USD" and (r[key] or 0) > 0)  # noqa: E731
    stat_cards([("Invoices processed", len(res), BLUE), ("Total paid", money(usd(paid, "paid")), GREEN),
                ("Paid automatically", len(paid), GREEN), ("Needs a person", len(held), AMBER),
                ("Money stopped", money(usd(rejected, "total")), RED)])
    st.caption("Money stopped is the total of the invoices we rejected. Amounts in other currencies are not added in.")
    if res:
        n = len(res)
        segs = [(GREEN, len(paid), "Paid"), (RED, len(rejected), "Rejected"), (AMBER, len(held), "Needs a person")]
        st.markdown('<div class="pw-bar">' + "".join(
            f'<div style="width:{100 * k / n:.2f}%; background:{c}"></div>' for c, k, _ in segs if k) + "</div>"
            + '<div class="pw-legend">' + "".join(f'<span style="background:{c}"></span>{t} {k}'
                                                  for c, k, t in segs) + "</div>", unsafe_allow_html=True)
        st.write("")
        st.dataframe(pd.DataFrame([{
            "Invoice": r["invoice"], "Supplier": r["supplier"],
            "Amount": money(r["total"], r["currency"]) if r["total"] is not None else "—",
            "Result": OUTCOME_LABEL[r["status"]], "Why": r["why"], "What it was": r["label"],
        } for r in reversed(res)]), hide_index=True, width="stretch",
            column_config={"Why": st.column_config.TextColumn(width="large")})
    else:
        st.info("Nothing checked yet in this session. Run all samples, or check one invoice.")

    rows = list(reversed(db.ledger_rows()))
    word = {"paid": "Paid", "rejected": "Rejected", "pending_review": "Waiting for a person"}
    with st.expander("Payment history"):
        if rows:
            st.dataframe(pd.DataFrame([{
                "When": (r["timestamp"] or "")[:16].replace("T", " "), "Invoice": r["invoice_number"] or "—",
                "Supplier": r["vendor"] or "—", "Amount": money(r["total"]) if r["total"] is not None else "—",
                "Status": word.get(r["status"], "—"), "Note": preview(history_note(r)),
            } for r in rows]), hide_index=True, width="stretch",
                column_config={"Note": st.column_config.TextColumn(width="large")})
            st.caption("Long notes are shortened here; the full text is under Payment history: full notes.")
        else:
            st.caption("No payments or decisions remembered yet.")
        if st.button("Clear history", key="clear_history",
                     help="Forget all remembered payments and held invoices (demo only)."):
            db.conn.execute("DELETE FROM ledger")
            db.conn.execute("DELETE FROM review_queue")
            db.conn.commit()
            ss.results = []
            ss.pop("last", None)
            st.rerun()
    if rows:
        with st.expander("Payment history: full notes"):
            for r in rows:
                st.markdown(f"**{esc(r['invoice_number'] or 'No invoice number')} · {esc(r['vendor'] or 'No supplier')}"
                            f" · {word.get(r['status'], '—')}**  \n{esc(history_note(r))}")


def page_review() -> None:
    back_home()
    st.title("Needs a person")
    st.caption("These invoices were held because something needs a human decision.")
    items = db.review_items()
    if not items:
        st.success("Nothing is waiting for you.")
    for it in items:
        cur = it["currency"] or "USD"
        with st.container(border=True):
            st.markdown(f"#### {esc(it['invoice_number'] or 'No invoice number')} · {esc(it['vendor'] or 'No supplier')}"
                        f" · {money(it['total'], cur)}")
            st.caption(f"From the file {it['source_file']}, held {(it['created'] or '')[:16].replace('T', ' at ')}")
            findings = [Finding(**f) for f in json.loads(it.get("findings_json") or "[]")]
            why = hold_explanation(findings, json.loads(it.get("review_questions") or "[]"), it["reasons"])
            st.markdown("**Why it was held**")
            if why["intro"]:
                st.markdown(why["intro"])
            for line in why["lines"]:
                st.markdown(f"- {line}")
            due = amount_due(db, it)
            if due is None:
                st.markdown("**If you approve:** nothing can be paid automatically (no amount was read).")
            elif due.amount <= 0:
                st.markdown(f"**If you approve:** nothing more to pay. {money(due.already_paid, cur)} was already paid.")
            elif due.already_paid:
                st.markdown(f"**If you approve, we pay {money(due.amount, cur)}**: the difference between this "
                            f"invoice ({money(due.invoice_total, cur)}) and the {money(due.already_paid, cur)} "
                            "already paid for the original.")
            elif cur != "USD":
                st.markdown(f"**If you approve, we pay {money(due.amount, cur)}**, the amount on the invoice in "
                            "its own currency. Check the exchange rate first.")
            else:
                st.markdown(f"**If you approve, we pay {money(due.amount, cur)}**, the full invoice total.")
            note = st.text_input("Note", key=f"note_{it['id']}",
                                 placeholder="Why you're approving or rejecting (required to reject)")
            b1, b2, _ = st.columns([1, 1, 3])
            if b1.button("Approve and pay", key=f"approve_{it['id']}", type="primary",
                         disabled=due is None or due.amount <= 0):
                try:
                    with contextlib.redirect_stdout(io.StringIO()):
                        res = approve_and_pay(db, it["id"], note)
                    ss.flash = f"Paid {money(res['amount'], cur)} to {it['vendor']}"
                    st.rerun()
                except ReviewError as exc:
                    st.error(str(exc))
            if b2.button("Reject", key=f"reject_{it['id']}"):
                if not note.strip():
                    st.error("Please add a note saying why you're rejecting this invoice.")
                else:
                    reject_item(db, it["id"], note)
                    ss.flash = f"Rejected {it['invoice_number'] or 'the invoice'}"
                    st.rerun()
    done = [d for d in db.review_items(status=None) if d["status"] != "open"]
    if done:
        with st.expander("Already decided"):
            st.dataframe(pd.DataFrame([{
                "Invoice": d["invoice_number"], "Supplier": d["vendor"], "Amount": money(d["total"], d["currency"]),
                "Decision": "Approved" if d["status"] == "approved" else "Rejected",
                "Note": preview(history_note(db.ledger_row(d.get("ledger_id")) or {}, d)),
            } for d in done]), hide_index=True, width="stretch",
                column_config={"Note": st.column_config.TextColumn(width="large")})
        with st.expander("Already decided: full notes"):
            for d in done:
                st.markdown(f"**{esc(d['invoice_number'] or 'No invoice number')} · {esc(d['vendor'] or 'No supplier')}**"
                            f"  \n{esc(history_note(db.ledger_row(d.get('ledger_id')) or {}, d))}")


{"Home": page_home, "Process an invoice": page_process, "All results": page_results,
 "Needs a person": page_review}[ss.page]()
