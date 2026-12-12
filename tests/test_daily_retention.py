import sqlite3
from concurrent.futures import ThreadPoolExecutor
from contextlib import closing
from datetime import datetime, timedelta, timezone

import pytest

from database import db
from services.data_retention import cleanup, run_cleanup

NOW = datetime(2026, 12, 12, 4, tzinfo=timezone.utc)


def test_daily_retention_workers_and_restart(app):
    path = db.engine.url.database
    with closing(sqlite3.connect(path)) as conn, conn:
        for hours in (49, 48, 47):
            conn.execute("INSERT INTO failed_login_attempts(email,timestamp) VALUES ('',?)",
                         ((NOW - timedelta(hours=hours)).isoformat(),))

    def run(_):
        with app.app_context():
            return run_cleanup(NOW)

    with ThreadPoolExecutor(max_workers=3) as pool:
        results = [r for r in pool.map(run, range(3)) if r is not None]
    assert len(results) == 1
    assert results[0]['failed_login_attempts'] == 1
    assert run_cleanup(NOW + timedelta(hours=23, minutes=59)) is None
    assert run_cleanup(NOW + timedelta(days=1))['failed_login_attempts'] == 2


def test_daily_retention_failure_retries_and_optional_history(app):
    path = db.engine.url.database
    with closing(sqlite3.connect(path)) as conn, conn:
        conn.execute("DROP TABLE login_history")
        conn.execute("INSERT INTO failed_login_attempts(email,timestamp) VALUES ('','2020-01-01')")
        conn.execute("ALTER TABLE exception_log RENAME TO missing_log")
    with pytest.raises(sqlite3.OperationalError):
        run_cleanup(NOW)
    with closing(sqlite3.connect(path)) as conn, conn:
        conn.execute("ALTER TABLE missing_log RENAME TO exception_log")
    assert cleanup(path, now=NOW)['failed_login_attempts'] == 1
    stats = run_cleanup(NOW)
    assert stats['failed_login_attempts'] == 1
    assert 'login_history' not in stats
