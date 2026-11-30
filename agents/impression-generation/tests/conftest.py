import pytest


@pytest.fixture(autouse=True)
def _signed_negation_switch_unset(monkeypatch):
    """#140's switch changes which critical flags the handler returns, so no test may inherit it
    from the dev shell. The tests that want it set it themselves (test_signed_negation.py)."""
    monkeypatch.delenv("IMPRESSION_SIGNED_NEGATION_CLEARS_AI_FLAG", raising=False)
