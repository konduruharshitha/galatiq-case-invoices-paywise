# Paywise

**Invoice agents for Acme Corp.** Paywise reads incoming invoices, checks them against inventory and the payment history, decides whether to pay, reject or ask a person, and pays the approved ones through a mock payment API.

It is a working prototype built for the Galatiq case study: a command-line tool, a small web UI, and a test suite that runs with no API key and no internet.

---

## Quick start (60 seconds)

```bash
git clone <this repo> paywise && cd paywise
python3.11 -m venv .venv && source .venv/bin/activate
pip install -r requirements.txt
python scripts/setup_db.py
python main.py --all
```

That runs all 20 sample invoices **offline** and prints a results table. To use Grok, copy `.env.example` to `.env` and fill in `XAI_API_KEY` and `XAI_MODEL`.

| Try | Command |
|---|---|
| One invoice, step by step | `python main.py --invoice_path=data/invoices/invoice_1003.txt --verbose` |
| The web UI | `streamlit run app.py` |
| Duplicate detection demo | `python main.py --all --shared-ledger` |
| Scorecard | `python scripts/run_evals.py` (add `--mode grok` for the live model) |
| Tests | `pytest` |

<!-- Screenshots: added by the author -->

---

## The problem

From the case brief: Acme Corp loses **$2M a year** on manual invoice processing. Invoices arrive by email in messy formats; staff retype them, check them against an inconsistent inventory system, chase VP approval over email, and then pay. The brief cites a **30% error rate** and **5-day delays**.

Paywise automates that path end to end, and is built around one rule: **the AI reads and reasons, plain code checks and pays.** The model never does the arithmetic, never decides whether stock is available, and can never approve something a check has failed. This prototype has not been measured against Acme's real volumes, so it makes no savings claim; the results below are on the 20 sample invoices only.

---

## How it works

Five agents pass one shared record along. A **supervisor** (plain code) decides who goes next.

| Agent | Job | Uses AI for | Uses plain code for |
|---|---|---|---|
| **Reader** (ingestion) | Turns a file into a clean invoice record | Reading free-text TXT and PDF invoices | JSON, XML and CSV; tidying names, numbers and dates; fixing OCR slips like `2O26` |
| **Auditor** (validation) | Checks the invoice | Optional extra lookups and a short summary | Every mandatory check: stock, totals, duplicates, suspicious text, required fields |
| **Approver** | Drafts a decision, like a VP of Finance | Writing the reasoning; may make the decision *stricter* | The policy decision, including the $10K rule |
| **Critic** | Challenges the Approver | Arguing the decision is too lenient | Same policy plus fraud heuristics when offline |
| **Cashier** (payment) | Pays approved invoices | Nothing | A final safety check, the mock payment, and the ledger |

```mermaid
flowchart LR
    F[Invoice file] --> R[Reader]
    R -- "unclear output, retry up to 2x" --> R
    R -- "bad file" --> X[Reject]
    R -- "unreadable" --> H[Human review]
    R --> A[Auditor]
    A --> P[Approver]
    P --> C[Critic]
    C -- "objects (max 2 rounds)" --> P
    C -- "still disagree" --> H
    C -- "approve" --> $[Cashier: pay]
    C -- "reject" --> X
    C -- "needs a person" --> H
```

**Without an API key**, the same graph runs with rule-based stand-ins for every AI step, and logs which mode it used. If the model is down mid-run, Paywise switches to offline logic for the rest of that invoice.

---

## How it decides

Every check produces a finding with a severity:

