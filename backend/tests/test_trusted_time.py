"""الوقت الموثوق للرخصة يجب ألا يوقف البيع عندما ينقطع الإنترنت."""
import threading
import time

import pytest

from services import timezone_service as ts


@pytest.fixture(autouse=True)
def trusted_time_on(monkeypatch):
    monkeypatch.setenv("FLOWPOS_TRUSTED_TIME_ENABLED", "1")
    ts.clear_trusted_time_cache()
    yield
    ts.clear_trusted_time_cache()


def _offline(monkeypatch, delay=0.0):
    calls = []

    def query():
        calls.append(threading.current_thread().name)
        time.sleep(delay)
        raise RuntimeError("offline")

    monkeypatch.setattr(ts, "_query_ntp_snapshot", query)
    return calls


def _wait_for_refresh():
    deadline = time.monotonic() + 5
    while ts._REFRESH_RUNNING and time.monotonic() < deadline:
        time.sleep(0.01)


def test_offline_store_asks_once_then_answers_immediately(monkeypatch):
    calls = _offline(monkeypatch, delay=0.2)
    ts.trusted_utc_now()
    started = time.monotonic()
    for _ in range(50):
        assert ts.trusted_utc_now().source == "local_fallback"
    assert time.monotonic() - started < 0.2
    assert len(calls) == 1


def test_retry_after_failure_runs_outside_the_request(monkeypatch):
    calls = _offline(monkeypatch)
    ts.trusted_utc_now()
    monkeypatch.setattr(ts, "_RETRY_AFTER_FAILURE_SECONDS", 0)
    ts.trusted_utc_now()
    _wait_for_refresh()
    assert calls == [threading.current_thread().name, "trusted-time-refresh"]


def test_expired_cache_stays_trusted_while_refreshing(monkeypatch):
    good = ts._build_trusted_snapshot(utc_value=ts.datetime.now(ts.timezone.utc), source="ntp", trusted=True)
    monkeypatch.setattr(ts, "_query_ntp_snapshot", lambda: good)
    assert ts.trusted_utc_now().trusted
    _offline(monkeypatch)
    monkeypatch.setattr(ts, "_trusted_time_cache_seconds", lambda: 1)
    monkeypatch.setattr(ts, "_TRUSTED_TIME_CACHE", ts._TrustedTimeCache(
        ts.replace(good, fetched_at=good.fetched_at - ts.timedelta(hours=1)), time.monotonic() - 3600,
    ))
    snapshot = ts.trusted_utc_now()
    _wait_for_refresh()
    assert snapshot.trusted and snapshot.source == "ntp_cache"
    assert (snapshot.utc_now - good.utc_now).total_seconds() == pytest.approx(3600, abs=5)


def test_activation_always_asks_directly(monkeypatch):
    calls = _offline(monkeypatch)
    ts.trusted_utc_now()
    ts.trusted_utc_now(force_refresh=True)
    assert len(calls) == 2
