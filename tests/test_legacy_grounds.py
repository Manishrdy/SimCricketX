"""Text grounds of older teams as stadium records: browsing, editing and use."""
import json

import pytest
from bs4 import BeautifulSoup

from database import db
from database.models import Stadium, StadiumRevision, Team, Tournament
from scripts.dev_test_accounts import logged_in_client
from services.legacy_grounds import ensure_legacy_grounds, team_ground
from services.stadium_tuning import create_personal, stadium_usage
from services.stadiums import current_profile, neutral_profile
from tests.test_fixture_replay import qa, tournament, fixture
from tests.test_stadiums import read_created


@pytest.fixture
def old(qa):
    """Four legacy teams; two of them share a ground name with an official one."""
    for team, (name, pitch) in zip(qa.teams, [('Wankhede Stadium', 'Dry'), ('Wankhede Stadium', 'Green'),
                                              ('Old Park', 'Dead'), ('Mill Lane', 'Flat')]):
        team.venue_mode, team.home_ground, team.pitch_preference = 'legacy', name, pitch
    db.session.commit()
    assert ensure_legacy_grounds() == 4
    qa.grounds = [team_ground(t) for t in qa.teams]
    return qa


def soup(client, url):
    response = client.get(url)
    assert response.status_code == 200
    return BeautifulSoup(response.data, 'html.parser')


def payload(home, away, **extra):
    return {'team_home': home.id, 'team_away': away.id, 'match_format': 'T20', 'toss': 'Heads', **extra}


def save(client, ground, name, pitch, revision=None):
    return client.post(f'/stadiums/{ground.id}', data={'name': name, 'pitch': pitch,
        'revision': ground.current_revision if revision is None else revision})


def pool_cup(qa, ids, teams=None):
    return qa.engine.create_tournament('Old cup', qa.user, [t.id for t in teams or qa.teams], stadium_ids=ids)


def test_migration_adds_one_ground_per_team_and_is_repeatable(old):
    assert len({g.id for g in old.grounds}) == 4
    assert [(current_profile(g)['name'], current_profile(g)['pitch_defaults']['FC']) for g in old.grounds[:2]] == [
        ('Wankhede Stadium', 'Dry'), ('Wankhede Stadium', 'Green')]
    before = Stadium.query.count(), StadiumRevision.query.count()
    assert ensure_legacy_grounds() == 0
    assert (Stadium.query.count(), StadiumRevision.query.count()) == before
    assert all(t.venue_mode == 'legacy' and t.stadium_id is None for t in old.teams)


def test_migration_skips_new_placeholder_and_blank_teams(qa):
    qa.teams[0].venue_mode = 'stadium'
    qa.teams[1].venue_mode, qa.teams[1].is_placeholder, qa.teams[1].home_ground = 'legacy', True, 'BYE'
    qa.teams[2].venue_mode, qa.teams[2].home_ground = 'legacy', None
    qa.teams[3].venue_mode, qa.teams[3].home_ground, qa.teams[3].pitch_preference = 'legacy', 'Odd', 'Lunar'
    db.session.commit()
    assert ensure_legacy_grounds() == 1
    assert current_profile(team_ground(qa.teams[3]))['pitch_defaults']['T20'] == 'Hard'
    assert qa.teams[3].pitch_preference == 'Lunar'


def test_registered_after_team_columns():
    from migrations.precheck import MIGRATIONS
    names = [name for name, _ in MIGRATIONS]
    assert names.index('add_legacy_grounds') > max(names.index(n) for n in
        ('add_stadiums', 'add_team_updated_at', 'add_team_logos', 'add_captaincy'))


def test_tab_lists_only_own_grounds_with_their_team(old):
    page = soup(old.client, '/stadiums?kind=legacy')
    assert [r.select_one('.ground-row-main').get_text(' ') for r in page.select('.ground-row')] == [
        'Mill Lane QA Replay 3', 'Old Park QA Replay 2', 'Wankhede Stadium QA Replay 0', 'Wankhede Stadium QA Replay 1']
    shown = [r for r in soup(old.client, '/stadiums?kind=legacy&q=replay+2').select('.ground-row') if not r.has_attr('hidden')]
    assert len(shown) == 1
    other = logged_in_client(old.app, 'user2')
    page = soup(other, '/stadiums')
    assert not page.select('[data-count="legacy"]')
    assert other.get(f'/stadiums/{old.grounds[0].id}').status_code == 404
    assert save(other, old.grounds[0], 'Stolen', 'Flat').status_code != 302


