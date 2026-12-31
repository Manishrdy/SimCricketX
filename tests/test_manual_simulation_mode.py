
from tests.match_store_helpers import instances as MATCH_INSTANCES, lock as MATCH_INSTANCES_LOCK
import json
import os
import sys
import uuid

import pytest

# Add project root for imports when running from tests/
sys.path.append(os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

import app as app_module
import engine.match as match_module


def _build_team_players(prefix: str):
    players = []
    for i in range(11):
        players.append(
            {
                "name": f"{prefix}_P{i+1}",
                "role": "Bowler" if i < 5 else "Batsman",
                "batting_rating": 60 + (10 - i),
                "bowling_rating": 70 - i,
                "fielding_rating": 65,
                "batting_hand": "Right",
                "bowling_type": "Fast-medium" if i < 5 else "Medium",
                "bowling_hand": "Right",
                "will_bowl": i < 5,
                "is_captain": i == 0,
            }
        )
    return players


def _build_match_data(user_id: str, simulation_mode: str = "manual"):
    match_id = str(uuid.uuid4())
    return {
        "match_id": match_id,
        "created_by": user_id,
        "team_home": f"HOM_{user_id}",
        "team_away": f"AWY_{user_id}",
        "stadium": "Test Ground",
        "pitch": "Flat",
        "toss": "Heads",
        "toss_winner": "HOM",
        "toss_decision": "Bat",
        "simulation_mode": simulation_mode,
        "playing_xi": {
            "home": _build_team_players("H"),
            "away": _build_team_players("A"),
        },
        "substitutes": {"home": [], "away": []},
    }


@pytest.fixture
def app_client(app):
    from scripts.dev_test_accounts import seed, logged_in_client, ACCOUNTS
    seed(app)
    client = logged_in_client(app, "user1")
    user_id = ACCOUNTS["user1"]["email"]

    yield app, client, user_id

    # Cleanup in-memory matches for this user only.
    with MATCH_INSTANCES_LOCK:
        remove_ids = [mid for mid, m in MATCH_INSTANCES.items() if m.data.get("created_by") == user_id]
        for mid in remove_ids:
            del MATCH_INSTANCES[mid]

    # Cleanup generated match json files for this user.
    match_dir = os.path.join(os.path.dirname(os.path.dirname(os.path.abspath(__file__))), "data", "matches")
    if os.path.isdir(match_dir):
        for fn in os.listdir(match_dir):
            if not fn.endswith(".json"):
                continue
            path = os.path.join(match_dir, fn)
            try:
                with open(path, "r", encoding="utf-8") as f:
                    payload = json.load(f)
                if payload.get("created_by") == user_id:
                    os.remove(path)
            except Exception:
                continue


def test_manual_wicket_last_ball_then_next_bowler_decision(app_client, monkeypatch):
    app, client, user_id = app_client
    data = _build_match_data(user_id, simulation_mode="manual")
    match = match_module.Match(data)

    # Force wicket on last legal ball of over.
    match.current_ball = 5
    match.current_over = 0
    match.current_bowler = match.bowling_team[0]
    match.bowler_selected_for_over = 0

    def fake_wicket_outcome(**_kwargs):
        return {
            "runs": 0,
            "batter_out": True,
            "is_extra": False,
            "wicket_type": "Bowled",
            "description": "Castled!"
        }

    monkeypatch.setattr(match_module, "calculate_outcome", fake_wicket_outcome)

    with MATCH_INSTANCES_LOCK:
        MATCH_INSTANCES[data["match_id"]] = match

    resp = client.post(f"/match/{data['match_id']}/next-ball")
    assert resp.status_code == 200
    payload = resp.get_json()
    assert payload["decision_required"] is True
    assert payload["decision_type"] == "next_batter"
    assert payload["over"] == 1
    assert payload["ball"] == 0
    assert len(payload["decision_options"]) > 0
    bowler_name = match.bowling_team[0]["name"]
    assert payload["bowler"] == bowler_name
    assert payload["bowler_wickets"] == match.bowler_stats[bowler_name]["wickets"] == 1
    non_striker = payload["non_striker"]
    assert payload["nonstriker_balls"] == match.batsman_stats[non_striker]["balls"]

    selected_index = payload["decision_options"][-1]["index"]
    submit_resp = client.post(
        f"/match/{data['match_id']}/submit-decision",
        json={"type": "next_batter", "selected_index": selected_index},
    )
    assert submit_resp.status_code == 200
    assert submit_resp.get_json()["success"] is True

    # Next call must ask for bowler selection for the new over.
    next_resp = client.post(f"/match/{data['match_id']}/next-ball")
    assert next_resp.status_code == 200
    next_payload = next_resp.get_json()
    assert next_payload["decision_required"] is True
    assert next_payload["decision_type"] == "next_bowler"
    for key in ("striker_runs", "striker_balls", "nonstriker_runs", "bowler_wickets", "bowler_runs", "bowler_overs"):
        assert key in next_payload
    striker = next_payload["striker"]
    assert next_payload["striker_balls"] == match.batsman_stats[striker]["balls"]


def test_mode_switch_manual_to_auto_auto_resolves_pending_decision(app_client, monkeypatch):
    app, client, user_id = app_client
    data = _build_match_data(user_id, simulation_mode="manual")
    match = match_module.Match(data)
    match._create_next_bowler_decision()

    # Persist match file because set-simulation-mode updates JSON.
    project_root = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
    match_dir = os.path.join(project_root, "data", "matches")
    os.makedirs(match_dir, exist_ok=True)
    match_path = os.path.join(match_dir, f"match_{data['match_id']}.json")
    with open(match_path, "w", encoding="utf-8") as f:
        json.dump(data, f, indent=2)

    with MATCH_INSTANCES_LOCK:
        MATCH_INSTANCES[data["match_id"]] = match

    mode_resp = client.post(f"/match/{data['match_id']}/set-simulation-mode", json={"mode": "auto"})
    assert mode_resp.status_code == 200
    assert mode_resp.get_json()["mode"] == "auto"
    assert match.simulation_mode == "auto"

    def fake_dot_ball(**_kwargs):
        return {
            "runs": 0,
            "batter_out": False,
            "is_extra": False,
            "description": "Defended.",
        }

    monkeypatch.setattr(match_module, "calculate_outcome", fake_dot_ball)

    resp = client.post(f"/match/{data['match_id']}/next-ball")
    assert resp.status_code == 200
    payload = resp.get_json()
    assert payload.get("decision_required") is not True
    assert payload.get("error") is None


def test_submit_decision_rejects_invalid_index_and_type(app_client):
    app, client, user_id = app_client
    data = _build_match_data(user_id, simulation_mode="manual")
    match = match_module.Match(data)
    decision = match._create_next_bowler_decision()
    valid_index = decision["options"][0]["index"]

    with MATCH_INSTANCES_LOCK:
        MATCH_INSTANCES[data["match_id"]] = match

    bad_type_resp = client.post(
        f"/match/{data['match_id']}/submit-decision",
        json={"type": "next_batter", "selected_index": valid_index},
    )
    assert bad_type_resp.status_code == 400
    assert "Decision type mismatch" in bad_type_resp.get_json()["error"]

    bad_index_resp = client.post(
        f"/match/{data['match_id']}/submit-decision",
        json={"type": "next_bowler", "selected_index": 9999},
    )
    assert bad_index_resp.status_code == 400
    assert "valid option" in bad_index_resp.get_json()["error"]


def test_next_ball_handles_missing_bowler_stats(app_client, monkeypatch):
    _app, _client, user_id = app_client
    data = _build_match_data(user_id, simulation_mode="manual")
    match = match_module.Match(data)

    match.current_over = 0
    match.current_ball = 1
    match.current_bowler = match.bowling_team[0]
    match.bowler_selected_for_over = 0

    assert match.current_bowler and "name" in match.current_bowler
    missing_bowler = match.current_bowler["name"]
    match.bowler_stats.pop(missing_bowler, None)

    def fake_single_outcome(**_kwargs):
        return {
            "runs": 1,
            "batter_out": False,
            "is_extra": False,
            "description": "Worked to long-on for a single.",
        }

    monkeypatch.setattr(match_module, "calculate_outcome", fake_single_outcome)

    response = match.next_ball()

    assert response.get("error") is None
    assert missing_bowler in match.bowler_stats
    assert match.bowler_stats[missing_bowler]["runs"] == 1


@pytest.mark.parametrize("simulation_mode", ["auto", "manual"])
@pytest.mark.parametrize("match_format", ["T20", "ListA"])
def test_each_bowler_is_announced_once_per_over(monkeypatch, match_format, simulation_mode):
    data = _build_match_data("announcements", simulation_mode)
    data["match_format"] = match_format
    match = match_module.Match(data)
    dot = {"runs": 0, "batter_out": False, "is_extra": False, "wicket_type": None, "description": "Defended."}
    no_ball = {"runs": 1, "batter_out": False, "is_extra": True, "extra_type": "No Ball",
               "wicket_type": None, "description": "Overstepped."}
    # Every over opens with a no-ball, so ball 0 is bowled twice.
    monkeypatch.setattr(match_module, "calculate_outcome", lambda **_kw: dict(
        no_ball if match.current_ball == 0 and not match.free_hit_active else dot))

    lines = []
    while match.current_over < 3:
        response = match.next_ball()
        assert "error" not in response, response
        if response.get("decision_required"):
            option = match.pending_decision["options"][0]
            assert match.submit_pending_decision(option["index"])[1] == 200
        else:
            lines.append(response.get("commentary", ""))
    text = "\n".join(lines)
    assert text.count("will open the attack for") == 1
    assert text.count("will bowl the opening over for") == 1
    assert text.count("is into the attack.") == 2
