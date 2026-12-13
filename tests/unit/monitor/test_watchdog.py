"""scripts/monitor/watchdog.py: 이상이면 False(→ exit 1), 정상이면 True."""

import importlib.util
from datetime import datetime, timedelta
from pathlib import Path
from types import SimpleNamespace

import pytest
import pytz

_PATH = Path(__file__).resolve().parents[3] / "scripts" / "monitor" / "watchdog.py"

# 2026-12-09(수) 15:00 KST = 06:00 UTC → 평일 낮(신선도 판단 시간대)
WEEKDAY_AFTERNOON = datetime(2026, 12, 9, 6, 0, tzinfo=pytz.utc)
# 2026-12-09(수) 03:00 KST → 평일 새벽
WEEKDAY_NIGHT = datetime(2026, 12, 8, 18, 0, tzinfo=pytz.utc)
# 2026-12-12(토) 15:00 KST → 주말
SATURDAY_AFTERNOON = datetime(2026, 12, 12, 6, 0, tzinfo=pytz.utc)


@pytest.fixture
def watchdog(monkeypatch):
    spec = importlib.util.spec_from_file_location("watchdog_under_test", _PATH)
    assert spec and spec.loader
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    monkeypatch.setattr(mod, "SUPABASE_URL", "https://example.invalid")
    monkeypatch.setattr(mod, "SUPABASE_KEY", "anon")
    # 기본은 수집기 확인을 건너뛴다(각 테스트에서 켬)
    monkeypatch.setattr(mod, "GITHUB_TOKEN", None)
    monkeypatch.setattr(mod, "GITHUB_REPOSITORY", None)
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


def _row(now: datetime, hours_ago: float):
    ts = now - timedelta(hours=hours_ago)
    # Supabase가 실제로 돌려준 형태: 소수점 5자리(Python 3.10 fromisoformat이 못 읽음)
    created_at = ts.strftime("%Y-%m-%dT%H:%M:%S.") + f"{ts.microsecond // 10:05d}+00:00"
    return {"created_at": created_at, "title": "t", "agency": "FSC"}


def _use_db(watchdog, monkeypatch, rows, error=None):
    monkeypatch.setattr(watchdog, "create_client", lambda u, k: _client(rows, error))


# --- 기본 실패 경로 -------------------------------------------------------

def test_missing_credentials_is_failure(watchdog, monkeypatch):
    monkeypatch.setattr(watchdog, "SUPABASE_URL", None)
    assert watchdog.check_system_health(WEEKDAY_AFTERNOON) is False


def test_query_error_is_failure_and_alerts(watchdog, monkeypatch):
    _use_db(watchdog, monkeypatch, [], OSError("dns"))
    assert watchdog.check_system_health(WEEKDAY_AFTERNOON) is False
    assert any("WATCHDOG ERROR" in m for m in watchdog._sent)


def test_empty_db_is_failure(watchdog, monkeypatch):
    _use_db(watchdog, monkeypatch, [])
    assert watchdog.check_system_health(WEEKDAY_NIGHT) is False


def test_five_digit_fraction_timestamp_parses(watchdog, monkeypatch):
    """회귀: '2026-12-13T03:02:26.80669+00:00'에서 'Invalid isoformat string'으로 실패했다."""
    now = datetime(2026, 12, 13, 3, 25, tzinfo=pytz.utc)
    _use_db(watchdog, monkeypatch, [{"created_at": "2026-12-13T03:02:26.80669+00:00", "title": "t", "agency": "FSC"}])
    assert watchdog.check_system_health(now) is True
    assert not any("WATCHDOG ERROR" in m for m in watchdog._sent)


# --- 데이터 신선도: 평일 낮에만 판단 ----------------------------------------

def test_fresh_data_is_healthy(watchdog, monkeypatch):
    _use_db(watchdog, monkeypatch, [_row(WEEKDAY_AFTERNOON, 0.5)])
    assert watchdog.check_system_health(WEEKDAY_AFTERNOON) is True
    assert watchdog._sent == []


def test_stale_on_weekday_afternoon_is_failure(watchdog, monkeypatch):
    _use_db(watchdog, monkeypatch, [_row(WEEKDAY_AFTERNOON, 7)])
    assert watchdog.check_system_health(WEEKDAY_AFTERNOON) is False
    assert any("No new articles" in m for m in watchdog._sent)


@pytest.mark.parametrize("now", [WEEKDAY_NIGHT, SATURDAY_AFTERNOON], ids=["weekday-night", "saturday"])
def test_stale_outside_business_hours_is_not_alert(watchdog, monkeypatch, now):
    _use_db(watchdog, monkeypatch, [_row(now, 26)])
    assert watchdog.check_system_health(now) is True
    assert watchdog._sent == []


# --- 수집기 생존: 시간대와 무관 --------------------------------------------

def _enable_collector(watchdog, monkeypatch, last):
    monkeypatch.setattr(watchdog, "GITHUB_TOKEN", "t")
    monkeypatch.setattr(watchdog, "GITHUB_REPOSITORY", "o/r")
    monkeypatch.setattr(watchdog, "latest_collector_success", lambda: last)


def test_collector_recent_is_healthy(watchdog, monkeypatch):
    _enable_collector(watchdog, monkeypatch, WEEKDAY_NIGHT - timedelta(minutes=20))
    _use_db(watchdog, monkeypatch, [_row(WEEKDAY_NIGHT, 9)])
    assert watchdog.check_system_health(WEEKDAY_NIGHT) is True


def test_collector_stopped_is_failure_even_at_night(watchdog, monkeypatch):
    _enable_collector(watchdog, monkeypatch, WEEKDAY_NIGHT - timedelta(hours=3))
    _use_db(watchdog, monkeypatch, [_row(WEEKDAY_NIGHT, 9)])
    assert watchdog.check_system_health(WEEKDAY_NIGHT) is False
    assert any("Collector has not succeeded" in m for m in watchdog._sent)


def test_collector_never_succeeded_is_failure(watchdog, monkeypatch):
    _enable_collector(watchdog, monkeypatch, None)
    _use_db(watchdog, monkeypatch, [_row(WEEKDAY_NIGHT, 1)])
    assert watchdog.check_system_health(WEEKDAY_NIGHT) is False


# --- 정상 보고: 09시·18시(KST)에만 ------------------------------------------

@pytest.mark.parametrize("utc_hour,expect_report", [(0, True), (9, True), (6, False)])
def test_daily_report_hours(watchdog, monkeypatch, utc_hour, expect_report):
    now = datetime(2026, 12, 9, utc_hour, 23, tzinfo=pytz.utc)  # KST = UTC+9
    _use_db(watchdog, monkeypatch, [_row(now, 0.2)])
    assert watchdog.check_system_health(now) is True
    assert any("Daily Health Report" in m for m in watchdog._sent) is expect_report
