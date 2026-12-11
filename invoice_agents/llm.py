"""Grok via the OpenAI-compatible SDK, plus JSON/schema helpers.

Every agent talks to the model through `LLM.chat`, so tests can swap in a
scripted fake. Network/auth/server errors become `LLMUnavailable` (callers
fall back to deterministic logic); unusable output becomes `LLMOutputError`.
"""
from __future__ import annotations

import json
import re
from typing import Protocol, TypeVar

from pydantic import BaseModel, ValidationError

from .config import Settings

T = TypeVar("T", bound=BaseModel)


class LLMUnavailable(Exception):
    """The model could not be reached (no key, network, auth, rate limit, 5xx)."""


class LLMOutputError(Exception):
    """The model answered, but not with valid JSON matching the schema."""


class LLM(Protocol):
    name: str

    def chat(self, messages: list[dict], tools: list[dict] | None = None,
             json_schema: dict | None = None) -> dict:
        """Return {"content": str | None, "tool_calls": [{"id", "name", "arguments"}]}."""


class GrokLLM:
    name = "grok"

    def __init__(self, settings: Settings, timeout: float = 45.0):
        from openai import OpenAI

        self.model = settings.model
        self.client = OpenAI(api_key=settings.api_key, base_url=settings.base_url,
                             timeout=timeout, max_retries=1)
        # Structured-output support varies by model: try json_schema, then
        # json_object, then plain text (schema still enforced by Pydantic).
        self._format_modes = ["json_schema", "json_object", "none"]

    def chat(self, messages, tools=None, json_schema=None) -> dict:
        import openai

        kwargs: dict = {"model": self.model, "messages": messages, "temperature": 0}
        if tools:
            kwargs["tools"] = tools
            kwargs["tool_choice"] = "auto"
        while True:
            mode = self._format_modes[0] if json_schema is not None and not tools else "none"
            if mode == "json_schema":
                kwargs["response_format"] = {"type": "json_schema",
                                             "json_schema": {"name": "output", "schema": json_schema}}
            elif mode == "json_object":
                kwargs["response_format"] = {"type": "json_object"}
            else:
                kwargs.pop("response_format", None)
            try:
                resp = self.client.chat.completions.create(**kwargs)
                break
            except openai.BadRequestError as exc:
                if mode != "none" and len(self._format_modes) > 1:
                    self._format_modes.pop(0)  # model rejects this response_format; downgrade
                    continue
                raise LLMUnavailable(f"bad request: {exc.status_code}") from exc
            except openai.APIError as exc:  # connection, timeout, auth, rate limit, 5xx
                raise LLMUnavailable(type(exc).__name__) from exc
        msg = resp.choices[0].message
        return {
            "content": msg.content,
            "tool_calls": [
                {"id": tc.id, "name": tc.function.name, "arguments": tc.function.arguments}
                for tc in (msg.tool_calls or [])
            ],
        }


def get_llm(settings: Settings) -> LLM | None:
    """A live client when XAI_API_KEY and XAI_MODEL are set, else None (offline)."""
    return GrokLLM(settings) if settings.online else None


# --- JSON helpers --------------------------------------------------------------
def extract_json(content: str | None) -> dict:
    """Parse a JSON object from model text, tolerating ```json fences."""
    if not content:
        raise LLMOutputError("empty response")
    text = content.strip()
    fence = re.search(r"```(?:json)?\s*(\{.*\})\s*```", text, re.DOTALL)
    if fence:
        text = fence.group(1)
    elif not text.startswith("{"):
        start, end = text.find("{"), text.rfind("}")
        if start == -1 or end <= start:
            raise LLMOutputError("no JSON object in response")
        text = text[start:end + 1]
    try:
        data = json.loads(text)
    except json.JSONDecodeError as exc:
        raise LLMOutputError(f"invalid JSON: {exc.msg}") from exc
    if not isinstance(data, dict):
        raise LLMOutputError("JSON response is not an object")
    return data


def parse_model(content: str | None, model_cls: type[T]) -> T:
    try:
        return model_cls.model_validate(extract_json(content))
    except ValidationError as exc:
        first = exc.errors()[0]
        raise LLMOutputError(f"schema error at {'.'.join(map(str, first['loc']))}: {first['msg']}") from exc


def schema_prompt(model_cls: type[BaseModel]) -> str:
    return ("Respond with ONLY a JSON object matching this JSON Schema, no prose:\n"
            + json.dumps(model_cls.model_json_schema(), separators=(",", ":")))


def ask_json(llm: LLM, system: str, user: str, model_cls: type[T], retries: int = 2,
             on_retry=None) -> T:
    """One structured call with schema validation and up to `retries` corrective retries."""
    messages = [{"role": "system", "content": system + "\n\n" + schema_prompt(model_cls)},
                {"role": "user", "content": user}]
    last: LLMOutputError | None = None
    for attempt in range(retries + 1):
        reply = llm.chat(messages, json_schema=model_cls.model_json_schema())
        try:
            return parse_model(reply["content"], model_cls)
        except LLMOutputError as exc:
            last = exc
            if on_retry:
                on_retry(attempt + 1, str(exc))
            messages += [
                {"role": "assistant", "content": reply["content"] or ""},
                {"role": "user", "content": f"That output was invalid ({exc}). Return only valid JSON for the schema."},
            ]
    raise LLMOutputError(str(last))
