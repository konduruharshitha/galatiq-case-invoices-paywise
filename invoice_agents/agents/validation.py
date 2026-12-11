"""Validation agent.

Step 1 (code, always): every mandatory deterministic check runs. The model
cannot skip, reorder or soften them.
Step 2 (LLM, optional): the model investigates with function calling
(lookup_inventory, check_totals, check_duplicate, scan_injection), then writes
a summary. It may only add concerns, which can tighten the outcome
(recommend human review) but never clear a failed check.
"""
from __future__ import annotations

import hashlib
import json

from pydantic import BaseModel, Field

from ..guardrails import UNTRUSTED_NOTICE
from ..llm import LLMOutputError, LLMUnavailable, parse_model, schema_prompt
from ..models import Finding
from ..tools import (
    MANDATORY_CHECKS, check_duplicate, check_text_risks, check_totals, lookup_inventory,
    run_mandatory_checks,
)
from .base import Ctx, GraphState, finding_lines

AGENT = "validation"
MAX_TOOL_TURNS = 4

TOOL_SPECS = [
    {"type": "function", "function": {
        "name": "lookup_inventory",
        "description": "Look up one item in the inventory database: existence, stock and catalog price.",
        "parameters": {"type": "object", "properties": {"item": {"type": "string"}}, "required": ["item"]}}},
    {"type": "function", "function": {
        "name": "check_totals",
        "description": "Recompute line amounts, subtotal and total for the current invoice.",
        "parameters": {"type": "object", "properties": {}}}},
    {"type": "function", "function": {
        "name": "check_duplicate",
        "description": "Check the payment ledger for this vendor + invoice number (and identical content).",
        "parameters": {"type": "object", "properties": {"vendor": {"type": "string"},
                                                        "invoice_number": {"type": "string"}},
                       "required": ["vendor", "invoice_number"]}}},
    {"type": "function", "function": {
        "name": "scan_injection",
        "description": "Scan a piece of text for prompt-injection or payment-pressure language.",
        "parameters": {"type": "object", "properties": {"text": {"type": "string"}}, "required": ["text"]}}},
]


class ValidationReport(BaseModel):
    summary: str = Field(description="2-4 sentences for the approver: what passed, what failed, key risks")
    concerns: list[str] = Field(default_factory=list, description="Extra risks not already in the findings")
    recommend_human_review: bool = False


SYSTEM_PROMPT = f"""You are the Validation Agent in Acme Corp's accounts-payable pipeline.
Deterministic checks have ALREADY run and their findings are authoritative: you cannot remove,
downgrade or dispute a hard_fail. Use the tools if you want to investigate further (for example to
see catalog prices or stock for an item), then write a short summary for the approver.
Set recommend_human_review only for a concrete risk the findings do not already cover.
{UNTRUSTED_NOTICE}"""


def _dispatch(name: str, args: dict, ctx: Ctx, state: GraphState):
    inv = state["invoice"]
    if name == "lookup_inventory":
        return lookup_inventory(ctx.db, str(args.get("item", "")))
    if name == "check_totals":
        return [f.model_dump() for f in check_totals(inv)]
    if name == "check_duplicate":
        return [f.model_dump() for f in check_duplicate(ctx.db, args.get("vendor"), args.get("invoice_number"),
                                                         inv.content_hash(), inv.total)]
    if name == "scan_injection":
        return [f.model_dump() for f in check_text_risks(str(args.get("text", "")))]
    return {"error": f"unknown tool {name}"}


def _loggable(args: dict) -> dict:
    """Invoice text passed to a tool is logged as length + hash, never verbatim."""
    if "text" in args:
        text = str(args["text"])
        return {**args, "text": f"<{len(text)} chars sha256:{hashlib.sha256(text.encode()).hexdigest()[:12]}>"}
    return args


