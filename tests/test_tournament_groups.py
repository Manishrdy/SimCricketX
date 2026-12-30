"""Group tournaments on the shared QA identities in the isolated test DB."""

from collections import Counter
from itertools import combinations, permutations
import json
from types import SimpleNamespace

import pytest

from database import db
from database.models import Team, TeamProfile, Player, Tournament
from engine.tournament_groups import validate_draw, seeds, tables
from tests.test_fixture_replay import qa, record, reset
from tests.test_tournament_stadium_pool import venues
from utils.fixture_replay import downstream_fixtures


def draw(qa, sizes):
    for i in range(len(qa.teams), sum(sizes)):
        team = Team(user_id=qa.user, name=f"Group club {i}", short_code=f"G{i}", is_draft=False)
        db.session.add(team)
        db.session.flush()
        profile = TeamProfile(team_id=team.id, format_type="T20")
        db.session.add(profile)
        db.session.flush()
        for n in range(11):
            db.session.add(
                Player(
                    team_id=team.id,
                    profile_id=profile.id,
                    name=f"Group {i} {n}",
                    role="All-rounder" if n else "Wicketkeeper",
                    is_captain=n == 0,
                    is_wicketkeeper=n == 0,
                )
            )
        qa.teams.append(team)
    db.session.commit()
    ids = [team.id for team in qa.teams]
    groups = [ids[sum(sizes[:i]) : sum(sizes[: i + 1])] for i in range(len(sizes))]
    return ids, groups


@pytest.mark.parametrize(
    "bad",
    [
        None,
        [],
        {},
        {"groups": [], "format": "round_robin"},
        [[1, 2, 3, 4, 5, 6]],
        [[1, 2, 3], []],
        [None, [1, 2, 3]],
        [[1, 2], [3, 4, 5, 6]],
        [[1, 2, 3], [4, 5, 5]],
        [[True, 2, 3], [4, 5, 6]],
        [["1", 2, 3], [4, 5, 6]],
        [[1, 2, 3], [4, 5, 7]],
        [[1, 2, 3], [4, 5, 6, 6]],
    ],
)
def test_invalid_draw(bad):
    config = dict(groups=bad, format="round_robin") if isinstance(bad, list) else bad
    with pytest.raises(ValueError):
        validate_draw(config, list(range(1, 7)))


@pytest.mark.parametrize(
    "sizes,fmt",
    [
        ([3, 5], "round_robin"),
        ([4, 4, 3], "round_robin"),
        ([3] * 5, "round_robin"),
        ([4] * 3, "ipl_style"),
        ([3] * 4, "ipl_style"),
        ([3] * 2, "knockout"),
        ([3] * 2, None),
        ([3, 3, 3, 2], "double_round_robin"),
    ],
)
def test_rule_limits(sizes, fmt):
    ids = list(range(1, sum(sizes) + 1))
    it = iter(ids)
    with pytest.raises(ValueError):
        validate_draw(dict(format=fmt, groups=[[next(it) for _ in range(n)] for n in sizes]), ids)


