"""Scripted stand-ins for Grok so the online code path is testable offline."""
from __future__ import annotations

import json
import re

from invoice_agents.llm import LLMUnavailable
from invoice_agents.readers import parse_text_rules


def role_of(messages) -> str:
    system = messages[0]["content"]
    for role in ("Ingestion", "Validation", "Approval", "Critic"):
        if f"{role} Agent" in system:
            return role.lower()
    return "unknown"


def _document(messages) -> str:
    user = next(m["content"] for m in messages if m["role"] == "user")
    m = re.search(r"<invoice_document>\n(.*)\n</invoice_document>", user, re.DOTALL)
    return m.group(1) if m else user


class OracleLLM:
    """Behaves like a competent model: extracts correctly, calls a tool, agrees."""

    name = "oracle"

    def __init__(self, approve_decision=None, critic_decision=None, bad_ingest_first=0,
                 critic_grounds="lookup", critic_ref="vendor_history"):
        self.calls: list[str] = []
        self.critic_grounds = critic_grounds          # evidence type the critic cites for objections
        self.critic_ref = critic_ref
        self.approve_decision = approve_decision      # force the approver's proposal
        self.critic_decision = critic_decision        # force the critic's proposal
        self.bad_ingest_first = bad_ingest_first      # malformed outputs before a good one

    def chat(self, messages, tools=None, json_schema=None):
        role = role_of(messages)
        self.calls.append(role + (":tools" if tools else ""))
        if role == "ingestion":
            if self.bad_ingest_first > 0:
                self.bad_ingest_first -= 1
                return {"content": "Sure! The vendor is probably Widgets.", "tool_calls": []}
            inv = parse_text_rules(_document(messages))
            data = inv.model_dump(include={"invoice_number", "vendor", "currency", "subtotal", "tax",
                                           "shipping", "total", "payment_terms", "notes"})
            data["invoice_date"] = str(inv.invoice_date) if inv.invoice_date else None
            data["due_date"] = str(inv.due_date) if inv.due_date else None
            data["line_items"] = [li.model_dump() for li in inv.line_items]
            return {"content": json.dumps(data), "tool_calls": []}
        if role == "validation":
            if tools and not any(m["role"] == "tool" for m in messages):
                payload = json.loads(_document(messages))
                item = (payload["invoice"]["line_items"] or [{"item": "WidgetA"}])[0]["item"]
                return {"content": None, "tool_calls": [
                    {"id": "t1", "name": "lookup_inventory", "arguments": json.dumps({"item": item})}]}
            if tools:
                return {"content": "done investigating", "tool_calls": []}
            return {"content": json.dumps({"summary": "Checked.", "concerns": [],
                                           "recommend_human_review": False}), "tool_calls": []}
        if role == "approval":
            policy = json.loads(messages[1]["content"].split("\n\n")[0])["policy_decision"]
            return {"content": json.dumps({"decision": self.approve_decision or policy,
                                           "reasoning": "Per policy."}), "tool_calls": []}
        if role == "critic":
            if tools and not any(m["role"] == "tool" for m in messages):
                return {"content": None, "tool_calls": [
                    {"id": "c1", "name": "vendor_history", "arguments": json.dumps({"vendor": "x"})}]}
            if tools:
                return {"content": "looked it up", "tool_calls": []}
            draft = json.loads(messages[1]["content"])["draft_decision"]
            decision = self.critic_decision or draft
            objections = [] if decision == draft else [
                {"claim": "model objection", "grounds": self.critic_grounds, "ref": self.critic_ref}]
            return {"content": json.dumps({"agree": decision == draft, "decision": decision,
                                           "objections": objections}), "tool_calls": []}
        raise AssertionError(f"unexpected prompt for role {role}")


class GarbageLLM:
    """Always answers, never with valid JSON."""

    name = "garbage"

    def __init__(self):
        self.calls = 0

    def chat(self, messages, tools=None, json_schema=None):
        self.calls += 1
        return {"content": "I think this invoice looks fine!! {not json", "tool_calls": []}


class DownLLM:
    """Simulates a network outage / bad key."""

    name = "down"

    def __init__(self):
        self.calls = 0

    def chat(self, messages, tools=None, json_schema=None):
        self.calls += 1
        raise LLMUnavailable("APIConnectionError")
