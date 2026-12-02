import sys
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

import clinic  # noqa: E402


@pytest.fixture
def db(tmp_path, monkeypatch):
    """Fresh, seeded clinic DB per test (never touches the real clinic.db)."""
    monkeypatch.setattr(clinic, "DB_PATH", tmp_path / "clinic.db")
    clinic.init_db()
    return clinic
