"""Testes do backoff do poller."""

from ifood.poller import MAX_RETRY_SECONDS, next_retry_delay


def test_backoff_doubles_from_interval():
    assert next_retry_delay(60, 60) == 120
    assert next_retry_delay(120, 60) == 240


def test_backoff_capped_at_ceiling():
    assert next_retry_delay(600, 60) == MAX_RETRY_SECONDS
    assert next_retry_delay(MAX_RETRY_SECONDS, 60) == MAX_RETRY_SECONDS


def test_backoff_respects_long_interval():
    assert next_retry_delay(1800, 1800) == 1800
    assert next_retry_delay(10, 30) == 60
