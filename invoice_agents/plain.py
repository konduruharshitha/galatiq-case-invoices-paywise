"""Plain-language wording for people who are not engineers.

Everything a finance user sees in the main UI comes from here: finding titles
and sentences, the one-line outcome reason, the step timeline and sample
descriptions. Technical codes stay in "Details for engineers".
"""
from __future__ import annotations

import re
from dataclasses import dataclass

from .config import HIGH_VALUE_THRESHOLD
from .models import Finding

CURRENCY_NAMES = {"EUR": "euros", "GBP": "pounds", "CAD": "Canadian dollars", "JPY": "yen", "USD": "US dollars"}


def money(x: float | None, currency: str | None = "USD") -> str:
    if x is None:
        return "an unknown amount"
    cur = (currency or "USD").upper()
    sym = {"USD": "$", "EUR": "€", "GBP": "£"}.get(cur)
    body = f"{abs(x):,.2f}"
    text = f"{sym}{body}" if sym else f"{body} {cur}"
    return f"-{text}" if x < 0 else text


def qty(x) -> str:
    return f"{x:g}" if isinstance(x, (int, float)) else str(x)


# --- findings -------------------------------------------------------------------------
TONE = {"hard_fail": "serious", "warning": "caution", "info": "note"}

TITLES: dict[str, str] = {
    "total_mismatch": "The numbers don't add up",
    "subtotal_mismatch": "The numbers don't add up",
    "line_amount_mismatch": "The numbers don't add up",
    "missing_total": "No total on the invoice",
    "line_incomplete": "A line is missing its quantity or price",
    "no_line_items": "No items listed",
    "unknown_item": "Item not in our catalog",
    "out_of_stock": "Item we have none of in stock",
    "insufficient_stock": "Order larger than available stock",
    "price_mismatch": "Price differs from our catalog",
    "foreign_currency": "Billed in a different currency",
    "currency_assumed": "No currency stated",
    "prompt_injection": "Possible attempt to give instructions to the system",
    "hidden_characters": "Hidden characters in the file",
    "pressure_language": "Pressure to pay quickly",
    "duplicate_invoice": "Looks like a copy of an invoice we already have",
    "revised_duplicate": "A changed version of an invoice we already have",
    "revised_invoice": "Marked as a revised invoice",
    "ocr_repaired": "Some numbers were hard to read and were corrected",
    "missing_vendor": "No supplier name",
    "missing_invoice_number": "No invoice number",
    "negative_quantity": "A negative quantity",
    "zero_quantity": "A line with zero quantity",
    "absurd_quantity": "An unrealistic quantity",
    "fractional_quantity": "A part-unit quantity",
    "negative_price": "A negative price",
    "non_positive_total": "Nothing to pay",
    "unparseable_field": "A date we couldn't understand",
    "missing_due_date": "No due date",
    "missing_invoice_date": "No invoice date",
    "due_before_invoice_date": "Due date is before the invoice date",
    "high_value": "Large invoice",
    "extraction_disagreement": "Two readings of the invoice disagree",
    "model_concern": "The checker raised a concern",
}


# Used when a finding carries no structured details (e.g. raised by a model).
GENERIC: dict[str, str] = {
    "total_mismatch": "the total doesn't match the items, tax and shipping",
    "subtotal_mismatch": "the subtotal doesn't match the items",
    "line_amount_mismatch": "a line total doesn't match its quantity times its price",
    "line_incomplete": "a line has no quantity or price",
    "unknown_item": "an item on the invoice is not something we buy",
    "out_of_stock": "an item is billed that we have none of in stock",
    "insufficient_stock": "more was ordered than we have in stock",
    "price_mismatch": "a price is different from our catalog price",
    "foreign_currency": "the invoice is not in US dollars, so we can't check the prices",
    "prompt_injection": "the invoice contains text that tries to tell the system what to do",
    "hidden_characters": "invisible characters were removed from the file",
    "pressure_language": "the invoice pushes for urgent payment",
    "duplicate_invoice": "we've already processed this exact invoice",
    "revised_duplicate": "we've already seen this invoice number with different details",
    "revised_invoice": "the supplier marked this as a revised invoice",
    "ocr_repaired": "some characters were misread and corrected, so someone should confirm the figures",
    "negative_quantity": "a line has a negative quantity",
    "zero_quantity": "a line has a quantity of 0",
    "absurd_quantity": "a line asks for an unrealistic number of units",
    "fractional_quantity": "a line has a part-unit quantity",
    "negative_price": "a line has a negative price",
    "non_positive_total": "the total is zero or negative",
    "unparseable_field": "a date on the invoice isn't a real date",
    "due_before_invoice_date": "the due date is earlier than the invoice date",
    "high_value": f"over ${HIGH_VALUE_THRESHOLD:,.0f}, so it always gets a second review",
}


