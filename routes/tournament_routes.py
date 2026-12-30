"""Tournament route registration."""

import json
import os
import secrets

from flask import flash, redirect, render_template, request, url_for, jsonify
from flask_login import current_user, login_required
from sqlalchemy import func as sa_func
from engine import tournament_groups
from utils.exception_tracker import log_exception
from utils.squad_rules import team_squad_readiness_error


_KNOCKOUT_STAGE_LABELS = {
    "final": "Final",
    "knockout_sf": "Semi Final",
    "knockout_qf": "Quarter Final",
    "knockout_r2": "Round of 16",
    "knockout_r1": "Round 1",
    "completed": "Completed",
}


def _format_knockout_stage(stage):
    """Human-readable label for a Tournament.current_stage value in
    Knockout mode. Named stages get a proper cricket-tournament label;
    the generic 'round_N' fallback (used for brackets larger than 16
    teams) just gets title-cased.
    """
    if not stage:
        return "—"
    return _KNOCKOUT_STAGE_LABELS.get(stage, stage.replace("_", " ").title())


def register_tournament_routes(
    app,
    *,
    db,
    limiter,
    tournament_engine,
    Tournament,
    DBTeam,
    DBMatch,
    DBPlayer,
    MatchScorecard,
    MatchPartnership,
    TournamentFixture,
    reverse_player_aggregates,
    MATCH_STORE,
    PROJECT_ROOT,
    match_is_live,
):
    from services.match_access import protect_registered_routes
    previous_endpoints = set(app.view_functions)
    # ── Shared helper ─────────────────────────────────────────────────────

    def _cleanup_match_artifacts(
        match, *, reverse_stats=True, delete_json=True
    ):
        """
        Delete all artifacts for a single DBMatch: reverse career aggregates,
        remove scorecards/partnerships, optionally delete the JSON file, and
        purge the memory cache.
        Caller is responsible for deleting the DBMatch itself and committing.

        JSON deletion is not transactional. Callers that can roll back the
        DB work (resimulate, tournament delete) should pass delete_json=False
        and call _delete_match_json only after commit succeeds.
        """
        match_id = match.id

        scorecards = MatchScorecard.query.filter_by(match_id=match_id).all()

        # 1. Reverse player career stats
        if reverse_stats and scorecards:
            reverse_player_aggregates(scorecards, logger=app.logger)

        # 2. Delete dependent records
        db.session.query(MatchPartnership).filter_by(match_id=match_id).delete(
            synchronize_session=False
        )
        db.session.query(MatchScorecard).filter_by(match_id=match_id).delete(
            synchronize_session=False
        )

        # 3. Delete JSON file — O(1) via stored path, O(N) fallback
        if delete_json:
            _delete_match_json(match)

        # Invalidate after commit, in _delete_match_json, so rollback keeps live state.

    def _delete_match_json(match):
        """Remove match JSON file from disk using stored path or fallback scan."""
        MATCH_STORE.invalidate(match.id)
        match_dir = os.path.join(PROJECT_ROOT, "data", "matches")

        # O(1) — use stored path
        if match.match_json_path:
            json_path = match.match_json_path
            if not os.path.isabs(json_path):
                json_path = os.path.join(match_dir, json_path)
            if os.path.isfile(json_path):
                try:
                    os.remove(json_path)
                    return
                except Exception as e:
                    log_exception(e)
                    app.logger.warning(f"Failed to delete JSON via stored path {json_path}: {e}")

        # O(1) — try canonical name
        canonical = os.path.join(match_dir, f"match_{match.id}.json")
        if os.path.isfile(canonical):
            try:
                os.remove(canonical)
                return
            except Exception:
                log_exception(source="backend")
                pass

        # O(N) fallback — only if directory exists
        if not os.path.isdir(match_dir):
            return
        for fn in os.listdir(match_dir):
            if not fn.endswith(".json"):
                continue
            path = os.path.join(match_dir, fn)
            try:
                with open(path, "r", encoding="utf-8") as f:
                    data = json.load(f)
                if data.get("match_id") == match.id:
                    os.remove(path)
                    break
            except Exception:
                log_exception(source="backend")
                continue

    def _discard_in_flight_match(fixture, *, commit=True):
        """Void a fixture's reservation and throw away the unfinished match.

        Shared by Abandon and Re-simulate: both mean "this fixture is free
        again", and both have to remove the match file as well as the claim,
        or the discarded match stays resumable by direct URL and can still
        come back later to claim a result.

        Returns the discarded match id, or None if nothing was in flight.
        """
        from utils.fixture_rules import release_fixture

        match_id = fixture.active_match_id
        release_fixture(fixture, commit=commit)
        if not match_id:
            return None

        MATCH_STORE.invalidate(match_id)

        json_path = os.path.join(
            PROJECT_ROOT, "data", "matches", f"match_{match_id}.json"
        )
        if os.path.isfile(json_path):
            try:
                os.remove(json_path)
            except Exception as e:
                # Harmless on its own: the claim is already gone, so the
                # fixture is playable and the stray file ages out.
                log_exception(e)
                app.logger.warning(
                    f"Could not remove in-flight match file {json_path}: {e}"
                )
        return match_id

    def _discard_in_flight_files(match_ids):
        """Forget unfinished matches whose fixtures were just deleted.

        Deleting a tournament removes the fixture rows, and with them the
        only record that a match was still running on one. Left alone, that
        match stays resumable by URL and finishes against a fixture id the
        database is free to hand to the next tournament. Call after the
        delete has committed: file removal cannot be rolled back.
        """
        for match_id in match_ids:
            MATCH_STORE.invalidate(match_id)
            json_path = os.path.join(
                PROJECT_ROOT, "data", "matches", f"match_{match_id}.json"
            )
            try:
                if os.path.isfile(json_path):
                    os.remove(json_path)
            except OSError as e:
                log_exception(e)
                app.logger.warning(
                    f"Could not remove in-flight match file {json_path}: {e}"
                )

    # ── Routes ────────────────────────────────────────────────────────────

    from database.models import Tour
    from routes.tour_routes import register_tour_routes
    register_tour_routes(app, limiter, _cleanup_match_artifacts, _delete_match_json,
                         _discard_in_flight_files)

    @app.route("/tournaments")
    @login_required
    def tournaments():
        user_tournaments = (
            Tournament.query.filter_by(user_id=current_user.id, tour_id=None)
            .order_by(Tournament.created_at.desc())
            .all()
        )
        return render_template("tournaments/dashboard_list.html", tournaments=user_tournaments,
                               tours=Tour.query.filter_by(user_id=current_user.id).order_by(Tour.created_at.desc()).all())

    @app.route("/tournaments/create", methods=["GET", "POST"])
    @login_required
    @limiter.limit("10 per minute")
    def create_tournament_route():
        from engine.format_catalog import SUPPORTED_FORMATS
        VALID_TOURNAMENT_FORMATS = set(SUPPORTED_FORMATS)

        if request.method == "POST":
            name = (request.form.get("name") or "").strip()
            team_ids = request.form.getlist("team_ids")
            mode = request.form.get("mode", "round_robin")
            match_format = request.form.get("match_format", "T20").strip()
            creation_token = request.form.get("creation_token", "").strip() or None

            if creation_token and len(creation_token) > 64:
                flash("Invalid tournament creation request.", "error")
                return redirect(url_for("create_tournament_route"))

            if match_format not in VALID_TOURNAMENT_FORMATS:
                flash("Invalid match format selected.", "error")
                return redirect(url_for("create_tournament_route"))

            if mode not in tournament_engine.MIN_TEAMS:
                flash("Invalid tournament format selected.", "error")
                return redirect(url_for("create_tournament_route"))

            if not name:
                flash("Tournament name cannot be empty.", "error")
                return redirect(url_for("create_tournament_route"))

            if len(name) > 100:
                flash("Tournament name must be 100 characters or less.", "error")
                return redirect(url_for("create_tournament_route"))

            if len(team_ids) < 2:
                flash("Please provide a tournament name and select at least 2 teams.", "error")
                return redirect(url_for("create_tournament_route"))

            try:
                team_ids = [int(tid) for tid in team_ids]

                owned_teams = (
                    DBTeam.query.filter_by(user_id=current_user.id)
                    .filter(DBTeam.id.in_(team_ids), DBTeam.is_placeholder != True)
                    .all()
                )
                if len(owned_teams) != len(team_ids):
                    flash("One or more selected teams are not owned by you.", "error")
                    return redirect(url_for("create_tournament_route"))

                for team in owned_teams:
                    reason = team_squad_readiness_error(team, match_format)
                    if reason:
                        flash(f"{team.name} — {match_format}: {reason}", "error")
                        return redirect(url_for("create_tournament_route"))

                series_config = None
                if mode == "groups":
                    draws = request.form.getlist("group_draw")
                    if len(draws) != 1 or len(request.form.getlist("mode")) != 1:
                        raise ValueError("Submit a single group draw.")
                    try:
                        series_config = json.loads(draws[0])
                    except (ValueError, RecursionError):
                        raise ValueError("Invalid group draw.") from None
                elif "group_draw" in request.form:
                    raise ValueError("Group assignments require Groups + Knockouts.")
                if mode == "custom_series":
                    if len(team_ids) != 2:
                        flash("Custom series requires exactly 2 teams.", "error")
                        return redirect(url_for("create_tournament_route"))

                    try:
                        num_matches = int(request.form.get("series_matches", 3))
                    except (TypeError, ValueError):
                        num_matches = 0
                    # Bound the request before allocating the match definitions
                    # or passing them to fixture generation.
                    if not 1 <= num_matches <= 7:
                        flash("Custom series must contain between 1 and 7 matches.", "error")
                        return redirect(url_for("create_tournament_route"))
                    series_config = {
                        "series_name": name,
                        "matches": [],
                    }
                    for i in range(num_matches):
                        series_config["matches"].append(
                            {
                                "match_num": i + 1,
                                "home": i % 2,
                                "venue_name": f"Match {i + 1}",
                            }
                        )

                min_teams = tournament_engine.MIN_TEAMS.get(mode, 2)
                if len(team_ids) < min_teams:
                    flash(
                        f"{mode.replace('_', ' ').title()} requires at least {min_teams} teams.",
                        "error",
                    )
                    return redirect(url_for("create_tournament_route"))

                t = tournament_engine.create_tournament(
                    name=name,
                    user_id=current_user.id,
                    team_ids=team_ids,
                    mode=mode,
                    series_config=series_config,
                    format_type=match_format,
                    scheduled_overs=request.form.get("scheduled_overs"),
                    creation_token=creation_token,
                    stadium_ids=request.form.getlist("stadium_ids"),
                )
                flash(f"Tournament '{name}' created successfully!", "success")
                return redirect(url_for("tournament_dashboard", tournament_id=t.id))
            except ValueError as e:
                log_exception(e)
                flash(str(e), "error")
                return redirect(url_for("create_tournament_route"))
            except Exception as e:
                log_exception(e)
                app.logger.error(f"Error creating tournament: {e}", exc_info=True)
                flash("An error occurred while creating the tournament.", "error")
                return redirect(url_for("create_tournament_route"))

        teams = DBTeam.query.filter_by(user_id=current_user.id).filter(DBTeam.is_placeholder != True).all()
        num_teams = len(teams)
        available_modes = tournament_engine.get_available_modes(num_teams) if num_teams >= 2 else []

        # Build a map of {team_id: [format_types]} so the template JS can filter
        # teams based on the selected match format.
        team_formats = {
            t.id: [p.format_type for p in t.profiles] + (["Hundred"] if any(p.format_type == "T20" for p in t.profiles) else [])
            for t in teams
        }

        return render_template(
            "tournaments/create.html",
            teams=teams,
            available_modes=available_modes,
            team_formats_json=json.dumps(team_formats),
            creation_token=secrets.token_urlsafe(32),
        )

    @app.route("/tournaments/<int:tournament_id>")
    @login_required
    def tournament_dashboard(tournament_id):
        t = db.session.get(Tournament, tournament_id)
        if not t or t.user_id != current_user.id:
            return "Tournament not found", 404

        _retry_replay_cleanup(tournament_id)
        standings = tournament_engine.get_standings(tournament_id)

        group_tables = []
        group_format = None
        qualifying_ids = set()
        if t.mode == "groups":
            config = json.loads(t.series_config)
            group_format = config["format"].replace("_", " ").title().replace("Ipl", "IPL")
            group_tables = tournament_groups.tables(config["groups"], standings)
            if all(len(rows) >= 3 for rows in group_tables):
                qualifying_ids = {tid for pair in tournament_groups.seeds(group_tables, standings)
                                  for tid in pair}

        # Eagerly load fixtures with relationships to avoid N+1
        fixtures = (
            TournamentFixture.query
            .filter_by(tournament_id=tournament_id)
            .order_by(TournamentFixture.round_number, TournamentFixture.id)
            .all()
        )

        from engine.tour_engine import fixture_block_reason
        tour_blocked = {f.id: fixture_block_reason(f) for f in fixtures if f.status == "Scheduled"}

        # Fixtures currently held by an unfinished match. Resolved through
        # active_match() rather than read straight off the column so a claim
        # left by a match that no longer exists is cleared here too, instead
        # of showing the user a Resume button for a match that can't load.
        from utils.fixture_rules import active_match
        active_matches = {}
        for f in fixtures:
            if f.status != "Scheduled" or not f.active_match_id:
                continue
            live_id = active_match(f, match_is_live)
            if live_id:
                active_matches[f.id] = live_id

        # Identify the next scheduled fixture for highlighting
        next_fixture_id = None
        for f in fixtures:
            if (
                f.status == "Scheduled"
                and not tour_blocked.get(f.id)
                and f.id not in active_matches
            ):
                next_fixture_id = f.id
                break

        # Tournament Leaders — live aggregates within this tournament's
        # matches, top 5 each. Computed directly over DBMatch/MatchScorecard
        # scorecards are the single source of truth for player statistics.
        # (A derived per-tournament cache table used to shadow them and went
        # stale; it was retired — do not reintroduce one.)
        motm_rows = (
            db.session.query(DBMatch.motm_player_id, sa_func.count(DBMatch.id))
            .filter(
                DBMatch.tournament_id == tournament_id,
                DBMatch.motm_player_id.isnot(None),
            )
            .group_by(DBMatch.motm_player_id)
            .order_by(sa_func.count(DBMatch.id).desc())
            .limit(5)
            .all()
        )

        top_scorer_rows = (
            db.session.query(MatchScorecard.player_id, sa_func.sum(MatchScorecard.runs))
            .join(DBMatch, MatchScorecard.match_id == DBMatch.id)
            .filter(
                DBMatch.tournament_id == tournament_id,
                MatchScorecard.record_type == "batting",
                MatchScorecard.is_super_over.isnot(True),
            )
            .group_by(MatchScorecard.player_id)
            .having(sa_func.sum(MatchScorecard.runs) > 0)
            .order_by(sa_func.sum(MatchScorecard.runs).desc())
            .limit(5)
            .all()
        )

        top_wicket_rows = (
            db.session.query(
                MatchScorecard.player_id,
                sa_func.sum(MatchScorecard.wickets),
                sa_func.sum(MatchScorecard.runs_conceded),
            )
            .join(DBMatch, MatchScorecard.match_id == DBMatch.id)
            .filter(
                DBMatch.tournament_id == tournament_id,
                MatchScorecard.record_type == "bowling",
                MatchScorecard.is_super_over.isnot(True),
            )
            .group_by(MatchScorecard.player_id)
            .having(sa_func.sum(MatchScorecard.wickets) > 0)
            .order_by(
                sa_func.sum(MatchScorecard.wickets).desc(),
                sa_func.sum(MatchScorecard.runs_conceded).asc(),
            )
            .limit(5)
            .all()
        )

        # Resolve players/teams for all three leaderboards in one pair of
        # queries instead of three.
        all_player_ids = (
            {pid for pid, _ in motm_rows}
            | {pid for pid, _ in top_scorer_rows}
            | {pid for pid, _, _ in top_wicket_rows}
        )
        players = {}
        teams = {}
        if all_player_ids:
            players = {
                p.id: p for p in DBPlayer.query.filter(DBPlayer.id.in_(all_player_ids)).all()
            }
            teams = {
                t2.id: t2 for t2 in DBTeam.query.filter(
                    DBTeam.id.in_([p.team_id for p in players.values() if p.team_id])
                ).all()
            }

        motm_leaderboard = []
        for player_id, count in motm_rows:
            player = players.get(player_id)
            if not player:
                continue
            team = teams.get(player.team_id)
            motm_leaderboard.append({
                "player_name": player.name,
                "team_name": team.name if team else "",
                "awards": count,
            })

        top_run_scorers = []
        for player_id, runs in top_scorer_rows:
            player = players.get(player_id)
            if not player:
                continue
            team = teams.get(player.team_id)
            top_run_scorers.append({
                "player_id": player_id,
                "player_name": player.name,
                "team_name": team.name if team else "",
                "runs": runs,
            })

        top_wicket_takers = []
        for player_id, wickets, _conceded in top_wicket_rows:
            player = players.get(player_id)
            if not player:
                continue
            team = teams.get(player.team_id)
            top_wicket_takers.append({
                "player_id": player_id,
                "player_name": player.name,
                "team_name": team.name if team else "",
                "wickets": wickets,
            })

        # Pure Knockout is the only mode whose fixtures are never staged
        # 'league' (see TournamentEngine.update_standings), so its
        # TournamentTeam rows never accumulate real W/L/points/NRR — a
        # Points Table for it would always read all-zero with arbitrary
        # ordering. Every other mode (round robin, the league+playoffs
        # modes, and custom series) has a genuine league stage.
        has_league_standings = t.mode != tournament_engine.MODE_KNOCKOUT
        current_round_label = (
            _format_knockout_stage(t.current_stage) if not has_league_standings else None
        )

        return render_template(
            "tournaments/dashboard.html",
            tournament=t,
            standings=standings,
            group_tables=group_tables,
            group_format=group_format,
            qualifying_ids=qualifying_ids,
            fixtures=fixtures,
            next_fixture_id=next_fixture_id,
            tour_blocked=tour_blocked,
            active_matches=active_matches,
            motm_leaderboard=motm_leaderboard,
            top_run_scorers=top_run_scorers,
            top_wicket_takers=top_wicket_takers,
            has_league_standings=has_league_standings,
            current_round_label=current_round_label,
        )

    @app.route("/tournaments/<int:tournament_id>/rename", methods=["POST"])
    @login_required
    @limiter.limit("10 per minute")
    def rename_tournament(tournament_id):
        t = db.session.get(Tournament, tournament_id)
        if not t or t.user_id != current_user.id:
            flash("Tournament not found.", "danger")
            return redirect(url_for("tournaments"))

        new_name = (request.form.get("name") or "").strip()
        if not new_name:
            flash("Tournament name cannot be empty.", "error")
            return redirect(url_for("tournament_dashboard", tournament_id=tournament_id))

        if len(new_name) > 100:
            flash("Tournament name must be 100 characters or less.", "error")
            return redirect(url_for("tournament_dashboard", tournament_id=tournament_id))

        t.name = new_name
        db.session.commit()
        flash(f"Tournament renamed to '{new_name}'.", "success")
        return redirect(url_for("tournament_dashboard", tournament_id=tournament_id))

    @app.route("/tournaments/<int:tournament_id>/delete", methods=["POST"])
    @login_required
    @limiter.limit("5 per minute")
    def delete_tournament(tournament_id):
        t = db.session.get(Tournament, tournament_id)
        if not t or t.user_id != current_user.id:
            flash("Tournament not found or you don't have permission.", "danger")
            return redirect(url_for("tournaments"))

        if t.tour_id:
            flash("Delete this series through its tour.", "error")
            return redirect(url_for("tour_dashboard", tour_id=t.tour_id))

        try:
            tournament_matches = DBMatch.query.filter_by(tournament_id=tournament_id).all()
            match_ids = [m.id for m in tournament_matches]
            in_flight = [f.active_match_id for f in t.fixtures if f.active_match_id]

            # Null tournament_fixtures.match_id before deleting the matches —
            # the FK has no ON DELETE cascade, so the match delete would
            # otherwise fail with an IntegrityError under Postgres.
            if match_ids:
                db.session.query(TournamentFixture).filter(
                    TournamentFixture.match_id.in_(match_ids)
                ).update({TournamentFixture.match_id: None}, synchronize_session=False)

            for m in tournament_matches:
                # JSON is removed after commit — disk deletes cannot roll back.
                _cleanup_match_artifacts(m, delete_json=False)
                db.session.delete(m)

            # Tournament cascades to TournamentTeam and TournamentFixture via
            # relationship cascade on the model.
            db.session.delete(t)
            db.session.commit()
            for m in tournament_matches:
                _delete_match_json(m)
            _discard_in_flight_files(in_flight)
            flash("Tournament deleted successfully.", "success")
        except Exception as e:
            log_exception(e)
            db.session.rollback()
            app.logger.error(f"Error deleting tournament {tournament_id}: {e}", exc_info=True)
            flash(
                f"Could not delete the tournament: {type(e).__name__}. "
                "Please contact support if this keeps happening.",
                "danger",
            )
        return redirect(url_for("tournaments"))

    @app.route("/fixture/<fixture_id>/abandon", methods=["POST"])
    @login_required
    @limiter.limit("10 per minute")
    def abandon_fixture_match(fixture_id):
        """Discard the in-flight match holding a fixture, freeing it to be set
        up again.

        The counterpart to the reservation /match/setup takes: without a way
        to give a claim back, a match the user started and never finished
        would lock its fixture out of play for good. Only ever touches an
        unfinished match — a completed one is Re-simulate's job, which has
        the stats reversal this deliberately doesn't need.
        """
        fixture = db.session.get(TournamentFixture, fixture_id)
        if not fixture:
            flash("Fixture not found.", "danger")
            return redirect(url_for("tournaments"))

        if fixture.tournament.user_id != current_user.id:
            flash("Unauthorized to modify this fixture.", "danger")
            return redirect(url_for("tournament_dashboard", tournament_id=fixture.tournament_id))

        match_id = fixture.active_match_id
        if not match_id:
            flash("No match is in progress for this fixture.", "warning")
            return redirect(url_for("tournament_dashboard", tournament_id=fixture.tournament_id))

        try:
            _discard_in_flight_match(fixture)
            app.logger.info(
                f"[Fixture] Abandoned in-progress match {match_id} on fixture {fixture_id}"
            )
            flash("Match abandoned. The fixture is ready to play again.", "success")
        except Exception as e:
            log_exception(e)
            db.session.rollback()
            app.logger.error(
                f"Failed to abandon match on fixture {fixture_id}: {e}", exc_info=True
            )
            flash("Could not abandon that match. Please try again.", "danger")

        return redirect(url_for("tournament_dashboard", tournament_id=fixture.tournament_id))

    def _retry_replay_cleanup(tournament_id):
        from database.models import FixtureReplay
        from utils.fixture_replay import cleanup
        for receipt in FixtureReplay.query.filter_by(
            tournament_id=tournament_id, user_id=current_user.id, cleanup_pending=True
        ).all():
            try:
                cleanup(receipt, PROJECT_ROOT, MATCH_STORE)
            except Exception:
                db.session.rollback()
                app.logger.exception("Replay artifact cleanup will be retried")

    @app.get("/fixture/<int:fixture_id>/replay-preview")
    @login_required
    def replay_fixture_preview(fixture_id):
        from utils.fixture_replay import impact, preview_token, ReplayError
        fixture = db.session.get(TournamentFixture, fixture_id)
        if not fixture or fixture.tournament.user_id != current_user.id:
            return jsonify(error="Fixture not found."), 404
        try:
            plan = impact(tournament_engine, fixture, current_user.id)
            plan['token'] = preview_token(plan, current_user.id)
            for blocker in plan['blockers']:
                blocker['url'] = url_for('team_squad', team_id=blocker['team_id'], fmt=blocker['format'])
            return jsonify(plan)
        except ReplayError as exc:
            return jsonify(error=str(exc)), exc.status

    @app.route("/fixture/<int:fixture_id>/resimulate", methods=["POST"])
    @login_required
    @limiter.limit("10 per minute")
    def resimulate_fixture(fixture_id):
        from utils.fixture_replay import execute, cleanup, ReplayError
        payload = request.get_json(silent=True) or request.form
        try:
            receipt, changed = execute(tournament_engine, fixture_id, current_user.id, payload.get('token', ''))
        except ReplayError as exc:
            db.session.rollback()
            return jsonify(error=str(exc)), exc.status
        except Exception:
            # Roll back before exception reporting, which may itself write to the DB.
            db.session.rollback()
            app.logger.exception("Fixture replay failed; reset transaction rolled back")
            return jsonify(error="The reset failed. Existing results were preserved. Please try again."), 500
        count = len(json.loads(receipt.impact_json)['fixtures'])
        pending = False
        try:
            pending = not cleanup(receipt, PROJECT_ROOT, MATCH_STORE)
        except Exception:
            db.session.rollback()
            pending = True
            app.logger.exception("Replay committed; artifact cleanup will be retried")
        # A retry must never reset a newly started/completed replacement match.
        destination = url_for('match_setup', fixture_id=fixture_id, tournament_id=receipt.tournament_id) if changed else url_for('tournament_dashboard', tournament_id=receipt.tournament_id)
        message = f"{count} fixture{'s' if count != 1 else ''} reset. Set up the fixture to play again." if changed else "This replay reset was already completed."
        if pending:
            message += " Result reset succeeded; archived-file cleanup is queued for retry."
        flash(message, "success")
        return jsonify(message=message, redirect=destination, cleanup_pending=pending, already_reset=not changed)

    protect_registered_routes(app, previous_endpoints)
