"""Retire three tracking tables after deploying compatible code and stopping workers.
Defaults to a read-only preview. Apply creates a private sibling backup first.
"""
import argparse
import sqlite3
import sys
from contextlib import closing
from pathlib import Path
from tempfile import NamedTemporaryFile

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from utils.runtime_registry import assert_no_stale_holders

TARGETS = {
    'login_history': {'user_id', 'event', 'timestamp'},
    'auth_event_log': {'user_id', 'event_type', 'created_at'},
    'support_prompt_events': {'user_id', 'event', 'created_at'},
}


def backup(path):
    # Read from a second connection while BEGIN IMMEDIATE prevents other writers.
    with NamedTemporaryFile(dir=path.parent, prefix='pre-retirement-', suffix='.db',
                            delete=False) as file:
        dest = Path(file.name)
    with closing(sqlite3.connect(path.as_uri() + '?mode=ro', uri=True)) as src, \
            closing(sqlite3.connect(dest)) as copy:
        src.backup(copy)
        if copy.execute('PRAGMA integrity_check').fetchall() != [('ok',)]:
            raise RuntimeError(f'Backup integrity check failed: {dest}')
    print(f'Verified backup: {dest}')


def migrate(path, apply=False):
    path = Path(path).resolve(strict=True)
    if apply:
        assert_no_stale_holders(str(path), 'retire tracking tables')
    uri = path.as_uri() + ('?mode=rw' if apply else '?mode=ro')
    with closing(sqlite3.connect(uri, uri=True, timeout=30)) as db, db:
        db.execute('PRAGMA foreign_keys=ON')
        db.execute('BEGIN IMMEDIATE' if apply else 'BEGIN')
        tables = {r[0] for r in db.execute("SELECT name FROM sqlite_master WHERE type='table'")}
        if not {'users', 'matches', 'active_sessions'} <= tables:
            raise RuntimeError('Expected a SimCricketX database')
        targets = tables.intersection(TARGETS)
        print('APPLY' if apply else 'DRY RUN', path)
        if not targets:
            print('Already retired. No changes needed.')
            return
        for name in sorted(targets):
            columns = {r[1] for r in db.execute(f'PRAGMA table_info("{name}")')}
            if not TARGETS[name] <= columns:
                raise RuntimeError(f'Unexpected schema for {name}')
            count = db.execute(f'SELECT count(*) FROM "{name}"').fetchone()[0]
            print(f'DROP TABLE {name} ({count} rows)')
        for name in tables - targets:
            for (parent,) in db.execute('SELECT "table" FROM pragma_foreign_key_list(?)', (name,)):
                if parent.lower() in targets:
                    raise RuntimeError(f'{name} references {parent}')
        for name, sql in db.execute("SELECT name, sql FROM sqlite_master WHERE type IN ('view','trigger')"):
            if any(t in sql.lower() for t in targets):
                raise RuntimeError(f'Check dependent view or trigger: {name}')
        if not apply:
            print('No changes. Deploy compatible code and stop workers before --apply.')
            return
        backup(path)
        before = set(db.execute('PRAGMA foreign_key_check'))
        for name in sorted(targets):
            db.execute(f'DROP TABLE "{name}"')
        if set(db.execute('PRAGMA foreign_key_check')) - before:
            raise RuntimeError('New foreign key violations')
    print('Committed tracking table removal.')


if __name__ == '__main__':
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--db', required=True)
    modes = parser.add_mutually_exclusive_group()
    modes.add_argument('--dry-run', action='store_true')
    modes.add_argument('--apply', action='store_true')
    args = parser.parse_args()
    try:
        migrate(args.db, args.apply)
    except (OSError, RuntimeError, sqlite3.Error) as exc:
        parser.exit(1, f'Migration failed: {exc}\n')
