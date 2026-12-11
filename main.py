"""Paywise: command-line entry point for the Acme Corp invoice agents.

    python main.py --invoice_path=data/invoices/invoice_1001.txt
    python main.py --all                    # every sample, isolated ledger per invoice
    python main.py --all --shared-ledger    # one ledger for the batch: shows duplicate detection
    python main.py --invoice_path=... --verbose --offline --json
"""
from __future__ import annotations

import argparse
import json
import sys
from pathlib import Path

from invoice_agents.config import get_settings
from invoice_agents.db import Database
from invoice_agents.graph import ProcessResult, open_persistent_db, process_invoice

ROOT = Path(__file__).resolve().parent
INVOICE_DIR = ROOT / "data" / "invoices"
EXPECTED_FILE = ROOT / "data" / "expected_outcomes.json"

_TTY = sys.stdout.isatty()
COLORS = {"paid": "32", "pay": "32", "rejected": "31", "reject": "31", "needs_review": "33",
          "human_review": "33", "hard_fail": "31", "warning": "33", "info": "36", "dim": "2", "bold": "1"}
LABELS = {"paid": "PAID", "rejected": "REJECTED", "needs_review": "NEEDS HUMAN REVIEW"}


def c(text: str, key: str) -> str:
    return f"\033[{COLORS[key]}m{text}\033[0m" if _TTY and key in COLORS else text


def money(x) -> str:
    if x is None:
        return "-"
    return f"-${-x:,.2f}" if x < 0 else f"${x:,.2f}"


def echo_event(rec: dict) -> None:
    skip = {"ts", "run_id", "agent", "event"}
    detail = ", ".join(f"{k}={v}" for k, v in rec.items() if k not in skip and v not in (None, [], ""))
    print(c(f"  [{rec['agent']:<10}] {rec['event']}", "dim") + (f"  {detail[:160]}" if detail else ""))


# --- single invoice ------------------------------------------------------------------
def print_result(r: ProcessResult) -> None:
    inv = r.invoice
    print()
    print(c("=" * 72, "dim"))
    print(c(f" {r.file}", "bold") + c(f"   run {r.run_id} · mode {r.mode}", "dim"))
    print(c("=" * 72, "dim"))
    if inv:
        print(c("\nExtracted", "bold") + c(f" ({inv.extraction_method})", "dim"))
        for label, val in [("Invoice #", inv.invoice_number), ("Vendor", inv.vendor),
                           ("Date", inv.invoice_date), ("Due", inv.due_date),
                           ("Currency", inv.currency or "(not stated)"), ("Subtotal", money(inv.subtotal)),
                           ("Tax", money(inv.tax)), ("Shipping", money(inv.shipping)),
                           ("Total", money(inv.total)), ("Terms", inv.payment_terms)]:
            if val not in (None, "-") or label in ("Invoice #", "Vendor", "Total", "Due"):
                print(f"  {label:<10} {val if val is not None else '(missing)'}")
        print(f"  {'Items':<10} " + "; ".join(
            f"{li.item} x{li.quantity:g} @ {money(li.unit_price)}" + (f" ({li.note})" if li.note else "")
            for li in inv.line_items if li.quantity is not None) or "  (none)")
    if r.findings:
        print(c("\nFindings", "bold"))
        order = {"hard_fail": 0, "warning": 1, "info": 2}
        for f in sorted(r.findings, key=lambda f: order[f.severity]):
            tag = f"{f.severity.upper():<9}" + (" +human" if f.requires_human else "")
            print(f"  {c(tag, f.severity)}  {f.message}")
    else:
        print(c("\nFindings", "bold") + "\n  none: every check passed")
    if r.validation_summary:
        print(c("\nValidation agent", "bold") + f"\n  {r.validation_summary}")
    if r.draft:
        print(c("\nApproval agent", "bold") + c(f" ({r.draft['source']})", "dim")
              + f"\n  policy: {r.draft['rule_decision']}  ->  draft: {r.draft['decision']}"
              + f"\n  {r.draft['reasoning']}")
    for cr in r.critic_rounds:
        verdict = "agrees" if cr["agree"] else f"objects -> {cr['decision']}"
        print(c(f"\nCritic round {cr['round']}", "bold") + c(f" ({cr['source']})", "dim") + f": {verdict}")
        for o in cr["objections"] or cr.get("notes", []):
            print(f"  - {o}")
    print(c("\nOutcome: ", "bold") + c(LABELS[r.status], r.status))
    for reason in r.reasons:
        print(f"  - {reason}")
    if r.payment:
        print(f"  payment: {r.payment['status']} · {money(r.payment['amount'])} to {r.payment['vendor']}")
    print()


