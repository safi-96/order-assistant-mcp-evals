import os
import sys
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))


@pytest.fixture(scope="session", autouse=True)
def isolated_data(tmp_path_factory):
    """Every test run uses its own fresh database and audit log."""
    from order_assistant.db import create_database

    work = tmp_path_factory.mktemp("shop")
    os.environ["SHOP_DB_PATH"] = str(work / "shop.db")
    os.environ["AUDIT_LOG_PATH"] = str(work / "audit.jsonl")
    create_database(Path(os.environ["SHOP_DB_PATH"]))
    yield work
