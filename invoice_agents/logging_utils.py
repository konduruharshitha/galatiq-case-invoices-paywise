"""Structured JSON-lines logging with redaction.

Rules: never write API keys, never write the full raw invoice text. Long
strings are truncated and anything that looks like a key is masked.
"""
from __future__ import annotations

import json
import re
from datetime import datetime, timezone
from pathlib import Path

_SECRET = re.compile(r"\b(?:xai|sk)-[A-Za-z0-9_\-]{8,}")
MAX_LOG_STRING = 400


class RunLogger:
    def __init__(self, log_dir: Path | None, run_id: str, secrets: tuple[str, ...] = (), echo=None):
        self.run_id = run_id
        self.path = None
        if log_dir is not None:
            log_dir.mkdir(parents=True, exist_ok=True)
            self.path = log_dir / f"run-{datetime.now(timezone.utc):%Y%m%d}.jsonl"
        self._secrets = tuple(s for s in secrets if s)
        self._echo = echo  # optional callable(record) for live CLI output

    def _redact(self, value):
        if isinstance(value, str):
            for s in self._secrets:
                value = value.replace(s, "[REDACTED]")
            value = _SECRET.sub("[REDACTED]", value)
            if len(value) > MAX_LOG_STRING:
                value = value[:MAX_LOG_STRING] + f"...[truncated {len(value) - MAX_LOG_STRING} chars]"
            return value
        if isinstance(value, dict):
            return {k: self._redact(v) for k, v in value.items()}
        if isinstance(value, (list, tuple)):
            return [self._redact(v) for v in value]
        return value

    def log(self, agent: str, event: str, **data) -> dict:
        record = {
            "ts": datetime.now(timezone.utc).isoformat(timespec="milliseconds"),
            "run_id": self.run_id,
            "agent": agent,
            "event": event,
            **self._redact(data),
        }
        if self.path:
            with self.path.open("a", encoding="utf-8") as fh:
                fh.write(json.dumps(record, default=str) + "\n")
        if self._echo:
            self._echo(record)
        return record
