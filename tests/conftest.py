import pytest


@pytest.fixture(autouse=True)
def _rewind_data(tmp_path_factory, monkeypatch):
    """Keep anything that reads REWIND_DATA off the real Sprite path."""
    monkeypatch.setenv("REWIND_DATA", str(tmp_path_factory.mktemp("rewind-data")))