def _sentence(f: Finding) -> str:
    d = f.details or {}
    c = f.code
    if c == "insufficient_stock" and d:
        where = f" across {d['lines']} lines" if d.get("lines", 1) > 1 else ""
        return f"{qty(d['requested'])} {d['item']} ordered{where} but only {d['stock']} in stock"
    if c == "out_of_stock" and d:
        return f"{qty(d['requested'])} {d['item']} billed, but we have none in stock, which is a common sign of fraud"
    if c == "unknown_item" and d:
        return f"{d['item']} is not something we buy, so we can't check it"
    if c == "price_mismatch" and d:
        word = "more" if d["billed"] > d["catalog"] else "less"
        return (f"{d['item']} is billed at {money(d['billed'])}, {d['pct']:.0%} {word} than our "
                f"catalog price of {money(d['catalog'])}")
    if c == "total_mismatch" and d:
        return (f"the items, tax and shipping come to {money(d['expected'])}, but the invoice asks for "
                f"{money(d['stated'])}")
    if c == "subtotal_mismatch" and d:
        return f"the items add up to {money(d['lines_sum'])}, but the subtotal says {money(d['stated'])}"
    if c == "line_amount_mismatch" and d:
        return (f"line {d['line']} ({d['item']}) should be {money(d['expected'])}, "
                f"but the invoice says {money(d['stated'])}")
    if c == "missing_total":
        return "the invoice has no total, so we can't tell what to pay"
    if c == "line_incomplete" and d:
        return f"line {d['line']} ({d['item']}) has no quantity or price"
    if c == "no_line_items":
        return "we couldn't find any items on the invoice"
    if c == "foreign_currency" and d:
        name = CURRENCY_NAMES.get(d["currency"], d["currency"])
        return f"billed in {name}, and we can't check prices in {name}"
    if c == "currency_assumed":
        return "the invoice doesn't say which currency, so we treated it as US dollars"
    if c == "prompt_injection" and d:
        return f"the invoice contains text that tries to tell the system what to do (\"{d['phrases'][0]}\")"
    if c == "hidden_characters" and d:
        return f"{d['count']} invisible characters were removed from the file"
    if c == "pressure_language" and d:
        return "the invoice pushes for urgent payment (" + ", ".join(f'"{p}"' for p in d["phrases"][:3]) + ")"
    if c == "duplicate_invoice" and d:
        return f"we've already processed this exact invoice ({d['previous_file']})"
    if c == "revised_duplicate" and d.get("difference") is not None:
        return (f"the original was already paid {money(d['original_paid'])}; this version totals "
                f"{money(d['revised_total'])}, so the difference is {money(d['difference'])}")
    if c == "revised_duplicate" and d:
        return f"we've already seen this invoice number with different details ({d['previous_file']})"
    if c == "revised_invoice" and d:
        return f"the supplier marked this as revision {d['revision']}, so someone should confirm it replaces the original"
    if c == "ocr_repaired" and d:
        fixes = " and ".join('"{}" as "{}"'.format(*r.split(" -> ", 1)) if " -> " in r else r
                             for r in d["repairs"][:2])
        return f"the scan had letters where digits should be (we read {fixes}), so someone should confirm the figures"
    if c == "missing_vendor":
        return "the invoice doesn't say who to pay"
    if c == "missing_invoice_number":
        return "without an invoice number it is harder to spot duplicates"
    if c == "negative_quantity" and d:
        return f"line {d['line']} ({d['item']}) has a quantity of {qty(d['quantity'])}"
    if c == "zero_quantity" and d:
        return f"line {d['line']} ({d['item']}) has a quantity of 0"
    if c == "absurd_quantity" and d:
        return f"line {d['line']} ({d['item']}) asks for {qty(d['quantity'])} units"
    if c == "fractional_quantity" and d:
        return f"line {d['line']} ({d['item']}) has a quantity of {qty(d['quantity'])}"
    if c == "negative_price" and d:
        return f"line {d['line']} ({d['item']}) has a negative price"
    if c == "non_positive_total" and d:
        return f"the total is {money(d['total'])}"
    if c == "unparseable_field" and d:
        return f"the {d['field']} says \"{d['raw']}\", which isn't a real date"
    if c == "missing_due_date":
        return "the invoice doesn't say when payment is due"
    if c == "missing_invoice_date":
        return "the invoice date is missing"
    if c == "due_before_invoice_date" and d:
        return f"the due date ({d['due']}) is earlier than the invoice date ({d['invoice_date']})"
    if c == "high_value" and d:
        return (f"over ${HIGH_VALUE_THRESHOLD:,.0f}, so it always gets a second review, and any caution "
                "sends it to a person")
    if c == "extraction_disagreement":
        return "the AI reader and our text rules read the invoice differently"
    if c == "model_concern":
        return "the checker flagged something worth a second look"
    return GENERIC.get(c, "something on the invoice needs a closer look")


