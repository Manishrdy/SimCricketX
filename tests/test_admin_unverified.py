from datetime import datetime, timedelta

from database import db
from database.models import User
from scripts.dev_test_accounts import ACCOUNTS, logged_in_client, seed

URL = '/admin/api/users/unverified/delete'


def test_unverified_cleanup(app):
    seed(app)
    emails = [ACCOUNTS[key]['email'] for key in ('user1', 'user2', 'user3', 'newbie')]
    for i, email in enumerate(emails):
        user = db.session.get(User, email)
        user.email_verified = False
        user.created_at = datetime.utcnow() - timedelta(days=2 if i == 3 else 8)
    db.session.commit()
    assert app.test_client().post(URL, json=dict(min_days=3, confirm=True)).status_code in (302, 401, 403)
    client = logged_in_client(app, 'admin')
    for invalid in ({}, {'min_days': True}, {'min_days': 0}, {'min_days': 3, 'emails': []},
                    {'min_days': 3, 'confirm': 'true'}, {'min_days': 3, 'email': emails[0]}):
        assert client.post(URL, json=invalid).status_code == 400
    page = client.get("/admin/users")
    assert b'/admin/users/unverified' in page.data
    page = client.get('/admin/users/unverified')
    assert page.status_code == 200 and URL.encode() in page.data
    assert b"Delete unverified users" in page.data
    preview = client.post(URL, json=dict(min_days=3))
    assert set(preview.json['matched']) == set(emails[:3])
    selected = client.post(URL, json=dict(min_days=3, emails=[emails[0].upper()], confirm=True))
    assert selected.json['deleted'] == emails[:1]
    bulk = client.post(URL, json=dict(min_days=7, confirm=True))
    assert bulk.json['deleted'] == sorted(emails[1:3])
    assert all(db.session.get(User, email) is None for email in emails[:3])
    assert db.session.get(User, emails[3]) is not None


def test_verified_and_non_admin_access(app):
    seed(app)
    email = ACCOUNTS['user1']['email']
    db.session.get(User, email).created_at = datetime.utcnow() - timedelta(days=31)
    db.session.commit()
    payload = dict(min_days=30, emails=[email], confirm=True)
    assert logged_in_client(app, 'user1').post(URL, json=payload).status_code == 403
    assert logged_in_client(app, 'admin').post(URL, json=payload).json['deleted'] == []
    assert db.session.get(User, email) is not None


def test_last_year_preview_and_deletion(app):
    seed(app)
    emails = [ACCOUNTS[key]['email'] for key in ('user1', 'user2', 'user3', 'newbie')]
    for email, days in zip(emails, [0, 364, 366, -1]):
        user = db.session.get(User, email)
        user.email_verified = False
        user.created_at = datetime.utcnow() - timedelta(days=days)
    db.session.commit()
    assert logged_in_client(app, 'user1').get('/admin/users/unverified').status_code == 403
    client = logged_in_client(app, 'admin')
    assert client.post(URL, json=dict(last_days=365, min_days=1)).status_code == 400
    assert client.post(URL, json=dict(last_days=1)).json['matched'] == emails[:1]
    preview = client.post(URL, json=dict(last_days=365)).json
    assert preview['matched'] == [emails[1], emails[0]]
    assert [row['days_since_registration'] for row in preview['users']] == [364, 0]
    for row, email in zip(preview['users'], preview['matched']):
        assert row['email'] == email
        assert row['created_at'] == db.session.get(User, email).created_at.isoformat() + 'Z'
    db.session.get(User, emails[0]).email_verified = True
    db.session.commit()
    result = client.post(URL, json=dict(last_days=365, emails=emails, confirm=True))
    assert result.json['deleted'] == emails[1:2]


def test_unverified_console_overview_stats(app):
    seed(app)
    admin = db.session.get(User, ACCOUNTS['admin']['email'])
    admin.email_verified = False  # excluded from stats and cleanup because is_admin=True
    ages = [('user1', 0), ('user2', 5), ('user3', 45), ('newbie', -1)]
    for key, days in ages:
        u = db.session.get(User, ACCOUNTS[key]['email'])
        u.email_verified = False
        u.created_at = datetime.utcnow() - timedelta(days=days)
    db.session.commit()

    client = logged_in_client(app, 'admin')
    page = client.get('/admin/users/unverified')
    assert page.status_code == 200
    body = page.get_data(as_text=True)
    # 4 non-admin unverified users total (1 today, 2 in 7d, 1 older than 30d; future timestamp excluded from rolling 30d)
    assert 'data-countup="4">4<' in body
    assert 'data-countup="1">1<' in body
    assert 'data-countup="2">2<' in body
    assert 'oldest is 45 days old' in body
    assert 'css/admin_unverified.css' in body
    assert 'js/admin_unverified.js' in body

    # Empty state when all non-admin users are verified
    for key, _ in ages:
        db.session.get(User, ACCOUNTS[key]['email']).email_verified = True
    db.session.commit()
    empty_body = client.get('/admin/users/unverified').get_data(as_text=True)
    assert 'nothing stale' in empty_body
    assert 'data-countup="0">0<' in empty_body
