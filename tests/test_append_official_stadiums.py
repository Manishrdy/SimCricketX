"""Exercise the offline catalogue import on disposable SQLite files."""
from contextlib import closing
import sqlite3

import pytest

from scripts import append_official_stadiums as importer


@pytest.fixture
def path(tmp_path):
    db = tmp_path / 'test.db'
    with closing(importer.connect(db, 'rwc')) as conn:
        conn.execute('PRAGMA journal_mode=WAL')
        for table, fields in importer.TABLES.items():
            conn.execute(f"CREATE TABLE {table} ({','.join(fields.split())})")
        importer.insert(conn, importer.batch()[:1])
        conn.execute("UPDATE stadiums SET status='retired'")
        conn.execute("""INSERT INTO stadiums (id,slug,kind,current_profile_version)
                        VALUES ('private','mine','custom',3)""")
        conn.execute('ALTER TABLE stadium_revisions_v3 ADD COLUMN name')
        conn.execute("INSERT INTO stadium_revisions_v3 VALUES ('private',1,?)",
                     (importer.batch()[1][2]['name'],))
    return db


def snapshot(path):
    with closing(importer.connect(path, 'ro')) as conn:
        return list(conn.iterdump())


def test_partial_and_repeat(path):
    before = snapshot(path)
    importer.run(path, False)
    assert before == snapshot(path)
    assert not list(path.parent.glob('pre-*.db'))
    importer.run(path, True)
    after = snapshot(path)
    importer.run(path, True)
    assert snapshot(path) == after
    backup, = path.parent.glob('pre-*.db')
    assert snapshot(backup) == before
    with closing(importer.connect(path, 'ro')) as conn:
        assert importer.plan(conn, importer.batch()) == ([], 1)
        assert conn.execute("SELECT count(*) FROM stadiums").fetchone() == (115,)
        assert conn.execute("SELECT * FROM stadium_revisions_v3").fetchall() == [
            ('private', 1, importer.batch()[1][2]['name'])]


def test_slug_conflict(path):
    with closing(importer.connect(path, 'rw')) as conn:
        conn.execute("UPDATE stadiums SET slug=? WHERE kind='custom'", (importer.batch()[3][1],))
    before = snapshot(path)
    for apply in (False, True):
        with pytest.raises(ValueError, match='collision'):
            importer.run(path, apply)
    assert before == snapshot(path)


def test_rollback(path, monkeypatch):
    before = snapshot(path)
    insert = importer.insert

    def fail(conn, missing):
        insert(conn, missing[:50])
        raise sqlite3.OperationalError('simulated write failure')

    monkeypatch.setattr(importer, 'insert', fail)
    with pytest.raises(sqlite3.OperationalError):
        importer.run(path, True)
    assert before == snapshot(path)


def test_missing_database_or_backup_directory(path):
    absent = path.parent / 'missing'
    before = snapshot(path)
    with pytest.raises(FileNotFoundError):
        importer.run(absent, True)
    with pytest.raises(FileNotFoundError):
        importer.run(path, True, absent)
    assert not absent.exists()
    assert before == snapshot(path)