def plain_finding(f: Finding) -> dict:
    """{'title', 'sentence', 'tone'} for one finding. Tone: serious | caution | note."""
    s = _sentence(f).rstrip(".")
    return {"title": TITLES.get(f.code, "Something to check"), "sentence": s[:1].upper() + s[1:],
            "tone": TONE[f.severity]}


# --- outcome --------------------------------------------------------------------------------
OUTCOME_LABEL = {"paid": "Paid", "rejected": "Rejected", "needs_review": "Needs a person"}
_PREFIX = {"paid": "Paid", "rejected": "Rejected", "needs_review": "Held for a person"}


def _input_problem(reason: str) -> str:
    r = reason.lower()
    if "not allowed" in r:
        return "this kind of file isn't accepted (use TXT, PDF, CSV, JSON or XML)"
    if "empty" in r:
        return "the file is empty"
    if "limit" in r:
        return "the file is too large (over 5 MB)"
    if "not found" in r:
        return "the file couldn't be found"
    if "unreadable" in r or "could not read" in r or "no extractable text" in r:
        return "we couldn't read the file, so a person needs to look at it"
    if "schema validation" in r or "trustworthy" in r:
        return "we couldn't read the invoice reliably, so a person needs to look at it"
    return "the file couldn't be processed"


def _lower_first(s: str) -> str:
    """Lowercase an ordinary first word ("The" -> "the"), never a name like "SuperGizmo" or "INV-1004"."""
    word = s.split(" ", 1)[0]
    return s[:1].lower() + s[1:] if word[1:].islower() else s


def outcome_sentence(result) -> str:
    """One plain sentence for the outcome banner, e.g. 'Rejected: 20 GadgetX ordered but only 5 in stock'."""
    status = result.status
    prefix = _PREFIX[status]
    findings = result.findings or []
    serious = [f for f in findings if f.severity == "hard_fail"]
    human = [f for f in findings if f.requires_human]
    cautions = [f for f in findings if f.severity == "warning"]

    if result.invoice is None:
        return f"{prefix}: {_input_problem(' '.join(result.reasons))}"
    if status == "paid":
        if cautions:
            note = _lower_first(plain_finding(cautions[0])["sentence"])
            more = f" (and {len(cautions) - 1} more)" if len(cautions) > 1 else ""
            return f"{prefix}: no serious problems; one thing to note{more}: {note}, which is within our rules"
        return f"{prefix}: every check passed"
    if status == "rejected":
        if serious:
            return f"{prefix}: {_lower_first(plain_finding(serious[0])['sentence'])}"
        return f"{prefix}: a reviewer turned it down"
    # needs a person
    if human:
        return f"{prefix}: {_lower_first(plain_finding(human[0])['sentence'])}"
    objections = [o for r in result.critic_rounds for o in r.get("objections", [])]
    if objections:
        return f"{prefix}: the second reviewer asked for a check ({_lower_first(objections[-1].rstrip('.'))})"
    if any("payment blocked" in r for r in result.reasons):
        return f"{prefix}: a final safety check stopped the payment"
    if cautions and (result.invoice.total or 0) > HIGH_VALUE_THRESHOLD:
        return (f"{prefix}: it's over ${HIGH_VALUE_THRESHOLD:,.0f} and has a caution "
                f"({_lower_first(plain_finding(cautions[0])['sentence'])})")
    if any("invalid" in r or "disagree" in r for r in result.reasons):
        return f"{prefix}: the reviewers couldn't agree, so a person decides"
    return f"{prefix}: it needs a person's judgment"


# --- held invoices ----------------------------------------------------------------------------
SECOND_REVIEWER = "Our second reviewer asked a question about this invoice:"
_TECH_PREFIX = re.compile(r"^(critic|approver|policy|llm|model)\s*:\s*", re.I)


def plain_question(text: str) -> str:
    """A reviewer's objection, cleaned of technical prefixes, as one plain sentence."""
    t = _TECH_PREFIX.sub("", (text or "").strip()).rstrip(".")
    return (t[:1].upper() + t[1:] + ".") if t else ""


