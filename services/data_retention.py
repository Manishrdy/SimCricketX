"""Daily SQLite retention, coordinated across workers by a transactional marker."""
import logging
import sqlite3
import threading
import time
from contextlib import closing
from datetime import datetime, timedelta, timezone
from pathlib import Path

logger = logging.getLogger(__name__)
_worker_thread = None
_worker_lock = threading.Lock()
MARKER = 'retention_last_utc_day'
RUN_HOUR = 4
HANDLED = "(processed=1 OR processing_error LIKE 'ignored event type:%')"
RULES = (
    ('failed_login_attempts', 'timestamp', 2, '1'),
    ('active_sessions', 'last_active', None, '1'),
    ('match_diagnostic_events', 'created_at', 7, '1'),
    ('exception_log', 'resolved_at', 30, 'resolved=1'),
    ('issue_webhook_event', 'received_at', 90, HANDLED),
    ('issue_webhook_event', 'received_at', 7, HANDLED + ' AND payload_json IS NOT NULL'),
)


def cleanup(path, apply=False, now=None, *, scheduled=False, session_minutes=2880):
    """Return affected counts, or None if another worker completed this cycle."""
    now = now or datetime.now(timezone.utc)
    if now.tzinfo is None:
        now = now.replace(tzinfo=timezone.utc)
    cycle = (now.astimezone(timezone.utc) - timedelta(hours=RUN_HOUR)).date().toordinal()
    uri = Path(path).resolve(strict=True).as_uri() + ('?mode=rw' if apply else '?mode=ro')
    stats = {}
    with closing(sqlite3.connect(uri, uri=True, timeout=15)) as db, db:
        db.execute('PRAGMA foreign_keys=ON')
        db.execute('BEGIN IMMEDIATE' if apply else 'BEGIN')
        tables = {r[0] for r in db.execute("SELECT name FROM sqlite_master WHERE type='table'")}
        if 'matches' not in tables:
            raise RuntimeError('Expected a SimCricketX database')
        if scheduled:
            last = db.execute('SELECT value FROM site_counters WHERE key=?', (MARKER,)).fetchone()
            if last and last[0] >= cycle:
                return None

        rules = list(RULES)
        # Preserve the existing policy until login history is retired.
        if 'login_history' in tables:
            rules.append(('login_history', 'timestamp', 90, '1'))
        for table, column, days, condition in rules:
            ttl = timedelta(minutes=session_minutes) if days is None else timedelta(days=days)
            where = f'julianday({column}) < julianday(?) AND {condition}'
            params = [(now - ttl).isoformat()]
            redact = table == 'issue_webhook_event' and days == 7
            if redact:
                # Exclude deliveries counted for deletion in preview mode.
                where += ' AND julianday(received_at) >= julianday(?)'
                params.append((now - timedelta(days=90)).isoformat())
            action = f'UPDATE {table} SET payload_json=NULL' if redact else f'DELETE FROM {table}'
            if apply:
                count = db.execute(f'{action} WHERE {where}', params).rowcount
            else:
                count = db.execute(f'SELECT count(*) FROM {table} WHERE {where}', params).fetchone()[0]
            stats['webhook_payloads_cleared' if redact else table] = count
        if scheduled and apply:
            db.execute('INSERT OR REPLACE INTO site_counters(key,value) VALUES (?,?)', (MARKER, cycle))
    return stats


def run_cleanup(now=None):
    from flask import current_app
    from database import db

    if db.engine.dialect.name != 'sqlite' or db.engine.url.database in (None, '', ':memory:'):
        raise RuntimeError('Retention requires a file-backed SQLite database')
    return cleanup(db.engine.url.database, True, now, scheduled=True,
                   session_minutes=current_app.config['SESSION_INACTIVITY_MINUTES'])


def start_worker(app):
    """Catch up at startup, then wake at 04:00 UTC. Retry failed runs in 15 minutes."""
    global _worker_thread
    with _worker_lock:
        if _worker_thread is not None and _worker_thread.is_alive():
            return

        def _loop():
            while True:
                now = datetime.now(timezone.utc)
                wake = now.replace(hour=RUN_HOUR, minute=0, second=0, microsecond=0)
                if wake <= now:
                    wake += timedelta(days=1)
                try:
                    with app.app_context():
                        stats = run_cleanup(now)
                    if stats is not None:
                        logger.info("Daily database cleanup completed: %s", stats)
                except Exception:
                    logger.exception("Daily database cleanup failed, retrying in 15 minutes")
                    time.sleep(900)
                    continue
                time.sleep(max(0, (wake - datetime.now(timezone.utc)).total_seconds()))

        _worker_thread = threading.Thread(target=_loop, name="data-retention-worker", daemon=True)
        _worker_thread.start()
