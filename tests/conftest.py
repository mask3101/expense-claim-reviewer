"""Every test runs against a fresh temporary workspace, never the real one."""
import pytest

_PATHS = ("INBOX", "PROCESSED", "OUTBOX", "SESSIONS_FILE", "AUDIT_FILE")


@pytest.fixture(autouse=True)
def tmp_workspace(tmp_path, monkeypatch):
    from core import config
    rels = {n: getattr(config, n).relative_to(config.WORKSPACE) for n in _PATHS}
    monkeypatch.setenv("EXPENSE_WORKSPACE", str(tmp_path))
    monkeypatch.setattr(config, "WORKSPACE", tmp_path)
    for name, rel in rels.items():
        monkeypatch.setattr(config, name, tmp_path / rel)
    config.ensure_dirs()
    yield tmp_path