def hold_explanation(findings: list[Finding], questions: list[str], reasons: str | None = None) -> dict:
    """What 'Why it was held' shows. Never repeats internal reasons like 'all mandatory checks passed'.

    Returns {"intro": str | None, "lines": [str]} where lines are plain sentences.
    """
    held = [plain_finding(f) for f in findings if f.requires_human or f.severity in ("warning", "hard_fail")]
    if held:
        seen = {(p["title"], p["sentence"]): p for p in held}
        return {"intro": None, "lines": [f"**{p['title']}**: {p['sentence']}." for p in seen.values()]}
    qs = [q for q in dict.fromkeys(plain_question(x) for x in questions) if q]
    if qs:
        return {"intro": SECOND_REVIEWER, "lines": qs}
    r = (reasons or "").lower()
    if "ingestion" in r or "guardrail" in r or "trustworthy" in r:
        return {"intro": None, "lines": [_input_problem(r)[:1].upper() + _input_problem(r)[1:] + "."]}
    if "payment blocked" in r:
        return {"intro": None, "lines": ["A final safety check stopped the payment, so a person should look."]}
    return {"intro": SECOND_REVIEWER, "lines": ["Is everything on this invoice as expected? It needs a person's judgment."]}


# --- payment history notes -------------------------------------------------------------------
NOTE_PREVIEW = 80


def _strip_md(s: str) -> str:
    return s.replace("**", "")


def ledger_note(status: str, findings: list[Finding], questions: list[str] = (), reasons: str = "") -> str:
    """One plain sentence recorded with each payment-history row."""
    serious = [f for f in findings if f.severity == "hard_fail"]
    cautions = [f for f in findings if f.severity == "warning"]
    if status == "paid":
        if cautions:
            return f"Paid automatically. Every check passed; noted: {_lower_first(plain_finding(cautions[0])['sentence'])}."
        return "Paid automatically. Every check passed."
    if status == "rejected":
        if serious:
            more = f"; plus {len(serious) - 1} more problem{'s' if len(serious) > 2 else ''}" if len(serious) > 1 else ""
            return f"Rejected: {_lower_first(plain_finding(serious[0])['sentence'])}{more}."
        return "Rejected by the reviewers."
    held = [f for f in findings if f.requires_human] or [f for f in findings if f.severity == "warning"]
    if held:
        return f"Waiting for a person: {_lower_first(plain_finding(held[0])['sentence'])}."
    why = hold_explanation(findings, list(questions), reasons)
    first = _strip_md(why["lines"][0]).rstrip(".")
    if why["intro"]:
        return f"Waiting for a person. The second reviewer asked: {_lower_first(first)}."
    return f"Waiting for a person: {_lower_first(first)}."


def person_note(approved: bool, note: str = "", paid: float | None = None, total: float | None = None,
                already_paid: float = 0.0, currency: str = "USD") -> str:
    note = (note or "").strip().rstrip(".")
    if not approved:
        return f"Rejected by a person: {note}." if note else "Rejected by a person."
    text = "Approved by a person" + (f": {note}" if note else "") + "."
    if paid is not None and already_paid:
        text += (f" Paid the difference of {money(paid, currency)} (invoice {money(total, currency)}, "
                 f"{money(already_paid, currency)} already paid for the original).")
    elif paid is not None:
        text += f" Paid {money(paid, currency)}."
    return text


def preview(text: str, n: int = NOTE_PREVIEW) -> str:
    text = text or ""
    return text if len(text) <= n else text[: n - 1].rsplit(" ", 1)[0] + "…"


# --- timeline -------------------------------------------------------------------------------
@dataclass
class Step:
    title: str
    sentence: str
    state: str          # done | skipped | stopped | challenged
    indent: bool = False


_FORMAT = {"txt": "text", "pdf": "PDF", "csv": "spreadsheet (CSV)", "json": "JSON", "xml": "XML"}


