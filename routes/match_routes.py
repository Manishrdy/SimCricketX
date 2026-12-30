import copy
"""Match and archive route registration."""

from engine.stadium_conditions import public_match_data

import json
import os
import random
import re
import time
import uuid
import zipfile
from datetime import datetime, timedelta

from services.match_delivery import MatchDelivery, DeliveryConflict
from services.match_store import MatchInvalidated
from services.match_access import match_operation, protect_registered_routes

from engine.format_config import get_any_format as _get_any_format, resolve_scheduled_overs, format_label as cricket_format_label
from engine.toss_commentary import build_toss_commentary
from engine.toss import correct_decision, decide_toss, explain_decision, home_bats_first
from flask import flash, jsonify, redirect, render_template, request, send_file, url_for
from flask_login import current_user, login_required
from sqlalchemy import or_
from sqlalchemy.orm import joinedload
from utils import support_prompt
from utils.partnership_format import fall_of_wickets, fow_text, ordinal
from utils.match_ownership import owns_match_snapshot, owns_archive, owned_archives
from utils.exception_tracker import log_exception
from werkzeug.exceptions import ClientDisconnected
from werkzeug.utils import secure_filename


def register_match_routes(
    app,
    *,
    limiter,
    db,
    Match,
    Tournament,
    TournamentFixture,
    DBTeam,
    DBMatch,
    MatchScorecard,
    MatchPartnership,
    load_user_teams,
    clean_old_archives,
    ARCHIVE_MAX_AGE_DAYS,
    ARCHIVE_MAX_AGE_SECS,
    cleanup_temp_scorecard_images,
    PROJECT_ROOT,
    MATCH_STORE,
    _get_match_file_lock,
    _load_match_file_for_user,
    load_config,
    increment_matches_simulated,
    rate_limit,
    _handle_tournament_match_completion,
    _persist_non_tournament_match_completion,
    load_match_metadata,
    _is_valid_match_id,
    reverse_player_aggregates,
):
    previous_endpoints = set(app.view_functions)

    def _cached(match_id):
        return MATCH_STORE.current_scope().get(match_id)

    app.jinja_env.globals["cricket_format_label"] = cricket_format_label
    from engine.format_catalog import SUPPORTED_FORMATS, squad_format
    MATCH_SETUP_FORMATS = set(SUPPORTED_FORMATS)

    def _hundred_knockout_context(fixture):
        """Freeze the existing league order for this knockout's tie-breaker."""
        from engine.tournament_engine import TournamentEngine
        return TournamentEngine().hundred_knockout_context(fixture)

    def _restore_hundred_knockout_context(match):
        if match.is_hundred and match.data.get("is_knockout") and not match.data.get("hundred_knockout"):
            fixture = db.session.get(TournamentFixture, match.data.get("fixture_id")) if match.data.get("fixture_id") else None
            if fixture and fixture.tournament.user_id == current_user.id:
                match.data["hundred_knockout"] = _hundred_knockout_context(fixture)
                match.data["hundred_repeat_super_fives"] = fixture.tournament.mode == "knockout"

    @app.route("/match/setup", methods=["GET", "POST"])
    @login_required
    def match_setup():
        # Check for tournament fixture execution
        fixture_id = request.args.get('fixture_id')
        preselect_home = None
        preselect_away = None
        tournament_id = None
        tournament_format = None  # None means free format selection (non-tournament match)

        if fixture_id:
            fixture = db.session.get(TournamentFixture, fixture_id)
            if fixture and fixture.tournament.user_id == current_user.id:
                # Startability rules live in utils.fixture_rules so this page
                # and the POST that actually creates the match can never
                # disagree about them again — see that module's docstring.
                from utils.fixture_rules import fixture_start_block, SCOPE_TOUR
                block = fixture_start_block(fixture)
                if block:
                    flash(block.reason, block.category)
                    if block.scope == SCOPE_TOUR:
                        return redirect(url_for('tour_dashboard', tour_id=fixture.tournament.tour_id))
                    return redirect(url_for("tournament_dashboard", tournament_id=fixture.tournament.id))

                # A fixture can only have one match running at a time. If one
                # already does, resuming it is what the user wants far more
                # often than silently setting up a second, competing match.
                from utils.fixture_rules import active_match
                live_match_id = active_match(fixture, _match_is_live)
                if live_match_id:
                    flash(
                        "A match is already in progress for this fixture. "
                        "Resume it here, or abandon it from the tournament "
                        "dashboard to set it up again.",
                        "info",
                    )
                    return redirect(url_for("match_detail", match_id=live_match_id))

                preselect_home = fixture.home_team_id
                preselect_away = fixture.away_team_id
                tournament_id = fixture.tournament_id
                tournament_format = fixture.tournament.format_type  # Lock format to tournament's setting

        # Load teams using the appropriate format (locked for tournament, T20 default otherwise)
        teams = load_user_teams(current_user.id, match_format=tournament_format or "T20")

        if request.method == "POST":
            clean_old_archives(ARCHIVE_MAX_AGE_SECS)
            cleanup_temp_scorecard_images()

            data = request.get_json(silent=True) or {}
            if not data:
                return jsonify({"error": "Invalid or missing JSON body"}), 400
            simulation_mode = str(data.get("simulation_mode", "auto")).lower()
            if simulation_mode not in {"auto", "manual"}:
                simulation_mode = "auto"
            data["simulation_mode"] = simulation_mode

            # Validate and normalise match format (T20 default when omitted).
            _raw_fmt = data.get("match_format")
            if _raw_fmt is None or str(_raw_fmt).strip() == "":
                data["match_format"] = "T20"
            else:
                _fmt = str(_raw_fmt).strip()
                if _fmt not in MATCH_SETUP_FORMATS:
                    return jsonify({"error": "Invalid or unsupported match format"}), 400
                data["match_format"] = _fmt

            if data["match_format"] == "FC":
                # First-Class matches are auto-only. A four-day match is
                # hundreds of overs and thousands of deliveries; being asked
                # to pick the next batter and bowler through all of it is not
                # a mode anyone wants, so the setup page hides the control
                # and this is the matching server-side guarantee.
                data["simulation_mode"] = "auto"
                # Match length — 4 or 5 days, defaults to 4. Every other
                # format ignores this field entirely.
                try:
                    _days = int(data.get("days"))
                except (TypeError, ValueError):
                    _days = 4
                data["days"] = _days if _days in (4, 5) else 4
            else:
                data["days"] = None

            # Normalise is_day_night to bool
            _dn_raw = data.get("is_day_night", False)
            if isinstance(_dn_raw, str):
                data["is_day_night"] = _dn_raw.strip().lower() in {"true", "1", "yes", "on"}
            else:
                data["is_day_night"] = bool(_dn_raw)

            scenario_options = ("last_ball_six", "win_by_1_run", "super_over_thriller")
            interesting_raw = data.get("make_match_interesting", False)
            if isinstance(interesting_raw, str):
                make_match_interesting = interesting_raw.strip().lower() in {"true", "1", "yes", "on"}
            else:
                make_match_interesting = bool(interesting_raw)

            # New interesting matches use open-result steering across both innings.
            if make_match_interesting:
                scenario_mode = "adaptive_v1"
            else:
                # Backward-compatible path for older clients that still post scenario_mode directly.
                scenario_mode = data.get("scenario_mode")
                if scenario_mode and scenario_mode not in scenario_options:
                    scenario_mode = None
            data["scenario_mode"] = scenario_mode

            # Step 1: Load teams from DB using IDs from frontend
            home_id = data.get("team_home")
            away_id = data.get("team_away")
            # Backward-compatible aliases used by tests/older clients.
            if home_id is None:
                home_id = data.get("team1_id")
            if away_id is None:
                away_id = data.get("team2_id")

            try:
                home_id = int(home_id)
                away_id = int(away_id)
            except (TypeError, ValueError):
                log_exception(source="backend")
                return jsonify({"error": "Invalid team selection"}), 400
            
            # Tournament context
            req_tournament_id = data.get("tournament_id")
            req_fixture_id = data.get("fixture_id")

            # Fix: Use db.session.get() instead of legacy Model.query.get()
            home_db = db.session.get(DBTeam, home_id)
            away_db = db.session.get(DBTeam, away_id)
            
            if not home_db or not away_db:
                return jsonify({"error": "Invalid team selection"}), 400
            if home_db.user_id != current_user.id or away_db.user_id != current_user.id:
                return jsonify({"error": "Unauthorized team selection"}), 403
            from services.stadiums import team_venue_error
            for selected_team in (home_db, away_db):
                venue_error = team_venue_error(selected_team, current_user.id)
                if venue_error:
                    return jsonify(error=f"{selected_team.name}: {venue_error}"), 400

            if home_db.id == away_db.id:
                return jsonify({"error": "Please select two different teams"}), 400

            if req_fixture_id:
                fixture = db.session.get(TournamentFixture, req_fixture_id)
                if not fixture or fixture.tournament.user_id != current_user.id:
                    return jsonify({"error": "Invalid tournament fixture"}), 403
                # Same canonical rules as the GET branch above. They matter
                # more here: this is the call that actually mints a match id,
                # and the setup page bakes its fixtureId in at render time, so
                # a stale tab can re-POST a fixture that has since been played.
                from utils.fixture_rules import fixture_start_block
                block = fixture_start_block(fixture)
                if block:
                    return jsonify({"error": block.reason}), 409

                if req_tournament_id and fixture.tournament_id != int(req_tournament_id):
                    return jsonify({"error": "Fixture does not match tournament"}), 400
                if fixture.home_team_id != home_id or fixture.away_team_id != away_id:
                    return jsonify({"error": "Fixture teams do not match selection"}), 400
                req_tournament_id = fixture.tournament_id
            elif req_tournament_id:
                tournament = db.session.get(Tournament, int(req_tournament_id))
                if not tournament or tournament.user_id != current_user.id:
                    return jsonify({"error": "Invalid tournament"}), 403

                if tournament.tour_id:
                    return jsonify({"error": "Choose a scheduled tour fixture."}), 400
                # Completion applies standings through the fixture; without
                # one, a tournament match would never contribute its result.
                return jsonify({"error": "Choose a scheduled tournament fixture."}), 400

            # Enforce tournament format: override any client-supplied format with the
            # tournament's locked format to prevent inconsistency across fixtures.
            if req_tournament_id:
                _tournament = db.session.get(Tournament, int(req_tournament_id))
                if _tournament and _tournament.format_type:
                    data["match_format"] = _tournament.format_type
                    data["scheduled_overs"] = _tournament.scheduled_overs

            try:
                data["scheduled_overs"] = resolve_scheduled_overs(data["match_format"], data.get("scheduled_overs"))
                if data["scheduled_overs"] is not None:
                    data["overs"] = data["scheduled_overs"]
            except ValueError as exc:
                return jsonify({"error": str(exc)}), 400

            # Story mode: a named story arc (historical scenario pack) takes
            # precedence over the random "interesting" drama modes. Validated
            # after the tournament format override so format gating is exact.
            story_id = data.get("story_id")
            if story_id:
                from engine.scenario_packs import get_scenario_pack
                story_pack = get_scenario_pack(str(story_id))
                if not story_pack:
                    return jsonify({"error": "Unknown story"}), 400
                if (story_pack.get("format", "T20") != data["match_format"] or
                    resolve_scheduled_overs(story_pack.get("format", "T20"), story_pack.get("scheduled_overs")) != data["scheduled_overs"]):
                    return jsonify({
                        "error": (
                            f"The story '{story_pack.get('title', story_id)}' is a "
                            f"{story_pack.get('format')} story and cannot run as "
                            f"{data['match_format']}."
                        )
                    }), 400
                data["scenario_mode"] = f"historical:{story_pack['id']}"
                data["scenario_pack"] = story_pack
                data["scenario_title"] = story_pack.get("title")

            # Fix: Define codes for filename generation later
            home_code = home_db.short_code
            away_code = away_db.short_code

            # Step 2: Construct legacy string identifiers for Match Engine compatibility
            # Engine expects "ShortCode_UserEmail" format to parse ShortCode via split('_')[0]
            data["team_home"] = f"{home_code}_{home_db.user_id}"
            data["team_away"] = f"{away_code}_{away_db.user_id}"
            # DB ids survive a later short-code rename; the match page uses
            # them to find each team's logo.
            data["team_home_id"] = home_db.id
            data["team_away_id"] = away_db.id

            data["is_knockout"] = False
            # Never trust league positions supplied by the client.
            data.pop("hundred_knockout", None)
            data.pop("hundred_repeat_super_fives", None)
            if data.get("fixture_id"):
                hundred_fixture = db.session.get(TournamentFixture, data["fixture_id"])
                data["is_knockout"] = bool(hundred_fixture and hundred_fixture.stage != "league")
                if data["match_format"] == "Hundred":
                    data["hundred_knockout"] = _hundred_knockout_context(hundred_fixture)
                    data["hundred_repeat_super_fives"] = hundred_fixture.tournament.mode == "knockout"
            _fmt = data.get("match_format", "T20")

            home_profile = next((p for p in home_db.profiles if p.format_type == squad_format(_fmt)), None)
            away_profile = next((p for p in away_db.profiles if p.format_type == squad_format(_fmt)), None)

            from engine.captaincy import parse_config, MODEL_VERSION
            data['captaincy_model_version'] = MODEL_VERSION
            data['captaincy'] = {side: {'config': parse_config(profile.captaincy_config if profile else None)}
                                for side, profile in [('home', home_profile), ('away', away_profile)]}

            def _resolve_players_for_format(team_obj, profile_obj):
                # Backward compatibility for legacy teams with players that are not
                # attached to TeamProfile rows (profile_id is NULL in older data/tests).
                if profile_obj:
                    return list(profile_obj.players)
                legacy_players = [p for p in team_obj.players if p.profile_id is None] if _fmt not in ("T10", "Hundred") else []
                if legacy_players:
                    return legacy_players
                return []

            # Helper to convert DB team to Full Dict (mimicking JSON file structure).
            def team_to_full_dict(t, players):
                d = {
                    "team_name": t.name,
                    "short_code": t.short_code,
                    "players": [],
                }
                for p in players:
                    d["players"].append({
                        "id": p.id,
                        "name": p.name,
                        "role": p.role,
                        "batting_rating": p.batting_rating,
                        "bowling_rating": p.bowling_rating,
                        "fielding_rating": p.fielding_rating,
                        # FC-only axes. The engine reads these for the
                        # defensive-technique dismissal blend, the pressure
                        # dampeners and per-bowler fatigue; omitting them
                        # silently neutralised all three in every real match.
                        "technique_rating": p.technique_rating or 50,
                        "temperament_rating": p.temperament_rating or 50,
                        "stamina_rating": p.stamina_rating or 50,
                        "batting_hand": p.batting_hand,
                        "bowling_type": p.bowling_type,
                        "bowling_hand": p.bowling_hand,
                        "is_captain": p.is_captain,
                        "will_bowl": False,
                    })
                return d

            home_players = _resolve_players_for_format(home_db, home_profile)
            away_players = _resolve_players_for_format(away_db, away_profile)
            if len(home_players) < 11 or len(away_players) < 11:
                return jsonify({
                    "error": (
                        f"Selected teams do not have enough players for {_fmt}. "
                        "Each side must have at least 11 players."
                    )
                }), 400

            full_home = team_to_full_dict(home_db, home_players)
            full_away = team_to_full_dict(away_db, away_players)

            # Backward-compatible payload support: if XI data is missing, derive a default XI.
            if not isinstance(data.get("playing_xi"), dict):
                def _default_xi(team_payload):
                    """The XI to use when the client sends none of its own.

                    Marks up to MIN_BOWLING_OPTIONS bowlers/all-rounders as
                    the attack. The count is of BOWLERS FOUND, not batting
                    positions: this used to read `idx < 5`, and since a real
                    side bats its bowlers at 7-11 that marked none of them —
                    the match then began with nobody able to bowl and died on
                    the first delivery with "Bowler selection failed at over
                    0.0". Roles come from squad_rules so this cannot drift
                    from the squad validation that guarantees five of them.
                    """
                    from utils.squad_rules import BOWLING_ROLES, MIN_BOWLING_OPTIONS

                    bowling_roles = {r.strip().lower() for r in BOWLING_ROLES}
                    players = list(team_payload.get("players", []))
                    xi, marked = [], 0
                    for player in players[:11]:
                        role = str(player.get("role", "")).strip().lower()
                        will_bowl = role in bowling_roles and marked < MIN_BOWLING_OPTIONS
                        if will_bowl:
                            marked += 1
                        xi.append({"name": player.get("name", ""), "will_bowl": will_bowl})

                    if not marked and xi:
                        # A published squad always carries five bowling
                        # options, so this means unset/unknown roles. Fall
                        # back to the lower order rather than handing the
                        # engine an XI with no attack at all.
                        for row in xi[-MIN_BOWLING_OPTIONS:]:
                            row["will_bowl"] = True
                        app.logger.warning(
                            "Default XI found no bowling roles for %s; marking the "
                            "lower order so the match is playable.",
                            team_payload.get("team_name", "?"),
                        )
                    return xi

                data["playing_xi"] = {
                    "home": _default_xi(full_home),
                    "away": _default_xi(full_away),
                }

            if not isinstance(data.get("substitutes"), dict):
                def _default_subs(team_payload):
                    players = list(team_payload.get("players", []))
                    return [{"name": p.get("name", "")} for p in players[11:]]

                data["substitutes"] = {
                    "home": _default_subs(full_home),
                    "away": _default_subs(full_away),
                }

            # Step 3: Generic function to enrich player lists (XI and substitutes)
            def enrich_player_list(players_to_enrich, full_team_data):
                enriched = []
                for player_info in players_to_enrich:
                    # Find the full player data from the team dict
                    full_player_data = next((p for p in full_team_data["players"] if p["name"] == player_info["name"]), None)
                    if full_player_data:
                        enriched_player = full_player_data.copy()
                        # If 'will_bowl' was sent from frontend (for playing_xi), add it.
                        print("Logger in app.py for player_info: {}".format(player_info))
                        if 'will_bowl' in player_info:
                            enriched_player["will_bowl"] = player_info.get("will_bowl", False)
                        enriched.append(enriched_player)
                return enriched

            # Enrich both playing XI and substitutes
            data["playing_xi"]["home"] = enrich_player_list(data["playing_xi"]["home"], full_home)
            data["playing_xi"]["away"] = enrich_player_list(data["playing_xi"]["away"], full_away)

            # ── Source-of-truth validation ────────────────────────────────────
            # After enrichment, every player name must be found in the DB profile
            # for the selected format.  If any player was sent from a wrong format
            # squad they will have been silently dropped by enrich_player_list().
            # Reject the request here so a stale/tampered payload never starts a match.
            for side in ('home', 'away'):
                xi = data['playing_xi'][side]
                captain = next((p for p in xi if p.get('is_captain')), xi[0] if xi else {})
                data['captaincy'][side]['captain'] = {k: captain.get(k) for k in ('id', 'name')}
            home_xi_count = len(data["playing_xi"]["home"])
            away_xi_count = len(data["playing_xi"]["away"])
            if home_xi_count != 11:
                return jsonify({
                    "error": (
                        f"Home XI has {home_xi_count}/11 valid players for the {_fmt} format. "
                        "Ensure the correct format squad is selected and all 11 players belong "
                        "to that profile."
                    )
                }), 400
            if away_xi_count != 11:
                return jsonify({
                    "error": (
                        f"Away XI has {away_xi_count}/11 valid players for the {_fmt} format. "
                        "Ensure the correct format squad is selected and all 11 players belong "
                        "to that profile."
                    )
                }), 400

            if "substitutes" in data:
                data["substitutes"]["home"] = enrich_player_list(data["substitutes"]["home"], full_home)
                data["substitutes"]["away"] = enrich_player_list(data["substitutes"]["away"], full_away)
            else:
                data["substitutes"] = {"home": [], "away": []}


            # Step 4: Generate metadata and save file
            match_id = str(uuid.uuid4())
            ts = datetime.now().strftime("%Y%m%d%H%M%S")
            user = current_user.id
            # D1: Use match_id in filename for O(1) lookup
            fname = f"match_{match_id}.json"

            match_dir = os.path.join(PROJECT_ROOT, "data", "matches")
            os.makedirs(match_dir, exist_ok=True)
            path = os.path.join(match_dir, fname)

            from engine.ground_config import get_effective_config as _get_gc

            if data["match_format"] in ("T10", "Hundred"):
                from engine.short_bowler_manager import ShortBowlerManager
                from engine.hundred_bowler_manager import HundredBowlerManager
                manager_cls = HundredBowlerManager if data["match_format"] == "Hundred" else ShortBowlerManager
                for side in ("home", "away"):
                    xi = data["playing_xi"][side]
                    if len(xi) != 11 or len({p["name"] for p in xi}) != 11:
                        return jsonify(error="This format requires eleven distinct players per XI"), 400
                    try:
                        manager_cls(xi, _get_any_format(data["match_format"])).validate_attack()
                    except ValueError as exc:
                        return jsonify(error=str(exc)), 400

            # Weather: sanitize the forecast tier and roll the hidden rain
            # script once, here, so it persists in the match JSON and a
            # resumed match replays identically.
            from engine.weather import (
                DEFAULT_FORECAST, FORECAST_TIERS, generate_weather_script,
            )
            from engine.format_config import get_any_format as _get_fmt
            _forecast = str(data.get("weather_forecast") or DEFAULT_FORECAST)
            if _forecast not in FORECAST_TIERS:
                _forecast = DEFAULT_FORECAST
            # get_any_format (not get_format) — get_format only knows T20/ListA
            # and silently falls back to T20's FormatConfig for "FC", which
            # would mislabel the ground_config lookup and desync the rolled
            # weather script from what the engine actually simulates.
            _fmt_cfg = _get_fmt(data.get("match_format", "T20"), days=data.get("days"), scheduled_overs=data.get("scheduled_overs"))

            data.update({
                "match_id": match_id,
                "created_by": user,
                "tournament_id": req_tournament_id,
                "fixture_id": req_fixture_id,
                "created_at": time.time(),
                "timestamp": ts,
                "ground_config": _get_gc(current_user.id, _fmt_cfg.name),
                "weather_forecast": _forecast,
            })
            # Resolve the venue on the server. A client cannot downgrade a
            # linked team or inject a ready-made engine snapshot.
            from database.models import Stadium
            from services.stadiums import current_profile
            from services.stadium_tuning import playable_stadium, revision_record
            from engine.stadium_conditions import resolve_conditions
            import secrets
            for key in ('conditions_snapshot', 'conditions_model_version', 'stadium_revision'):
                data.pop(key, None)
            data['ground_config'].pop('_stadium', None)
            # A fixture remembers the last venue as a setup default, not a
            # restriction on a fresh attempt. Resume uses the saved snapshot.
            remembered_stadium = fixture.stadium_id if req_fixture_id else None
            default_stadium = remembered_stadium
            if default_stadium:
                try:
                    playable_stadium(default_stadium, current_user.id, default_stadium)
                except ValueError:
                    default_stadium = None  # Retired/inaccessible previous venue.
            pool = (fixture.tournament.stadium_ids
                    if req_fixture_id and not fixture.tournament.tour_id else None)
            if pool is not None:
                selected_stadium = data.get('stadium_id', default_stadium)
                if selected_stadium not in pool:
                    return jsonify(error='Choose a stadium selected for this tournament.'), 400
            elif 'stadium_id' in data:
                selected_stadium = data.get('stadium_id') or home_db.stadium_id
            else:
                selected_stadium = default_stadium or home_db.stadium_id
            # A legacy ground supplies a name and pitch, then plays on the
            # original engine path below, exactly like a legacy home ground.
            legacy_venue = None
            if selected_stadium:
                chosen = db.session.get(Stadium, str(selected_stadium))
                if chosen is not None and chosen.kind == 'legacy':
                    try:
                        legacy_venue = current_profile(playable_stadium(chosen.id, current_user.id, allow_legacy=True))
                    except ValueError as exc:
                        return jsonify(error=str(exc)), 400
                    legacy_venue['id'], selected_stadium = chosen.id, None
            if selected_stadium:
                if not app.config.get('STADIUM_MATCHES_ENABLED', True):
                    return jsonify(error='New stadium matches are temporarily disabled.'), 503
                try:
                    existing_stadium = selected_stadium if selected_stadium in (remembered_stadium, home_db.stadium_id) else None
                    venue = playable_stadium(selected_stadium, current_user.id, existing_stadium)
                    if venue.current_profile_version == 3 and not app.config.get('STADIUM_V3_ENABLED', True):
                        return jsonify(error='New stadium tuning is temporarily disabled.'), 503
                    tuning = revision_record(venue) if venue.current_profile_version == 3 else None
                    overrides = data.get('condition_overrides') or {}
                    if not isinstance(overrides, dict):
                        raise ValueError('Invalid condition overrides.')
                    snapshot = resolve_conditions(current_profile(venue), venue.id, venue.current_revision,
                        _fmt_cfg, data['ground_config'],
                        bool(data.get('is_day_night', False)), overrides, secrets.randbits(64),
                        forecast=_forecast,
                        baseline_configs=tuning.baseline_configs if tuning else None,
                        baseline_provenance=tuning.baseline_provenance if tuning else None)
                except ValueError as exc:
                    return jsonify(error=str(exc)), 400
                data.update(stadium_id=venue.id, stadium_revision=venue.current_revision,
                    stadium=snapshot['name'], pitch=snapshot['pitch'],
                    conditions_model_version=snapshot['conditions_model_version'], conditions_snapshot=snapshot,
                    weather_forecast=snapshot['forecast'])
                data['ground_config'] = copy.deepcopy(snapshot['ground_config'])
                data['ground_config']['_stadium'] = snapshot
                if 'weather_script' in snapshot:
                    data['weather_script'] = snapshot['weather_script']
                if 'fc_weather_script' in snapshot:
                    data['fc_weather_script'] = snapshot['fc_weather_script']
            else:
                data['stadium_id'] = legacy_venue['id'] if legacy_venue else None
                data['conditions_model_version'] = 'legacy'
                data['stadium'] = legacy_venue['name'] if legacy_venue else home_db.home_ground
                if legacy_venue and not data.get('pitch'):
                    data['pitch'] = legacy_venue['pitch_defaults'][data.get('match_format', 'T20')]
            if selected_stadium:
                pass  # Both scripts were resolved once with the saved venue seed.
            elif _fmt_cfg.format_family == "multi_day":
                # FC's own day-scoped rain model — rolled once here (like
                # T20/ListA's weather_script below) so a resumed match
                # replays identically instead of re-rolling on every
                # reconstruction. engine/match.py's __init__ only falls back
                # to generating this itself for older payloads/tests.
                from engine import fc_weather
                data["fc_weather_script"] = fc_weather.generate_weather_script(
                    _forecast, _fmt_cfg.days, _fmt_cfg.overs_per_day,
                    min_overs_last_hour=_fmt_cfg.min_overs_last_hour,
                    is_day_night=bool(data.get("is_day_night", False)),
                )
            else:
                data["weather_script"] = generate_weather_script(
                    _forecast, _fmt_cfg.overs, _fmt_cfg.name
                )
            # Transient setup flag: do not persist beyond match creation.
            data.pop("make_match_interesting", None)

            # Reserve the fixture before anything is written. A conditional
            # UPDATE, so two concurrent setups for one fixture cannot both
            # see it free — the loser is told which match already has it
            # instead of being handed a second, competing match id.
            if req_fixture_id:
                from utils.fixture_rules import (
                    active_match, claim_fixture, release_fixture,
                )
                # Resolves (and clears) a claim left behind by a match that no
                # longer exists, so an abandoned setup can't lock the fixture.
                existing_match_id = active_match(fixture, _match_is_live)
                if existing_match_id or not claim_fixture(fixture, match_id):
                    return jsonify({
                        "error": (
                            "A match is already in progress for this fixture. "
                            "Resume it, or abandon it from the tournament "
                            "dashboard to start over."
                        ),
                        "active_match_id": fixture.active_match_id or existing_match_id,
                    }), 409

            try:
                with open(path, "w") as f:
                    json.dump(data, f, indent=2)
                if req_fixture_id:
                    fixture.stadium_id = data['stadium_id']
                    db.session.commit()
            except Exception:
                # Never leave the fixture reserved for a match whose file was
                # never written — that would lock it with nothing to resume.
                if req_fixture_id:
                    db.session.rollback()
                    release_fixture(fixture, match_id)
                raise

            if req_fixture_id and fixture.tournament.tour_id:
                try:
                    fixture.tournament.tour_started_at = fixture.tournament.tour_started_at or datetime.utcnow()
                    db.session.commit()
                except Exception:
                    db.session.rollback()
                    release_fixture(fixture, match_id)
                    os.remove(path)
                    raise

            app.logger.info(f"[MatchSetup] Saved {fname} for {user}")
            return jsonify(match_id=match_id), 200

        from engine.ground_config import get_effective_config as _get_gc_for_setup
        from engine.ground_config import get_pitch_options as _get_pitch_options
        _setup_cfg = _get_gc_for_setup(current_user.id)
        _mode_name = _setup_cfg.get("active_game_mode", "natural_game")
        _modes = _setup_cfg.get("game_modes", {})
        active_mode_label = _modes.get(_mode_name, {}).get("label", "Natural Game")

        # Pitch conditions per format, straight from each user's effective
        # ground-conditions config — the setup wizard's dropdown must never
        # hardcode this list separately from what Ground Conditions defines.
        pitch_conditions_by_format = {
            fmt: _get_pitch_options(fmt, _get_gc_for_setup(current_user.id, fmt))
            for fmt in MATCH_SETUP_FORMATS
        }

        from engine.scenario_packs import list_scenario_packs
        story_packs = [
            {
                "id": p["id"],
                "title": p.get("title", p["id"]),
                "tagline": p.get("tagline", ""),
                "format": p.get("format", "T20"),
                "scheduled_overs": resolve_scheduled_overs(p.get("format", "T20"), p.get("scheduled_overs")),
            }
            for p in list_scenario_packs()
        ]

        return render_template("match_setup.html",
                               teams=teams,
                               tournament_stadium_ids=(fixture.tournament.stadium_ids
                                   if tournament_id and not fixture.tournament.tour_id else None),
                               fixture_stadium_id=fixture.stadium_id if tournament_id else None,
                               preselect_home=preselect_home,
                               preselect_away=preselect_away,
                               tournament_id=tournament_id,
                               fixture_id=fixture_id,
                               tournament_format=tournament_format,
                               tournament_scheduled_overs=fixture.tournament.scheduled_overs if tournament_format else None,
                               active_game_mode_label=active_mode_label,
                               pitch_conditions_by_format=pitch_conditions_by_format,
                               story_packs=story_packs,
                               preselect_story=request.args.get("story", ""))

    @app.route("/api/match/verify-lineups", methods=["POST"])
    @login_required
    def verify_match_lineups():
        """Pre-simulate DB verification: confirm all named XI players exist in
        the team's format-specific squad in the database.  Called by the
        frontend just before POSTing to /match/setup so the user sees a clear
        error before the match starts rather than a cryptic 400 from enrichment.
        """
        data = request.get_json(silent=True) or {}
        _raw_fmt = data.get("match_format")
        if _raw_fmt is None or str(_raw_fmt).strip() == "":
            fmt = "T20"
        else:
            fmt = str(_raw_fmt).strip()
            if fmt not in MATCH_SETUP_FORMATS:
                return jsonify({"error": "Invalid or unsupported match format"}), 400

        home_id = data.get("home_team_id")
        away_id = data.get("away_team_id")
        home_xi_names = data.get("home_xi", [])
        away_xi_names = data.get("away_xi", [])

        home_db = db.session.get(DBTeam, home_id)
        away_db = db.session.get(DBTeam, away_id)

        if not home_db or not away_db:
            return jsonify({"error": "Invalid team IDs"}), 400
        if home_db.user_id != current_user.id or away_db.user_id != current_user.id:
            return jsonify({"error": "Unauthorized"}), 403

        def _check(team_db, xi_names):
            profile = next(
                (p for p in team_db.profiles if p.format_type == squad_format(fmt)), None
            )
            if not profile:
                # Team has no profile for this format — all names are invalid.
                return [], list(xi_names)
            squad_names = {p.name for p in profile.players}
            valid   = [n for n in xi_names if n in squad_names]
            invalid = [n for n in xi_names if n not in squad_names]
            return valid, invalid

        home_valid, home_invalid = _check(home_db, home_xi_names)
        away_valid, away_invalid = _check(away_db, away_xi_names)
        all_valid = not home_invalid and not away_invalid

        return jsonify({
            "valid": all_valid,
            "home": {"valid": home_valid, "invalid": home_invalid},
            "away": {"valid": away_valid, "invalid": away_invalid},
        }), 200

    def _normalize_match_format(raw_format):
        """(canonical_code, display_label) for any stored/legacy format string."""
        normalized = (
            str(raw_format or "")
            .strip()
            .lower()
            .replace(" ", "")
            .replace("_", "")
            .replace("-", "")
        )
        format_map = {
            "t20": ("T20", "T20"),
            "t10": ("T10", "T10"),
            "hundred": ("Hundred", "The Hundred"),
            "lista": ("ListA", "List A"),
            "odi": ("ListA", "List A"),
            "fc": ("FC", "First-Class"),
        }
        return format_map.get(normalized, ("T20", "T20"))

    def _support_note_due():
        """Whether the quiet post-match support note may be revealed on this page."""
        try:
            return support_prompt.should_show_postmatch_note(
                current_user, DBMatch.query.filter_by(user_id=current_user.id).count()
            )
        except Exception as e:
            log_exception(e)
            return False

    def _match_header_meta(match_data):
        """Display-only labels for the match page's meta chips.

        Both come from code that already owns the naming — the shared format
        normaliser and engine.weather's forecast tiers — so the template never
        carries a second copy of either mapping.
        """
        from engine.weather import forecast_label

        fmt_code, fmt_label = _normalize_match_format(match_data.get("match_format"))
        fmt_label = cricket_format_label(fmt_code, match_data.get("scheduled_overs"))
        if fmt_code == "FC" and match_data.get("days"):
            fmt_label = f"{fmt_label} \u00b7 {match_data['days']} days"

        forecast = match_data.get("weather_forecast")
        return {
            "format_label": fmt_label,
            "weather_label": forecast_label(forecast) if forecast else None,
            "team_logos": _match_team_logos(match_data),
        }

    def _match_team_logos(match_data):
        """Logo URL (or None) for each side of a match, keyed "home"/"away".

        Teams are found by the stored DB id, falling back to the owner's
        short code for matches created before ids were stored. Any lookup
        problem just means no logo: the page keeps its short-code display.
        """
        logos = {"home": None, "away": None}
        owner = match_data.get("created_by")
        if not owner:
            return logos
        for side in ("home", "away"):
            try:
                team = None
                team_id = match_data.get(f"team_{side}_id")
                if team_id is not None:
                    team = DBTeam.query.filter_by(id=int(team_id), user_id=owner).first()
                if team is None:
                    code = str(match_data.get(f"team_{side}") or "").split("_")[0]
                    if code:
                        team = DBTeam.query.filter_by(short_code=code, user_id=owner).first()
                if team is not None and team.logo_version:
                    logos[side] = url_for("team_logo", team_id=team.id, v=team.logo_version)
            except Exception:
                app.logger.warning("Could not resolve %s team logo for match %s",
                                   side, match_data.get("match_id"), exc_info=True)
        return logos

    @app.route("/match/<match_id>")
    @login_required
    def match_detail(match_id):
        # Check live in-memory state first — handles resume and completed-but-not-archived cases
        live_match = _cached(match_id)

        if live_match and owns_match_snapshot(live_match.data, current_user.id, match_id):
            if live_match.data.get("current_state") == "completed":
                # Match finished in memory; if DB record exists go straight to scoreboard
                db_match = DBMatch.query.filter_by(id=match_id, user_id=current_user.id).first()
                if db_match:
                    return redirect(url_for("view_scoreboard", match_id=match_id))
            else:
                # Match is live — render page with resume flag so JS can restore state
                match_data, _path, _err = _load_match_file_for_user(match_id)
                if match_data:
                    return render_template(
                        "match_detail.html", match=public_match_data(match_data), resume_mode=True,
                        show_support_note=_support_note_due(),
                        **_match_header_meta(match_data))

        match_data, _path, _err = _load_match_file_for_user(match_id)

        if not match_data:
            # JSON cleaned up after archiving — check DB for completed match
            db_match = DBMatch.query.filter_by(id=match_id, user_id=current_user.id).first()
            if db_match:
                return redirect(url_for("view_scoreboard", match_id=match_id))
            return redirect(url_for("home"))

        # Check if match is completed
        if match_data.get("current_state") == "completed":
            return redirect(url_for("view_scoreboard", match_id=match_id))

        return render_template(
            "match_detail.html", match=public_match_data(match_data),
            resume_mode=bool(match_data.get("fc_snapshot") or match_data.get("hundred_snapshot")
                             or match_data.get("super_over_snapshot")),
            show_support_note=_support_note_due(), **_match_header_meta(match_data))

    def _live_innings_snapshot(match, outcome=None):
        outcome = outcome or {}
        if outcome.get("match_over"):
            return {"status": "complete", **match.get_final_live_board()}
        if (outcome.get("match_tied") or outcome.get("super_over_in_progress")
                or outcome.get("super_over_required")):
            return {"status": "tiebreak"}
        if outcome.get("innings_end"):
            return {"status": "break"}
        return match.get_live_innings()

    @app.route("/match/<match_id>/live-state", methods=["GET"])
    @login_required
    def match_live_state(match_id):
        """Return a snapshot of the current in-memory match state for resume detection."""
        match = _cached(match_id)

        wants_delivery = request.args.get("delivery") == "1"

        if not match:
            db_match = DBMatch.query.filter_by(id=match_id, user_id=current_user.id).first()
            if db_match:
                return jsonify({"status": "completed", "live_innings": {"status": "complete"}})
            # Not in memory — but a persisted super-over OR FC snapshot means
            # this match CAN be rebuilt. Restore it so the frontend resumes
            # play instead of offering a fresh toss (which would silently
            # restart the match).
            #
            # A delivery request rebuilds regardless of any snapshot: the
            # client is asking to bowl, and set-toss/spin-toss deliberately
            # evict the cached instance so every toss-derived field is rebuilt
            # by Match.__init__. That makes "nothing in memory" the NORMAL
            # state for the first ball of every match, and startMatch() asks
            # for it here because it has no delivery token yet. Reporting
            # not_in_memory stranded those matches: recoverDelivery() cannot
            # act on that status and stops with a reload prompt.
            match_data, _path, _err = _load_match_file_for_user(match_id)
            has_snapshot = bool(
                match_data
                and (match_data.get("super_over_snapshot") or match_data.get("fc_snapshot") or match_data.get("hundred_snapshot"))
            )
            if match_data and (has_snapshot or wants_delivery):
                match, err = _get_or_restore_match_instance(match_id)
                if err:
                    return jsonify({"status": "not_in_memory"})
            else:
                return jsonify({"status": "not_in_memory"})

        if not owns_match_snapshot(match.data, current_user.id, match_id):
            return jsonify({"error": "Unauthorized"}), 403

        if wants_delivery:
            try:
                return jsonify(_delivery_for(match).recover(request.args.get("request_id")))
            except DeliveryConflict as exc:
                return jsonify({"error": str(exc), "reload_required": True}), 409

        if match.data.get("current_state") == "completed":
            return jsonify({"status": "completed", "live_innings": {"status": "complete"}})

        # Super-over state (innings >= 4): return a super-over-specific snapshot so
        # the frontend can rebuild the right modal / resume the ball loop instead
        # of trying to restore a normal-innings banner.
        if getattr(match, "innings", 1) >= 4:
            so_state = match.get_super_over_resume_state()
            if so_state.get("phase") == "complete":
                return jsonify({"status": "completed", "live_innings": {"status": "complete"}})
            return jsonify({
                "status": "in_progress",
                "live_innings": {"status": "tiebreak"},
                "super_over": so_state,
                "match_format": match.data.get("match_format", "T20"),
                "commentary_log": getattr(match, "commentary_replay_log", []),
                "captaincy": match.captaincy_status(),
            })

        striker = match.current_striker or {}
        non_striker = match.current_non_striker or {}
        current_bowler = getattr(match, "current_bowler", None) or {}

        striker_stats = match.batsman_stats.get(striker.get("name", ""), {})
        non_striker_stats = match.batsman_stats.get(non_striker.get("name", ""), {})
        bowler_stats_entry = match.bowler_stats.get(current_bowler.get("name", ""), {})

        current_ball = getattr(match, "current_ball", 0)
        total_balls = match.current_over * match.balls_per_over + current_ball
        crr = round((match.score * (1 if match.is_hundred else 6) / total_balls), 2) if total_balls > 0 else 0.0

        batting_name = match._get_team_name(match.batting_team) if hasattr(match, "_get_team_name") else ""
        bowling_name = match._get_team_name(match.bowling_team) if hasattr(match, "_get_team_name") else ""
        pending_card = match.pending_interval_card
        decision = match.pending_decision
        pending_selection = None
        if decision:
            pending_selection = {
                "decision_type": decision["type"],
                "decision_context": decision["context"],
                "decision_options": decision["options"],
                "score": match.score,
                "wickets": match.wickets,
            }

        return jsonify({
            "status": "in_progress",
            "live_innings": _live_innings_snapshot(match, pending_card["payload"] if pending_card else None),
            "pending_selection": pending_selection,
            # match.innings stays 1 for the whole match for FC by design
            # (it's the super-over-overloaded counter) — report fc_innings
            # instead so a reconnecting client sees the real innings number.
            "innings": match.fc_innings if match.is_fc else match.innings,
            "score": match.score,
            "wickets": match.wickets,
            "current_over": match.current_over,
            "current_ball": current_ball,
            "current_over_outcomes": list(getattr(match, "current_over_outcomes", [])),
            "target": match.target,
            "batting_team_name": batting_name,
            "bowling_team_name": bowling_name,
            "striker": {
                "name": striker.get("name", ""),
                "runs": striker_stats.get("runs", 0),
                "balls": striker_stats.get("balls", 0),
                "fours": striker_stats.get("fours", 0),
                "sixes": striker_stats.get("sixes", 0),
            },
            "non_striker": {
                "name": non_striker.get("name", ""),
                "runs": non_striker_stats.get("runs", 0),
                "balls": non_striker_stats.get("balls", 0),
                "fours": non_striker_stats.get("fours", 0),
                "sixes": non_striker_stats.get("sixes", 0),
            },
            "current_bowler": {
                "name": current_bowler.get("name", ""),
                "overs": bowler_stats_entry.get("overs", 0),
                "runs": bowler_stats_entry.get("runs", 0),
                "wickets": bowler_stats_entry.get("wickets", 0),
            },
            "partnership_runs": getattr(match, "current_partnership_runs", 0),
            "partnership_balls": getattr(match, "current_partnership_balls", 0),
            "crr": crr,
            "match_format": match.data.get("match_format", "T20"),
            "commentary_log": getattr(match, "commentary_replay_log", []),
            "captaincy": match.captaincy_status(),
            # Interval cards awaiting acknowledgment, or an innings-end card
            # that can be reopened until the next innings starts.
            "pending_card": pending_card,
            "total_overs": getattr(match, "overs", None),
            "original_overs": getattr(match, "original_overs", None),
            "scheduled_overs": match.data.get("scheduled_overs"),
            "phase_name": None if match.is_fc else match.fmt.phase_key(match.current_over),
            "bowler_max_overs": getattr(match.fmt, "max_bowler_overs", None),
            "bowling_eligibility": match.get_bowling_eligibility(),
            **({**match.hundred_state(), "hundred_deliveries": match.hundred_deliveries,
                 "bowler_overs_remaining": match.bowler_manager.overs_remaining(current_bowler.get("name", ""))} if match.is_hundred else {}),
            **({"deliveries": getattr(match, "dashboard_deliveries", [])} if not (match.is_hundred or match.is_fc) else {}),
            "rain_affected": getattr(match, "rain_affected", False),
            "dls_par": match._current_dls_par() if hasattr(match, "_current_dls_par") else None,
            "win_probability": match._calculate_win_probability(),
            "rain_events": getattr(match, "rain_events_log", []),
            "fc_weather_status": (
                match._fc_weather_status()
                if match.is_fc and getattr(match, "fc_weather_v2", False)
                else None
            ),
            "fc_weather_log": (
                list(getattr(match, "fc_weather_log", [])) if match.is_fc else []
            ),
        })
    
    @app.route("/match/<match_id>/scoreboard")
    @login_required
    def view_scoreboard(match_id):
        db_match = DBMatch.query.filter_by(id=match_id, user_id=current_user.id).first()
        if not db_match:
            flash("Match not found", "error")
            return redirect(url_for("home"))

        scorecards = (
            MatchScorecard.query.options(joinedload(MatchScorecard.player_ref))
            .filter_by(match_id=match_id)
            .all()
        )
        if not scorecards:
            flash("Detailed scorecard stats unavailable - showing summary only", "warning")
            # Don't redirect, just continue with empty scorecards


        teams = {
            team.id: team
            for team in DBTeam.query.filter(DBTeam.id.in_([db_match.home_team_id, db_match.away_team_id])).all()
        }

        def format_overs(card):
            if db_match.match_format == "Hundred":
                return str(card.balls_bowled or 0)
            if card.balls_bowled:
                return f"{card.balls_bowled // 6}.{card.balls_bowled % 6}"
            if card.overs:
                return str(card.overs)
            return "0.0"

        innings_data = {}
        for card in scorecards:
            # Super-over rows exist only for career-stat aggregation/reversal —
            # they are not part of the displayed innings. FC matches do not have super overs.
            if card.is_super_over and getattr(db_match, "match_format", None) != "FC":
                continue
            entry = innings_data.setdefault(
                card.innings_number,
                {
                    "number": card.innings_number,
                    "batting": [],
                    "bowling": [],
                    "batting_team_id": None,
                    "bowling_team_id": None,
                },
            )
            player_name = card.player_ref.name if card.player_ref else "Unknown"

            if card.record_type == "batting":
                entry["batting_team_id"] = card.team_id
                entry["batting"].append(
                    {
                        "name": player_name,
                        "runs": card.runs,
                        "balls": card.balls,
                        "fours": card.fours,
                        "sixes": card.sixes,
                        "is_out": card.is_out,
                        "wicket_type": card.wicket_type,
                        "wicket_taker_name": card.wicket_taker_name,
                        "fielder_name": card.fielder_name,
                        "strike_rate": card.strike_rate if card.strike_rate else (card.runs * 100.0 / card.balls if card.balls > 0 else 0),
                        "position": card.position or 9999,
                    }
                )
            elif card.record_type == "bowling":
                entry["bowling_team_id"] = card.team_id
                entry["bowling"].append(
                    {
                        "name": player_name,
                        "overs": format_overs(card),
                        "balls": card.balls_bowled,
                        "runs_conceded": card.runs_conceded,
                        "wickets": card.wickets,
                        "maidens": card.maidens,
                        "wides": card.wides,
                        "noballs": card.noballs,
                        "byes": card.byes or 0,
                        "leg_byes": card.leg_byes or 0,
                        "economy": (card.runs_conceded * (100 if db_match.match_format == "Hundred" else 6.0) / card.balls_bowled) if card.balls_bowled else 0,
                        "rpb": card.runs_conceded / card.balls_bowled if card.balls_bowled else None,
                        "position": card.position or 9999,
                    }
                )

        innings_list = []
        team_bat_occurrence = {}
        for innings_number in sorted(innings_data.keys()):
            entry = innings_data[innings_number]
            entry["batting"].sort(key=lambda item: item["position"])
            entry["bowling"].sort(key=lambda item: item["position"])
            # Compute extras breakdown from bowling stats (byes/leg_byes are
            # tracked live by the engine and persisted directly — no need to
            # derive them as a leftover remainder from the total score).
            total_wides = sum(item.get("wides", 0) for item in entry["bowling"])
            total_noballs = sum(item.get("noballs", 0) for item in entry["bowling"])
            total_byes = sum(item.get("byes", 0) for item in entry["bowling"])
            total_leg_byes = sum(item.get("leg_byes", 0) for item in entry["bowling"])
            batting_team_id = entry["batting_team_id"]
            # FC sides can bat twice (follow-on / normal 2nd innings) — the
            # team's SECOND appearance here must read the *_innings2 columns,
            # not the base columns again.
            team_bat_occurrence[batting_team_id] = team_bat_occurrence.get(batting_team_id, 0) + 1
            is_second_bat = team_bat_occurrence[batting_team_id] == 2
            if batting_team_id == db_match.home_team_id:
                entry["score"] = (db_match.home_team_score_innings2 if is_second_bat else db_match.home_team_score) or 0
            else:
                entry["score"] = (db_match.away_team_score_innings2 if is_second_bat else db_match.away_team_score) or 0
            byes_legbyes = total_byes + total_leg_byes
            total_extras = total_wides + total_noballs + byes_legbyes
            entry["extras"] = {
                "wides": total_wides,
                "noballs": total_noballs,
                "byes_legbyes": byes_legbyes,
                "total": total_extras,
            }
            entry["wickets"] = sum(1 for item in entry["batting"] if item["is_out"])
            entry["batting_team_name"] = teams.get(entry["batting_team_id"]).name if entry["batting_team_id"] in teams else "Unknown"
            entry["bowling_team_name"] = teams.get(entry["bowling_team_id"]).name if entry["bowling_team_id"] in teams else "Unknown"
            if db_match.match_format == 'Hundred':
                entry['legal_balls'] = sum(item.get('balls') or 0 for item in entry['bowling'])
                limits = (db_match.format_metadata or {}).get('innings_limits', {})
                entry['ball_limit'] = limits.get(str(innings_number), limits.get(innings_number, 100))
                entry['rpb'] = entry['score'] / entry['legal_balls'] if entry['legal_balls'] else None
            innings_list.append(entry)

        # Partnerships + fall of wickets. FoW is derived from the broken
        # stands, the same way the live scorecard does it.
        stands_by_innings = {}
        partnership_rows = (
            MatchPartnership.query.options(
                joinedload(MatchPartnership.batsman1), joinedload(MatchPartnership.batsman2))
            .filter_by(match_id=match_id)
            .order_by(MatchPartnership.innings_number, MatchPartnership.wicket_number, MatchPartnership.id)
            .all()
        )
        for row in partnership_rows:
            stands_by_innings.setdefault(row.innings_number, []).append({
                "wicket_number": row.wicket_number,
                "batsman1_name": row.batsman1.name if row.batsman1 else "Unknown",
                "batsman2_name": row.batsman2.name if row.batsman2 else "Unknown",
                "batsman1_contribution": row.batsman1_contribution,
                "batsman2_contribution": row.batsman2_contribution,
                "batsman1_balls": row.batsman1_balls,
                "batsman2_balls": row.batsman2_balls,
                "runs": row.runs or 0,
                "balls": row.balls or 0,
                "fours": row.fours,
                "sixes": row.sixes,
                "is_unbroken": bool(row.is_unbroken),
                "score_at_fall": row.score_at_fall,
                "fall_over": row.fall_over,
                "wicket_type": row.wicket_type,
                "dismissed_slot": row.dismissed_slot,
            })
        fow_unit = "b" if db_match.match_format == "Hundred" else "ov"
        for entry in innings_list:
            stands = stands_by_innings.get(entry["number"], [])
            entry["partnerships"] = stands
            entry["fall_of_wickets"] = [
                fow_text(item, fow_unit) for item in fall_of_wickets(stands)
            ]

        motm_player_name = motm_team_name = motm_stat_line = None
        if db_match.motm_player_id:
            motm_cards = [
                c for c in scorecards
                if c.player_id == db_match.motm_player_id and not c.is_super_over
            ]
            if motm_cards:
                motm_player_name = motm_cards[0].player_ref.name if motm_cards[0].player_ref else None
                motm_team = teams.get(motm_cards[0].team_id)
                motm_team_name = motm_team.name if motm_team else None
                m_runs = sum(c.runs or 0 for c in motm_cards if c.record_type == "batting")
                m_wkts = sum(c.wickets or 0 for c in motm_cards if c.record_type == "bowling")
                m_catches = sum(c.catches or 0 for c in motm_cards)
                m_run_outs = sum(c.run_outs or 0 for c in motm_cards)
                parts = []
                if m_runs:
                    parts.append(f"{m_runs} runs")
                if m_wkts:
                    parts.append(f"{m_wkts} wicket{'s' if m_wkts != 1 else ''}")
                if m_catches:
                    parts.append(f"{m_catches} catch{'es' if m_catches != 1 else ''}")
                if m_run_outs:
                    parts.append(f"{m_run_outs} run out{'s' if m_run_outs != 1 else ''}")
                motm_stat_line = ", ".join(parts) if parts else None

        _result_text = db_match.result_description or ""
        match_summary = {
            "match_format": db_match.match_format,
            "format_label": cricket_format_label(db_match.match_format, db_match.scheduled_overs),
            "result_description": db_match.result_description or "Match Completed",
            "team_home": teams.get(db_match.home_team_id).name if db_match.home_team_id in teams else "Home",
            "team_away": teams.get(db_match.away_team_id).name if db_match.away_team_id in teams else "Away",
            "venue": db_match.venue or "Stadium",
            "tournament_id": db_match.tournament_id,
            "rain_affected": (
                getattr(db_match, "match_status", None) == "no_result"
                or "DLS method" in _result_text
                or "D/L approximation" in _result_text
                or "abandoned due to rain" in _result_text.lower()
            ),
            "weather_affected": bool(getattr(db_match, "weather_affected", False)),
            "weather_minutes_lost": int(
                getattr(db_match, "weather_minutes_lost", 0) or 0),
            "weather_overs_lost": int(
                getattr(db_match, "weather_overs_lost", 0) or 0),
            "motm_player_name": motm_player_name,
            "motm_team_name": motm_team_name,
            "motm_stat_line": motm_stat_line,
        }

        return render_template(
            "scorecard_view.html",
            match=match_summary,
            innings_list=innings_list,
            ordinal=ordinal,
        )
    


    @app.route("/match/<match_id>/set-toss", methods=["POST"])
    @login_required
    def set_toss(match_id):
        with _get_match_file_lock(match_id):  # D3: serialize file access per match
            match_data, match_path, err = _load_match_file_for_user(match_id)
            if err:
                return err

            data = request.get_json() or {}
            toss_winner = data.get("winner")
            decision = data.get("decision")
            if not toss_winner or not decision:
                return jsonify({"error": "winner and decision are required"}), 400

            match_data["toss_winner"] = toss_winner
            match_data["toss_decision"] = decision

            with open(match_path, "w") as f:
                json.dump(match_data, f, indent=2)
            app.logger.info(f"[MatchToss] {toss_winner} chose to {decision} (Match: {match_id})")
            return jsonify({"status": "success"}), 200
    
    def _match_is_underway(match_id, match_data):
        """True once the match has moved past the toss — a ball bowled, a super
        over started, or the match archived as completed. Re-tossing at that
        point cannot be honoured without restarting the match, so the toss is
        locked in. Caller must already hold the match file lock."""
        if match_data.get("current_state") == "completed":
            return True
        if match_data.get("super_over_snapshot"):
            return True
        inst = _cached(match_id)
        if inst is None:
            return False
        return bool(inst.innings > 1 or inst.current_over > 0 or inst.current_ball > 0)

    @app.route("/match/<match_id>/spin-toss", methods=["POST"])
    @login_required
    def spin_toss(match_id):
        with _get_match_file_lock(match_id):  # D3: serialize file access per match
            match_data, match_path, err = _load_match_file_for_user(match_id)
            if err:
                return err

            if not match_data:
                return jsonify({"error": "Match not found"}), 404

            if match_data.get("toss_winner") and _match_is_underway(match_id, match_data):
                app.logger.warning(f"[MatchToss] Re-toss rejected for in-progress match {match_id}")
                return jsonify({"error": "Toss already completed for this match"}), 409

            team_home = match_data["team_home"].split('_')[0]
            team_away = match_data["team_away"].split('_')[0]
            # Manual mode lets the user make the away captain's call in the
            # toss popup; anything else keeps the call chosen at match setup.
            _body = request.get_json(silent=True) or {}
            _call = str(_body.get("call", "")).strip().capitalize()
            if _call in ("Heads", "Tails"):
                match_data["toss"] = _call
            toss_choice = match_data["toss"]
            # Manual mode is two requests: "flip" lands the coin and names the
            # winner without deciding anything; the follow-up carries the
            # user's Bat/Bowl pick and reuses that stored coin.
            _phase = str(_body.get("phase", "")).strip().lower()
            _pick = str(_body.get("decision", "")).strip().capitalize()
            _pick = _pick if _pick in ("Bat", "Bowl") else None
            _pending = match_data.get("toss_pending")
            if _pick and not _pending:
                return jsonify({"error": "Flip the coin before choosing"}), 400
            toss_result = _pending["coin"] if _pick else random.choice(["Heads", "Tails"])
            if _pick:
                toss_choice = _pending["call"]
            
            # Get captain names with fallback logic
            def get_captain_name(team_players, team_short_code):
                """Find captain in playing XI, fallback to first player or team code"""
                # Try to find player with is_captain flag
                captain = next((p for p in team_players if p.get("is_captain")), None)
                if captain:
                    return captain["name"]
                
                # Fallback 1: First player in XI (for old data without is_captain)
                if team_players:
                    app.logger.warning(f"[Toss] No captain found for {team_short_code}, using first player")
                    return team_players[0]["name"]
                
                # Fallback 2: Team short code (shouldn't happen)
                app.logger.error(f"[Toss] No players in XI for {team_short_code}!")
                return team_short_code
            
            home_captain = get_captain_name(match_data["playing_xi"]["home"], team_home)
            away_captain = get_captain_name(match_data["playing_xi"]["away"], team_away)

            toss_winner = team_away if toss_choice == toss_result else team_home
            # The captain reads the pitch rather than flipping a second coin.
            # decide_toss() resolves the format's correct_toss_choice (with
            # the day/night override where one applies) and lets him get it
            # wrong one time in five — see engine/toss.py. get_any_format,
            # not get_format: the latter only knows T20/ListA and silently
            # returns T20's config for "FC", whose pitch table is different.
            _toss_fmt = _get_any_format(
                match_data.get("match_format", "T20"), days=match_data.get("days"), scheduled_overs=match_data.get("scheduled_overs")
            )
            _public_forecast = (match_data.get("conditions_snapshot") or {}).get("public_forecast")
            if _phase == "flip" and not _pick:
                _recommended = correct_decision(
                    _toss_fmt, match_data.get("pitch"),
                    is_day_night=bool(match_data.get("is_day_night", False)),
                    venue_forecast=_public_forecast)
                match_data["toss_pending"] = {"coin": toss_result, "call": toss_choice, "winner": toss_winner}
                with open(match_path, "w") as f:
                    json.dump(match_data, f, indent=2)
                return jsonify({
                    "toss_winner": toss_winner, "toss_call": toss_choice, "toss_coin": toss_result,
                    "toss_caller": away_captain,
                    "toss_recommended": _recommended,
                    "toss_reason": explain_decision(
                        _recommended, _toss_fmt, match_data.get("pitch"),
                        is_day_night=bool(match_data.get("is_day_night", False)),
                        venue_forecast=_public_forecast),
                })
            toss_decision = _pick or decide_toss(
                _toss_fmt,
                match_data.get("pitch"),
                is_day_night=bool(match_data.get("is_day_night", False)),
                venue_forecast=(match_data.get("conditions_snapshot") or {}).get("public_forecast"),
                captaincy_config=(match_data.get("captaincy", {}).get("home" if toss_winner == team_home else "away", {}).get("config")
                                  if match_data.get("captaincy_model_version") == 1 else None),
            )

            match_data["toss_winner"] = toss_winner
            match_data["toss_decision"] = toss_decision
            match_data.pop("toss_pending", None)
            toss_reason = explain_decision(
                toss_decision,
                _toss_fmt,
                match_data.get("pitch"),
                is_day_night=bool(match_data.get("is_day_night", False)),
                venue_forecast=(match_data.get("conditions_snapshot") or {}).get("public_forecast"),
            )

            with open(match_path, "w") as f:
                json.dump(match_data, f, indent=2)

            # Every toss-derived field on a cached instance is now stale — not
            # just batting_team/bowling_team, but the BowlerManager, the
            # batsman/bowler stat dicts keyed off each XI, the openers, and the
            # toss-advantage flags. Drop the instance rather than patching it:
            # the next request rebuilds it from the JSON we just wrote via
            # Match.__init__, the one path that derives all of it consistently.
            if _cached(match_id) is not None:
                MATCH_STORE.current_scope().discard(match_id)
                app.logger.info(f"[MatchToss] Discarded stale instance for {match_id} after toss")

        # Build toss commentary (outside lock — no file/instance access needed)
        full_commentary = f"{home_captain} spins the coin and {away_captain} calls for {toss_choice}.<br>" \
                        f"{toss_winner} won the toss and choose to {toss_decision} first.<br>"

        try:
            toss_lines = build_toss_commentary(
                match_data, toss_call=toss_choice, toss_coin=toss_result, winner=toss_winner,
                decision=toss_decision, caller=away_captain,
                home_captain=home_captain, away_captain=away_captain, fmt=_toss_fmt)
        except Exception:
            # The broadcast is flavour; never let it fail the toss itself.
            app.logger.exception("[MatchToss] toss commentary failed")
            toss_lines = []

        return jsonify({
            "toss_lines":      toss_lines,
            "toss_commentary": full_commentary,
            "toss_winner":     toss_winner,
            "toss_decision":   toss_decision,
            "toss_call":       toss_choice,
            "toss_coin":       toss_result,
            "toss_caller":     away_captain,
            "toss_reason":     toss_reason,
        })

    @app.route("/match/<match_id>/impact-player-swap", methods=["POST"])
    @login_required
    def impact_player_swap(match_id):
        """Handle impact player substitution with optional swaps for each team."""
        app.logger.info(f"[ImpactSwap] Starting impact player swap for match {match_id}")

        try:
            swap_data = request.get_json()
            if not swap_data:
                return jsonify({"error": "Request body is required"}), 400

            home_swap = swap_data.get("home_swap")
            away_swap = swap_data.get("away_swap")

            with _get_match_file_lock(match_id):  # D3: serialize file access per match
                match_data, match_path, err = _load_match_file_for_user(match_id)
                if err:
                    return err

                match_format = str(match_data.get("match_format", "T20")).strip().upper()
                if match_format != "T20":
                    return jsonify({"error": "Impact player is supported only for T20 format"}), 400

                impact_swaps = {}

                # Perform home team swap
                if home_swap:
                    home_out_idx = home_swap["out_player_index"]
                    home_in_idx = home_swap["in_player_index"]
                    home_out_player = match_data["playing_xi"]["home"][home_out_idx]
                    home_in_player = match_data["substitutes"]["home"][home_in_idx]
                    match_data["playing_xi"]["home"][home_out_idx] = home_in_player
                    match_data["substitutes"]["home"][home_in_idx] = home_out_player
                    impact_swaps["home"] = {"out": home_out_player["name"], "in": home_in_player["name"]}

                # Perform away team swap
                if away_swap:
                    away_out_idx = away_swap["out_player_index"]
                    away_in_idx = away_swap["in_player_index"]
                    away_out_player = match_data["playing_xi"]["away"][away_out_idx]
                    away_in_player = match_data["substitutes"]["away"][away_in_idx]
                    match_data["playing_xi"]["away"][away_out_idx] = away_in_player
                    match_data["substitutes"]["away"][away_in_idx] = away_out_player
                    impact_swaps["away"] = {"out": away_out_player["name"], "in": away_in_player["name"]}

                # Mark that swaps have occurred
                match_data["impact_players_swapped"] = True

                # Update in-memory instance within the match operation scope
                if _cached(match_id) is not None:
                    app.logger.info(f"[ImpactSwap] Found active match instance for {match_id}. Updating state.")
                    match_instance = _cached(match_id)
                    match_instance.home_xi = match_data["playing_xi"]["home"]
                    match_instance.away_xi = match_data["playing_xi"]["away"]
                    match_instance.data = match_data
                    app.logger.info(f"[ImpactSwap] Instance updated. Home XI now has {len(match_instance.home_xi)} players.")
                else:
                    app.logger.warning(f"[ImpactSwap] No active match instance found for {match_id}.")

                # Save the updated data back to the JSON file
                with open(match_path, "w", encoding="utf-8") as f:
                    json.dump(match_data, f, indent=2)

            app.logger.info(f"[ImpactSwap] Successfully completed swaps for match {match_id}: {impact_swaps}")

            return jsonify({
                "success": True,
                "match_id": match_id,
                "updated_match_data": public_match_data(match_data),
                "swaps_made": impact_swaps
            }), 200

        except Exception as e:
            log_exception(e)
            app.logger.error(f"[ImpactSwap] Unexpected error for match {match_id}: {e}", exc_info=True)
            return jsonify({"error": "Internal server error"}), 500


    @app.route("/match/<match_id>/update-final-lineups", methods=["POST"])
    @login_required
    def update_final_lineups(match_id):
        """
        Update match instance with final reordered lineups and resync stats dictionaries.
        """
        try:
            if _cached(match_id) is None:
                _match_data, _match_path, err = _load_match_file_for_user(match_id)
                if err:
                    return err if err else (jsonify({"error": "Match not found"}), 404)
                app.logger.info(f"[FinalLineups] Match instance {match_id} not yet in memory. No action needed.")
                return jsonify({"success": True, "message": "Lineups will be loaded from updated file."}), 200

            match_instance = _cached(match_id)
            if not owns_match_snapshot(match_instance.data, current_user.id, match_id):
                return jsonify({"error": "Unauthorized"}), 403
            lineup_data = request.get_json() or {}
            home_final_xi = lineup_data.get("home_final_xi")
            away_final_xi = lineup_data.get("away_final_xi")

            if getattr(match_instance.fmt, "strict_short_bowling", False):
                # Short-format reorder requests cannot substitute players or
                # change bowling designations after the attack was validated.
                def canonical_order(submitted, existing):
                    if submitted is None:
                        return None
                    if not isinstance(submitted, list) or not all(isinstance(p, dict) for p in submitted):
                        raise ValueError("Lineup must contain the existing eleven players")
                    names = [p.get("name") for p in submitted]
                    by_name = {p["name"]: p for p in existing}
                    if len(names) != 11 or len(set(names)) != 11 or set(names) != set(by_name):
                        raise ValueError("T10 permits reordering only; player substitutions are unavailable")
                    return [by_name[name] for name in names]
                try:
                    home_final_xi = canonical_order(home_final_xi, match_instance.home_xi)
                    away_final_xi = canonical_order(away_final_xi, match_instance.away_xi)
                except (ValueError, TypeError) as exc:
                    return jsonify({"error": str(exc)}), 400

            # Update the master XI lists in the instance
            if home_final_xi:
                match_instance.home_xi = home_final_xi
                match_instance.data["playing_xi"]["home"] = home_final_xi
                app.logger.info(f"[FinalLineups] Updated HOME XI for match {match_id}")

            if away_final_xi:
                match_instance.away_xi = away_final_xi
                match_instance.data["playing_xi"]["away"] = away_final_xi
                app.logger.info(f"[FinalLineups] Updated AWAY XI for match {match_id}")

            # --- START FIX ---
            # Determine the current batting and bowling teams based on the updated XIs
            team_home_code = match_instance.match_data["team_home"].split("_")[0]
            first_batting_team_was_home = home_bats_first(
                match_instance.toss_winner, match_instance.toss_decision, team_home_code
            )

            current_batting_team_list = None
            if match_instance.innings == 1:
                if first_batting_team_was_home:
                    match_instance.batting_team = match_instance.home_xi
                    match_instance.bowling_team = match_instance.away_xi
                else:
                    match_instance.batting_team = match_instance.away_xi
                    match_instance.bowling_team = match_instance.home_xi
            else:  # Innings 2
                if first_batting_team_was_home:
                    match_instance.batting_team = match_instance.away_xi
                    match_instance.bowling_team = match_instance.home_xi
                else:
                    match_instance.batting_team = match_instance.home_xi
                    match_instance.bowling_team = match_instance.away_xi
            
            # Preserve old stats before rebuilding the dictionary
            old_batsman_stats = getattr(match_instance, 'batsman_stats', {}).copy()
            new_batsman_stats = {}

            # Rebuild the batsman_stats dictionary using the new batting_team
            for player in match_instance.batting_team:
                player_name = player["name"]
                if player_name in old_batsman_stats:
                    # If player already has stats, keep them
                    new_batsman_stats[player_name] = old_batsman_stats[player_name]
                else:
                    # If it's a new player (e.g., impact sub), initialize their stats
                    new_batsman_stats[player_name] = {
                        "runs": 0, "balls": 0, "fours": 0, "sixes": 0,
                        "ones": 0, "twos": 0, "threes": 0, "dots": 0,
                        "wicket_type": "", "bowler_out": "", "fielder_out": ""
                    }
            
            # Overwrite the instance's stats with the newly synced dictionary
            match_instance.batsman_stats = new_batsman_stats
            app.logger.info(f"[FinalLineups] Batsman stats dictionary resynced. Contains {len(new_batsman_stats)} players.")
            
            # Update the current striker and non-striker objects
            if match_instance.wickets < 10 and len(match_instance.batting_team) > 1:
                # Ensure batter_idx is valid for the current team size
                if match_instance.batter_idx[0] < len(match_instance.batting_team) and \
                match_instance.batter_idx[1] < len(match_instance.batting_team):
                    match_instance.current_striker = match_instance.batting_team[match_instance.batter_idx[0]]
                    match_instance.current_non_striker = match_instance.batting_team[match_instance.batter_idx[1]]
            # --- END FIX ---

            app.logger.info(f"[FinalLineups] Confirmed batting order for Innings {match_instance.innings}:")
            for i, player in enumerate(match_instance.batting_team):
                app.logger.info(f"   {i+1}. {player['name']}")

            return jsonify({"success": True}), 200

        except Exception as e:
            log_exception(e)
            app.logger.error(f"Error updating final lineups: {e}", exc_info=True)
            return jsonify({"error": "An internal error occurred"}), 500
        
    def _persist_super_over_snapshot(match, match_id):
        """Write the current super-over snapshot into the match JSON so the
        super over survives process restarts and instance eviction. Called
        after every state-changing super-over step; a completed match skips
        this (the archiver deletes the JSON). Non-fatal on failure — the
        in-memory state is still authoritative for the live session."""
        try:
            snap = match.serialize_super_over_snapshot()
            if not snap:
                return
            with _get_match_file_lock(match_id):
                match_data, match_path, err = _load_match_file_for_user(match_id)
                if err or not match_path:
                    return
                match_data["super_over_snapshot"] = snap
                with open(match_path, "w", encoding="utf-8") as f:
                    json.dump(match_data, f, indent=2)
        except Exception as e:
            log_exception(e)
            app.logger.warning(f"[SuperOver] Snapshot persist failed for {match_id}: {e}")

    def _persist_hundred_snapshot(match, match_id):
        from engine.hundred_snapshot import serialize
        match_data, path, err = _load_match_file_for_user(match_id)
        if not match_data:
            raise ValueError("Hundred match file is unavailable")
        match_data["hundred_snapshot"] = serialize(match)
        match_data.pop("super_over_snapshot", None)
        temporary = path + ".hundred.tmp"
        with open(temporary, "w", encoding="utf-8") as handle:
            json.dump(match_data, handle)
        os.replace(temporary, path)

    @app.route("/match/<match_id>/strategic-timeout", methods=["POST"])
    @login_required
    def hundred_timeout(match_id):
        match, err = _get_or_restore_match_instance(match_id)
        if err:
            return err
        if not owns_match_snapshot(match.data, current_user.id, match_id):
            return jsonify(error="Unauthorized"), 403
        payload = request.get_json(silent=True) or {}
        if type(payload.get("active")) is not bool:
            return jsonify(error="active must be a boolean"), 400
        try:
            with _delivery_for(match).lock:
                result = match.set_strategic_timeout(payload["active"])
                _persist_hundred_snapshot(match, match_id)
            return jsonify(result)
        except ValueError as exc:
            return jsonify(error=str(exc)), 400

    def _persist_fc_snapshot(match, match_id):
        """Write the current FC match snapshot into the match JSON so a
        process restart or instance eviction mid-match resumes instead of
        silently restarting the match from fc_innings=1 — the same failure
        mode _persist_super_over_snapshot exists to prevent for tied
        T20/ListA matches. Called after every over completes (see the
        next_ball route: current_ball == 0 right after a ball is processed
        means an over/innings/day boundary was just reached). Non-fatal on
        failure — the in-memory state is still authoritative for the live
        session."""
        try:
            snap = match.serialize_fc_snapshot()
            if not snap:
                return
            with _get_match_file_lock(match_id):
                match_data, match_path, err = _load_match_file_for_user(match_id)
                if err or not match_path:
                    return
                match_data["fc_snapshot"] = snap
                with open(match_path, "w", encoding="utf-8") as f:
                    json.dump(match_data, f, indent=2)
        except Exception as e:
            log_exception(e)
            app.logger.warning(f"[FC] Snapshot persist failed for {match_id}: {e}")

    def _remember_pending_card(match, outcome):
        """Hold on to an interval / stumps / innings-end card until the client
        says it displayed it.

        These payloads are built once and were emitted once. When the call
        that builds one also takes tens of seconds — which is exactly what
        happens, because the FC declaration model runs at the same session
        boundary that produces the card — the socket can be gone by the time
        the emit happens, and the card is simply lost. The engine meanwhile
        has already consumed the session (fc_sessions_taken_today), so it will
        never be produced again.

        Stashing it here makes delivery at-least-once instead of at-most-once:
        a reconnecting client picks it up from /live-state and acknowledges
        it. The final match-over card is excluded — that one has a persisted
        scoreboard page of its own.
        """
        if not outcome or outcome.get("match_over"):
            return
        if not outcome.get("scorecard_data"):
            return
        card_id = uuid.uuid4().hex
        # Stamped into the outcome itself, so the copy that goes out live and
        # the copy replayed after a reconnect carry the same id and the client
        # can acknowledge either one.
        outcome["pending_card_id"] = card_id
        match.pending_interval_card = {
            "card_id": card_id,
            "payload": outcome,
        }

    def _restore_match_instance(match_id):
        """Fetch the in-memory match instance; if absent, rebuild it from the
        match JSON — restoring a persisted super-over or FC snapshot when
        present, so a restart/eviction mid-match resumes instead of stranding
        the match (or silently resimulating it). Returns (match,
        error_response); exactly one is non-None."""
        from utils.fixture_replay import is_voided
        if is_voided(match_id):
            return None, (jsonify(error="This match was removed by a fixture replay. Return to the tournament."), 410)
        match_data, _path, err = _load_match_file_for_user(match_id)
        if not match_data:
            return None, (err if err else (jsonify({"error": "Match not found"}), 404))
        if match_data.get("current_state") == "completed" or db.session.get(DBMatch, match_id):
            return None, (jsonify(error="Match is completed. Open its scoreboard or archive."), 409)
        if match_data.get("tournament_id"):
            fixture = db.session.get(TournamentFixture, match_data.get("fixture_id")) if match_data.get("fixture_id") else None
            if (fixture is None or fixture.tournament_id != match_data["tournament_id"]
                    or fixture.tournament.user_id != current_user.id
                    or (fixture.active_match_id and fixture.active_match_id != match_id)):
                return None, (jsonify(error="This tournament match is no longer available."), 410)
        if 'rain_probability' not in match_data:
            match_data['rain_probability'] = load_config().get('rain_probability', 0.0)

        match = Match(match_data)
        if match.is_hundred and match_data.get("hundred_snapshot"):
            from engine.hundred_snapshot import restore
            try:
                restore(match, match_data["hundred_snapshot"])
            except (ValueError, KeyError, TypeError) as exc:
                app.logger.exception("Hundred checkpoint restore failed")
                return None, (jsonify(error="Hundred state could not be restored"), 500)
        _restore_hundred_knockout_context(match)
        snap = match_data.get("super_over_snapshot")
        if snap:
            try:
                match.restore_super_over_snapshot(snap)
                app.logger.info(
                    f"[SuperOver] Restored super-over state for {match_id} "
                    f"(phase={match.super_over_phase}, round={match.super_over_round})"
                )
            except Exception as e:
                # Do NOT fall through to a fresh instance: that would
                # silently restart the tied match — the exact failure mode
                # this snapshot exists to prevent.
                log_exception(e)
                app.logger.error(
                    f"[SuperOver] Snapshot restore failed for {match_id}: {e}", exc_info=True
                )
                return None, (jsonify({"error": "Super over state could not be restored"}), 500)

        fc_snap = match_data.get("fc_snapshot")
        if match.is_fc and fc_snap:
            try:
                match.restore_fc_snapshot(fc_snap)
                app.logger.info(
                    f"[FC] Restored match state for {match_id} "
                    f"(fc_innings={match.fc_innings}, day={match.fc_day})"
                )
            except Exception as e:
                # Same discipline as the super-over branch above: never
                # fall through to a fresh (fc_innings=1) instance.
                log_exception(e)
                app.logger.error(
                    f"[FC] Snapshot restore failed for {match_id}: {e}", exc_info=True
                )
                return None, (jsonify({"error": "FC match state could not be restored"}), 500)

        match.last_accessed = time.time()
        return match, None

    class _RestoreFailure(Exception):
        def __init__(self, response):
            self.response = response

    def _get_or_restore_match_instance(match_id):
        from utils.fixture_replay import is_voided
        if is_voided(match_id):
            return None, (jsonify(error="This match was removed by a fixture replay."), 410)
        def load():
            match, error = _restore_match_instance(match_id)
            if error is not None:
                raise _RestoreFailure(error)
            return match
        try:
            match = MATCH_STORE.current_scope().get(match_id, loader=load)
        except _RestoreFailure as exc:
            return None, exc.response
        except MatchInvalidated:
            return None, (jsonify(error="This match was removed. Return to the tournament."), 410)
        if not owns_match_snapshot(match.data, current_user.id, match_id):
            return None, (jsonify(error="Unauthorized"), 403)
        _restore_hundred_knockout_context(match)
        MATCH_STORE.touch(MATCH_STORE.current_scope().leases[match_id])
        match.last_accessed = time.time()  # legacy display only; policy uses monotonic time
        return match, None

    @match_operation
    def _match_is_live(match_id):
        """Whether `match_id` is an in-flight match that can still be resumed.

        Answers the question utils.fixture_rules.active_match() asks before
        trusting a fixture's claim. Deliberately free of current_user: the
        completion path needs the same answer with no request user in scope,
        and the claim's owner is already implied by the fixture's tournament.
        """
        if not _is_valid_match_id(match_id):
            return False
        from utils.fixture_replay import is_voided
        if is_voided(match_id):
            return False
        instance = _cached(match_id)
        if instance is not None:
            return instance.data.get("current_state") != "completed"
        path = os.path.join(PROJECT_ROOT, "data", "matches", f"match_{match_id}.json")
        if not os.path.isfile(path):
            # The archiver deletes the JSON when a match finishes, so a
            # missing file means finished or discarded — either way the claim
            # is stale and the fixture must not stay locked to it.
            return False
        try:
            with open(path, "r", encoding="utf-8") as handle:
                data = json.load(handle)
        except Exception:
            log_exception(source="backend")
            return False
        return data.get("current_state") != "completed"

    def _finalize_completed_match(match, match_id, outcome):
        """One-time completion side effects for a finished match: simulated-
        match counter + DB persistence (tournament fixture/standings or plain
        match history, which also sets current_state to "completed"). Shared
        by the regular next-ball path and the super-over path — both end
        matches mid-request. No-op when the match is already finalized, so
        repeated calls cannot double-count."""
        lease = MATCH_STORE.current_scope().leases[match_id]
        MATCH_STORE.mark_completed(lease)
        if match.data.get("current_state") == "completed":
            return
        if not getattr(match, "_lifecycle_counted", False):
            increment_matches_simulated()
            match._lifecycle_counted = True
        if match.data.get("tournament_id"):
            _handle_tournament_match_completion(match, match_id, outcome, app.logger)
            saved = (match.data.get("current_state") == "completed"
                     and db.session.get(DBMatch, match_id) is not None)
        else:
            saved = _persist_non_tournament_match_completion(match, match_id, outcome, app.logger)
        MATCH_STORE.mark_result(lease, "succeeded" if saved else "failed",
                               error=None if saved else "Result persistence did not complete; instance retained")

    def _delivery_for(match):
        if not hasattr(match, "_delivery_guard"):
            match._delivery_guard = MatchDelivery()
        return match._delivery_guard

    @match_operation
    def _advance_one_ball(match_id, user_id, delivery_token=None):
        match, err = _get_or_restore_match_instance(match_id)
        if err:
            return None, err
        if not owns_match_snapshot(match.data, user_id, match_id):
            return None, (jsonify({"error": "Unauthorized"}), 403)
        try:
            return _delivery_for(match).advance(
                delivery_token, lambda: _advance_one_ball_unlocked(match_id, user_id))
        except DeliveryConflict as exc:
            return None, (jsonify({"error": str(exc), "reload_required": True}), 409)

    def _advance_one_ball_unlocked(match_id, user_id):
        """Advance a match by one ball. Transport-agnostic.

        Shared by the HTTP POST /next-ball route below AND app.py's
        WebSocket next_ball handler. They used to be two hand-copied
        implementations, and the copy had silently drifted: it never
        restored an FC/super-over snapshot (rebuilding a fresh
        fc_innings=1 match instead) and never persisted one, so a
        first-class match played over WebSocket ran completely
        uncheckpointed. One body, called by both, is what stops that
        recurring.

        Returns (payload, error) with exactly one non-None. `error` is a
        Flask (response, status) pair; each caller renders it in its own
        idiom.
        """
        # Thread-safe fetch/rebuild (Bug Fix B2), snapshot-aware: a rebuilt
        # instance restores any persisted super-over or FC state.
        match, err = _get_or_restore_match_instance(match_id)
        if err:
            return None, err
        if not owns_match_snapshot(match.data, user_id, match_id):
            return None, (jsonify({"error": "Unauthorized"}), 403)

        outcome = (match.next_ball(wait_for_decision=False)
                   if match.is_fc else match.next_ball())
        if match.is_fc:
            discussion = match.take_fc_captain_discussion()
            if discussion:
                outcome["fc_captain_discussion"] = discussion
        # A poll is not a delivery or a new interval. Its pending decision
        # marker was checkpointed by the request that started the worker.
        if outcome.get("fc_decision_pending"):
            marker = (match.fc_innings, match.current_over)
            if getattr(match, "_fc_pending_checkpoint", None) != marker:
                _persist_fc_snapshot(match, match_id)
                match._fc_pending_checkpoint = marker
            return outcome, None
        if match.is_fc and getattr(match, "fc_weather_v2", False):
            outcome.setdefault("fc_weather_status", match._fc_weather_status())

        if not outcome.get("error") or outcome.get("match_over"):
            outcome["live_innings"] = _live_innings_snapshot(match, outcome)

        # Accumulate commentary for resume replay
        commentary_html = outcome.get("commentary")
        if commentary_html:
            if not hasattr(match, "commentary_replay_log"):
                match.commentary_replay_log = []
            match.commentary_replay_log.append(commentary_html)

        # An innings-end card stays owed through the break, including after
        # the user has opened it. Advancing play ends that break.
        pending = getattr(match, "pending_interval_card", None)
        resumed_from_break = pending and pending["payload"].get("innings_end") and not outcome.get("error")
        if resumed_from_break:
            match.pending_interval_card = None
        # A snapshot written in this call carries any newly owed card.
        _remember_pending_card(match, outcome)

        # A tie just pushed the match into super-over state — persist the
        # snapshot immediately so a crash before the first super-over ball
        # is already recoverable.
        if outcome.get("super_over_required"):
            (_persist_hundred_snapshot if match.is_hundred else _persist_super_over_snapshot)(match, match_id)

        # FC: persist after every over/innings/day boundary (current_ball
        # == 0 right after a ball was just processed means one of those
        # was just reached) so a restart/eviction resumes instead of
        # silently restarting the match from fc_innings=1.
        if (
            match.is_fc and not outcome.get("match_over")
            and (
                match.current_ball == 0
                or outcome.get("fc_weather_event")
                or outcome.get("fc_interval")
                or outcome.get("day_break")
                or resumed_from_break
                # Any card the client still owes us an ack for must reach
                # disk with the state that produced it.
                or outcome.get("scorecard_data")
            )
        ):
            _persist_fc_snapshot(match, match_id)

        if getattr(match, "is_hundred", False) and not outcome.get("match_over"):
            _persist_hundred_snapshot(match, match_id)

        if outcome.get("match_over"):
            _finalize_completed_match(match, match_id, outcome)

            # FC's own next_ball() response already carries the correct
            # innings number (fc_innings, via _fc_finalize_match) — for
            # FC, match.innings stays 1 for the whole match by design
            # (it's the super-over-overloaded counter), so deriving from
            # it here would always report innings 1. Source from the
            # engine's own outcome dict for FC; keep match.innings for
            # T20/ListA, unchanged.
            if match.is_fc:
                innings_number = outcome.get("innings_number", match.fc_innings)
                innings_end_flag = bool(outcome.get("innings_end"))
            else:
                innings_number = match.innings
                innings_end_flag = match.innings == 2

            return {
                "innings_end":     innings_end_flag,
                "innings_number":  innings_number,
                "match_over":      True,
                "live_innings":    outcome["live_innings"],
                "commentary":      outcome.get("commentary", "<b>Match Over!</b>"),
                "scorecard_data":  outcome.get("scorecard_data"),
                "score":           outcome.get("final_score", match.score),
                "wickets":         outcome.get("wickets",  match.wickets),
                "result":          outcome.get("result",  "Match ended"),
                "fc_weather_status": outcome.get("fc_weather_status"),
                **({"fc_captain_discussion": outcome["fc_captain_discussion"]}
                   if outcome.get("fc_captain_discussion") else {}),
            }, None

        return outcome, None

    @app.route("/match/<match_id>/next-ball", methods=["POST"])
    @login_required
    @rate_limit(max_requests=60, window_seconds=10)  # C3: Rate limit to prevent DoS
    def next_ball(match_id):
        try:
            payload, err = _advance_one_ball(
                match_id, current_user.id,
                (request.get_json(silent=True) or {}).get("delivery_token"))
            if err is not None:
                return err
            return jsonify(payload)
        except Exception as e:
            log_exception(e)
            # Log the complete error with stack trace to execution.log
            app.logger.error(f"[NextBall] Error processing ball for match {match_id}: {e}", exc_info=True)
            
            # Also log to console for immediate visibility
            import traceback
            traceback.print_exc()
            
            # Return JSON error response instead of HTML 500 page
            return jsonify({
                "error": "An error occurred while processing the ball",
                "details": str(e),
                "match_id": match_id
            }), 500

    @app.route("/match/<match_id>/ack-card", methods=["POST"])
    @login_required
    def ack_interval_card(match_id):
        """Client confirms it displayed an interval / stumps / innings-end
        card, so the server can stop offering it on resume.

        Acks carry the card_id they are acking. A late ack for a card that has
        already been superseded must not clear the newer one — that would
        reintroduce the very loss this exists to prevent — so a mismatched
        card_id is accepted and ignored rather than treated as an error.
        """
        card_id = (request.get_json(silent=True) or {}).get("card_id")
        match = _cached(match_id)
        if match is None:
            # Nothing in memory means nothing is owed.
            return jsonify({"acked": False, "reason": "not_in_memory"})
        if not owns_match_snapshot(match.data, current_user.id, match_id):
            return jsonify({"error": "Unauthorized"}), 403
        pending = getattr(match, "pending_interval_card", None)
        if pending and pending.get("card_id") == card_id:
            match.pending_interval_card = None
            acked = True
        else:
            acked = False
        if acked and match.is_fc:
            # Persist the cleared state, or a restart would re-offer a card
            # the user has already seen.
            _persist_fc_snapshot(match, match_id)
        if acked and match.is_hundred:
            _persist_hundred_snapshot(match, match_id)
        return jsonify({"acked": acked})

    @app.route("/match/<match_id>/set-simulation-mode", methods=["POST"])
    @login_required
    def set_simulation_mode(match_id):
        data = request.get_json() or {}
        mode = str(data.get("mode", "auto")).lower()
        if mode not in {"auto", "manual"}:
            return jsonify({"error": "mode must be auto or manual"}), 400

        with _get_match_file_lock(match_id):
            match_data, match_path, err = _load_match_file_for_user(match_id)
            if err:
                return err

            # FC is auto-only (see the creation route). The live page hides
            # the Auto/Manual control for it, so anything reaching here for
            # an FC match is not the UI.
            if str(match_data.get("match_format", "")).strip().upper() == "FC":
                return jsonify({
                    "error": "First-class matches are simulated in auto mode only"
                }), 400

            match_data["simulation_mode"] = mode
            with open(match_path, "w", encoding="utf-8") as f:
                json.dump(match_data, f, indent=2)

        if _cached(match_id) is not None:
            match = _cached(match_id)
            if not owns_match_snapshot(match.data, current_user.id, match_id):
                return jsonify({"error": "Unauthorized"}), 403
            match.simulation_mode = mode
            match.data["simulation_mode"] = mode
            if match.is_hundred:
                if mode == "auto":
                    match.timeout_active = False
                _persist_hundred_snapshot(match, match_id)

        return jsonify({"success": True, "mode": mode}), 200

    @app.route("/match/<match_id>/submit-decision", methods=["POST"])
    @login_required
    def submit_decision(match_id):
        payload = request.get_json() or {}
        selected_index = payload.get("selected_index")
        decision_type = payload.get("type")

        if selected_index is None:
            return jsonify({"error": "selected_index is required"}), 400

        match, err = _get_or_restore_match_instance(match_id)
        if err:
            return err

        if not owns_match_snapshot(match.data, current_user.id, match_id):
            return jsonify({"error": "Unauthorized"}), 403

        if not match.pending_decision:
            return jsonify({"error": "No pending decision"}), 400
        if decision_type and decision_type != match.pending_decision.get("type"):
            return jsonify({"error": "Decision type mismatch"}), 400

        result, status_code = match.submit_pending_decision(selected_index)
        if status_code == 200:
            transition = result.get("transition")
            result["live_innings"] = _live_innings_snapshot(match, transition)
            if transition:
                transition["live_innings"] = result["live_innings"]
                _remember_pending_card(match, transition)
                _persist_fc_snapshot(match, match_id)
            elif match.is_hundred:
                _persist_hundred_snapshot(match, match_id)
        return jsonify(result), status_code
    

    @app.route("/match/<match_id>/start-super-over", methods=["POST"])
    @login_required
    def start_super_over(match_id):
        # Snapshot-aware fetch: rebuilds + restores after restart/eviction.
        match, err = _get_or_restore_match_instance(match_id)
        if err:
            return err
        if not owns_match_snapshot(match.data, current_user.id, match_id):
            return jsonify({"error": "Unauthorized"}), 403

        data = request.get_json(silent=True) or {}
        first_batting_team = data.get("first_batting_team")
        batsmen_names = data.get("batsmen")
        bowler_name = data.get("bowler")

        result = match.start_super_over(first_batting_team, batsmen_names, bowler_name)
        if isinstance(result, dict) and result.get("error"):
            return jsonify(result), 400
        (_persist_hundred_snapshot if match.is_hundred else _persist_super_over_snapshot)(match, match_id)
        return jsonify(result)

    @app.route("/match/<match_id>/start-super-over-innings2", methods=["POST"])
    @login_required
    def start_super_over_innings2(match_id):
        match, err = _get_or_restore_match_instance(match_id)
        if err:
            return err
        if not owns_match_snapshot(match.data, current_user.id, match_id):
            return jsonify({"error": "Unauthorized"}), 403

        data = request.get_json(silent=True) or {}
        batsmen_names = data.get("batsmen")
        bowler_name = data.get("bowler")

        result = match.start_super_over_innings2(batsmen_names, bowler_name)
        if isinstance(result, dict) and result.get("error"):
            return jsonify(result), 400
        (_persist_hundred_snapshot if match.is_hundred else _persist_super_over_snapshot)(match, match_id)
        return jsonify(result)

    @app.route("/match/<match_id>/next-super-over-ball", methods=["POST"])
    @login_required
    def next_super_over_ball(match_id):
        match, err = _get_or_restore_match_instance(match_id)
        if err:
            return err
        if not owns_match_snapshot(match.data, current_user.id, match_id):
            return jsonify({"error": "Unauthorized"}), 403
        try:
            result = match.next_super_over_ball()
            # Accumulate super-over ball commentary for resume replay — the
            # same log the regular next-ball path feeds. Without this, a page
            # refresh mid-super-over replayed only main-innings commentary.
            if isinstance(result, dict) and result.get("commentary"):
                if not hasattr(match, "commentary_replay_log"):
                    match.commentary_replay_log = []
                match.commentary_replay_log.append(result["commentary"])
            # A super over can decide the match inside this request. Run the
            # same completion side effects as the regular next-ball path —
            # without this, tournament fixtures decided by super over never
            # get their DBMatch row / standings update, and the match stays
            # "in_progress" (resumable) forever.
            if isinstance(result, dict) and result.get("match_over"):
                # No snapshot write here: the archiver deletes the match JSON
                # at completion; writing after would resurrect a stale file.
                _finalize_completed_match(match, match_id, result)
            elif isinstance(result, dict) and not result.get("error"):
                (_persist_hundred_snapshot if match.is_hundred else _persist_super_over_snapshot)(match, match_id)
            return jsonify(result)
        except Exception as e:
            log_exception(e)
            app.logger.error(f"Error in super over: {e}", exc_info=True)
            return jsonify({"error": "An internal error occurred"}), 500
    
    # Add this endpoint to your app.py

    @app.route("/match/<match_id>/save-commentary", methods=["POST"])
    @login_required
    def save_commentary(match_id):
        """Receive and store the complete frontend commentary for archiving"""
        try:
            # gevent can surface the socket reset directly during a body read.
            try:
                data = request.get_json(silent=True) or {}
            except (ConnectionResetError, ClientDisconnected):
                app.logger.info("[Commentary] Upload interrupted for match %s", match_id)
                return jsonify({"error": "Commentary upload interrupted"}), 400

            commentary_html = data.get('commentary_html', '')

            if not commentary_html:
                return jsonify({"error": "No commentary provided"}), 400

            # Store commentary for the match instance
            if _cached(match_id) is not None:
                match_instance = _cached(match_id)
                if not owns_match_snapshot(match_instance.data, current_user.id, match_id):
                    return jsonify({"error": "Unauthorized"}), 403

                # Store the raw innerHTML so the HTML archive can clone it exactly
                match_instance.frontend_commentary_html = commentary_html

                # Convert HTML to clean text list (used for TXT file generation)
                frontend_commentary = html_to_commentary_list(commentary_html)

                # Replace the backend commentary with frontend commentary
                match_instance.frontend_commentary_captured = frontend_commentary
                MATCH_STORE.begin_archive(MATCH_STORE.current_scope().leases[match_id])

                app.logger.info(f"[Commentary] Captured {len(frontend_commentary)} items for match {match_id}")
                return jsonify({"message": "Commentary captured successfully"}), 200
            else:
                app.logger.warning(f"[Commentary] Match instance {match_id} not found in the match store")
                return jsonify({"error": "Match instance not found"}), 404

        except Exception as e:
            log_exception(e)
            app.logger.error(f"Error saving commentary: {e}", exc_info=True)
            return jsonify({"error": "Failed to save commentary"}), 500

    def html_to_commentary_list(html_content):
        """Convert commentary-log HTML to a list of div strings, preserving token classes."""
        from bs4 import BeautifulSoup

        soup = BeautifulSoup(html_content, 'html.parser')
        commentary_items = []

        for div in soup.find_all('div', class_='code-line'):
            span = div.find('span')
            if not span:
                continue
            text = span.get_text().strip()
            # Skip empty entries and the initial placeholder
            if not text or text in ('// Match simulation ready. Waiting for toss...',
                                    '// Match simulation ready...'):
                continue
            # Store the full div HTML so the archiver can read the token class
            commentary_items.append(str(div))

        return commentary_items


    @app.route("/match/<match_id>/download-archive", methods=["POST"])
    @login_required
    @limiter.limit("10 per minute")
    def download_archive(match_id):
        """
        Build the match archive and return a link to it.

        1) Load match metadata and instance
        2) Use MatchArchiver to create complete archive with CSV, JSON, TXT, AND HTML
        3) Store the ZIP under <PROJECT_ROOT>/data/ and return its download URL

        Returns JSON rather than the ZIP itself; the page renders a download
        button pointing at serve_archive(). See section H for why.
        """
        try:
            app.logger.info(f"[DownloadArchive] Starting archive creation for match '{match_id}'")

            # ??? A) Extract HTML content from request ???????????????????????????
            # html_content is accepted for backwards-compatibility but is no longer
            # used to build the archive HTML file. The HTML report is now generated
            # entirely from commentary_log + match metadata on the backend.
            payload = request.get_json(silent=True) or {}
            html_content = payload.get("html_content")
            if html_content:
                app.logger.debug(f"[DownloadArchive] html_content received ({len(html_content):,} chars) — not used for HTML generation")

            # ??? B) Load match metadata ?????????????????????????????????????????
            match_meta = load_match_metadata(match_id)
            if not match_meta:
                # JSON cleaned up after archiving — try in-memory instance
                inst = _cached(match_id)
                if inst and owns_match_snapshot(inst.data, current_user.id, match_id):
                    match_meta = inst.data
                    app.logger.info(f"[DownloadArchive] Using in-memory match data for '{match_id}'")
                else:
                    app.logger.error(f"[DownloadArchive] Match metadata not found for match_id='{match_id}'")
                    return jsonify({"error": "Match not found"}), 404

            # Verify ownership
            if not owns_match_snapshot(match_meta, current_user.id, match_id):
                app.logger.warning(f"[DownloadArchive] Unauthorized access: user='{current_user.id}' attempted to archive match='{match_id}'")
                return jsonify({"error": "Unauthorized"}), 403

            # ??? C) Retrieve or rehydrate match instance ?????????????????????????
            match_instance = _cached(match_id)
            if not match_instance:
                return jsonify(error="Completed match state is unavailable. Download an existing archive from My Matches."), 409
            archive_lease = MATCH_STORE.current_scope().leases[match_id]
            archive_revision = MATCH_STORE.begin_archive(archive_lease)

            # ??? D) Locate original JSON file on disk ???????????????????????????
            from services.match_archiver import find_original_json_file
            original_json_path = find_original_json_file(match_id)
            _temp_json_created = False
            if not original_json_path:
                # JSON cleaned up after archiving — write match_meta to temp file
                app.logger.info(f"[DownloadArchive] Original JSON cleaned up; writing temp file from match_meta")
                temp_dir = os.path.join(PROJECT_ROOT, "data", "matches")
                os.makedirs(temp_dir, exist_ok=True)
                original_json_path = os.path.join(temp_dir, f"_temp_{match_id}.json")
                with open(original_json_path, "w", encoding="utf-8") as f:
                    json.dump(match_meta, f, indent=2)
                _temp_json_created = True

            app.logger.debug(f"[DownloadArchive] Using JSON at '{original_json_path}'")

            # ??? E) Extract commentary log + raw HTML ????????????????????????????????????
            # Raw HTML: used to clone the commentary box exactly in the HTML archive file
            commentary_raw_html = getattr(match_instance, "frontend_commentary_html", None)
            if commentary_raw_html:
                app.logger.info(f"[DownloadArchive] Raw commentary HTML captured ({len(commentary_raw_html):,} chars)")

            # Text list: used for TXT file generation
            if getattr(match_instance, "frontend_commentary_captured", None):
                commentary_log = match_instance.frontend_commentary_captured
                app.logger.info(f"[DownloadArchive] Using frontend commentary (items={len(commentary_log)})")
            elif getattr(match_instance, "commentary", None):
                commentary_log = match_instance.commentary
                app.logger.info(f"[DownloadArchive] Using backend commentary (items={len(commentary_log)})")
            else:
                commentary_log = ["Match completed - commentary preserved in HTML"]
                app.logger.warning("[DownloadArchive] No commentary found; using fallback single-line log")

            # ??? F) Instantiate MatchArchiver and create ZIP ????????????????????
            from services.match_archiver import MatchArchiver
            archive_meta = dict(match_meta, created_by=current_user.id)
            archiver = MatchArchiver(archive_meta, match_instance)
            zip_name = f"{archiver.folder_name}.zip"
            app.logger.info(f"[DownloadArchive] Creating archive '{zip_name}' via MatchArchiver")

            try:
                # create_archive() will write ZIP to <PROJECT_ROOT>/data/<zip_name>
                success = archiver.create_archive(
                    original_json_path=original_json_path,
                    commentary_log=commentary_log,
                    commentary_raw_html=commentary_raw_html
                )
                if not success:
                    MATCH_STORE.mark_archive(archive_lease, archive_revision, "failed",
                                             error="Archive generation failed")
                    app.logger.error(f"[DownloadArchive] MatchArchiver reported failure for '{match_id}'")
                    return jsonify({"error": "Failed to create archive"}), 500
            except ValueError as ve:
                MATCH_STORE.mark_archive(archive_lease, archive_revision, "failed", error=str(ve))
                log_exception(ve)
                app.logger.error(f"[DownloadArchive] Validation error during archiving: {ve}", exc_info=True)
                return jsonify({"error": "Invalid archive data provided"}), 400
            except Exception as arch_err:
                MATCH_STORE.mark_archive(archive_lease, archive_revision, "failed", error=str(arch_err))
                log_exception(arch_err)
                app.logger.error(f"[DownloadArchive] Failed to create archive for match '{match_id}': {arch_err}", exc_info=True)
                return jsonify({"error": "Failed to create archive"}), 500
            finally:
                # Clean up temp JSON if we created one
                if _temp_json_created and os.path.isfile(original_json_path):
                    try:
                        os.remove(original_json_path)
                    except Exception:
                        log_exception(source="backend")
                        pass

            # ??? G) Compute and confirm ZIP path on disk ?????????????????????????
            zip_path = os.path.join(PROJECT_ROOT, "data", zip_name)
            if not os.path.isfile(zip_path):
                MATCH_STORE.mark_archive(archive_lease, archive_revision, "failed", error="Archive ZIP missing")
                app.logger.error(f"[DownloadArchive] ZIP file missing after creation: '{zip_path}'")
                return jsonify({"error": "Archive ZIP file not found"}), 500

            zip_size = os.path.getsize(zip_path)
            app.logger.info(f"[DownloadArchive] ZIP successfully created: '{zip_name}' ({zip_size:,} bytes)")

            # ??? H) Hand the browser a link instead of the bytes ?????????????????
            # This endpoint used to stream the ZIP as an attachment, which meant
            # the archive's only delivery path was a download the page triggered
            # itself, with no user activation, minutes after the last click.
            # Chromium gates exactly that ("automatic downloads"): the browser
            # accepts the response, then cancels the download at 0 bytes before
            # picking a filename. A native form navigation gives the frontend no
            # way to observe that, so the archive vanished silently.
            #
            # The ZIP already lives under data/ and serve_archive() streams it
            # with an ownership check, so return its URL and let the page render
            # a real button. A click carries user activation and is never gated.
            milestones = getattr(archiver, '_milestones', [])
            download_url = url_for(
                "serve_archive", username=current_user.id, filename=zip_name
            )
            app.logger.info(f"[DownloadArchive] Archive ready for '{match_id}': {download_url}")
            return jsonify({
                "ok": True,
                "filename": zip_name,
                "download_url": download_url,
                "size_bytes": zip_size,
                "milestones": milestones,
            })

        except Exception as e:
            log_exception(e)
            app.logger.error(f"[DownloadArchive] Unexpected error: {e}", exc_info=True)
            return jsonify({"error": "An unexpected error occurred while creating the archive"}), 500



    @app.route("/my-matches")
    @login_required
    def my_matches():
        """
        Display all ZIP archives in data/files/ matching current_user.id,
        regardless of subfolders. Only show files up to 7 days old.
        """
        _FMT_TAG_RE = re.compile(r'_fmt-(\w+)')

        def _get_archive_format(zip_path):
            """Extract format from filename tag (fast) or ZIP contents (legacy fallback)."""
            filename = os.path.basename(zip_path)
            tag_match = _FMT_TAG_RE.search(filename)
            if tag_match:
                return _normalize_match_format(tag_match.group(1))

            # Legacy fallback: open ZIP and read JSON
            try:
                with zipfile.ZipFile(zip_path, "r") as zf:
                    json_members = [name for name in zf.namelist() if name.lower().endswith(".json")]
                    for member in json_members:
                        try:
                            with zf.open(member, "r") as raw_json:
                                payload = json.load(raw_json)
                        except Exception:
                            log_exception(source="backend")
                            continue
                        if isinstance(payload, dict):
                            raw_format = payload.get("match_format")
                            if raw_format is not None and str(raw_format).strip():
                                return _normalize_match_format(raw_format)
            except Exception as exc:
                log_exception(exc)
                app.logger.debug(f"Could not infer format for archive '{zip_path}': {exc}")
            return ("T20", "T20")

        username    = current_user.id
        files_dir   = app.config['ARCHIVES_FOLDER']
        valid_files = []
        match_history = []

        app.logger.info(f"User '{username}' requested /my-matches")

        try:
            if not os.path.isdir(files_dir):
                app.logger.warning(f"'{files_dir}' does not exist for user '{username}'")
            else:
                now = time.time()
                max_age = ARCHIVE_MAX_AGE_SECS

                # Stat first, then resolve ownership for the whole folder in one
                # batch. The folder holds every user's exports, so a per-file
                # owns_archive() here costs queries in proportion to site-wide
                # activity on each page load.
                candidates = {}
                for fn in os.listdir(files_dir):
                    if not fn.lower().endswith(".zip"):
                        continue
                    full_path = os.path.join(files_dir, fn)
                    try:
                        if not os.path.isfile(full_path):
                            continue
                        mtime = os.path.getmtime(full_path)
                    except OSError:
                        continue  # removed between listdir and stat
                    if now - mtime > max_age:
                        continue
                    candidates[fn] = (full_path, mtime)

                owned = owned_archives(
                    [full_path for full_path, _ in candidates.values()], username
                )

                for fn, (full_path, mtime) in candidates.items():
                    if fn not in owned:
                        continue
                    created_at = datetime.fromtimestamp(mtime)
                    expires_at = created_at + timedelta(days=ARCHIVE_MAX_AGE_DAYS)

                    # Build URLs for download & delete
                    download_url = f"/archives/{username}/{fn}"
                    delete_url   = f"/archives/{username}/{fn}"
                    format_code, format_label = _get_archive_format(full_path)
                    valid_files.append({
                        "filename":     fn,
                        "download_url": download_url,
                        "delete_url":   delete_url,
                        "created_at":   created_at,
                        "expires_at":   expires_at,
                        "format_code":  format_code,
                        "format_label": format_label,
                    })

                app.logger.info(f"User '{username}' has {len(valid_files)} valid archives")
                valid_files.sort(key=lambda x: x.get("created_at") or datetime.min, reverse=True)

        except Exception as e:
            log_exception(e)
            app.logger.error(f"Error listing archives in '{files_dir}' for '{username}': {e}", exc_info=True)

        # ── Pagination & filter params ──────────────────────────────────
        PAGE_SIZE = 12
        page = max(1, request.args.get("page", 1, type=int))
        from engine.length_filter import parse_length_filter, length_predicate
        try:
            filter_length = parse_length_filter(request.args.get("scheduled_overs"))
        except ValueError:
            return "Invalid scheduled overs filter", 400
        filter_format = request.args.get("format", "").strip()
        filter_type = request.args.get("type", "").strip()        # "tournament" | "exhibition"
        filter_tournament = request.args.get("tournament_id", "", type=str).strip()
        filter_date_from = request.args.get("date_from", "").strip()
        filter_date_to = request.args.get("date_to", "").strip()
        filter_query = request.args.get("q", "").strip()
        total_matches = 0

        try:
            query = (
                db.session.query(DBMatch, Tournament.name)
                .outerjoin(Tournament, DBMatch.tournament_id == Tournament.id)
                .filter(DBMatch.user_id == current_user.id)
            )

            # Search the complete history before counting or paginating. Escape
            # LIKE wildcards so team names containing % or _ are literal queries.
            if filter_query:
                matching_teams = db.session.query(DBTeam.id).filter(
                    DBTeam.name.ilike(
                        "%" + filter_query.replace("/", "//").replace("%", "/%").replace("_", "/_") + "%",
                        escape="/",
                    )
                )
                query = query.filter(or_(
                    DBMatch.home_team_id.in_(matching_teams),
                    DBMatch.away_team_id.in_(matching_teams),
                ))

            query = query.filter(length_predicate(DBMatch, filter_length))
            # Apply filters
            if filter_format:
                query = query.filter(DBMatch.match_format == filter_format)
            if filter_type == "tournament":
                query = query.filter(DBMatch.tournament_id.isnot(None))
            elif filter_type == "exhibition":
                query = query.filter(DBMatch.tournament_id.is_(None))
            if filter_tournament:
                query = query.filter(DBMatch.tournament_id == int(filter_tournament))
            if filter_date_from:
                try:
                    dt_from = datetime.strptime(filter_date_from, "%Y-%m-%d")
                    query = query.filter(DBMatch.date >= dt_from)
                except ValueError:
                    log_exception(source="backend")
                    pass
            if filter_date_to:
                try:
                    dt_to = datetime.strptime(filter_date_to, "%Y-%m-%d")
                    dt_to = dt_to.replace(hour=23, minute=59, second=59)
                    query = query.filter(DBMatch.date <= dt_to)
                except ValueError:
                    log_exception(source="backend")
                    pass

            total_matches = query.count()
            all_matches = (
                query.order_by(DBMatch.date.desc(), DBMatch.id.desc())
                .offset((page - 1) * PAGE_SIZE)
                .limit(PAGE_SIZE)
                .all()
            )

            # Collect team IDs for bulk fetching names
            team_ids = set()
            for m, _ in all_matches:
                if m.home_team_id:
                    team_ids.add(m.home_team_id)
                if m.away_team_id:
                    team_ids.add(m.away_team_id)

            teams_by_id = {}
            if team_ids:
                teams_by_id = {
                    t.id: t for t in DBTeam.query.filter(DBTeam.id.in_(team_ids)).all()
                }

            for m, tour_name in all_matches:
                home_name = teams_by_id.get(m.home_team_id).name if m.home_team_id in teams_by_id else "Home"
                away_name = teams_by_id.get(m.away_team_id).name if m.away_team_id in teams_by_id else "Away"
                format_code, format_label = _normalize_match_format(getattr(m, "match_format", None))
                format_label = cricket_format_label(format_code, m.scheduled_overs)

                if format_code == "FC":
                    home_inn1 = f"{m.home_team_score or 0}/{m.home_team_wickets or 0}"
                    home_inn2 = f" & {m.home_team_score_innings2}/{m.home_team_wickets_innings2}" if m.home_team_score_innings2 is not None else ""
                    away_inn1 = f"{m.away_team_score or 0}/{m.away_team_wickets or 0}"
                    away_inn2 = f" & {m.away_team_score_innings2}/{m.away_team_wickets_innings2}" if m.away_team_score_innings2 is not None else ""
                    match_scoreline = f"{home_name} {home_inn1}{home_inn2} vs {away_name} {away_inn1}{away_inn2}"
                elif format_code == "Hundred":
                    def hundred_balls(value):
                        return int(float(value or 0)) * 5 + round((float(value or 0) % 1) * 10)
                    match_scoreline = (f"{home_name} {m.home_team_score or 0}/{m.home_team_wickets or 0} "
                        f"({hundred_balls(m.home_team_overs)} balls) vs "
                        f"{away_name} {m.away_team_score or 0}/{m.away_team_wickets or 0} "
                        f"({hundred_balls(m.away_team_overs)} balls)")
                else:
                    match_scoreline = (
                        f"{home_name} {m.home_team_score or 0}/{m.home_team_wickets or 0} "
                        f"({m.home_team_overs or '0.0'}) vs "
                        f"{away_name} {m.away_team_score or 0}/{m.away_team_wickets or 0} "
                        f"({m.away_team_overs or '0.0'})"
                    )

                match_history.append({
                    "match_id": m.id,
                    "home_team": home_name,
                    "away_team": away_name,
                    "result_description": m.result_description or "Match Completed",
                    "played_at": m.date,
                    "scoreline": match_scoreline,
                    "scoreboard_url": url_for("view_scoreboard", match_id=m.id),
                    "is_tournament": m.tournament_id is not None,
                    "tournament_name": tour_name if tour_name else None,
                    "format_code": format_code,
                    "format_label": format_label,
                })
        except Exception as e:
            log_exception(e)
            app.logger.error(f"Error loading match history for '{username}': {e}", exc_info=True)

        # Build list of user's tournaments for the filter dropdown
        user_tournaments = []
        try:
            user_tournaments = Tournament.query.filter_by(user_id=current_user.id).order_by(Tournament.name).all()
        except Exception:
            log_exception(source="sqlite")
            pass

        has_more = (page * PAGE_SIZE) < total_matches

        return render_template(
            "my_matches.html",
            files=valid_files,
            match_history=match_history,
            archive_max_age_days=ARCHIVE_MAX_AGE_DAYS,
            page=page,
            has_more=has_more,
            total_matches=total_matches,
            filter_query=filter_query,
            filter_format=filter_format,
            filter_type=filter_type,
            filter_tournament=filter_tournament,
            filter_date_from=filter_date_from,
            filter_date_to=filter_date_to,
            user_tournaments=user_tournaments,
        )


    @app.route("/archives/<username>/<filename>", methods=["GET"])
    @login_required
    def serve_archive(username, filename):
        """
        Serve a ZIP file stored under PROJECT_ROOT/data/<filename>
        Only the user whose email == username can download it.
        """
        # 1) Authorization check: current_user.id holds the email
        if current_user.id != username:
            app.logger.warning(f"Unauthorized download attempt by '{current_user.id}' for '{username}/{filename}'")
            return jsonify({"error": "Unauthorized"}), 403
        if not owns_archive(os.path.join(app.config['ARCHIVES_FOLDER'], filename), current_user.id):
            app.logger.warning(f"Unauthorized download attempt by '{current_user.id}' for filename '{filename}'")
            return jsonify({"error": "Unauthorized"}), 403

        # 2) Prevent directory-traversal (reject anything with a slash)
        if "/" in filename or "\\" in filename:
            app.logger.warning(f"Invalid filename in download: {filename}")
            return jsonify({"error": "Invalid filename"}), 400

        # 3) Build the absolute path to the ZIP under data/
        zip_path = os.path.join(app.config['ARCHIVES_FOLDER'], filename)
        if not os.path.isfile(zip_path):
            app.logger.warning(f"Attempt to download non-existent file: {zip_path}")
            return jsonify({"error": "File not found"}), 404

        # 4) Stream the file back
        try:
            app.logger.info(f"Sending archive '{filename}' to user '{username}'")
            return send_file(
                zip_path,
                mimetype="application/zip",
                as_attachment=True,
                download_name=filename
            )
        except Exception as e:
            log_exception(e)
            app.logger.error(f"Error sending archive {zip_path}: {e}", exc_info=True)
            return jsonify({"error": "Failed to send file"}), 500



    @app.route("/matches/delete-multiple", methods=["POST"])
    @login_required
    def delete_multiple_matches():
        """
        Delete multiple non-tournament matches and reverse their stats.
        """
        try:
            data = request.get_json(silent=True) or {}
            match_ids = data.get('match_ids', [])
            app.logger.info(f"Bulk delete requested for matches: {match_ids} by user {current_user.id}")
            
            if not match_ids:
                return jsonify({'error': 'No matches selected'}), 400
                
            deleted_count = 0
            deleted_ids = []
            
            for match_id in match_ids:
                try:
                    # Find the match and verify ownership
                    match = DBMatch.query.get(match_id)
                    if not match:
                        app.logger.warning(f"Match {match_id} not found during bulk delete")
                        continue
                        
                    if match.user_id != current_user.id:
                        app.logger.warning(f"Unauthorized delete attempt by {current_user.id} for match {match_id}")
                        continue
                        
                    # Only allow deleting non-tournament matches here to be safe
                    if match.tournament_id is not None:
                        app.logger.warning(f"Attempt to delete tournament match {match_id} via loose match deletion")
                        continue

                    # 1. Get scorecards to reverse stats
                    scorecards = MatchScorecard.query.filter_by(match_id=match_id).all()
                    
                    # 2. Reverse aggregates
                    if scorecards:
                        try:
                            # Import here or rely on global scope? assuming global scope based on view_file earlier
                            reverse_player_aggregates(scorecards, logger=app.logger)
                        except Exception as rev_err:
                            log_exception(rev_err)
                            app.logger.error(f"Error reversing stats for match {match_id}: {rev_err}", exc_info=True)
                    
                    # 3. Delete dependent records explicitly
                    MatchPartnership.query.filter_by(match_id=match_id).delete()
                    MatchScorecard.query.filter_by(match_id=match_id).delete()
                    
                    # 4. Delete the match record; invalidate only after commit.
                    db.session.delete(match)
                    deleted_ids.append(match_id)
                    deleted_count += 1
                    
                    # 6. Try to delete the JSON file if it exists
                    match_dir = os.path.join(PROJECT_ROOT, "data", "matches")
                    json_path = None
                    if match.match_json_path:
                        # Handle both absolute and relative paths
                        json_path = match.match_json_path
                        if not os.path.isabs(json_path):
                             json_path = os.path.join(match_dir, json_path)
                    
                    # Try explicit path first
                    if json_path and os.path.isfile(json_path):
                        try:
                            os.remove(json_path)
                        except Exception as e:
                            log_exception(e)
                            app.logger.warning(f"Failed to delete JSON file {json_path}: {e}")
                    else:
                        # Fallback search if path wasn't stored or file wasn't found
                        if os.path.isdir(match_dir):
                            # Look for files containing the match ID
                            for fn in os.listdir(match_dir):
                                if fn.endswith(".json") and match_id in fn:
                                    try:
                                        full_path = os.path.join(match_dir, fn)
                                        if os.path.isfile(full_path):
                                            os.remove(full_path)
                                    except Exception as e:
                                        log_exception(e)
                                        app.logger.warning(f"Failed to delete fallback JSON {fn}: {e}")

                except Exception as inner_e:
                    log_exception(inner_e)
                    app.logger.error(f"Error deleting individual match {match_id}: {inner_e}", exc_info=True)
                    continue
            
            db.session.commit()
            for deleted_id in deleted_ids:
                MATCH_STORE.invalidate(deleted_id)
            app.logger.info(f"Bulk delete completed. Deleted {deleted_count} matches.")
            return jsonify({'success': True, 'deleted_count': deleted_count}), 200
            
        except Exception as e:
            log_exception(e)
            db.session.rollback()
            app.logger.error(f"Error deleting matches: {e}", exc_info=True)
            return jsonify({'error': str(e)}), 500


    @app.route('/archives/<path:archive_name>', methods=['DELETE'])
    @login_required
    def delete_archive(archive_name):
        """
        DELETE endpoint to remove an archive file.
        Expects archive_name to be either 'filename' or 'username/filename'.
        Verified against current_user.id for security.
        """
        # 1. Extract filename and verify ownership
        if '/' in archive_name:
            username_part, filename = archive_name.split('/', 1)
            # Ensure the user is deleting their own file
            if username_part != current_user.id:
                app.logger.warning(f"Unauthorized delete attempt by {current_user.id} for {archive_name}")
                return jsonify({'error': 'Unauthorized'}), 403
        else:
            filename = archive_name

        if '/' in filename or '\\' in filename or not owns_archive(
                os.path.join(app.config['ARCHIVES_FOLDER'], filename), current_user.id):
            return jsonify({'error': 'Unauthorized'}), 403

        # 2. Normalize filename
        filename = os.path.basename(filename)
        
        # 3. Build the absolute path under ARCHIVES_FOLDER
        archive_folder = app.config.get('ARCHIVES_FOLDER')
        if not archive_folder:
            app.logger.error("ARCHIVES_FOLDER is not configured")
            return jsonify({'error': 'Server misconfiguration'}), 500

        file_path = os.path.join(archive_folder, filename)

        # 4. Check existence
        if not os.path.isfile(file_path):
            app.logger.info(f"Delete requested for non-existent file: {file_path}")
            return jsonify({'error': 'File not found'}), 404

        # 5. Attempt removal
        try:
            os.remove(file_path)
            app.logger.info(f"Deleted archive: {file_path}")
            
            # Also cleanup any related CSV files if they exist in statistics?
            # (Optional, but good for storage)
            
            return jsonify({'message': 'Archive deleted successfully'}), 200

        except PermissionError:
            log_exception(source="backend")
            app.logger.exception(f"Permission denied deleting {file_path}")
            return jsonify({'error': 'Permission denied'}), 403

        except Exception:
            log_exception(source="backend")
            app.logger.exception(f"Unexpected error deleting {file_path}")
            return jsonify({'error': 'Internal server error'}), 500
        





    # ============================================================================
    @app.route('/match/<match_id>/save-scorecard-images', methods=['POST'])
    @login_required
    @limiter.limit("60 per minute")
    def save_scorecard_images(match_id):
        MAX_IMAGE_SIZE = 5 * 1024 * 1024  # 5 MB
        ALLOWED_CONTENT_TYPES = {'image/png', 'image/jpeg', 'image/webp'}

        try:
            from pathlib import Path
            if not _is_valid_match_id(match_id):
                return jsonify({"error": "Invalid match id"}), 400

            _match_data, _match_path, err = _load_match_file_for_user(match_id)
            if err:
                # JSON may be cleaned up after archiving — check in-memory or DB
                authorized = False
                if _cached(match_id) is not None:
                    authorized = owns_match_snapshot(_cached(match_id).data, current_user.id, match_id)
                if not authorized:
                    db_match = DBMatch.query.filter_by(id=match_id, user_id=current_user.id).first()
                    authorized = db_match is not None
                if not authorized:
                    return err

            # Use absolute path with user isolation
            temp_dir = Path(PROJECT_ROOT) / "data" / "temp_scorecard_images" / secure_filename(current_user.id)
            temp_dir.mkdir(parents=True, exist_ok=True)

            saved_files = []
            image_fields = [
                ('first_innings_image', 'first_innings_scorecard'),
                ('second_innings_image', 'second_innings_scorecard'),
            ]

            # FC sends one image for every displayed interval/innings card.
            # Keep the two legacy multipart fields above for T20/List A.
            if 'scorecard_image' in request.files:
                archive_label = str(request.form.get('archive_label') or '').strip().lower()
                if not re.fullmatch(r'[a-z0-9][a-z0-9_-]{0,95}', archive_label):
                    return jsonify({"error": "Invalid scorecard image label"}), 400
                image_fields.append(('scorecard_image', archive_label))

            if not any(field_name in request.files for field_name, _label in image_fields):
                return jsonify({"error": "No scorecard images supplied"}), 400

            for field_name, label in image_fields:
                if field_name in request.files:
                    img = request.files[field_name]
                    if img.filename:
                        # Validate content type
                        if img.content_type not in ALLOWED_CONTENT_TYPES:
                            return jsonify({"error": f"Invalid file type for {label}. Allowed: PNG, JPEG, WebP"}), 400

                        # Validate file size
                        img.seek(0, 2)  # Seek to end
                        size = img.tell()
                        img.seek(0)     # Reset to start
                        if size > MAX_IMAGE_SIZE:
                            return jsonify({"error": f"The {label} image exceeds the 5 MB size limit"}), 400

                        safe_match_id = secure_filename(match_id)
                        if safe_match_id != match_id:
                            return jsonify({"error": "Invalid match id"}), 400

                        ext = 'png' if img.content_type == 'image/png' else ('jpg' if img.content_type == 'image/jpeg' else 'webp')
                        img_path = temp_dir / f"{safe_match_id}_{label}.{ext}"
                        lease = MATCH_STORE.current_scope().leases.get(match_id)
                        if lease is not None and not saved_files:
                            MATCH_STORE.begin_archive(lease)
                        img.save(img_path)
                        saved_files.append(str(img_path))

            return jsonify({
                "success": True,
                "saved_files": saved_files
            })

        except Exception as e:
            log_exception(e)
            app.logger.error(f"Error saving scorecard images: {e}", exc_info=True)
            return jsonify({"error": "An error occurred while saving images"}), 500

    protect_registered_routes(app, previous_endpoints)

    # Handed to app.py so the WebSocket next_ball handler runs this module's
    # implementation instead of keeping its own copy. The two diverged once
    # (the copy lost FC snapshot restore/persist entirely); sharing the
    # callable is what prevents a second divergence.
    return {
        "advance_one_ball": _advance_one_ball,
        "get_or_restore_match_instance": _get_or_restore_match_instance,
        "persist_fc_snapshot": _persist_fc_snapshot,
        "persist_super_over_snapshot": _persist_super_over_snapshot,
        "finalize_completed_match": _finalize_completed_match,
        # Shared with the tournament dashboard so it and /match/setup agree on
        # whether a fixture's claimed match is still resumable.
        "match_is_live": _match_is_live,
    }
