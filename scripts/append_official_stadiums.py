"""Append only the 114 reviewed official venues to an existing SimCricketX SQLite DB.

Run from a deployed checkout with config/stadium_catalogue.json. No Flask startup.
Use --db /absolute/path/to/cricket_sim.db --dry-run, then repeat with --apply.
"""
import argparse
from contextlib import closing
from datetime import datetime, timezone
import hashlib
import json
import os
from pathlib import Path
import sqlite3
import sys
import tempfile
from uuid import NAMESPACE_URL, uuid5


CATALOGUE = Path(__file__).resolve().parents[1] / 'config/stadium_catalogue.json'
# Pin this batch independently of whitespace and JSON key order. Never silently
# import unrelated additions or modified ratings from a later release.
BATCH_SHA256 = '126616e29431b19e03a1156330f7521e641c5eeac2d383756f7da136c53fcbaf'
TABLES = {
    'stadiums': 'id slug owner_user_id kind status current_revision current_profile_version created_at updated_at',
    'stadium_revisions_v2': 'stadium_id revision schema_version name pitch_defaults outfield_speed dimensions_m average_temperature_c created_at',
    'stadium_revisions_v3': 'stadium_id revision',
    'stadium_adoptions': 'stadium_id source_stadium_id',
    'users': 'id',
}


def batch():
    entries = json.loads(CATALOGUE.read_text(encoding='utf-8'))
    if not isinstance(entries, list):
        raise ValueError('Expected a catalogue array.')
    additions = entries[16:130]
    digest = hashlib.sha256(json.dumps(additions, sort_keys=True).encode()).hexdigest()
    if digest != BATCH_SHA256:
        raise ValueError('Catalogue batch mismatch. Use the catalogue shipped with this script.')
    return [(str(uuid5(NAMESPACE_URL, 'simcricketx:stadium:' + e['slug'])),
             e['slug'], e['profile']) for e in additions]


def connect(path, mode):
    return sqlite3.connect(path.as_uri() + '?mode=' + mode, uri=True,
                           isolation_level=None, timeout=10)


def check_schema(conn):
    for table, fields in TABLES.items():
        columns = {r[1] for r in conn.execute(f'PRAGMA table_info({table})')}
        if not set(fields.split()) <= columns:
            raise ValueError(f'Missing or incompatible {table}. Check database and migrations.')
    if conn.execute("""SELECT 1 FROM sqlite_master WHERE type='trigger'
                       AND lower(tbl_name) IN ('stadiums','stadium_revisions_v2')""").fetchone():
        raise ValueError('Unexpected stadium triggers. Review before running.')
    if not conn.execute("SELECT 1 FROM stadiums WHERE kind='official'").fetchone():
        raise ValueError('No existing official catalogue. Check database and migrations.')


def plan(conn, targets):
    missing = []
    conflicts = []
    retired = 0
    for ident, slug, profile in targets:
        rows = conn.execute("""SELECT id,slug,kind,owner_user_id,status,
                               current_profile_version,current_revision FROM stadiums
                               WHERE id=? OR slug=?""", (ident, slug)).fetchall()
        if not rows:
            if any(conn.execute(f'SELECT 1 FROM stadium_revisions_v{v} WHERE stadium_id=?',
                                (ident,)).fetchone() for v in (2, 3)):
                conflicts.append(slug)
            else:
                missing.append((ident, slug, profile))
            continue
        if len(rows) != 1 or rows[0][:4] != (ident, slug, 'official', None):
            conflicts.append(slug)
            continue
        status, version, revision = rows[0][4:]
        if (status not in ('active', 'retired') or version not in (2, 3)
                or not conn.execute(f'''SELECT 1 FROM stadium_revisions_v{version}
                                        WHERE stadium_id=? AND revision=?''',
                                    (ident, revision)).fetchone()):
            conflicts.append(slug)
            continue
        retired += status == 'retired'
    if conflicts:
        raise ValueError('Identity collision or invalid revision for: ' + ', '.join(conflicts))
    return missing, retired


def backup(path, directory):
    # A separate reader sees the committed state while BEGIN IMMEDIATE excludes
    # competing writers. SQLite's backup API includes committed WAL contents.
    fd, filename = tempfile.mkstemp(prefix='pre-stadiums-', suffix='.db', dir=directory)
    os.close(fd)
    dest = Path(filename).resolve()
    try:
        with closing(connect(path, 'ro')) as src, closing(connect(dest, 'rw')) as out:
            src.backup(out)
            if out.execute('PRAGMA integrity_check').fetchall() != [('ok',)]:
                raise ValueError('Backup integrity check failed.')
    except BaseException:
        dest.unlink(missing_ok=True)
        raise
    print(f'Verified backup: {dest}', flush=True)


def insert(conn, missing):
    now = datetime.now(timezone.utc).replace(tzinfo=None).isoformat(' ')
    for ident, slug, profile in missing:
        conn.execute("""INSERT INTO stadiums
            (id,slug,owner_user_id,kind,status,current_revision,current_profile_version,created_at,updated_at)
            VALUES (?,?,NULL,'official','active',1,2,?,?)""", (ident, slug, now, now))
        conn.execute("""INSERT INTO stadium_revisions_v2
            (stadium_id,revision,schema_version,name,pitch_defaults,outfield_speed,
             dimensions_m,average_temperature_c,created_at) VALUES (?,1,2,?,?,?,?,?,?)""",
            (ident, profile['name'], json.dumps(profile['pitch_defaults']),
             profile['outfield_speed'], json.dumps(profile['dimensions_m']),
             profile['average_temperature_c'], now))


def run(path, apply, directory=None):
    targets = batch()
    path = path.expanduser().resolve(strict=True)
    if not path.is_file():
        raise ValueError('Expected an existing SQLite database file.')
    print(f'{"APPLY" if apply else "DRY RUN"} | {path}')
    with closing(connect(path, 'rw' if apply else 'ro')) as conn:
        conn.execute('PRAGMA foreign_keys=ON')
        conn.execute('BEGIN IMMEDIATE' if apply else 'BEGIN')
        check_schema(conn)
        missing, retired = plan(conn, targets)
        print(f'Batch: {len(targets)} | existing: {len(targets)-len(missing)} '
              f'(retired: {retired}) | missing: {len(missing)}')
        if not apply:
            for _, _, profile in missing:
                print('  +', profile['name'])
            print('Dry run complete. No changes.')
            return
        if not missing:
            print('Nothing to add. No changes.')
            return
        backup(path, directory or path.parent)
        insert(conn, missing)
        if conn.total_changes != 2 * len(missing) or plan(conn, targets)[0]:
            raise ValueError('Post-insert verification failed.')
        # Closing an uncommitted connection rolls back on any failure above.
        conn.commit()
    print(f'Committed {len(missing)} official stadiums and their profiles.')


def main():
    parser = argparse.ArgumentParser(description=__doc__, allow_abbrev=False)
    parser.add_argument('--db', type=Path, required=True, help='Existing production SQLite file')
    parser.add_argument('--backup-dir', type=Path, help='Existing private directory (default: beside DB)')
    mode = parser.add_mutually_exclusive_group()
    mode.add_argument('--dry-run', action='store_true', help='Read-only preview (default)')
    mode.add_argument('--apply', action='store_true', help='Back up, insert, verify and commit')
    args = parser.parse_args()
    try:
        run(args.db, args.apply, args.backup_dir)
    except (OSError, ValueError, sqlite3.Error) as exc:
        print(f'Aborted: {exc}', file=sys.stderr)
        return 1
    return 0


if __name__ == '__main__':
    sys.exit(main())