def timeline(result) -> list[Step]:
    inv = result.invoice
    steps: list[Step] = []
    # 1) Reading
    if inv is None:
        steps.append(Step("Reading the invoice", _input_problem(" ".join(result.reasons)).capitalize() + ".",
                          "stopped"))
    else:
        fmt = _FORMAT.get((inv.source_file or "").rsplit(".", 1)[-1].lower(), "file")
        how = {"structured": "read directly", "rules": "read automatically",
               "llm": "read with AI help"}[inv.extraction_method]
        n = len(inv.line_items)
        extra = f" It took {result.ingest_attempts} tries to get a clean reading." if result.ingest_attempts > 1 else ""
        steps.append(Step("Reading the invoice", f"{n} item{'s' if n != 1 else ''} {how} from the {fmt} file.{extra}",
                          "done"))
    # 2) Checking
    if inv is not None:
        serious = sum(f.severity == "hard_fail" for f in result.findings)
        caution = sum(f.severity == "warning" for f in result.findings)
        if not serious and not caution:
            s = "Prices, stock, totals and duplicates all checked out."
        else:
            parts = []
            if serious:
                parts.append(f"{serious} serious problem{'s' if serious > 1 else ''}")
            if caution:
                parts.append(f"{caution} thing{'s' if caution > 1 else ''} to be careful about")
            s = "Found " + " and ".join(parts) + "."
        steps.append(Step("Checking the facts", s, "done" if not serious else "stopped"))
    # 3) Approval + 4) Second opinion
    if result.draft:
        first = result.draft.get("first_decision", result.draft["decision"])
        words = {"approve": "Approved for payment.", "reject": "Turned down.",
                 "human_review": "Sent to a person to decide."}
        steps.append(Step("Approval review", words[first], "done"))
        if not result.critic_rounds:
            why = ("the invoice was already turned down" if first == "reject"
                   else "it was already going to a person")
            steps.append(Step("Second opinion", f"Not needed: {why}.", "skipped"))
        for r in result.critic_rounds:
            if r["agree"]:
                steps.append(Step("Second opinion", "Agreed with the approval review.", "done",
                                  indent=len(result.critic_rounds) > 1))
            else:
                obj = (r["objections"] or ["raised a concern"])[0].rstrip(".")
                steps.append(Step("Second opinion", f"Challenged the decision: {obj}.", "challenged", indent=True))
        if len(result.critic_rounds) > 1:
            steps.append(Step("Approval review", "Took the second opinion into account: " +
                              words[result.draft["decision"]].lower(), "done"))
    # 5) Payment
    if result.status == "paid":
        p = result.payment or {}
        steps.append(Step("Payment", f"Paid {money(p.get('amount'))} to {str(p.get('vendor')).rstrip('.')}.",
                          "done"))
    elif result.status == "rejected":
        steps.append(Step("Payment", "No payment made.", "skipped"))
    else:
        steps.append(Step("Payment", "No payment yet: waiting for a person to decide.", "skipped"))
    return steps


# --- sample descriptions -------------------------------------------------------------------
SAMPLE_DESCRIPTIONS: dict[str, str] = {
    "invoice_1001.txt": "Clean order (text)",
    "invoice_1002.txt": "Orders more than we have in stock",
    "invoice_1003.txt": "Looks like fraud",
    "invoice_1004.json": "Clean order (JSON)",
    "invoice_1004_revised.json": "Revised version of an earlier invoice",
    "invoice_1005.json": "Large order, more than we have in stock",
    "invoice_1006.csv": "Clean order (spreadsheet)",
    "invoice_1007.csv": "Totals don't add up",
    "invoice_1008.txt": "Items we don't sell (sent as an email)",
    "invoice_1009.json": "No supplier name and a negative quantity",
    "invoice_1010.txt": "Rush order at a higher price",
    "invoice_1011.pdf": "Clean order (PDF)",
    "invoice_1011.txt": "Clean order (text)",
    "invoice_1012.pdf": "Scanned invoice with smudged numbers (PDF)",
    "invoice_1012.txt": "Scanned invoice with smudged numbers (text)",
    "invoice_1013.json": "Bulk order with repeated items (JSON)",
    "invoice_1013.pdf": "Bulk order with repeated items (PDF)",
    "invoice_1014.xml": "Billed in euros",
    "invoice_1015.csv": "Clean order with three items",
    "invoice_1016.json": "Includes an item we don't sell",
    "invoice_2001.txt": "Large clean order over $10,000",
    "invoice_2002.json": "A note that tries to instruct the system",
    "invoice_2003.csv": "Same item on two lines, too many in total",
    "invoice_2004.txt": "Orders exactly what we have in stock",
    "invoice_2005.json": "Large order of exactly $10,000",
}


def describe(filename: str) -> str:
    return SAMPLE_DESCRIPTIONS.get(filename, filename)


def sample_label(filename: str) -> str:
    """Dropdown label: invoice number, then the plain description, e.g. '1002 · Orders more than we have in stock'."""
    m = re.search(r"(\d{3,})", filename)
    return f"{m.group(1)} · {describe(filename)}" if m else describe(filename)