def test_edit_updates_only_its_own_team_and_rejects_bad_input(old):
    ground, team = old.grounds[0], old.teams[0]
    assert save(old.client, ground, '  New Name ', 'Flat').status_code == 302
    db.session.expire_all()
    assert (team.home_ground, team.pitch_preference, team.venue_mode) == ('New Name', 'Flat', 'legacy')
    assert (old.teams[1].home_ground, old.teams[1].pitch_preference) == ('Wankhede Stadium', 'Green')
    assert save(old.client, ground, 'Stale', 'Flat', revision=1).status_code == 400
    assert save(old.client, ground, 'X', 'Lunar').status_code == 400
    assert save(old.client, ground, ' ', 'Flat').status_code == 400
    db.session.expire_all()
    assert team.home_ground == 'New Name' and ground.current_revision == 2


def test_not_available_as_a_home_stadium(old):
    ground, team = old.grounds[0], old.teams[1]
    form = dict(team_name='Fresh', short_code='FRE', team_color='#123456', stadium_id=ground.id)
    assert old.client.post('/team/create', data=form).status_code == 400
    assert old.client.post(f'/api/team/{team.id}/stadium', json={'stadium_id': ground.id}).status_code == 400
    assert old.client.post(f'/api/stadiums/{ground.id}/adopt', json={'revision': 1}).status_code == 400
    assert old.client.post(f'/api/stadiums/{ground.id}/retire').status_code == 403
    assert old.client.patch(f'/api/stadiums/{ground.id}', json={'revision': 1, 'profile': {'name': 'X'}}).status_code == 400
    assert ground.id not in old.client.get('/team/create').get_data(as_text=True)
    db.session.expire_all()
    assert ground.kind == 'legacy' and ground.current_profile_version == 2


def test_tournament_mixes_same_named_grounds(old):
    mine = create_personal(old.user, {**neutral_profile(), 'name': 'Wankhede Stadium'})
    db.session.commit()
    cards = soup(old.client, '/tournaments/create').select('.venue-card')
    text = {c.input['value']: c.select_one('.venue-card-origin').get_text() for c in cards}
    assert text[mine.id] == 'My stadium · Hard'
    assert text[old.grounds[0].id] == 'Legacy · QA Replay 0 · Dry'
    ids = [mine.id, old.grounds[0].id, old.grounds[1].id]
    response = old.client.post('/tournaments/create', data=dict(name='Mixed', mode='round_robin',
        team_ids=[t.id for t in old.teams], stadium_ids=ids))
    assert response.status_code == 302
    cup = Tournament.query.filter_by(name='Mixed').one()
    assert cup.stadium_ids == ids and {f.stadium_id for f in cup.fixtures} <= set(ids)


def test_tournament_match_uses_ground_and_later_edits(old):
    ground = old.grounds[2]
    cup = pool_cup(old, [ground.id])
    first, second = cup.fixtures[:2]

    def start(f):
        return read_created(old.client.post('/match/setup', json=payload(f.home_team, f.away_team,
            fixture_id=f.id, tournament_id=cup.id, stadium_id=ground.id)))

    data, path = start(first)
    assert (data['stadium'], data['pitch'], data['stadium_id']) == ('Old Park', 'Dead', ground.id)
    assert data['conditions_model_version'] == 'legacy'
    assert 'conditions_snapshot' not in data and '_stadium' not in data['ground_config']
    assert data['weather_script'] is not None
    assert save(old.client, ground, 'Newer Park', 'Green').status_code == 302
    later, later_path = start(second)
    assert (later['stadium'], later['pitch']) == ('Newer Park', 'Green')
    assert json.loads(path.read_text())['stadium'] == 'Old Park'
    page = old.client.get(f'/match/setup?fixture_id={cup.fixtures[2].id}').get_data(as_text=True)
    assert 'Newer Park · Legacy · QA Replay 2 · Green' in page
    for item in (path, later_path):
        item.unlink(missing_ok=True)


