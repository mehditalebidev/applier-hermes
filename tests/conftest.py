import pytest

from app import config, db


@pytest.fixture(autouse=True)
def isolated_db(tmp_path, monkeypatch):
    # The browser worker and API poller need separate SQLite connections.
    # StaticPool shares one connection across threads, which can crash CPython.
    monkeypatch.setattr(config, "PROFILE_PATH", config.PROFILE_SAMPLE_PATH)
    monkeypatch.setattr(config, "DATA_DIR", tmp_path)
    monkeypatch.setattr(config, "DOCS_DIR", tmp_path / "docs")
    monkeypatch.setenv("JT_NO_SCHEDULER", "1")
    db.reset_engine(f"sqlite:///{tmp_path / 'tracker.db'}")
    yield
