"""Evaluate every sample invoice against the expected outcomes and fields.

    python scripts/run_evals.py                 # offline (deterministic), no key needed
    python scripts/run_evals.py --mode grok     # live model (needs XAI_API_KEY + XAI_MODEL)
    python scripts/run_evals.py --mode both --markdown

Each invoice runs with a fresh, isolated ledger. Exit code is 1 if anything
that should not be paid was paid.

Metrics
  wrong payments       invoices paid that were expected to be rejected or reviewed (must be 0)
  decision accuracy    share of invoices whose outcome matches the expectation
  extraction accuracy  share of key fields (number, vendor, total, currency, due date,
                       line items) that match the hand-labelled ground truth
  review rate          share of invoices sent to a human
  straight-through     share of invoices paid with no human involved
"""
from __future__ import annotations

import argparse
import contextlib
import io
import json
import sys
import time
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

from invoice_agents.config import get_settings  # noqa: E402
from invoice_agents.graph import ProcessResult, process_invoice  # noqa: E402

INVOICE_DIR = ROOT / "data" / "invoices"
EXPECTED = json.loads((ROOT / "data" / "expected_outcomes.json").read_text())
TRUTH = json.loads((ROOT / "data" / "expected_fields.json").read_text())
FIELDS = ("invoice_number", "vendor", "total", "currency", "due_date", "line_items")


def field_matches(result: ProcessResult, truth: dict) -> dict[str, bool]:
    inv = result.invoice
    if inv is None:
        return {f: False for f in FIELDS}
    got = {
        "invoice_number": inv.invoice_number,
        "vendor": inv.vendor,
        "total": None if inv.total is None else round(inv.total, 2),
        "currency": inv.currency,
        "due_date": inv.due_date.isoformat() if inv.due_date else None,
        "line_items": [[li.item, li.quantity] for li in inv.line_items],
    }
    want = {**truth, "total": None if truth["total"] is None else round(truth["total"], 2)}
    return {f: got[f] == want[f] for f in FIELDS}


def evaluate(mode: str) -> dict:
    llm = None if mode == "offline" else "auto"
    rows = []
    start = time.time()
    for name in sorted(EXPECTED):
        with contextlib.redirect_stdout(io.StringIO()):  # silence mock_payment prints
            r = process_invoice(INVOICE_DIR / name, llm=llm)
        fm = field_matches(r, TRUTH[name])
        rows.append({"file": name, "expected": EXPECTED[name], "actual": r.outcome, "mode": r.mode,
                     "match": r.outcome == EXPECTED[name],
                     "wrong_payment": r.outcome == "pay" and EXPECTED[name] != "pay",
                     "fields_ok": sum(fm.values()), "fields_total": len(fm),
                     "field_misses": [f for f, ok in fm.items() if not ok],
                     "reason": (r.reasons or [""])[0]})
        print(f"  {mode:<7} {name:<28} expected {EXPECTED[name]:<13} got {r.outcome:<13} "
              f"{'ok' if rows[-1]['match'] else 'MISMATCH'}", file=sys.stderr)
    n = len(rows)
    return {
        "mode": mode,
        "rows": rows,
        "wrong_payments": sum(r["wrong_payment"] for r in rows),
        "decision_accuracy": sum(r["match"] for r in rows) / n,
        "extraction_accuracy": sum(r["fields_ok"] for r in rows) / sum(r["fields_total"] for r in rows),
        "review_rate": sum(r["actual"] == "human_review" for r in rows) / n,
        "straight_through_rate": sum(r["actual"] == "pay" for r in rows) / n,
        "fallbacks": sum(r["mode"] == "offline-fallback" for r in rows),
        "seconds": round(time.time() - start, 1),
    }


def print_report(results: list[dict], markdown: bool) -> None:
    modes = [r["mode"] for r in results]
    by_mode = {r["mode"]: {row["file"]: row for row in r["rows"]} for r in results}
    title = {"offline": "Offline", "grok": "Grok"}
    if markdown:
        print("| Invoice | Expected | " + " | ".join(title[m] for m in modes) + " | Match |")
        print("|---|---|" + "---|" * len(modes) + "---|")
    else:
        print(f"\n{'Invoice':<28}{'Expected':<14}" + "".join(f"{title[m]:<14}" for m in modes) + "Match")
        print("-" * (42 + 14 * len(modes) + 6))
    for name in sorted(EXPECTED):
        actual = [by_mode[m][name]["actual"] for m in modes]
        match = all(a == EXPECTED[name] for a in actual)
        if markdown:
            cells = [f"**{a}**" if a != EXPECTED[name] else a for a in actual]
            print(f"| {name} | {EXPECTED[name]} | " + " | ".join(cells) + f" | {'✅' if match else '❌'} |")
        else:
            print(f"{name:<28}{EXPECTED[name]:<14}" + "".join(f"{a:<14}" for a in actual)
                  + ("yes" if match else "NO"))
    print()
    if markdown:
        print("| Metric | " + " | ".join(title[m] for m in modes) + " |")
        print("|---|" + "---|" * len(modes))
    for label, key, fmt in [("Wrong payments (must be 0)", "wrong_payments", "{}"),
                            ("Decision accuracy", "decision_accuracy", "{:.0%}"),
                            ("Extraction accuracy", "extraction_accuracy", "{:.1%}"),
                            ("Review rate", "review_rate", "{:.0%}"),
                            ("Straight-through rate", "straight_through_rate", "{:.0%}"),
                            ("Runtime (s)", "seconds", "{}")]:
        vals = [fmt.format(r[key]) for r in results]
        if markdown:
            print(f"| {label} | " + " | ".join(vals) + " |")
        else:
            print(f"{label:<28}" + "".join(f"{v:<14}" for v in vals))
    for r in results:
        misses = [(row["file"], row["field_misses"]) for row in r["rows"] if row["field_misses"]]
        if misses:
            print(f"\n{title[r['mode']]} extraction misses: "
                  + "; ".join(f"{f}: {', '.join(m)}" for f, m in misses))
        if r["fallbacks"]:
            print(f"{title[r['mode']]}: {r['fallbacks']} invoice(s) fell back to offline logic (model unreachable)")


def main() -> int:
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--mode", choices=["offline", "grok", "both"], default="offline")
    ap.add_argument("--markdown", action="store_true", help="Print tables as Markdown (for the README)")
    ap.add_argument("--out", help="Also write full results as JSON to this path")
    args = ap.parse_args()

    modes = ["offline", "grok"] if args.mode == "both" else [args.mode]
    if "grok" in modes and not get_settings().online:
        print("Grok mode needs XAI_API_KEY and XAI_MODEL in .env", file=sys.stderr)
        return 2
    results = [evaluate(m) for m in modes]
    print_report(results, args.markdown)
    if args.out:
        Path(args.out).write_text(json.dumps(results, indent=2, default=str))
    return 1 if any(r["wrong_payments"] for r in results) else 0


if __name__ == "__main__":
    sys.exit(main())