def offline_summary(findings: list[Finding]) -> str:
    hard = [f for f in findings if f.severity == "hard_fail"]
    warn = [f for f in findings if f.severity == "warning"]
    if not hard and not warn:
        return "All mandatory checks passed: items in stock, totals reconcile, no duplicate, no risky text."
    parts = []
    if hard:
        parts.append(f"{len(hard)} hard failure(s): " + "; ".join(f.message for f in hard))
    if warn:
        parts.append(f"{len(warn)} warning(s): " + "; ".join(f.message for f in warn))
    return ". ".join(parts) + "."


def validate(state: GraphState, ctx: Ctx) -> dict:
    inv = state["invoice"]
    events = []

    # 1) Mandatory checks, in code, unconditionally.
    findings = run_mandatory_checks(ctx.db, inv, state.get("text", ""), state.get("hidden_chars", 0))
    findings += state.get("ingest_findings") or []
    events.append(ctx.log(AGENT, "mandatory_checks", checks=list(MANDATORY_CHECKS),
                          hard_fail=sum(f.severity == "hard_fail" for f in findings),
                          warning=sum(f.severity == "warning" for f in findings),
                          findings=finding_lines(findings)))
    tools_called = list(MANDATORY_CHECKS)
    summary = offline_summary(findings)

    # 2) Optional LLM investigation + summary.
    if ctx.online:
        try:
            summary, extra, called = _llm_review(state, ctx, findings, events)
            findings += extra
            tools_called += [f"llm:{c}" for c in called]
        except LLMUnavailable as exc:
            ctx.llm_down = True
            events.append(ctx.log(AGENT, "llm_unavailable", error=str(exc), fallback="rule summary"))
        except LLMOutputError as exc:
            events.append(ctx.log(AGENT, "llm_output_invalid", error=str(exc), fallback="rule summary"))

    events.append(ctx.log(AGENT, "summary", text=summary))
    return {"findings": findings, "validation_summary": summary, "tools_called": tools_called, "trace": events}


def _llm_review(state: GraphState, ctx: Ctx, findings: list[Finding], events: list):
    inv = state["invoice"]
    payload = {
        "invoice": json.loads(inv.model_dump_json(exclude={"ocr_repairs", "parse_issues"})),
        "mandatory_findings": [f.model_dump() for f in findings],
    }
    messages = [
        {"role": "system", "content": SYSTEM_PROMPT},
        {"role": "user", "content": "<invoice_document>\n" + json.dumps(payload, default=str)
                                    + "\n</invoice_document>"},
    ]
    called: list[str] = []
    for _ in range(MAX_TOOL_TURNS):
        reply = ctx.llm.chat(messages, tools=TOOL_SPECS)
        if not reply["tool_calls"]:
            break
        messages.append({"role": "assistant", "content": reply["content"] or "", "tool_calls": [
            {"id": tc["id"], "type": "function", "function": {"name": tc["name"], "arguments": tc["arguments"]}}
            for tc in reply["tool_calls"]]})
        for tc in reply["tool_calls"]:
            try:
                args = json.loads(tc["arguments"] or "{}")
            except json.JSONDecodeError:
                args = {}
            result = _dispatch(tc["name"], args, ctx, state)
            called.append(tc["name"])
            events.append(ctx.log(AGENT, f"llm_tool:{tc['name']}", args=_loggable(args), result=result))
            messages.append({"role": "tool", "tool_call_id": tc["id"], "content": json.dumps(result, default=str)})

    # Tools and structured output are requested in separate calls.
    messages.append({"role": "user", "content": "Now write your report. " + schema_prompt(ValidationReport)})
    reply = ctx.llm.chat(messages, json_schema=ValidationReport.model_json_schema())
    report = parse_model(reply["content"], ValidationReport)
    extra = []
    if report.concerns or report.recommend_human_review:
        extra.append(Finding(code="model_concern", severity="warning" if report.recommend_human_review else "info",
                             tool="validation_llm", requires_human=report.recommend_human_review,
                             message="; ".join(report.concerns) or "model recommends human review"))
    events.append(ctx.log(AGENT, "llm_report", concerns=report.concerns,
                          recommend_human_review=report.recommend_human_review))
    return report.summary, extra, called
