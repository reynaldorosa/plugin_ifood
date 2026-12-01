"""Alerta de falhas consecutivas do poller."""

from ifood import poller


def test_alert_only_at_threshold(monkeypatch):
    calls = []
    monkeypatch.setattr(poller, "notify_event", lambda *a, **k: calls.append(a))
    assert not poller.maybe_alert_failures(None, None, "t", 2, None, "E")
    assert poller.maybe_alert_failures(None, None, "t", 3, "2026-01-01", "E")
    assert not poller.maybe_alert_failures(None, None, "t", 4, "2026-01-01", "E")
    assert len(calls) == 1
    assert calls[0][3] == "poller-failing:2026-01-01"


def test_recovery_only_after_alerted_outage(monkeypatch):
    calls = []
    monkeypatch.setattr(poller, "notify_event", lambda *a, **k: calls.append(a))
    assert not poller.maybe_alert_recovery(None, None, "t", 2, None)
    assert poller.maybe_alert_recovery(None, None, "t", 5, "2026-01-01")
    assert len(calls) == 1
    assert calls[0][3] == "poller-recovered:2026-01-01"
