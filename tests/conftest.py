import os
import sys
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

# The suite must pass with no API key and no internet.
os.environ["XAI_API_KEY"] = ""
os.environ["XAI_MODEL"] = ""

INVOICE_DIR = ROOT / "data" / "invoices"


@pytest.fixture
def db():
    from invoice_agents.db import Database

    d = Database.fresh()
    yield d
    d.close()
