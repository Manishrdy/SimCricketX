from datetime import datetime, timedelta

import pytest

from database import db
from database.models import Match
from scripts.dev_test_accounts import ACCOUNTS, logged_in_client, seed
from services.admin_match_activity import match_activity


@pytest.fixture
def qa(app):
    seed(app)
    return logged_in_client(app, 'admin')


def test_counts_boundaries_ties_and_formats(app, qa):
    now = datetime(2026, 11, 29, 12)
    today = now.replace(hour=0)
    with app.app_context():
        for i, (key, date, fmt, status) in enumerate([
            ('user1', today, 'T20', 'completed'),
            ('user1', today - timedelta(microseconds=1), 'FC', 'drawn'),
            ('user1', today - timedelta(days=7), 'T20', None),
            ('user2', now, 'T10', 'aborted'),
            ('user2', today - timedelta(days=6), 'T10', 'no_result'),
            ('user2', today + timedelta(days=1), 'T20', 'completed'),
            (None, today, 'T20', 'completed'),
        ]):
            db.session.add(Match(id=f'activity-{i}', user_id=ACCOUNTS[key]['email'] if key else None,
                                 date=date, match_format=fmt, match_status=status))
        db.session.commit()
        data = match_activity(now)
        assert data['summary'] == dict(matches_overall=6, matches_today=3, matches_7d=5,
                                       accounts_overall=2, accounts_today=2)
        assert [r['overall'] for r in data['overall']] == [3, 2]
        assert [r['rank'] for r in data['today']] == [1, 1]
        assert [r['email'] for r in data['today']] == sorted([ACCOUNTS[k]['email'] for k in ('user1', 'user2')])
        assert sum(r['overall'] for r in data['formats']) == 6
        assert data['overall'][0]['week'] == 2


def test_page_json_empty_and_permissions(app, qa):
    response = qa.get('/admin/match-activity')
    assert response.status_code == 200
    assert b'No saved matches today' in response.data
    assert b'Most played overall' in response.data
    assert response.headers['Cache-Control'] == 'no-store'
    response = qa.get('/admin/match-activity?format=json')
    assert response.status_code == 200
    assert response.json['overall'] == []
    assert response.json['summary']['matches_today'] == 0
    user = logged_in_client(app, 'user1')
    for suffix in ('', '?format=json'):
        assert user.get('/admin/match-activity' + suffix).status_code in (302, 403)
        assert app.test_client().get('/admin/match-activity' + suffix).status_code in (302, 401)
