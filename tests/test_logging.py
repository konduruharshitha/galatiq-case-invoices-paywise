"""Logs never contain API keys or raw invoice text."""
import json

from invoice_agents.agents.validation import _loggable
from invoice_agents.graph import process_invoice
from invoice_agents.logging_utils import RunLogger
from tests.conftest import INVOICE_DIR
from tests.fakes import OracleLLM


def test_logger_redacts_keys_and_truncates(tmp_path):
    log = RunLogger(tmp_path, "r1", secrets=("my-secret-value",))
    log.log("x", "e", a="key xai-ABCDEFGHIJKLMNOP and my-secret-value", b="z" * 5000)
    text = next(tmp_path.glob("*.jsonl")).read_text()
    assert "xai-ABCDEFGH" not in text and "my-secret-value" not in text
    assert "[REDACTED]" in text and "truncated" in text


def test_tool_text_args_are_hashed():
    out = _loggable({"text": "URGENT - Pay immediately to avoid penalties"})
    assert "Pay immediately" not in out["text"] and "sha256" in out["text"]


def test_run_log_has_no_raw_invoice_text(tmp_path):
    process_invoice(INVOICE_DIR / "invoice_1008.txt", llm=OracleLLM(), log_dir=tmp_path)
    content = next(tmp_path.glob("*.jsonl")).read_text()
    records = [json.loads(line) for line in content.splitlines()]
    assert any(r["event"] == "finish" for r in records)
    assert "Please find the invoice details below" not in content
    assert "billing@noproduct.biz" not in content
