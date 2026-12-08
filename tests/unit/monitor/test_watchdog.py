"""scripts/monitor/watchdog.py: 이상이면 False(→ exit 1), 정상이면 True."""

import importlib.util
from datetime import datetime, timedelta
from pathlib import Path
from types import SimpleNamespace

import pytest
import pytz

_PATH = Path(__file__).resolve().parents[3] / "scripts" / "monitor" / "watchdog.py"


@pytest.fixture
def watchdog(monkeypatch):
    spec = importlib.util.spec_from_file_location("watchdog_under_test", _PATH)
    assert spec and spec.loader
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    monkeypatch.setattr(mod, "SUPABASE_URL", "https://example.invalid")
    monkeypatch.setattr(mod, "SUPABASE_KEY", "anon")
    sent: list[str] = []
    monkeypatch.setattr(mod, "send_telegram_alert", sent.append)
    mod._sent = sent
    return mod


class _Query:
    def __init__(self, rows, error=None):
        self._rows, self._error = rows, error

    def select(self, *a, **k):
        return self

    def order(self, *a, **k):
        return self

    def limit(self, *a, **k):
        return self

    def gte(self, *a, **k):
        return self

    def execute(self):
        if self._error:
            raise self._error
        return SimpleNamespace(data=self._rows, count=len(self._rows))


def _client(rows, error=None):
    return SimpleNamespace(table=lambda name: _Query(rows, error))


def _row(hours_ago: float):
    ts = datetime.now(pytz.utc) - timedelta(hours=hours_ago)
    return {"created_at": ts.isoformat(), "title": "t", "agency": "FSC"}


def test_missing_credentials_is_failure(watchdog, monkeypatch):
    monkeypatch.setattr(watchdog, "SUPABASE_URL", None)
    assert watchdog.check_system_health() is False


def test_query_error_is_failure_and_alerts(watchdog, monkeypatch):
    monkeypatch.setattr(watchdog, "create_client", lambda u, k: _client([], OSError("dns")))
    assert watchdog.check_system_health() is False
    assert any("WATCHDOG ERROR" in m for m in watchdog._sent)


def test_empty_db_is_failure(watchdog, monkeypatch):
    monkeypatch.setattr(watchdog, "create_client", lambda u, k: _client([]))
    assert watchdog.check_system_health() is False


def test_stale_data_is_failure(watchdog, monkeypatch):
    monkeypatch.setattr(watchdog, "create_client", lambda u, k: _client([_row(7)]))
    assert watchdog.check_system_health() is False
    assert any("No new articles" in m for m in watchdog._sent)


def test_fresh_data_is_healthy(watchdog, monkeypatch):
    monkeypatch.setattr(watchdog, "create_client", lambda u, k: _client([_row(0.5)]))
    assert watchdog.check_system_health() is True