@pytest.mark.parametrize("order", permutations(range(3)))
def test_all_wildcard_orders(order):
    rows = [
        [SimpleNamespace(team_id=i * 4 + j, points=3 - order.index(i), played=3) for j in range(4)]
        for i in range(3)
    ]
    pairs = seeds(rows, sum(rows, []))
    assert all(a // 4 != b // 4 for a, b in pairs)
    assert {tid for pair in pairs for tid in pair} == {
        i * 4 + j for i in range(3) for j in range(3 if i != order[-1] else 2)
    }


@pytest.mark.parametrize(
    "sizes,fmt,cricket",
    [
        ([3, 3], "round_robin", "FC"),
        ([4, 3], "double_round_robin", "ListA"),
        ([3, 4], "ipl_style", "Hundred"),
        ([5, 5], "ipl_style", "T20"),
        ([4, 4, 5], "round_robin", "T10"),
        ([4] * 3, "double_round_robin", "T20"),
        ([3] * 4, "round_robin", "T20"),
        ([4, 3, 4, 3], "double_round_robin", "T20"),
    ],
)
def test_schedule_through_final(qa, sizes, fmt, cricket):
    ids, groups = draw(qa, sizes)
    t = qa.engine.create_tournament(
        "Cup",
        qa.user,
        ids,
        mode="groups",
        format_type=cricket,
        series_config=dict(groups=groups, format=fmt),
    )
    league = [f for f in t.fixtures if f.stage == "league"]
    bracket = sorted(
        (f for f in t.fixtures if f.stage != "league"), key=lambda f: f.bracket_position
    )
    assert len(bracket) == (3 if len(groups) == 2 else 7)
    assert all(f.status == "Locked" for f in bracket)
    assert sorted(f.series_match_number for f in league) == list(range(1, len(league) + 1))
    played = Counter((f.home_team_id, f.away_team_id) for f in league)
    assert not any(a == b for a, b in played)
    for a, b in combinations(ids, 2):
        same = any(a in group and b in group for group in groups)
        expected = (1 if fmt == "round_robin" else 2) if same else int(fmt == "ipl_style")
        assert played[a, b] + played[b, a] == expected
        if expected == 2:
            assert played[a, b] == played[b, a]
    slots = [(f.round_number, team) for f in league for team in (f.home_team_id, f.away_team_id)]
    assert len(slots) == len(set(slots))
    for f in league[:-1]:
        f.status = "Completed"
    assert not qa.engine.check_and_progress_tournament(t.id)
    league[-1].status = "Completed"
    assert qa.engine.check_and_progress_tournament(t.id)
    standings = qa.engine.get_standings(t.id)
    rows = tables(groups, standings)
    opening = [(f.home_team_id, f.away_team_id) for f in bracket[: t.playoff_teams // 2]]
    assert opening == seeds(rows, standings)
    if len(groups) == 4:
        a, b, c, d = groups
        assert opening == [(a[0], b[1]), (c[0], d[1]), (b[0], a[1]), (d[0], c[1])]
    assert downstream_fixtures(qa.engine, league[0]) == bracket
    assert downstream_fixtures(qa.engine, bracket[0]) == (
        [bracket[4]] if len(bracket) == 7 else []
    ) + [bracket[-1]]
    for f in bracket:
        assert f.status == "Scheduled"
        feeders = qa.engine.get_feeder_fixtures(t, f)
        if feeders[0]:
            assert [f.home_team_id, f.away_team_id] == [x.winner_team_id for x in feeders]
        f.status = "Completed"
        assert not qa.engine.check_and_progress_tournament(t.id)
        f.winner_team_id = f.home_team_id
        qa.engine.check_and_progress_tournament(t.id)
    qa.engine._check_tournament_completion(t.id)
    assert t.status == "Completed"


def test_unequal_games_and_stable_ties():
    rows = [
        [SimpleNamespace(team_id=i * 5 + j, points=points, played=played) for j in range(4)]
        for i, (points, played) in enumerate([(5, 8), (4, 6), (4, 6)])
    ]
    assert {tid for p in seeds(rows, sum(rows, [])) for tid in p} == {0, 1, 5, 6, 7, 10, 11, 12}
    for group in rows:
        group[2].points = 0
    assert {tid for p in seeds(rows, sum(rows, [])) for tid in p} == {0, 1, 2, 5, 6, 7, 10, 11}


def test_form_dashboard_and_replay(qa, venues):
    ids, groups = draw(qa, [3, 3])
    data = dict(
        name="Cup", team_ids=ids, mode="groups", stadium_ids=venues[:1], creation_token="group-test"
    )
    for bad in ["{", "null", json.dumps(dict(groups=groups, format="custom_series"))]:
        qa.client.post("/tournaments/create", data=dict(data, group_draw=bad))
        assert not Tournament.query.filter_by(name="Cup").first()
    data["group_draw"] = json.dumps(dict(groups=groups, format="round_robin"))
    for _ in range(2):
        response = qa.client.post("/tournaments/create", data=data)
        t = Tournament.query.filter_by(name="Cup").one()
        assert response.location.endswith(f"/tournaments/{t.id}")
    page = qa.client.get(response.location).get_data(as_text=True)
    assert "<h3>Group A</h3>" in page and "<h3>Group B</h3>" in page
    assert all(f.stadium_id == venues[0] for f in t.fixtures)
    league = [f for f in t.fixtures if f.stage == "league"]
    for f in league:
        record(qa, f)
    sf1, sf2, final = sorted(
        (f for f in t.fixtures if f.stage != "league"), key=lambda f: f.bracket_position
    )
    a, b = tables(groups, qa.engine.get_standings(t.id))
    assert (sf1.home_team_id, sf1.away_team_id) == (a[0].team_id, b[1].team_id)
    assert (sf2.home_team_id, sf2.away_team_id) == (b[0].team_id, a[1].team_id)
    for f in [sf1, sf2, final]:
        match, _ = record(qa, f)
        qa.engine.update_standings(match)
    assert t.status == "Completed"
    assert reset(qa, sf1).status_code == 200
    assert (sf1.status, sf2.status, final.status) == ("Scheduled", "Completed", "Locked")
    assert reset(qa, league[0]).status_code == 200
    assert all(f.status == "Locked" for f in [sf1, sf2, final])
    record(qa, league[0])
    assert (sf1.status, sf2.status, final.status) == ("Scheduled", "Scheduled", "Locked")


def test_quarterfinal_replay_preserves_other_half(qa):
    ids, groups = draw(qa, [4] * 3)
    t = qa.engine.create_tournament(
        "Three groups",
        qa.user,
        ids,
        mode="groups",
        series_config=dict(groups=groups, format="round_robin"),
    )
    league = [f for f in t.fixtures if f.stage == "league"]
    bracket = sorted(
        (f for f in t.fixtures if f.stage != "league"), key=lambda f: f.bracket_position
    )
    for f in league:
        record(qa, f, outcome="no_result" if f == league[0] else "completed")
    page = qa.client.get(f"/tournaments/{t.id}").get_data(as_text=True)
    assert "<h3>Group C</h3>" in page and page.count("standing-row qualified") == 8
    for f in bracket:
        assert f.status == "Scheduled"
        match, _ = record(qa, f)
        qa.engine.update_standings(match)
    assert t.status == "Completed"
    original = [f.match_id for f in bracket]
    assert reset(qa, bracket[0]).status_code == 200
    for i in (1, 2, 3, 5):
        assert bracket[i].status == "Completed" and bracket[i].match_id == original[i]
    for i in (4, 6):
        assert bracket[i].status == "Locked" and bracket[i].match_id is None
    for i in (0, 4, 6):
        assert bracket[i].status == "Scheduled"
        match, _ = record(qa, bracket[i])
        qa.engine.update_standings(match)
    assert t.status == "Completed"
    assert bracket[5].match_id == original[5]


def test_invalid_ownership_duplicates_and_placeholders_roll_back(qa):
    ids, groups = draw(qa, [3, 3])
    config = dict(groups=groups, format="round_robin")
    with pytest.raises(ValueError):
        qa.engine.create_tournament(
            "Invalid", qa.user, ids + ids[:1], mode="groups", series_config=config
        )
    qa.teams[0].is_placeholder = True
    db.session.commit()
    with pytest.raises(ValueError):
        qa.engine.create_tournament("Invalid", qa.user, ids, mode="groups", series_config=config)
    from scripts.dev_test_accounts import ACCOUNTS

    with pytest.raises(ValueError):
        qa.engine.create_tournament(
            "Invalid", ACCOUNTS["user2"]["email"], ids, mode="groups", series_config=config
        )
    assert not Tournament.query.filter_by(name="Invalid").first()