# --- batch ---------------------------------------------------------------------------
def run_all(shared: bool, llm, echo, as_json: bool) -> int:
    expected = json.loads(EXPECTED_FILE.read_text()) if EXPECTED_FILE.exists() else {}
    files = sorted(p for p in INVOICE_DIR.iterdir() if p.is_file() and not p.name.startswith("."))
    shared_db = Database.fresh() if shared else None
    results = []
    for p in files:
        r = process_invoice(p, db=shared_db, llm=llm, echo=echo)
        results.append(r)
    if as_json:
        print(json.dumps([r.to_dict() for r in results], indent=2, default=str))
        return 0

    ledger = "shared ledger (one batch)" if shared else "isolated ledger per invoice"
    print(c(f"\nResults · {len(results)} invoices · {ledger} · mode {results[0].mode if results else '-'}", "bold"))
    header = f"{'File':<28}{'Invoice':<10}{'Vendor':<30}{'Total':>13}  {'Outcome':<14}{'Expected':<18}Key reason"
    print(header)
    print("-" * (len(header) + 30))
    wrong_payments = 0
    for r in results:
        inv = r.invoice
        exp = "" if shared else expected.get(r.file, "")
        if r.outcome == "pay" and exp and exp != "pay":
            wrong_payments += 1
        mark = "" if not exp else (" ok" if exp == r.outcome else " MISMATCH")
        reason = next((x for x in r.reasons if x), "")[:70]
        print(f"{r.file:<28}{(inv.invoice_number if inv else '-') or '-':<10}"
              f"{((inv.vendor if inv else None) or '-')[:28]:<30}{money(inv.total if inv else None):>13}  "
              f"{c(f'{r.outcome:<14}', r.outcome)}{(exp + mark):<18}{reason}")
    counts = {k: sum(r.outcome == k for r in results) for k in ("pay", "reject", "human_review")}
    print(f"\npaid {counts['pay']} · rejected {counts['reject']} · human review {counts['human_review']}"
          + ("" if shared else f" · wrong payments {wrong_payments}"))
    if shared:
        print(c("Shared ledger: later copies of the same invoice (other format or revision) are caught "
                "as duplicates, so outcomes differ from the isolated expectations.", "dim"))
    return 1 if wrong_payments else 0


def main(argv=None) -> int:
    ap = argparse.ArgumentParser(description="Paywise: multi-agent invoice processing for Acme Corp.")
    src = ap.add_mutually_exclusive_group(required=True)
    src.add_argument("--invoice_path", help="Path to one invoice (txt, json, csv, xml, pdf)")
    src.add_argument("--all", action="store_true", help="Process every file in data/invoices")
    ap.add_argument("--shared-ledger", action="store_true",
                    help="With --all: one ledger for the whole batch to demonstrate duplicate detection")
    ap.add_argument("--fresh", action="store_true",
                    help="With --invoice_path: use an isolated ledger instead of inventory.db")
    ap.add_argument("--offline", action="store_true", help="Force deterministic mode (no LLM calls)")
    ap.add_argument("--verbose", "-v", action="store_true", help="Stream every agent event as it happens")
    ap.add_argument("--json", action="store_true", help="Print machine-readable JSON instead of text")
    args = ap.parse_args(argv)

    settings = get_settings()
    llm = None if args.offline else "auto"
    if not args.json:
        mode = "offline (forced)" if args.offline else (
            f"online · model {settings.model}" if settings.online else "offline (no XAI_API_KEY / XAI_MODEL)")
        print(c("Paywise · invoice agents for Acme Corp", "bold"))
        print(c(f"Mode: {mode} · logs: {settings.log_dir.relative_to(Path.cwd()) if settings.log_dir.is_relative_to(Path.cwd()) else settings.log_dir}", "dim"))
    echo = echo_event if args.verbose and not args.json else None

    if args.all:
        return run_all(args.shared_ledger, llm, echo, args.json)

    path = Path(args.invoice_path)
    db = Database.fresh() if args.fresh else open_persistent_db()
    try:
        r = process_invoice(path, db=db, llm=llm, echo=echo)
    finally:
        db.close()
    if args.json:
        print(json.dumps(r.to_dict(), indent=2, default=str))
    else:
        print_result(r)
    return 0


if __name__ == "__main__":
    sys.exit(main())