def test_same_delivery_sequence_as_the_legacy_home_ground(old, monkeypatch):
    """Choosing the ground by ID must not alter how it plays."""
    results = []
    for extra in ({}, {'stadium_id': old.grounds[0].id}):
        data, path = read_created(old.client.post('/match/setup', json=payload(
            old.teams[0], old.teams[1], pitch='Dry', **extra)))
        path.unlink(missing_ok=True)
        results.append({k: v for k, v in data.items() if k in
            ('stadium', 'pitch', 'conditions_model_version', 'ground_config')})
    assert results[0] == results[1]


def test_tour_match_accepts_and_remembers_a_legacy_ground(old):
    from engine.tour_engine import create_tour
    tour = create_tour('Old tour', old.user, old.teams[0].id, old.teams[1].id, {'T20': 2}, ['T20'])
    f, ground = tour.series[0].fixtures[0], old.grounds[2]
    data, path = read_created(old.client.post('/match/setup', json=payload(f.home_team, f.away_team,
        fixture_id=f.id, tournament_id=f.tournament_id, stadium_id=ground.id)))
    path.unlink(missing_ok=True)
    db.session.expire_all()
    assert data['stadium'] == 'Old Park' and f.stadium_id == ground.id
    assert stadium_usage(ground)['tournaments'] == ['Old tour']
    old.client.post('/team/delete', data={'short_code': old.teams[2].short_code})
    assert db.session.get(Team, old.teams[2].id) is not None


def test_team_cannot_be_deleted_while_others_use_its_ground(old):
    team, ground = old.teams[3], old.grounds[3]
    cup = pool_cup(old, [ground.id], old.teams[:3])
    team_id, ground_id = team.id, ground.id
    old.client.post('/team/delete', data={'short_code': team.short_code})
    assert db.session.get(Team, team_id) is not None
    with old.client.session_transaction() as session:
        assert "'Old cup'" in session['_flashes'][-1][1] and 'Mill Lane' in session['_flashes'][-1][1]
    cup.status = 'Completed'
    for f in cup.fixtures:
        f.status = 'Completed'
    db.session.commit()
    old.client.post('/team/delete', data={'short_code': team.short_code})
    db.session.expire_all()
    assert db.session.get(Team, team_id) is None
    assert db.session.get(Stadium, ground_id).status == 'retired'


def test_admin_deletion_keeps_a_ground_still_in_use(old):
    pool_cup(old, [old.grounds[3].id], old.teams[:3])
    ids = [(old.teams[3].id, old.grounds[3].id)]
    admin = logged_in_client(old.app, 'admin')
    assert admin.post(f'/admin/teams/{ids[0][0]}/delete').status_code == 200
    db.session.expire_all()
    assert db.session.get(Stadium, ids[0][1]).status == 'active'
    assert 'Team deleted' in old.client.get('/stadiums?kind=legacy').get_data(as_text=True)


def test_personal_stadium_cannot_be_retired_while_in_use(old):
    mine = create_personal(old.user, {**neutral_profile(), 'name': 'Mine'})
    db.session.commit()
    cup = pool_cup(old, [mine.id])
    response = old.client.post(f'/api/stadiums/{mine.id}/retire')
    assert response.status_code == 409 and 'Old cup' in response.json['error']
    button = soup(old.client, f'/stadiums/{mine.id}').select_one('#retire-form button')
    assert button.has_attr('disabled')
    cup.status = 'Completed'
    for f in cup.fixtures:
        f.status = 'Completed'
    db.session.commit()
    assert old.client.post(f'/api/stadiums/{mine.id}/retire').status_code == 200


def test_switching_team_to_a_stadium_leaves_ground_editable_on_its_own(old):
    team, ground = old.teams[0], old.grounds[0]
    mine = create_personal(old.user, {**neutral_profile(), 'name': 'Mine'})
    db.session.commit()
    assert old.client.post(f'/api/team/{team.id}/stadium', json={'stadium_id': mine.id}).status_code == 200
    assert save(old.client, ground, 'Archive Park', 'Flat').status_code == 302
    db.session.expire_all()
    assert team.home_ground == 'Wankhede Stadium' and team.stadium_id == mine.id
    assert current_profile(ground)['name'] == 'Archive Park'