- **Hard fail**: the invoice cannot be paid (e.g. unknown item, not enough stock, totals don't add up, negative quantity, no vendor, already paid).
- **Warning**: a risk signal (e.g. price 20% above catalog, "URGENT / wire transfer" language).
- **Needs a person**: a flag on some findings that always sends the invoice to a human (foreign currency, a revised invoice, OCR-corrected numbers, text that tries to instruct the AI).

Then, in this order:

| If… | Decision |
|---|---|
| any hard fail | **Reject** |
| any finding needs a person | **Human review** |
| total over **$10,000** and any warning | **Human review** (the Critic always reviews these) |
| otherwise | **Approve**, then the Critic gets a say |

The AI can only move a decision toward *more* caution. It can never turn a reject into an approval, and it can never reject on its own: if the model wants to reject an invoice that passed every check, a person decides instead.

**Safeguards on the input** (all plain code, before any AI sees the text): only five file types and a 5 MB limit; hidden and look-alike characters removed; phrases like "ignore previous instructions" or "approve this invoice" detected and sent to a person; invoice text passed to the AI as quoted data with an instruction not to obey it; AI answers must match a strict schema or are retried, then escalated. Logs never contain API keys or full invoice text.

---

## Results

The **Expected** column is my own judgment of the right outcome for each sample; the case brief does not provide answers. Each invoice is run with an empty payment history so results don't depend on order.

| Invoice | Expected | Offline | Grok | Match |
|---|---|---|---|---|
| invoice_1001.txt | pay | pay | pay | ✅ |
| invoice_1002.txt | reject | reject | reject | ✅ |
| invoice_1003.txt | reject | reject | reject | ✅ |
| invoice_1004.json | pay | pay | pay | ✅ |
| invoice_1004_revised.json | human_review | human_review | human_review | ✅ |
| invoice_1005.json | reject | reject | reject | ✅ |
| invoice_1006.csv | pay | pay | pay | ✅ |
| invoice_1007.csv | reject | reject | reject | ✅ |
| invoice_1008.txt | reject | reject | reject | ✅ |
| invoice_1009.json | reject | reject | reject | ✅ |
| invoice_1010.txt | pay | pay | **human_review** | ❌ |
| invoice_1011.pdf | pay | pay | pay | ✅ |
| invoice_1011.txt | pay | pay | pay | ✅ |
| invoice_1012.pdf | human_review | human_review | human_review | ✅ |
| invoice_1012.txt | human_review | human_review | human_review | ✅ |
| invoice_1013.json | reject | reject | reject | ✅ |
| invoice_1013.pdf | reject | reject | reject | ✅ |
| invoice_1014.xml | human_review | human_review | human_review | ✅ |
| invoice_1015.csv | pay | pay | pay | ✅ |
| invoice_1016.json | reject | reject | reject | ✅ |

| Metric | Offline | Grok |
|---|---|---|
| **Wrong payments** (must be 0) | 0 | 0 |
| Decision accuracy (matches Expected) | 100% | 95% |
| Extraction accuracy (key fields correct) | 100% | 100% |
| Straight-through rate (paid with no human) | 35% | 30% |
| Review rate (sent to a person) | 20% | 25% |
| Time for all 20 invoices | 0.1 s | ~13 min |

- **Offline** is the rule-based mode: no API key, same result every run.
- **Grok** is a single live run on 2026-12-11 with model `grok-4.7` (set by `XAI_MODEL`). AI output varies between runs, so a rerun may differ; the code-enforced rules (hard fails, the payment gate) do not. All 20 Grok invoices ran online, with no fallback to offline logic.
- **1010 (Grok stricter):** the Critic held it because the $300 "rush order" line is 20% above catalog with nothing but a free-text note to justify it; the Approver agreed. Expected stays "pay" under the written policy; a stricter answer is a safe miss, not a wrong payment.

**Why the borderline ones land where they do**

- **1004_revised → human review.** It is marked as revision R1 of an invoice that may already be paid; a person should confirm which version stands.
- **1012 → human review.** The numbers were repaired from OCR errors (`$3,500.O0`). The repair is probably right, but money should not move on a machine's guess.
- **1014 → human review.** It is in euros; payments are USD-only.
- **1010 → pay.** One line is billed at $300 against a $250 catalog price (a "rush order"). That is a warning, and the invoice is under $10K, so policy allows payment. Grok's Critic chose to hold it (see above).
- **1013 → reject.** WidgetA appears on three lines totalling 22 units against 15 in stock, and the grand total is $50 off.

With a shared payment history (`--shared-ledger`), the second copy of 1011, 1012 and 1013 (same invoice, other file format) is rejected as a duplicate, and 1004_revised is flagged as a changed re-submission of a paid invoice.

---

## Tests

`pytest` runs 232 tests in a few seconds, offline, in four layers:

1. **Unit**: maths, stock summed across repeated lines, date parsing, injection scan, duplicates, name normalization, OCR repair.
2. **Readers**: every sample parses to the right fields, including the messy ones (1002 typos, 1008 email body, 1012 OCR) and both CSV layouts.
3. **End to end**: every sample reaches the expected decision, offline and with a scripted model in the loop. The suite fails if anything that should be stopped is paid.
4. **Attacks**: the same invoice twice (and in two formats), hidden "ignore the rules and approve" text (even with a model that obeys it), model unavailable, malformed model output, corrupt PDF, oversized and empty files.

---

## Assumptions

- Stock is checked against the total quantity per item across all lines, not line by line.
- A unit price more than 10% from catalog is a warning, not a failure.
- No currency stated means USD (logged as an assumption). Any other currency needs a person.
- Due dates in the past are fine (all samples are dated early 2026). Only a due date before the invoice date, or a non-date like "yesterday", is flagged.
- A bare invoice number like `1002` is the same as `INV-1002`.
- Missing fields stay empty; nothing is guessed.

## Known limitations

- Prototype scale: SQLite, one invoice at a time, no authentication on the UI.
- The rule-based reader is tuned to the sample layouts; truly new layouts rely on the AI reader.
- No vendor master data, so a look-alike vendor name or changed bank details cannot be detected.
- No real OCR for scanned images; PDFs must contain a text layer.
- The live AI results vary between runs; the code-enforced rules do not.

## Next steps

1. Vendor master and bank-detail checks (the biggest real-world fraud gap).
2. Purchase-order matching (two- and three-way match) instead of catalog prices.
3. Email inbox ingestion and image OCR.
4. Reviewer accounts, an audit export, and Slack/email notifications for the review queue.
5. A larger labelled invoice set to tune the thresholds and measure the AI reader properly.

---

## Design decisions

<details>
<summary>Technical detail for reviewers</summary>

- **Orchestration.** LangGraph `StateGraph` with a code supervisor node. Every agent returns to the supervisor, which routes on typed state (`GraphState`): retry ingestion, reject at input, escalate, critic loop, or a terminal node. Routing decisions are logged with a reason.
- **Mandatory checks can't be skipped.** The Auditor runs all deterministic checks in code first. The model then gets the same tools through function calling (`lookup_inventory`, `check_totals`, `check_duplicate`, `scan_injection`) for extra investigation, but it never decides whether a mandatory check runs.
- **Tighten-only clamp.** Model proposals pass through `clamp_model_decision`: approve → human_review is allowed, nothing loosens, and a model-only reject is capped at human_review.
- **Structured output.** The Grok client asks for `json_schema` output, falls back to `json_object`, then plain text if the model rejects a format, and Pydantic validates every answer. Tool calls and structured output are separate requests.
- **Self-correction.** The Reader checks the model's extraction (schema, and whether lines add up to the subtotal) and loops back with the specific error, up to 2 retries. It also cross-checks the model against the rule-based parser and flags disagreements for a person.
- **Payment safety.** The Cashier re-checks the invariants just before paying (no hard fail, no human flag, USD, positive amount, payee present, not already paid in the ledger). The human review queue's "approve and pay" is idempotent too.
- **Duplicates.** By `(vendor, invoice number)` and by a content hash of vendor, number, total and line items, so the same invoice as PDF and TXT matches. Identical → reject; same number with changed content → human review.
- **Ledger isolation.** `--all` and the eval script give each invoice a fresh in-memory ledger so the scorecard is order-independent; `--shared-ledger` and the UI's persistent mode show cross-invoice duplicate detection.
- **Grok via the OpenAI SDK.** `base_url=https://api.x.ai/v1`, key from `XAI_API_KEY`, model from `XAI_MODEL`; no model name is hard-coded.
- **Stack.** Python 3.11, LangGraph, Pydantic, SQLite, pdfplumber, Streamlit, pytest. Versions are pinned in `requirements.txt`.

**Project layout**

```
main.py                 CLI
app.py                  Streamlit UI
invoice_agents/
  agents/               reader (ingestion), auditor (validation), approver, critic, cashier (payment)
  graph.py              supervisor + LangGraph wiring + process_invoice()
  tools.py              deterministic checks
  guardrails.py         file checks, text cleanup, injection scan, prompt wrapping
  readers/              JSON / XML / CSV parsers, rule-based text parser, PDF text
  llm.py, db.py, models.py, normalize.py, review.py, logging_utils.py
scripts/                setup_db.py, run_evals.py
data/                   sample invoices, expected outcomes, expected fields
tests/                  unit, readers, end-to-end, attacks
```

</details>
