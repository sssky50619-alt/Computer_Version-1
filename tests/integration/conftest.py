import pytest

from conversation import service


@pytest.fixture
def approved_safety(monkeypatch):
    monkeypatch.setattr(service, "crisis_text_approved", lambda: True)
