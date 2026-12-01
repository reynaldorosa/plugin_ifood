"""Migração e persistência das métricas de saúde do poller."""

import sqlite3

from ifood.storage import SyncStorage


def test_legacy_poller_table_gets_health_columns(tmp_path):
    db = tmp_path / "legacy.db"
    conn = sqlite3.connect(db)
    conn.execute("""CREATE TABLE sheets_poller_status (
        tenant_key TEXT PRIMARY KEY, last_success_at TEXT, last_error TEXT,
        consecutive_failures INTEGER NOT NULL DEFAULT 0, last_summary TEXT)""")
    conn.execute("INSERT INTO sheets_poller_status VALUES ('t1','2026-01-01',NULL,0,'ok')")
    conn.commit()
    conn.close()

    status = SyncStorage(db).get_poller_status("t1")
    assert status["last_summary"] == "ok"
    assert status["total_failures"] == 0
    assert status["next_retry_at"] is None
    SyncStorage(db)  # idempotente


def test_total_failures_accumulates_and_metrics_persist(tmp_path):
    s = SyncStorage(tmp_path / "n.db")
    kw = {"tenant_key": "t1", "last_success_at": None, "last_summary": None, "last_attempt_at": "a", "last_duration_ms": 12, "next_retry_at": "n"}
    s.update_poller_status(last_error="x", consecutive_failures=1, **kw)
    s.update_poller_status(last_error="x", consecutive_failures=2, **kw)
    s.update_poller_status(last_error=None, consecutive_failures=0, **kw)
    st = s.get_poller_status("t1")
    assert st["total_failures"] == 2
    assert st["consecutive_failures"] == 0
    assert st["last_duration_ms"] == 12

