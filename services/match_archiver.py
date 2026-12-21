"""
Production-Level Match Archiver (match_archiver.py)
===============================

Comprehensive cricket match archiving system that creates complete match records
including JSON data, commentary text, CSV statistics, HTML webpage, and ZIP packaging.

Features:
- Complete match data preservation
- Multiple output formats (JSON, TXT, CSV, HTML)
- Automatic ZIP packaging
- Robust error handling and validation
- Production-level logging
- Security and performance optimizations
- Offline-compatible HTML generation

Author: Cricket Simulation System
Version: 1.0.0 (Production)
"""

import os
import gc
import ctypes
import json
import csv
import shutil
import re
import tempfile
import logging
from datetime import datetime
from pathlib import Path
from tabulate import tabulate
from tabulate import tabulate
from typing import Dict, List, Any, Optional, Union
import zipfile
from werkzeug.utils import secure_filename

from sqlalchemy import func as sa_func

from database import db
from database.models import Match as DBMatch, MatchScorecard, Team as DBTeam, Player as DBPlayer, TeamProfile as DBTeamProfile, Tournament, MatchPartnership
from utils.exception_tracker import log_exception, log_data_anomaly
from engine.cricket_math import balls_to_overs_str
from engine.batting_activity import stats_have_batting_activity
from engine.bowling_activity import bowling_activity_predicate
from engine.format_catalog import squad_format, balls_per_over
from engine import fc_weather

# ─── Define PROJECT_ROOT so that we can write to /<project_root>/data/… ─────────────────────────────────────
PROJECT_ROOT = Path(__file__).resolve().parents[1]


class MatchArchiverError(Exception):
    """Custom exception for MatchArchiver-specific errors"""
    pass


try:
    _libc = ctypes.CDLL("libc.so.6")
except OSError:
    _libc = None


def _release_memory():
    """Force Python to collect cycles and return freed pages to the OS."""
    gc.collect()
    if _libc is not None:
        _libc.malloc_trim(0)


def _counts_career_not_out(card):
    # Legacy rows contributed not-outs only when they faced a ball. Keep
    # reversal symmetric for those rows; new archives carry explicit markers.
    return not card.is_out and (
        card.did_bat is True or (card.did_bat is None and (card.balls or 0) > 0)
    )


def _career_card_filters(player_id, record_type, exclude_match_id=None):
    """Rows that may set a career high-water mark on the Player row.

    Super-over cards are not real innings/spells, and Hundred matches reuse
    the T20 Player rows without contributing to their career aggregates.
    """
    filters = [
        MatchScorecard.player_id == player_id,
        MatchScorecard.record_type == record_type,
        MatchScorecard.is_super_over.isnot(True),
        sa_func.coalesce(DBMatch.match_format, "") != "Hundred",
    ]
    if exclude_match_id is not None:
        filters.append(MatchScorecard.match_id != exclude_match_id)
    return filters


def _recompute_best_bowling(player, exclude_match_id=None):
    """Set a player's career best bowling from their real spells.

    Every member of the XI gets a bowling row, so unused bowlers' empty 0/0
    rows are excluded; otherwise one would outrank a genuine 0/18. Recomputing
    (rather than comparing against the stored figures) also avoids the 0/0
    column default being mistaken for an unbeatable wicketless best.
    """
    best = db.session.query(
        MatchScorecard.wickets, MatchScorecard.runs_conceded
    ).join(DBMatch, MatchScorecard.match_id == DBMatch.id).filter(
        *_career_card_filters(player.id, "bowling", exclude_match_id),
        bowling_activity_predicate(MatchScorecard),
    ).order_by(
        sa_func.coalesce(MatchScorecard.wickets, 0).desc(),
        sa_func.coalesce(MatchScorecard.runs_conceded, 0).asc(),
    ).first()
    player.best_bowling_wickets = (best.wickets or 0) if best else 0
    player.best_bowling_runs = (best.runs_conceded or 0) if best else 0


def reverse_player_aggregates(scorecards, logger=None):
    """
    Reverse player aggregate (career) stats from old scorecards.

    This must be called BEFORE the scorecards are deleted from the DB,
    otherwise the old stats are lost and career totals become inflated
    on every re-simulation.

    Args:
        scorecards: List of MatchScorecard objects to reverse
        logger: Optional logger instance
    """
    if not scorecards:
        return

    updated_players = set()

    for card in scorecards:
        if card.match and card.match.match_format == "Hundred":
            continue
        player = DBPlayer.query.get(card.player_id)
        if not player:
            continue

        # Decrement matches_played only once per player
        if card.player_id not in updated_players:
            player.matches_played = max(0, player.matches_played - 1)
            updated_players.add(card.player_id)

        # Reverse batting stats
        if card.record_type == "batting":
            player.total_runs = max(0, player.total_runs - (card.runs or 0))
            player.total_balls_faced = max(0, player.total_balls_faced - (card.balls or 0))
            player.total_fours = max(0, player.total_fours - (card.fours or 0))
            player.total_sixes = max(0, player.total_sixes - (card.sixes or 0))

            # Mirror of the forward aggregation: super-over cards never
            # contributed fifties/centuries/not-outs, so don't reverse them.
            if not card.is_super_over:
                if card.runs and card.runs >= 50 and card.runs < 100:
                    player.total_fifties = max(0, player.total_fifties - 1)
                elif card.runs and card.runs >= 100:
                    player.total_centuries = max(0, player.total_centuries - 1)

                if _counts_career_not_out(card):
                    player.not_outs = max(0, player.not_outs - 1)

        # Reverse bowling stats
        if card.record_type == "bowling":
            player.total_wickets = max(0, player.total_wickets - (card.wickets or 0))
            player.total_balls_bowled = max(0, player.total_balls_bowled - (card.balls_bowled or 0))
            player.total_runs_conceded = max(0, player.total_runs_conceded - (card.runs_conceded or 0))
            player.total_maidens = max(0, player.total_maidens - (card.maidens or 0))

            if not card.is_super_over and card.wickets and card.wickets >= 5:
                player.five_wicket_hauls = max(0, player.five_wicket_hauls - 1)

    # Recalculate high-water-mark stats using DB-level aggregation (O(1) per player).
    match_id = scorecards[0].match_id if scorecards else None
    if match_id:
        for player_id in updated_players:
            player = DBPlayer.query.get(player_id)
            if not player:
                continue

            # Highest score — single DB query instead of loading all rows.
            # Super-over rows are excluded: they never set high-water marks.
            best_score = db.session.query(
                sa_func.coalesce(sa_func.max(MatchScorecard.runs), 0)
            ).join(DBMatch, MatchScorecard.match_id == DBMatch.id).filter(
                *_career_card_filters(player_id, "batting", match_id)
            ).scalar()
            player.highest_score = best_score or 0

            _recompute_best_bowling(player, exclude_match_id=match_id)

    if logger:
        logger.info(f"Reversed aggregate stats for {len(updated_players)} players")


class MatchArchiver:
    """
    Production-level cricket match archiver with comprehensive error handling,
    validation, and multi-format output generation.
    """
    
    # Class constants
    REQUIRED_MATCH_FIELDS = ['match_id', 'created_by', 'timestamp', 'team_home', 'team_away']
    MIN_HTML_SIZE = 1000  # Minimum expected HTML size
    MAX_FILE_SIZE = 100 * 1024 * 1024  # 100MB max file size
    SUPPORTED_FORMATS = ['json', 'txt', 'csv', 'html', 'zip']
    
    def __init__(self, match_data: Dict[str, Any], match_instance: Any):
        """
        Initialize MatchArchiver with match data and instance.
        
        Args:
            match_data: Dictionary containing match metadata
            match_instance: Match object with game state and statistics
            
        Raises:
            MatchArchiverError: If required data is missing or invalid
        """
        self.logger = logging.getLogger(__name__)
        self.match_data = self._validate_match_data(match_data)
        self.match = match_instance
        from engine.format_config import resolve_scheduled_overs, format_label
        self.match_data["scheduled_overs"] = resolve_scheduled_overs(
            self.match_data.get("match_format", "T20"), self.match_data.get("scheduled_overs"))
        self.format_label = format_label(self.match_data.get("match_format", "T20"), self.match_data["scheduled_overs"])
        if self.match_data.get("match_format") != "FC":
            effective_overs = (
                int(self.match.overs)
                if getattr(self.match, "rain_affected", False) and getattr(self.match, "overs", None)
                else self.match_data.get("overs")
            )
            if not effective_overs or effective_overs > self.match_data["scheduled_overs"]:
                effective_overs = self.match_data["scheduled_overs"]
            self.match_data["overs"] = int(effective_overs)

        if not self.match_data.get("format_metadata"):
            if getattr(self.match, "is_hundred", False) and hasattr(self.match, "hundred_archive_metadata"):
                self.match_data["format_metadata"] = self.match.hundred_archive_metadata()
            elif (
                self.match_data.get("match_format") != "FC"
                and getattr(self.match, "rain_affected", False)
                and getattr(self.match, "match_status", None) != "no_result"
                and getattr(self.match, "target", None)
                and hasattr(self.match, "rain_nrr_metadata")
            ):
                self.match_data["format_metadata"] = self.match.rain_nrr_metadata()
        
        # Extract core identifiers
        self.match_id = self.match_data.get('match_id')
        self.username = self.match_data.get('created_by')
        self.timestamp = self.match_data.get('timestamp')
        
        # Extract and validate team names
        self.team_home = self._extract_team_name(self.match_data.get('team_home', ''))
        self.team_away = self._extract_team_name(self.match_data.get('team_away', ''))
        
        if not self.team_home or not self.team_away:
            raise MatchArchiverError("Invalid team names in match data")
        
        # Match format tag for embedding in filename
        raw_fmt = str(self.match_data.get("match_format") or "T20").strip()
        self.format_tag = re.sub(r'[^\w]', '', raw_fmt) or "T20"

        # Generate standardized names
        self.folder_name = self._generate_folder_name()
        self.archive_path = Path("data") / self.folder_name
        
        # Generate all file names
        self.filenames = self._generate_filenames()
        
        # Initialize tracking
        self.created_files = []
        self.temp_files = []
        self._milestones = []  # Populated after save_to_database
        
        self.logger.info(f"MatchArchiver initialized for {self.team_home} vs {self.team_away} (ID: {self.match_id})")



    def _include_scorecard_images(self):
        """Include every scorecard image uploaded for this match.

        New uploads are isolated under a per-user directory. The flat root is
        also scanned for backwards compatibility with images created before
        user isolation was added.
        """
        temp_root = PROJECT_ROOT / "data" / "temp_scorecard_images"
        user_dir = temp_root / secure_filename(str(self.username))
        source_dirs = (user_dir, temp_root)
        allowed_suffixes = {".png", ".jpg", ".webp"}
        match_prefix = f"{self.match_id}_"
        copied_names = set()
        created_names = {Path(path).name for path in self.created_files}

        for source_dir in source_dirs:
            if not source_dir.exists():
                continue
            for source_path in sorted(source_dir.glob(f"{self.match_id}_*")):
                if not source_path.is_file() or source_path.suffix.lower() not in allowed_suffixes:
                    continue

                label = source_path.stem[len(match_prefix):]
                if not label or not re.fullmatch(r"[A-Za-z0-9_-]+", label):
                    self.logger.warning("Skipping unsafe scorecard image name: %s", source_path.name)
                    continue

                dest_name = (
                    f"{self.team_home}_vs_{self.team_away}_{label}"
                    f"{source_path.suffix.lower()}"
                )
                if dest_name in copied_names:
                    continue
                copied_names.add(dest_name)

                dest_path = self.archive_path / dest_name
                shutil.copy2(source_path, dest_path)
                # A final browser-side capture may replace the provisional
                # copy restored from the server-created archive. Keep one ZIP
                # entry for the name while allowing the newer file to win.
                if dest_name not in created_names:
                    self.created_files.append(dest_path)
                    created_names.add(dest_name)
                self.logger.debug("Added scorecard image: %s", dest_path.name)

    def _restore_scorecard_images_from_existing_archive(self):
        """Carry scorecard images forward when finalizing an existing ZIP.

        The engine creates a durable archive as soon as a match ends. The
        browser then uploads the final scorecard and requests the downloadable
        archive. That second pass must retain interval/innings images already
        sealed into the first ZIP, because their temporary upload files have
        correctly been cleaned up by then.
        """
        zip_path = PROJECT_ROOT / "data" / self.filenames["zip"]
        if not zip_path.is_file() or not zipfile.is_zipfile(zip_path):
            return

        allowed_suffixes = {".png", ".jpg", ".webp"}
        restored_names = {Path(path).name for path in self.created_files}

        try:
            with zipfile.ZipFile(zip_path, "r") as existing_zip:
                for member in existing_zip.infolist():
                    member_name = Path(member.filename)
                    safe_name = member_name.name
                    if (
                        member.is_dir()
                        or member.filename != safe_name
                        or member_name.suffix.lower() not in allowed_suffixes
                        or ("scorecard" not in member_name.stem.lower()
                            and not member_name.stem.lower().endswith("_prematch_presentation"))
                        or member.file_size > self.MAX_FILE_SIZE
                    ):
                        continue

                    dest_path = self.archive_path / safe_name
                    with existing_zip.open(member, "r") as source, dest_path.open("wb") as destination:
                        shutil.copyfileobj(source, destination)
                    if safe_name not in restored_names:
                        self.created_files.append(dest_path)
                        restored_names.add(safe_name)
                    self.logger.debug("Restored scorecard image from existing ZIP: %s", safe_name)
        except (OSError, zipfile.BadZipFile) as exc:
            # A stale/corrupt prior ZIP must not prevent creation of a fresh
            # archive; normal validation below will cover the new output.
            self.logger.warning("Could not restore scorecard images from %s: %s", zip_path, exc)


    def _validate_match_data(self, match_data: Dict[str, Any]) -> Dict[str, Any]:
        """Validate match data contains required fields"""
        if not isinstance(match_data, dict):
            raise MatchArchiverError("Match data must be a dictionary")
        
        missing_fields = [field for field in self.REQUIRED_MATCH_FIELDS if not match_data.get(field)]
        if missing_fields:
            raise MatchArchiverError(f"Missing required match data fields: {missing_fields}")
        
        return match_data

    def _extract_team_name(self, team_identifier: str) -> str:
        """Extract clean team name from team identifier"""
        if not team_identifier:
            return ""
        return team_identifier.split('_')[0]

    def _generate_folder_name(self) -> str:
        """Generate standardized folder name for the archive"""
        # Sanitize components
        safe_home = re.sub(r'[^\w]', '', self.team_home)
        safe_away = re.sub(r'[^\w]', '', self.team_away)
        safe_username = re.sub(r'[^\w@.]', '', self.username)
        safe_timestamp = re.sub(r'[^\w]', '', self.timestamp)
        
        return f"playing_{safe_home}_vs_{safe_away}_{safe_username}_{safe_timestamp}_fmt-{self.format_tag}"

    def _generate_filenames(self) -> Dict[str, str]:
        """Generate all required filenames with consistent naming"""
        base_name = f"playing_{self.team_home}_vs_{self.team_away}_{self.username}_{self.timestamp}"
        
        return {
            'json': f"{base_name}.json",
            'txt': f"{base_name}.txt",
            'html': f"{base_name}.html",
            'zip': f"{self.folder_name}.zip"
        }

    def create_archive(self,
                  original_json_path: str,
                  commentary_log: List[str],
                  html_content: Optional[str] = None,
                  commentary_raw_html: Optional[str] = None,
                  cleanup_temp: bool = True) -> bool:
        """
        Create complete match archive with all formats and ZIP packaging.

        Args:
            original_json_path: Path to original match JSON file
            commentary_log: List of commentary entries (used for TXT file)
            html_content: Unused legacy parameter, kept for compatibility
            commentary_raw_html: Raw innerHTML of #commentary-log (used for HTML file)
            cleanup_temp: Whether to clean up temporary files (default: True)

        Returns:
            bool: True if archive creation successful, False otherwise
        """
        try:
            self.logger.info(f"Starting archive creation for match {self.match_id}")
            
            # Create archive directory
            self._create_archive_directory()

            # If this is the browser's finalization pass, preserve the cards
            # already captured by the engine's durable completion archive.
            self._restore_scorecard_images_from_existing_archive()
            
            # Create all individual files
            self._copy_json_file(original_json_path)
            self._create_commentary_text_file(commentary_log)
            self._create_all_csv_files()
            

            
            self._include_scorecard_images()
            
            self._create_html_file(commentary_log, commentary_raw_html)
            
            # Create ZIP archive
            zip_path = self._create_zip_archive()
            
            # Validate final archive
            if not self._validate_archive(zip_path):
                raise MatchArchiverError("Archive validation failed")
            
            # Cleanup if requested
            if cleanup_temp:
                self._cleanup_temporary_files()
            
            # Save to Database — skipped for tournament matches; the tournament
            # completion handler in app.py owns that transaction (fixture link
            # + standings must be atomic with the DBMatch row).
            is_tournament = bool(self.match_data.get("tournament_id"))
            if is_tournament:
                self.logger.info(
                    f"[Archive] Match {self.match_id} is a tournament match; "
                    f"DB write deferred to tournament completion handler."
                )
            else:
                db_saved = self._save_to_database()
                if not db_saved:
                    raise MatchArchiverError(
                        f"Failed to save match {self.match_id} to database"
                    )
                self.logger.info(f"Match {self.match_id} saved to database")

            archive_size = os.path.getsize(zip_path)
            self.logger.info(f"Archive creation completed successfully: {zip_path} ({archive_size:,} bytes)")

            # Break cycles: clear the large engine objects so Python's reference
            # counter can free them immediately without waiting for the cyclic GC.
            self.match = None
            self.match_data = None
            _release_memory()

            return True

        except Exception as e:
            log_exception(e)
            self.logger.error(f"Archive creation failed: {e}", exc_info=True)
            self._cleanup_on_error()
            self.match = None
            self.match_data = None
            _release_memory()
            return False



    def _create_archive_directory(self) -> None:
        """Create archive directory with proper permissions"""
        try:
            self.archive_path.mkdir(parents=True, exist_ok=True)
            
            # Verify directory is writable
            test_file = self.archive_path / ".test_write"
            test_file.touch()
            test_file.unlink()
            
            self.logger.debug(f"Archive directory created: {self.archive_path}")
            
        except Exception as e:
            log_exception(e)
            raise MatchArchiverError(f"Failed to create archive directory: {e}")

    def _resolve_toss_winner_id(self, home_team, away_team) -> int:
        """
        Resolve toss winner team ID from match data.
        
        Args:
            home_team: Home team database object
            away_team: Away team database object
        
        Returns:
            int: Team ID of toss winner, or None
        """
        toss_winner = self.match_data.get('toss_winner')
        if not toss_winner:
            return None
        
        # Match against team short codes
        if toss_winner == home_team.short_code:
            return home_team.id
        elif toss_winner == away_team.short_code:
            return away_team.id
        
        return None
    
    def _count_wicket_types_for_bowler(self, bowler_name: str, batting_stats: dict) -> dict:
        """
        Count different types of wickets taken by a bowler.
        
        Args:
            bowler_name: Name of the bowler
            batting_stats: Dictionary of batting statistics
        
        Returns:
            dict: Count of each wicket type
        """
        wicket_counts = {
            'bowled': 0,
            'caught': 0,
            'lbw': 0,
            'stumped': 0,
            'run out': 0,
            'hit wicket': 0
        }
        
        for player_stats in batting_stats.values():
            wicket_type = player_stats.get('wicket_type', '').lower()
            bowler_out = player_stats.get('bowler_out', '')
            
            # Only count if this bowler took the wicket
            if bowler_out != bowler_name:
                continue
            
            if 'bowled' in wicket_type:
                wicket_counts['bowled'] += 1
            elif 'caught' in wicket_type or 'c ' in wicket_type:
                wicket_counts['caught'] += 1
            elif 'lbw' in wicket_type:
                wicket_counts['lbw'] += 1
            elif 'stumped' in wicket_type or 'st ' in wicket_type:
                wicket_counts['stumped'] += 1
            elif 'run out' in wicket_type:
                wicket_counts['run out'] += 1
            elif 'hit wicket' in wicket_type:
                wicket_counts['hit wicket'] += 1
        
        return wicket_counts

    def _save_fielding_stats(self, batting_stats: dict, fielding_team_id: int, innings_number: int) -> None:
        """
        Save fielding statistics (catches, run outs) for the fielding team.
        Analyzes batting dismissals to attribute fielding contributions.
        
        Args:
            batting_stats: Dictionary of batting statistics for the innings
            fielding_team_id: ID of the fielding team
            innings_number: 1 or 2
        """
        if not batting_stats:
            return
        
        # Track fielding contributions by player name
        fielding_contributions = {}
        
        def _ensure(name):
            if name not in fielding_contributions:
                fielding_contributions[name] = {'catches': 0, 'run_outs': 0, 'stumpings': 0}
            return fielding_contributions[name]

        for player_stats in batting_stats.values():
            wicket_type = player_stats.get('wicket_type', '').lower()
            fielder_name = player_stats.get('fielder_out', '').strip()

            if not wicket_type or not fielder_name:
                continue

            # Stumpings must be checked before catches: "stumped" never contains
            # "caught"/"c ", but keep the order explicit for safety.
            if 'stumped' in wicket_type or wicket_type.startswith('st '):
                _ensure(fielder_name)['stumpings'] += 1
            elif 'caught' in wicket_type or 'c ' in wicket_type:
                _ensure(fielder_name)['catches'] += 1
            elif 'run out' in wicket_type:
                _ensure(fielder_name)['run_outs'] += 1
        
        # Save to database - update existing batting/bowling records or create new fielding records
        _fmt = self.match_data.get('match_format', 'T20')
        for fielder_name, contributions in fielding_contributions.items():
            # Find the fielder via format profile; fall back to team-wide lookup
            fielder = None
            _fld_profile = DBTeamProfile.query.filter_by(
                team_id=fielding_team_id, format_type=squad_format(_fmt)
            ).first()
            if _fld_profile:
                fielder = DBPlayer.query.filter_by(
                    name=fielder_name, profile_id=_fld_profile.id
                ).first()
            if not fielder and _fmt != 'T10':
                # Legacy fallback: only accept unassigned (pre-migration) rows.
                # Falling back to any team-wide match would bind this match's
                # fielding stats to a Player row in a *different* format profile.
                fielder = DBPlayer.query.filter_by(
                    name=fielder_name, team_id=fielding_team_id, profile_id=None
                ).first()
            if not fielder:
                self.logger.warning(f"Fielder {fielder_name} not found in team {fielding_team_id} for format {_fmt}")
                continue
            
            # Try to find existing scorecard entry (batting or bowling) for this player
            existing_card = MatchScorecard.query.filter_by(
                match_id=self.match_id,
                player_id=fielder.id,
                innings_number=innings_number
            ).first()
            
            if existing_card:
                # Update existing record with fielding stats
                existing_card.catches = (existing_card.catches or 0) + contributions['catches']
                existing_card.run_outs = (existing_card.run_outs or 0) + contributions['run_outs']
                existing_card.stumpings = (existing_card.stumpings or 0) + contributions['stumpings']
                self.logger.debug(f"Updated fielding stats for {fielder_name}: {contributions}")
            else:
                # Create new fielding-only record
                fielding_card = MatchScorecard(
                    match_id=self.match_id,
                    player_id=fielder.id,
                    team_id=fielding_team_id,
                    innings_number=innings_number,
                    record_type="fielding",
                    catches=contributions['catches'],
                    run_outs=contributions['run_outs'],
                    stumpings=contributions['stumpings'],
                )
                db.session.add(fielding_card)
                self.logger.debug(f"Created fielding record for {fielder_name}: {contributions}")

    def _build_innings_plan(self, home_team=None, away_team=None) -> List[Dict[str, Any]]:
        """
        Chronological list of every real innings in this match, each with
        batting/bowling team identity + stats + partnerships.

        T20/ListA: always exactly 2 entries (fixed by format).
        FC: 2-4 entries sourced from Match.fc_innings_stats/fc_innings_totals/
        fc_innings_partnerships — a side can bat twice (follow-on or a
        normal 2nd innings), so batting_team_id can repeat across entries.

        home_team/away_team (DB Team rows) are optional: callers that only
        need names (TXT/CSV export, which runs before the DB save resolves
        these) can omit them and get batting_team_id/bowling_team_id as None.
        """
        is_fc = bool(getattr(self.match, "is_fc", False))
        side_to_team = {"home": home_team, "away": away_team}
        side_to_name = {"home": self.team_home, "away": self.team_away}

        def _team_id(side):
            team = side_to_team[side]
            return team.id if team is not None else None

        if is_fc:
            fc_partnerships = getattr(self.match, "fc_innings_partnerships", {}) or {}
            fc_totals = getattr(self.match, "fc_innings_totals", {}) or {}
            plan = []
            for stats_entry in self.match.fc_innings_stats:
                n = stats_entry["innings_number"]
                bat_side = stats_entry["batting_side"]
                bowl_side = stats_entry["bowling_side"]
                totals = fc_totals.get(n, {})
                plan.append({
                    "innings_number": n,
                    "batting_team_id": _team_id(bat_side),
                    "bowling_team_id": _team_id(bowl_side),
                    "batting_team_name": side_to_name[bat_side],
                    "bowling_team_name": side_to_name[bowl_side],
                    "batting_stats": stats_entry["batting_stats"],
                    "bowling_stats": stats_entry["bowling_stats"],
                    "partnerships": fc_partnerships.get(n, []),
                    "score": totals.get("score", 0),
                    "wickets": totals.get("wickets", 0),
                    "overs_str": totals.get("overs_str") or "0.0",
                })
            return plan

        first_bat_name = self.match.first_batting_team_name
        if first_bat_name == self.match.match_data["team_home"].split('_')[0]:
            order = ["home", "away"]
        else:
            order = ["away", "home"]
        stats_pairs = [
            (self.match.first_innings_batting_stats, self.match.first_innings_bowling_stats,
             self.match.first_innings_partnerships),
            (self.match.second_innings_batting_stats, self.match.second_innings_bowling_stats,
             self.match.second_innings_partnerships),
        ]
        plan = []
        for idx, side in enumerate(order):
            # Non-FC matches always have exactly two sides, so the bowling
            # side for innings N is simply "whichever side isn't batting".
            bowl_side = order[1 - idx]
            batting_stats, bowling_stats, partnerships = stats_pairs[idx]
            plan.append({
                "innings_number": idx + 1,
                "batting_team_id": _team_id(side),
                "bowling_team_id": _team_id(bowl_side),
                "batting_team_name": side_to_name[side],
                "bowling_team_name": side_to_name[bowl_side],
                "batting_stats": batting_stats,
                "bowling_stats": bowling_stats,
                "partnerships": partnerships,
            })
        return plan

    def _save_to_database(self) -> bool:
        """Save match results and stats to SQLite database"""
        try:
            if self.match_data.get('tournament_id'):
                from utils.fixture_replay import lock_tournament, is_voided
                lock_tournament(int(self.match_data['tournament_id']))
                if is_voided(self.match_id):
                    db.session.rollback()
                    self.logger.info("Refusing to archive invalidated match %s", self.match_id)
                    return False
            home_team = None
            away_team = None
            db_match = DBMatch.query.get(self.match_id)

            if db_match:
                # Use existing match record to identify teams (More robust)
                home_team = DBTeam.query.get(db_match.home_team_id)
                away_team = DBTeam.query.get(db_match.away_team_id)
                self.logger.info(f"Resolved teams from existing DBMatch: {home_team.name} vs {away_team.name}")
            
            if not home_team or not away_team:
                # Fallback to string parsing
                try:
                    # Try splitting by first underscore (standard format expectation: CODE_email)
                    if '_' in self.match_data['team_home']:
                        h_parts = self.match_data['team_home'].split('_', 1)
                        h_code, h_user = h_parts[0], h_parts[1]
                        home_team = DBTeam.query.filter_by(short_code=h_code, user_id=h_user).first()
                    
                    if '_' in self.match_data['team_away']:
                        a_parts = self.match_data['team_away'].split('_', 1)
                        a_code, a_user = a_parts[0], a_parts[1]
                        away_team = DBTeam.query.filter_by(short_code=a_code, user_id=a_user).first()

                except Exception as parse_err:
                     log_exception(parse_err)
                     self.logger.warning(f"Team string parsing failed: {parse_err}")

            if not home_team or not away_team:
                self.logger.error(f"Could not resolve teams for DB save. Match ID: {self.match_id}")
                return False

            # Winner/margin/status are structured outputs set directly by the
            # engine at the moment the outcome was decided (see Match._set_outcome)
            # instead of being re-parsed here from the result prose.
            winner_is_home = getattr(self.match, 'winner_is_home', None)
            winner_team = None
            if winner_is_home is True:
                winner_team = home_team
            elif winner_is_home is False:
                winner_team = away_team

            margin_type = getattr(self.match, 'margin_type', None)
            margin_value = getattr(self.match, 'margin_value', None)
            match_status = getattr(self.match, 'match_status', None)
            fc_weather_summary = self._fc_weather_totals()

            # Resolve toss winner
            toss_winner_id = self._resolve_toss_winner_id(home_team, away_team)

            # 2. Check for Existing Match Record
            db_match = DBMatch.query.get(self.match_id)
            
            if db_match:
                self.logger.info(f"Match {self.match_id} already exists in DB. Updating record.")
                # Update existing fields
                db_match.user_id = self.username
                db_match.home_team_id = home_team.id
                db_match.away_team_id = away_team.id
                db_match.winner_team_id = winner_team.id if winner_team else None
                db_match.stadium_id = self.match_data.get('stadium_id')
                db_match.stadium_revision = self.match_data.get('stadium_revision')
                db_match.conditions_model_version = self.match_data.get('conditions_model_version', 'legacy')
                db_match.conditions_snapshot = self.match_data.get('conditions_snapshot')
                db_match.venue = self.match_data.get('stadium')
                db_match.pitch_type = self.match_data.get('pitch')
                db_match.date = datetime.utcnow()
                db_match.result_description = self.match.result
                db_match.match_json_path = self.filenames['json']
                
                # NEW: Margin of victory
                db_match.margin_type = margin_type
                db_match.margin_value = margin_value
                db_match.match_status = match_status

                # NEW: Toss information
                db_match.toss_winner_team_id = toss_winner_id
                db_match.toss_decision = self.match_data.get('toss_decision')
                
                # NEW: Match format
                db_match.match_format = self.match_data.get('match_format', 'T20')
                db_match.format_metadata = self.match_data.get('format_metadata')
                db_match.scheduled_overs = self.match_data.get('scheduled_overs')
                db_match.overs_per_side = self.match_data.get('overs', 20)
                db_match.is_day_night = bool(self.match_data.get('is_day_night', False))
                db_match.weather_forecast = self.match_data.get('weather_forecast', 'clear')
                db_match.weather_affected = bool(
                    fc_weather_summary and fc_weather_summary['affected'])
                db_match.weather_minutes_lost = (
                    fc_weather_summary['net_lost_minutes'] if fc_weather_summary else 0)
                db_match.weather_overs_lost = (
                    fc_weather_summary['overs_lost'] if fc_weather_summary else 0)

                # First-Class (FC) match length + follow-on outcome
                if getattr(self.match, 'is_fc', False):
                    db_match.days = getattr(self.match.fmt, 'days', None)
                    db_match.follow_on_enforced = getattr(self.match, 'follow_on_enforced', None)

                # Bug Fix B4: Reverse old aggregate stats before deletion to prevent double-counting
                # Wrap in a savepoint so reversal + deletion is atomic — if a player
                # was deleted between saves the partial reversal is rolled back cleanly.
                nested = db.session.begin_nested()
                try:
                    old_scorecards = MatchScorecard.query.filter_by(match_id=self.match_id).all()
                    self._reverse_player_aggregates(old_scorecards)
                    # Clear existing scorecards to avoid duplication/stale data
                    MatchScorecard.query.filter_by(match_id=self.match_id).delete()
                    # Clear existing partnerships
                    MatchPartnership.query.filter_by(match_id=self.match_id).delete()
                    nested.commit()
                except Exception as rev_err:
                    log_exception(rev_err)
                    nested.rollback()
                    self.logger.warning(
                        f"Aggregate reversal failed (match {self.match_id}), "
                        f"falling back to full delete: {rev_err}"
                    )
                    # Scorecards may not have been deleted yet — ensure cleanup
                    MatchScorecard.query.filter_by(match_id=self.match_id).delete()
                    MatchPartnership.query.filter_by(match_id=self.match_id).delete()
            else:
                self.logger.info(f"Creating new DB record for Match {self.match_id}")
                db_match = DBMatch(
                    id=self.match_id,
                    user_id=self.username,
                    home_team_id=home_team.id,
                    away_team_id=away_team.id,
                    winner_team_id=winner_team.id if winner_team else None,
                    stadium_id=self.match_data.get('stadium_id'),
                    stadium_revision=self.match_data.get('stadium_revision'),
                    conditions_model_version=self.match_data.get('conditions_model_version', 'legacy'),
                    conditions_snapshot=self.match_data.get('conditions_snapshot'),
                    venue=self.match_data.get('stadium'),
                    pitch_type=self.match_data.get('pitch'),
                    date=datetime.utcnow(),
                    result_description=self.match.result,
                    match_json_path=self.filenames['json'],
                    # NEW: Margin of victory
                    margin_type=margin_type,
                    margin_value=margin_value,
                    match_status=match_status,
                    # NEW: Toss information
                    toss_winner_team_id=toss_winner_id,
                    toss_decision=self.match_data.get('toss_decision'),
                    # NEW: Match format
                    format_metadata=self.match_data.get('format_metadata'),
                    match_format=self.match_data.get('match_format', 'T20'),
                    scheduled_overs=self.match_data.get('scheduled_overs'),
                    overs_per_side=self.match_data.get('overs', 20),
                    is_day_night=bool(self.match_data.get('is_day_night', False)),
                    weather_forecast=self.match_data.get('weather_forecast', 'clear'),
                    weather_affected=bool(
                        fc_weather_summary and fc_weather_summary['affected']),
                    weather_minutes_lost=(
                        fc_weather_summary['net_lost_minutes'] if fc_weather_summary else 0),
                    weather_overs_lost=(
                        fc_weather_summary['overs_lost'] if fc_weather_summary else 0),
                    # First-Class (FC) match length + follow-on outcome
                    days=(getattr(self.match.fmt, 'days', None) if getattr(self.match, 'is_fc', False) else None),
                    follow_on_enforced=(getattr(self.match, 'follow_on_enforced', None) if getattr(self.match, 'is_fc', False) else None),
                )
                db.session.add(db_match)

            is_fc = bool(getattr(self.match, 'is_fc', False))

            # Helper to calculate overs from legal deliveries bowled in the innings.
            # Prefer bowling stats (balls_bowled) because batting balls can include
            # no-ball deliveries and inflate overs (e.g., 20.1 in a 20-over innings).
            ops_cap = int(self.match_data.get('overs', 20) or 20)
            archive_match_id = self.match_id
            archive_tournament_id = self.match_data.get('tournament_id')

            def calc_overs(batting_stats, bowling_stats, innings_label="?"):
                legal_balls = sum(
                    int(b.get('balls_bowled', 0) or 0)
                    for b in (bowling_stats or {}).values()
                )
                source = "bowling"
                if legal_balls <= 0:
                    legal_balls = sum(
                        int(p.get('balls', 0) or 0)
                        for p in (batting_stats or {}).values()
                    )
                    source = "batting_fallback"
                if legal_balls > ops_cap * balls_per_over(self.match_data.get('match_format')):
                    try:
                        from utils.exception_tracker import log_data_anomaly
                        log_data_anomaly(
                            "OversExceedQuota",
                            f"innings {innings_label} reported {legal_balls} legal balls "
                            f"in a {ops_cap}-over match (capped to {ops_cap * balls_per_over(self.match_data.get('match_format'))})",
                            payload={
                                "match_id": archive_match_id,
                                "tournament_id": archive_tournament_id,
                                "innings": innings_label,
                                "raw_balls": legal_balls,
                                "overs_per_side": ops_cap,
                                "balls_source": source,
                                "writer": "match_archiver.calc_overs",
                            },
                        )
                    except Exception:
                        pass
                    legal_balls = ops_cap * balls_per_over(self.match_data.get('match_format'))
                return balls_to_overs_str(legal_balls, balls_per_over(self.match_data.get("match_format")))

            innings_plan = self._build_innings_plan(home_team, away_team)

            # Each team's chronological batting occurrences map onto the DB
            # row's fixed slots: 1st appearance -> the base score/wickets/overs
            # columns, 2nd appearance (FC only, follow-on or a normal 2nd
            # innings) -> the *_innings2 columns.
            team_bat_occurrence = {}
            for entry in innings_plan:
                tid = entry["batting_team_id"]
                team_bat_occurrence[tid] = team_bat_occurrence.get(tid, 0) + 1
                occurrence = team_bat_occurrence[tid]

                if is_fc:
                    score = entry["score"]
                    wkts = entry["wickets"]
                    overs_str = entry["overs_str"]
                elif entry["innings_number"] == 1:
                    score = self.match.first_innings_score
                    wkts = sum(1 for p in entry["batting_stats"].values() if p.get('wicket_type'))
                    overs_str = calc_overs(entry["batting_stats"], entry["bowling_stats"], innings_label="1")
                else:
                    score = self.match.score
                    wkts = self.match.wickets
                    overs_str = calc_overs(entry["batting_stats"], entry["bowling_stats"], innings_label="2")

                is_home = (tid == home_team.id)
                if occurrence == 1:
                    if is_home:
                        db_match.home_team_score, db_match.home_team_wickets, db_match.home_team_overs = score, wkts, overs_str
                    else:
                        db_match.away_team_score, db_match.away_team_wickets, db_match.away_team_overs = score, wkts, overs_str
                else:
                    # occurrence == 2: FC-only, a side batting a second time.
                    if is_home:
                        db_match.home_team_score_innings2 = score
                        db_match.home_team_wickets_innings2 = wkts
                        db_match.home_team_overs_innings2 = overs_str
                    else:
                        db_match.away_team_score_innings2 = score
                        db_match.away_team_wickets_innings2 = wkts
                        db_match.away_team_overs_innings2 = overs_str

            db.session.flush()

            # 3. Ensure tournament_id is set (standings update is handled
            #    by the tournament completion handler in app.py to avoid
            #    double-application)
            if self.match_data.get('tournament_id'):
                tournament_id = self.match_data.get('tournament_id')
                tournament = db.session.get(Tournament, tournament_id)
                if tournament and tournament.user_id == db_match.user_id:
                    db_match.tournament_id = tournament_id

            # 4. Save Scorecards
            _match_format = self.match_data.get('match_format', 'T20')

            def _lookup_player(p_name, team_id, player_id=None):
                """Resolve player, preferring the id carried through the engine's
                player dicts (set at match-setup time from DBPlayer.id) when
                present, since it can't collide the way a name can. Falls back
                to the name/profile lookup for older matches or hand-built
                fixtures that never had an id attached.
                """
                if player_id:
                    player = DBPlayer.query.get(player_id)
                    if (player and player.team_id == team_id and
                            (_match_format not in ('T10', 'Hundred') or
                             (player.profile is not None and player.profile.format_type == squad_format(_match_format)))):
                        return player
                    # id present but stale/mismatched (e.g. player moved teams,
                    # or a spoofed/garbage value) — fall through to name lookup.

                # Resolve player via format profile; only fall back to team-wide
                # lookup for genuinely legacy (profile_id IS NULL) rows.
                #
                # Post-migration, every player belongs to a profile. Falling back
                # to any team-wide match would risk attaching this match's stats
                # to a player row in a *different* format profile.
                profile = DBTeamProfile.query.filter_by(
                    team_id=team_id, format_type=squad_format(_match_format)
                ).first()
                if profile:
                    player = DBPlayer.query.filter_by(
                        name=p_name, profile_id=profile.id
                    ).first()
                    if player:
                        return player
                # Legacy fallback: only accept an unassigned (pre-migration) row.
                if _match_format in ('T10', 'Hundred'):
                    return None
                return DBPlayer.query.filter_by(
                    name=p_name, team_id=team_id, profile_id=None
                ).first()

            def save_stats(stats_dict, team_id, innings_number, record_type, batting_stats=None):
                if not stats_dict:
                    return
                for position, (p_name, s) in enumerate(stats_dict.items(), start=1):
                    # Find player ID (id-preferred, profile-aware name fallback)
                    player = _lookup_player(p_name, team_id, player_id=s.get("id"))
                    if not player:
                        self.logger.warning(
                            "Scorecard skipped: player '%s' (id=%s) not found for team_id=%s "
                            "(match_id=%s, format=%s, innings=%s, record_type=%s). "
                            "Stats for this player will not be archived.",
                            p_name, s.get("id"), team_id, self.match_id, _match_format,
                            innings_number, record_type,
                        )
                        log_data_anomaly(
                            "ScorecardPlayerLookupMiss",
                            f"Scorecard skipped: player '{p_name}' (id={s.get('id')}) not found "
                            f"for team_id={team_id}",
                            payload={
                                "match_id": self.match_id, "player_name": p_name,
                                "player_id": s.get("id"), "team_id": team_id,
                                "innings_number": innings_number, "record_type": record_type,
                            },
                        )
                        self._stats_incomplete = True
                        continue

                    card = MatchScorecard.query.filter_by(
                        match_id=self.match_id,
                        player_id=player.id,
                        innings_number=innings_number,
                        record_type=record_type
                    ).first()
                    if not card:
                        card = MatchScorecard(
                            match_id=self.match_id,
                            player_id=player.id,
                            team_id=team_id,
                            innings_number=innings_number,
                            record_type=record_type
                        )
                        db.session.add(card)
                    else:
                        card.team_id = team_id
                        card.innings_number = innings_number
                        card.record_type = record_type
                    card.position = position
                    
                    if record_type == "batting":
                        # Preserve unknown legacy all-zero rows rather than
                        # guessing that every initialized player batted.
                        participated = stats_have_batting_activity(s)
                        card.did_bat = participated if (
                            s.get("did_bat") is not None or participated
                        ) else None
                        card.runs = s.get('runs', 0)
                        card.balls = s.get('balls', 0)
                        card.fours = s.get('fours', 0)
                        card.sixes = s.get('sixes', 0)
                        card.is_out = bool(s.get('wicket_type'))
                        card.wicket_type = s.get('wicket_type')
                        # New fields for detailed scorecard
                        card.wicket_taker_name = s.get('bowler_out')
                        card.fielder_name = s.get('fielder_out')
                        
                        # NEW: Detailed batting stats
                        card.ones = s.get('ones', 0)
                        card.twos = s.get('twos', 0)
                        card.threes = s.get('threes', 0)
                        card.dot_balls = s.get('dots', 0)
                        card.strike_rate = (s['runs'] * 100.0 / s['balls']) if s.get('balls', 0) > 0 else 0.0
                        card.batting_position = position
                    else:
                        card.balls_bowled = s.get('balls_bowled', 0)
                        card.overs = balls_to_overs_str(card.balls_bowled, balls_per_over(_match_format))
                        card.runs_conceded = s.get('runs', 0)
                        card.wickets = s.get('wickets', 0)
                        card.maidens = s.get('maidens', 0)
                        card.wides = s.get('wides', 0)
                        card.noballs = s.get('noballs', 0)
                        card.byes = s.get('byes', 0)
                        card.leg_byes = s.get('legbyes', 0)


                        # NEW: Detailed bowling stats
                        card.dot_balls_bowled = s.get('dots', 0)
                        
                        # Count wicket types for this bowler (only if batting_stats provided)
                        if batting_stats:
                            wicket_counts = self._count_wicket_types_for_bowler(p_name, batting_stats)
                            card.wickets_bowled = wicket_counts.get('bowled', 0)
                            card.wickets_caught = wicket_counts.get('caught', 0)
                            card.wickets_lbw = wicket_counts.get('lbw', 0)
                            card.wickets_stumped = wicket_counts.get('stumped', 0)
                            card.wickets_run_out = wicket_counts.get('run out', 0)
                            card.wickets_hit_wicket = wicket_counts.get('hit wicket', 0)

            for entry in innings_plan:
                save_stats(entry["batting_stats"], entry["batting_team_id"], entry["innings_number"], "batting")
                save_stats(entry["bowling_stats"], entry["bowling_team_id"], entry["innings_number"], "bowling", entry["batting_stats"])

                # NEW: Save fielding stats for the bowling/fielding team
                self._save_fielding_stats(entry["batting_stats"], entry["bowling_team_id"], entry["innings_number"])

            # Super Over stats → dedicated scorecard rows at innings_number = 3.
            # Writing them as real rows means the SAME forward aggregation (below)
            # AND reverse aggregation (reverse_player_aggregates, on re-sim) that
            # handle innings 1/2 also count and un-count super-over runs/wickets
            # toward career totals — no separate, drift-prone code path. The
            # scoreboard view skips innings_number > 2, so these never render as a
            # phantom innings. Empty for non-super-over matches (no-op).
            #
            # The aggregate loop below reads this match's persisted rows (it
            # flushes + re-queries by match_id), so it no longer matters whether
            # these cards are still pending in db.session.new. The two-phase
            # write (resolve all players first, then add every card) is kept
            # purely as a tidy structure; correctness no longer depends on
            # avoiding interleaved queries. Re-sim deletes prior scorecards, so
            # an always-insert here is safe.
            so_bat = getattr(self.match, "super_over_career_batting", None) or {}
            so_bowl = getattr(self.match, "super_over_career_bowling", None) or {}
            _so_specs = [
                (so_bat.get("home"), home_team.id, "batting"),
                (so_bat.get("away"), away_team.id, "batting"),
                (so_bowl.get("home"), home_team.id, "bowling"),
                (so_bowl.get("away"), away_team.id, "bowling"),
            ]
            _so_resolved = []
            for _stats, _team_id, _rectype in _so_specs:
                if not _stats:
                    continue
                for _pos, (_pname, _s) in enumerate(_stats.items(), start=1):
                    _player = _lookup_player(_pname, _team_id)
                    if not _player:
                        self.logger.warning(
                            "Super-over scorecard skipped: player '%s' not found "
                            "(match_id=%s, team_id=%s).", _pname, self.match_id, _team_id,
                        )
                        continue
                    _so_resolved.append((_player, _team_id, _rectype, _pos, _s))
            for _player, _team_id, _rectype, _pos, _s in _so_resolved:
                _card = MatchScorecard(
                    match_id=self.match_id, player_id=_player.id, team_id=_team_id,
                    innings_number=3, record_type=_rectype, position=_pos,
                    is_super_over=True,
                )
                if _rectype == "batting":
                    _card.runs = _s.get("runs", 0)
                    _card.balls = _s.get("balls", 0)
                    _card.fours = _s.get("fours", 0)
                    _card.sixes = _s.get("sixes", 0)
                    _card.is_out = bool(_s.get("wicket_type"))
                    _card.wicket_type = _s.get("wicket_type")
                    _card.strike_rate = (_s.get("runs", 0) * 100.0 / _s["balls"]) if _s.get("balls", 0) > 0 else 0.0
                    _card.batting_position = _pos
                else:
                    _card.balls_bowled = _s.get("balls_bowled", 0)
                    _card.runs_conceded = _s.get("runs", 0)
                    _card.wickets = _s.get("wickets", 0)
                    _card.maidens = _s.get("maidens", 0)
                db.session.add(_card)

            # Update Player Aggregates. Track per-player deltas so milestone
            # detection knows the exact "before" total (multi-wicket / multi-
            # catch matches that straddle a milestone need the precise jump).
            #
            # Aggregate from this match's PERSISTED scorecard rows, not from
            # db.session.new. The session runs with autoflush=True (Flask-
            # SQLAlchemy default), and every save_stats() call issues a
            # MatchScorecard lookup query that autoflushes previously-added
            # cards out of db.session.new — so by the time this loop runs only
            # the last-added card(s) would still be pending. Flushing then
            # re-querying by match_id gives us every batting/bowling card
            # (innings 1, 2, and super-over innings 3) exactly once. Old rows
            # for this match were already reversed + deleted above, so this
            # set contains only the cards just written for this archive.
            db.session.flush()
            match_cards = MatchScorecard.query.filter_by(match_id=self.match_id).all()
            updated_players = set()
            bowled_players = {}
            player_deltas = {}
            for card in match_cards:
                if _match_format == "Hundred":
                    continue  # Shared T20 player totals remain T20-only; Hundred uses scorecards.
                # relationship loading fallback
                p = DBPlayer.query.get(card.player_id)
                if not p: continue

                if card.player_id not in updated_players:
                    p.matches_played += 1
                    updated_players.add(card.player_id)
                d = player_deltas.setdefault(card.player_id, {"runs": 0, "wickets": 0, "catches": 0})

                if card.record_type == "batting":
                    p.total_runs += card.runs
                    p.total_balls_faced += card.balls
                    p.total_fours += card.fours
                    p.total_sixes += card.sixes
                    # Innings-shaped stats: a super-over card is not a real
                    # innings, so it must not mint fifties, claim the career
                    # highest score, or count as a not-out (totals above DO
                    # include it — that's the designed behavior).
                    if not card.is_super_over:
                        if card.runs >= 50 and card.runs < 100:
                            p.total_fifties += 1
                        if card.runs >= 100:
                            p.total_centuries += 1
                        if card.runs > p.highest_score:
                            p.highest_score = card.runs
                        if _counts_career_not_out(card):
                            p.not_outs += 1
                    d["runs"] += card.runs or 0

                if card.record_type == "bowling":
                    p.total_wickets += card.wickets
                    p.total_balls_bowled += card.balls_bowled
                    p.total_runs_conceded += card.runs_conceded
                    p.total_maidens += card.maidens
                    # Same rule as batting: super-over spells don't set career
                    # best bowling or five-wicket hauls.
                    if not card.is_super_over:
                        if card.wickets >= 5:
                            p.five_wicket_hauls += 1

                        bowled_players[p.id] = p
                    d["wickets"] += card.wickets or 0

                # Fielding contributions live on any record_type — they can
                # appear on batting/bowling/fielding-only cards.
                d["catches"] += card.catches or 0

            # Career best bowling is recomputed from the persisted spells
            # (this match's rows are already flushed) rather than compared
            # against the stored figures: the 0/0 default would otherwise beat
            # every wicketless spell.
            for p in bowled_players.values():
                _recompute_best_bowling(p)

            # Save Partnerships (every real innings, not just the first two)
            for entry in innings_plan:
                self._save_partnerships_to_db(entry["partnerships"], entry["innings_number"], entry["batting_team_id"], lookup=_lookup_player)

            # Detect career milestones after aggregate updates
            all_milestones = []
            try:
                from engine.stats_service import StatsService
                for pid in updated_players:
                    ms = StatsService.detect_milestones(pid, deltas=player_deltas.get(pid))
                    all_milestones.extend(ms)
                if all_milestones:
                    self.logger.info(f"Milestones reached: {all_milestones}")
            except Exception as ms_err:
                log_exception(ms_err)
                self.logger.warning(f"Milestone detection failed (non-fatal): {ms_err}")
            self._milestones = all_milestones

            db_match.stats_incomplete = getattr(self, '_stats_incomplete', False)

            db.session.commit()
            return True
            
        except Exception as e:
            log_exception(e)
            self.logger.error(f"DB Save Error: {e}", exc_info=True)
            db.session.rollback()
            return False

    def _save_partnerships_to_db(self, partnerships: List[Dict], innings_number: int,
                                 batting_team_id: int, lookup) -> None:
        """
        Save partnerships for an innings to the database.

        Args:
            partnerships: List of partnership dictionaries from Match engine
            innings_number: 1-4 (FC) or 1-2
            batting_team_id: ID of the batting team
            lookup: the scorecard player resolver (id-preferred, then the
                format profile by name) so partnerships attach to exactly the
                same Player rows as the scorecard does.
        """
        if not partnerships:
            return

        for p_data in partnerships:
            b1 = lookup(p_data['batsman1_name'], batting_team_id, player_id=p_data.get('batsman1_id'))
            b2 = lookup(p_data['batsman2_name'], batting_team_id, player_id=p_data.get('batsman2_id'))

            if not b1 or not b2:
                log_data_anomaly(
                    "PartnershipPlayerLookupMiss",
                    f"Partnership skipped: {p_data['batsman1_name']} (found: {bool(b1)}), "
                    f"{p_data['batsman2_name']} (found: {bool(b2)}) for team_id={batting_team_id}",
                    payload={
                        "match_id": self.match_id, "innings_number": innings_number,
                        "wicket_number": p_data.get('wicket_number'),
                        "batsman1_name": p_data['batsman1_name'],
                        "batsman2_name": p_data['batsman2_name'],
                        "team_id": batting_team_id,
                    },
                )
                self._stats_incomplete = True
                continue

            mp = MatchPartnership(
                match_id=self.match_id,
                innings_number=innings_number,
                wicket_number=p_data.get('wicket_number'),
                batsman1_id=b1.id,
                batsman2_id=b2.id,
                runs=p_data['runs'],
                balls=p_data['balls'],
                batsman1_contribution=p_data.get('batsman1_contribution', 0),
                batsman2_contribution=p_data.get('batsman2_contribution', 0),
                batsman1_balls=p_data.get('batsman1_balls'),
                batsman2_balls=p_data.get('batsman2_balls'),
                fours=p_data.get('fours'),
                sixes=p_data.get('sixes'),
                is_unbroken=bool(p_data.get('is_unbroken')),
                score_at_fall=p_data.get('score_at_fall'),
                fall_over=p_data.get('fall_over'),
                wicket_type=p_data.get('wicket_type'),
                dismissed_slot=p_data.get('dismissed_slot'),
                start_over=p_data['start_over'],
                end_over=p_data['end_over']
            )
            db.session.add(mp)

    def _reverse_player_aggregates(self, scorecards: List[MatchScorecard]) -> None:
        """Delegate to module-level function (kept for backwards compatibility)."""
        reverse_player_aggregates(scorecards, logger=self.logger)

    def _copy_json_file(self, original_path: str) -> None:
        """Copy original JSON file to archive with validation"""
        if not os.path.exists(original_path):
            raise MatchArchiverError(f"Original JSON file not found: {original_path}")
        
        destination = self.archive_path / self.filenames['json']
        
        try:
            # Validate JSON before copying
            with open(original_path, 'r', encoding='utf-8') as f:
                json.load(f)  # Validate JSON format
            
            shutil.copy2(original_path, destination)
            if self.match_data.get('captaincy_model_version'):
                with open(destination, 'r', encoding='utf-8') as source:
                    archived = json.load(source)
                for key in ('captaincy_model_version', 'captaincy', 'captaincy_events'):
                    archived[key] = self.match_data.get(key)
                with open(destination, 'w', encoding='utf-8') as target:
                    json.dump(archived, target, indent=2)
            self.created_files.append(destination)
            
            self.logger.debug(f"JSON file copied: {self.filenames['json']}")
            
        except json.JSONDecodeError as e:
            log_exception(e)
            raise MatchArchiverError(f"Invalid JSON in original file: {e}")
        except Exception as e:
            log_exception(e)
            raise MatchArchiverError(f"Failed to copy JSON file: {e}")

    def _create_commentary_text_file(self, commentary_log: List[str]) -> None:
        """Create comprehensive text file with commentary and statistics"""
        txt_path = self.archive_path / self.filenames['txt']
        
        try:
            with open(txt_path, 'w', encoding='utf-8') as f:
                # Write header
                f.write(self._generate_text_header())
                
                # Write playing XIs
                f.write(self._format_playing_xi())
                
                # Write live commentary
                f.write(self._format_commentary_section(commentary_log))
                
                # Write detailed scorecards
                f.write(self._format_detailed_scorecards())
                
                # Write match summary
                f.write(self._format_match_summary())
            
            self.created_files.append(txt_path)
            self.logger.debug(f"Text file created: {self.filenames['txt']}")
            
        except Exception as e:
            log_exception(e)
            raise MatchArchiverError(f"Failed to create text file: {e}")

    def _weather_label(self) -> str:
        """Human label for the forecast chosen at setup."""
        from engine.weather import forecast_label
        return forecast_label(self.match_data.get('weather_forecast', 'clear'))

    def _fc_weather_totals(self):
        """Compact completed-match weather record; never carries DLS data."""
        if not getattr(self.match, 'is_fc', False):
            return None
        gross = int(getattr(self.match, 'fc_total_gross_delay_minutes', 0) or 0)
        makeup = int(getattr(self.match, 'fc_total_makeup_minutes', 0) or 0)
        net = int(getattr(self.match, 'fc_total_net_lost_minutes', 0) or 0)
        # The current day is not banked until stumps; include it when a match
        # finishes during that day.
        gross += int(getattr(self.match, 'fc_day_gross_delay_minutes', 0) or 0)
        makeup += int(getattr(self.match, 'fc_day_makeup_minutes', 0) or 0)
        net += int(getattr(self.match, 'fc_day_net_lost_minutes', 0) or 0)
        return {
            'forecast': self.match_data.get('weather_forecast', 'clear'),
            'affected': bool(getattr(self.match, 'fc_weather_affected', False)),
            'gross_delay_minutes': gross,
            'makeup_minutes': makeup,
            'net_lost_minutes': net,
            # The minutes-to-overs exchange rate belongs to the weather model,
            # not to a literal 4 here — this is the same number the engine
            # converts with, and it must not drift away from it.
            'overs_lost': net // fc_weather.MINUTES_PER_OVER,
        }

    def _match_type_label(self) -> str:
        """Human label for day/day-night conditions and the FC ball colour."""
        is_day_night = bool(self.match_data.get('is_day_night', False))
        is_fc = str(self.match_data.get('match_format', '')).strip().upper() == 'FC'
        if is_fc:
            return "Day/Night · Pink ball" if is_day_night else "Day · Red ball"
        return self.format_label + " · " + ("Day/Night" if is_day_night else "Day")

    def _generate_text_header(self) -> str:
        """Generate formatted header for text file"""
        header_lines = [
            "=" * 80,
            "CRICKET MATCH ARCHIVE - OFFICIAL RECORD",
            "=" * 80,
            f"Match: {self.team_home} vs {self.team_away}",
            f"Match ID: {self.match_id}",
            f"Date: {self.timestamp}",
            f"Created by: {self.username}",
            f"Stadium: {self.match_data.get('stadium', 'N/A')}",
            f"Pitch: {self.match_data.get('pitch', 'N/A')}",
            f"Match type: {self._match_type_label()}",
            f"Weather: {self._weather_label()}",
        ]
        fc_weather_summary = self._fc_weather_totals()
        if fc_weather_summary and fc_weather_summary['affected']:
            header_lines.append(
                "WEATHER AFFECTED - "
                f"{fc_weather_summary['net_lost_minutes']} minutes / "
                f"{fc_weather_summary['overs_lost']} overs lost (no DLS)"
            )
        elif getattr(self.match, 'rain_affected', False):
            header_lines.append("RAIN AFFECTED - Duckworth-Lewis-Stern method applied")
        header_lines.extend([
            f"Archive Generated: {datetime.now().strftime('%Y-%m-%d %H:%M:%S')}",
            "=" * 80,
            ""
        ])
        return "\n".join(header_lines)

    def _format_playing_xi(self) -> str:
        """Format playing XI for both teams"""
        lines = []
        
        try:
            # Team 1 Playing XI
            lines.extend([
                f"TEAM 1 - {self.team_home} PLAYING XI:",
                "-" * 40
            ])
            
            home_xi = self.match_data.get('playing_xi', {}).get('home', [])
            for i, player in enumerate(home_xi, 1):
                bowling_info = " (Bowling)" if player.get('will_bowl', False) else ""
                lines.append(f"{i:2}. {player.get('name', 'Unknown')} ({player.get('role', 'Unknown')}){bowling_info}")
            
            lines.extend(["", f"TEAM 2 - {self.team_away} PLAYING XI:", "-" * 40])
            
            away_xi = self.match_data.get('playing_xi', {}).get('away', [])
            for i, player in enumerate(away_xi, 1):
                bowling_info = " (Bowling)" if player.get('will_bowl', False) else ""
                lines.append(f"{i:2}. {player.get('name', 'Unknown')} ({player.get('role', 'Unknown')}){bowling_info}")
            
            lines.extend(["", ""])
            
        except Exception as e:
            log_exception(e)
            self.logger.warning(f"Error formatting playing XI: {e}")
            lines.extend(["Playing XI information unavailable", "", ""])
        
        return "\n".join(lines)

    def _format_commentary_section(self, commentary_log: List[str]) -> str:
        """Format commentary section with proper cleaning"""
        lines = [
            "LIVE COMMENTARY",
            "=" * 50,
            ""
        ]
        
        for comment in commentary_log:
            cleaned_comment = self._clean_html_for_text(comment)
            if cleaned_comment.strip():
                lines.append(cleaned_comment)
                lines.append("")  # Add spacing between comments
        
        lines.extend(["", ""])
        return "\n".join(lines)

    def _format_detailed_scorecards(self) -> str:
        """Format comprehensive scorecards using tabulate"""
        lines = [
            "=" * 80,
            "DETAILED MATCH SCORECARDS",
            "=" * 80,
            ""
        ]
        
        try:
            # Every real innings that occurred (2 for T20/ListA; 2-4 for FC).
            for entry in self._build_innings_plan():
                lines.extend(self._format_innings_scorecard(
                    innings_num=entry["innings_number"],
                    batting_team=entry["batting_team_name"],
                    bowling_team=entry["bowling_team_name"],
                    batting_stats=entry["batting_stats"],
                    bowling_stats=entry["bowling_stats"],
                ))

            # Match result
            if hasattr(self.match, 'result') and self.match.result:
                lines.extend([
                    "",
                    "=" * 80,
                    f"MATCH RESULT: {self.match.result}",
                    "=" * 80
                ])
        
        except Exception as e:
            log_exception(e)
            self.logger.warning(f"Error formatting scorecards: {e}")
            lines.append("Scorecard information unavailable due to data formatting issues")
        
        return "\n".join(lines)

    @staticmethod
    def _ordinal_suffix(n: int) -> str:
        if 10 <= n % 100 <= 20:
            return "TH"
        return {1: "ST", 2: "ND", 3: "RD"}.get(n % 10, "TH")

    def _format_innings_scorecard(self, innings_num: int, batting_team: str,
                                bowling_team: str, batting_stats: Dict,
                                bowling_stats: Dict) -> List[str]:
        """Format a single innings scorecard"""
        suffix = self._ordinal_suffix(innings_num)
        lines = [
            f"{innings_num}{suffix} INNINGS - {batting_team} BATTING",
            "-" * 60
        ]

        # Batting table
        lines.append(self._create_batting_table(batting_stats))
        lines.extend([
            "",
            f"{innings_num}{suffix} INNINGS - {bowling_team} BOWLING",
            "-" * 60
        ])
        
        # Bowling table
        lines.append(self._create_bowling_table(bowling_stats))
        lines.extend(["", ""])
        
        return lines

    def _create_batting_table(self, batting_stats: Dict) -> str:
        """Create formatted batting statistics table"""
        if not batting_stats:
            return "No batting statistics available"
        
        headers = ['Player', 'Runs', 'Balls', '1s', '2s', '3s', '4s', '6s', 'Dots', 'S/R', 'Status']
        rows = []
        
        for player_name, stats in batting_stats.items():
            if stats_have_batting_activity(stats):
                strike_rate = f"{(stats['runs'] * 100 / stats['balls']):.1f}" if stats['balls'] > 0 else "-"
                status = stats.get('wicket_type', '') or "not out"
                
                rows.append([
                    player_name,
                    stats.get('runs', 0),
                    stats.get('balls', 0),
                    stats.get('ones', 0),
                    stats.get('twos', 0),
                    stats.get('threes', 0),
                    stats.get('fours', 0),
                    stats.get('sixes', 0),
                    stats.get('dots', 0),
                    strike_rate,
                    status
                ])
        
        if not rows:
            return "No batting data available"
        
        return tabulate(rows, headers=headers, tablefmt="grid")

    def _create_bowling_table(self, bowling_stats: Dict) -> str:
        """Create formatted bowling statistics table"""
        if not bowling_stats:
            return "No bowling statistics available"
        
        headers = ['Bowler', 'Balls' if self.match_data.get('match_format') == 'Hundred' else 'Overs', 'Maidens', 'Runs', 'Wickets', 'Econ/100' if self.match_data.get('match_format') == 'Hundred' else 'Economy', 'Wides', 'No Balls']
        if self.match_data.get('match_format') == 'Hundred':
            headers.append('RPB')
        rows = []
        
        for bowler_name, stats in bowling_stats.items():
            if stats.get('balls_bowled', 0) > 0 or (self.match_data.get('match_format') == 'Hundred' and stats.get('runs', 0)):
                total_balls = stats['balls_bowled']
                overs_display = str(total_balls) if self.match_data.get("match_format") == "Hundred" else balls_to_overs_str(total_balls)
                economy = f"{(stats['runs'] * (100 if self.match_data.get('match_format') == 'Hundred' else 6) / total_balls):.2f}" if total_balls > 0 else "0.00"
                
                rows.append([
                    bowler_name,
                    overs_display,
                    stats.get('maidens', 0),
                    stats.get('runs', 0),
                    stats.get('wickets', 0),
                    economy,
                    stats.get('wides', 0),
                    stats.get('noballs', 0)
                ] + ([f"{stats['runs'] / total_balls:.2f}" if total_balls else '—'] if self.match_data.get('match_format') == 'Hundred' else []))
        
        if not rows:
            return "No bowling data available"
        
        return tabulate(rows, headers=headers, tablefmt="grid")

    def _format_match_summary(self) -> str:
        """Generate match summary statistics"""
        lines = [
            "=" * 80,
            "MATCH SUMMARY & STATISTICS",
            "=" * 80,
            ""
        ]
        
        try:
            # Add toss information
            toss_winner = self.match_data.get('toss_winner', 'Unknown')
            toss_decision = self.match_data.get('toss_decision', 'Unknown')
            lines.extend([
                f"Toss: {toss_winner} won and chose to {toss_decision}",
                ""
            ])
            
            # Add match conditions
            lines.append(f"Match type: {self._match_type_label()}")
            lines.append(f"Weather forecast: {self._weather_label()}")

            fc_weather_summary = self._fc_weather_totals()
            if fc_weather_summary and fc_weather_summary['affected']:
                lines.extend([
                    "",
                    "MATCH AFFECTED BY WEATHER - FIRST-CLASS TIME-LOSS RULES",
                    f"  Gross delay: {fc_weather_summary['gross_delay_minutes']} minute(s)",
                    f"  Time recovered: {fc_weather_summary['makeup_minutes']} minute(s)",
                    f"  Net lost: {fc_weather_summary['net_lost_minutes']} minute(s) "
                    f"({fc_weather_summary['overs_lost']} over(s))",
                ])
                for ev in getattr(self.match, 'fc_weather_log', []):
                    cause = str(ev.get('cause', 'weather')).replace('_', ' ').title()
                    lines.append(
                        f"  Day {ev.get('day')}, {cause}: "
                        f"{ev.get('delay_minutes', 0)} minute(s) - "
                        f"{str(ev.get('outcome', '')).replace('_', ' ')}"
                    )
                lines.append("")

            # Per-day over record: what each day owed and what it delivered.
            day_log = getattr(self.match, 'fc_day_log', None) or []
            if day_log:
                lines.extend([
                    "",
                    "OVERS PER DAY",
                    f"  {'Day':<5}{'Bowled':>8}{'Minimum':>9}"
                    f"{'Extra time':>12}{'Shortfall':>11}",
                ])
                for rec in day_log:
                    if rec.get('no_play'):
                        lines.append(f"  {rec.get('day'):<5}{'no play':>8}")
                        continue
                    extra = rec.get('overtime_minutes', 0)
                    short = rec.get('shortfall_overs', 0)
                    lines.append(
                        f"  {rec.get('day'):<5}"
                        f"{rec.get('overs_bowled', 0):>8}"
                        f"{rec.get('minimum_overs', 0):>9}"
                        f"{(str(extra) + ' min') if extra else '-':>12}"
                        f"{(str(short) + ' ov') if short else '-':>11}"
                    )
                lines.append("")

            # Add rain interruption details if any occurred
            if (not getattr(self.match, 'is_fc', False)
                    and hasattr(self.match, 'rain_affected') and self.match.rain_affected):
                lines.extend([
                    "",
                    "MATCH AFFECTED BY RAIN - " + ("D/L approximation applied" if self.match_data.get("match_format") == "Hundred" else "DLS method applied"),
                ])
                for ev in getattr(self.match, 'rain_events_log', []):
                    innings_label = "1st innings" if ev.get('innings') == 1 else "2nd innings"
                    outcome = ev.get('outcome', '')
                    hundred = self.match_data.get('match_format') == 'Hundred'
                    unit = 'balls' if hundred else 'overs'
                    multiplier = 5 if hundred else 1
                    at = ev.get('at_over', 0) * multiplier
                    revised = ev.get('revised_overs', 0) * multiplier
                    lost = ev.get('overs_lost', 0) * multiplier
                    if outcome == 'no_result':
                        detail = "match abandoned"
                    elif outcome == 'chase_terminated':
                        detail = "no further play possible - decided on " + ("D/L approximation par" if hundred else "DLS par")
                    elif outcome == 'innings_terminated':
                        detail = f"innings closed at {at} {unit}"
                    else:
                        detail = f"revised to {revised} {unit}"
                    lines.append(
                        f"  Rain after {at} {unit} ({innings_label}), "
                        f"{lost} {unit} lost - {detail}"
                    )
                lines.append("")
            
            lines.extend([
                f"Archive created: {datetime.now().strftime('%Y-%m-%d %H:%M:%S')}",
                f"Total files in archive: {len(self.created_files) + 1}",  # +1 for upcoming ZIP
                ""
            ])
        
        except Exception as e:
            log_exception(e)
            self.logger.warning(f"Error generating match summary: {e}")
            lines.append("Match summary unavailable")
        
        return "\n".join(lines)



    def _create_all_csv_files(self) -> None:
        """Create all CSV files for batting and bowling statistics"""
        try:
            # Get full team lineups
            home_xi = self.match_data.get('playing_xi', {}).get('home', [])
            away_xi = self.match_data.get('playing_xi', {}).get('away', [])
            lineup_by_name = {self.team_home: home_xi, self.team_away: away_xi}

            # One batting + one bowling CSV per real innings (2 for T20/ListA,
            # 2-4 for FC — innings number is always in the filename since an
            # FC side can bat under the same team name twice).
            for entry in self._build_innings_plan():
                n = entry["innings_number"]
                bat_name = entry["batting_team_name"]
                bowl_name = entry["bowling_team_name"]
                self._create_batting_csv(
                    f"{self.match_id}_{self.username}_{bat_name}_innings{n}_batting.csv",
                    entry["batting_stats"], bat_name, lineup_by_name.get(bat_name, []),
                )
                self._create_bowling_csv(
                    f"{self.match_id}_{self.username}_{bowl_name}_innings{n}_bowling.csv",
                    entry["bowling_stats"], bowl_name,
                )

            self.logger.debug("All CSV files created successfully")
            
        except Exception as e:
            log_exception(e)
            raise MatchArchiverError(f"Failed to create CSV files: {e}")

    def _create_batting_csv(self, filename: str, stats: Dict, team_name: str, full_lineup: List) -> None:
        """Create batting statistics CSV file with comprehensive data including all players"""
        csv_path = self.archive_path / filename
        
        try:
            with open(csv_path, 'w', newline='', encoding='utf-8') as f:
                writer = csv.writer(f)
                
                # Enhanced headers with team name
                headers = [
                    'Player Name', 'Team Name', 'Runs', 'Balls', '1s', '2s', '3s', 'Fours', 'Sixes', 
                    'Dots', 'Strike Rate', 'Status', 'Bowler Out', 'Fielder Out'
                ]
                writer.writerow(headers + ['Match Format', 'Scheduled Balls' if self.match_data.get('match_format') == 'Hundred' else 'Scheduled Overs'])
                
                # Write data for ALL players in the lineup
                for player in full_lineup:
                    player_name = player.get('name', 'Unknown')
                    
                    if player_name in stats and stats_have_batting_activity(stats[player_name]):
                        
                        # Player has stats (actually batted)
                        player_stats = stats[player_name]
                        strike_rate = f"{(player_stats['runs'] * 100 / player_stats['balls']):.2f}" if player_stats['balls'] > 0 else "-"
                        status = player_stats.get('wicket_type', '') or "not out"
                        
                        writer.writerow([
                            player_name,
                            team_name,
                            player_stats.get('runs', 0),
                            player_stats.get('balls', 0),
                            player_stats.get('ones', 0),
                            player_stats.get('twos', 0),
                            player_stats.get('threes', 0),
                            player_stats.get('fours', 0),
                            player_stats.get('sixes', 0),
                            player_stats.get('dots', 0),
                            strike_rate,
                            status,
                            player_stats.get('bowler_out', ''),
                            player_stats.get('fielder_out', '')
                        ] + [self.format_label, 100 if self.match_data.get("match_format") == "Hundred" else self.match_data.get("scheduled_overs")])
                    else:
                        # Player didn't bat - include only name and team, rest empty
                        writer.writerow([
                            player_name,
                            team_name,
                            '',  # Empty runs
                            '',  # Empty balls
                            '',  # Empty 1s
                            '',  # Empty 2s
                            '',  # Empty 3s
                            '',  # Empty 4s
                            '',  # Empty 6s
                            '',  # Empty dots
                            '',  # Empty strike rate
                            '',  # Empty status
                            '',  # Empty bowler out
                            ''   # Empty fielder out
                        ] + [self.format_label, 100 if self.match_data.get("match_format") == "Hundred" else self.match_data.get("scheduled_overs")])
            
            self.created_files.append(csv_path)
            self.logger.debug(f"Batting CSV created: {filename}")
            
        except Exception as e:
            log_exception(e)
            raise MatchArchiverError(f"Failed to create batting CSV {filename}: {e}")

    def _create_bowling_csv(self, filename: str, stats: Dict, team_name: str) -> None:
        """Create bowling statistics CSV file with comprehensive data including team name"""
        csv_path = self.archive_path / filename
        
        try:
            with open(csv_path, 'w', newline='', encoding='utf-8') as f:
                writer = csv.writer(f)
                
                # Enhanced headers with team name
                headers = [
                    'Bowler Name', 'Team Name', 'Balls' if self.match_data.get('match_format') == 'Hundred' else 'Overs', 'Maidens', 'Runs', 'Wickets',
                    'Econ/100' if self.match_data.get('match_format') == 'Hundred' else 'Economy', 'Wides', 'No Balls', 'Byes', 'Leg Byes'
                ]
                if self.match_data.get('match_format') == 'Hundred':
                    headers.append('RPB')
                writer.writerow(headers + ['Match Format', 'Scheduled Balls' if self.match_data.get('match_format') == 'Hundred' else 'Scheduled Overs'])
                
                # Write bowler data
                for bowler_name, bowler_stats in stats.items():
                    if bowler_stats.get('balls_bowled', 0) > 0 or (self.match_data.get('match_format') == 'Hundred' and bowler_stats.get('runs', 0)):
                        total_balls = bowler_stats['balls_bowled']
                        overs_display = str(total_balls) if self.match_data.get("match_format") == "Hundred" else balls_to_overs_str(total_balls)
                        economy = f"{(bowler_stats['runs'] * (100 if self.match_data.get('match_format') == 'Hundred' else 6) / total_balls):.2f}" if total_balls > 0 else "0.00"
                        
                        writer.writerow([
                            bowler_name,
                            team_name,  # Added team name
                            overs_display,
                            bowler_stats.get('maidens', 0),
                            bowler_stats.get('runs', 0),
                            bowler_stats.get('wickets', 0),
                            economy,
                            bowler_stats.get('wides', 0),
                            bowler_stats.get('noballs', 0),
                            bowler_stats.get('byes', 0),
                            bowler_stats.get('legbyes', 0)
                        ] + ([f"{bowler_stats['runs'] / total_balls:.2f}" if total_balls else '—'] if self.match_data.get('match_format') == 'Hundred' else []) + [self.format_label, 100 if self.match_data.get("match_format") == "Hundred" else self.match_data.get("scheduled_overs")])
            
            self.created_files.append(csv_path)
            self.logger.debug(f"Bowling CSV created: {filename}")
            
        except Exception as e:
            log_exception(e)
            raise MatchArchiverError(f"Failed to create bowling CSV {filename}: {e}")

    def _create_html_file(self, commentary_log: List[str], commentary_raw_html: Optional[str] = None) -> None:
        """Create a self-contained HTML commentary report for archival"""
        html_path = self.archive_path / self.filenames['html']
        try:
            html_content = self._build_commentary_html(commentary_log, commentary_raw_html)
            with open(html_path, 'w', encoding='utf-8') as f:
                f.write(html_content)
            self.created_files.append(html_path)
            self.logger.debug(f"HTML file created: {self.filenames['html']}")
        except Exception as e:
            log_exception(e)
            raise MatchArchiverError(f"Failed to create HTML file: {e}")

    def _classify_commentary_entry(self, entry: str) -> str:
        """Return a CSS class name based on the type of commentary entry"""
        lower = entry.lower()
        if any(k in lower for k in ('wicket', ' out ', 'bowled', 'caught', 'lbw', 'stumped', 'run out', 'retired')):
            return 'ev-wicket'
        if 'six' in lower or ' 6 ' in lower:
            return 'ev-six'
        if 'four' in lower or ' 4 ' in lower:
            return 'ev-four'
        if 'end of over' in lower or lower.startswith('over '):
            return 'ev-over'
        return 'ev-ball'

    def _build_commentary_html(self, commentary_log: List[str], commentary_raw_html: Optional[str] = None) -> str:
        """
        Build a self-contained HTML archive file.

        When commentary_raw_html is available (frontend capture), the exact
        #commentary-log innerHTML is embedded with the same CSS from the live
        match page — every line, colour, spacing and separator preserved.

        Falls back to building from commentary_log (text list) when raw HTML
        is unavailable (e.g. server-side only archiving).
        """
        import html as html_mod

        generated_at = datetime.now().strftime('%Y-%m-%d %H:%M:%S')

        # ── Match result ────────────────────────────────────────────────────────
        result_text = ''
        if hasattr(self.match, 'result') and self.match.result:
            result_text = str(self.match.result)

        # ── Toss ────────────────────────────────────────────────────────────────
        # The winner and the decision live in their own top-level keys, which
        # is what the .txt summary has always read. `match_data['toss']` is the
        # *coin call* ("Heads"/"Tails"), not a {winner, decision} dict, so the
        # dict branch this used to take never matched and every archived match
        # reported "Toss: N/A" while its own commentary narrated the toss.
        toss_winner   = self.match_data.get('toss_winner')
        toss_decision = self.match_data.get('toss_decision')
        if toss_winner and toss_decision:
            _verb = {'bat': 'bat', 'bowl': 'field'}.get(
                str(toss_decision).strip().lower(), str(toss_decision).lower())
            toss_line = f"{toss_winner} won the toss and elected to {_verb}"
        elif toss_winner:
            toss_line = f"{toss_winner} won the toss"
        else:
            toss_line = 'N/A'

        weather_text = self._weather_label()
        fc_weather_summary = self._fc_weather_totals()
        if fc_weather_summary and fc_weather_summary['affected']:
            weather_text += (
                f" (weather affected - {fc_weather_summary['overs_lost']} overs lost, no DLS)"
            )
        elif getattr(self.match, 'rain_affected', False):
            weather_text += " (rain affected - DLS)"
        weather  = html_mod.escape(weather_text)
        match_type = html_mod.escape(self._match_type_label())
        stadium  = html_mod.escape(self.match_data.get('stadium', 'N/A'))
        pitch    = html_mod.escape(self.match_data.get('pitch', 'N/A'))

        # ── Commentary section ────────────────────────────────────────────────
        if commentary_raw_html:
            # Exact clone path: embed raw innerHTML directly inside the styled box
            commentary_section = f'<div class="commentary-box">\n{commentary_raw_html}\n</div>'
        else:
            # Fallback path: build from text list with keyword-based classification
            TOKEN_TO_CSS = {
                'token-string':  'ev-ball',
                'token-error':   'ev-wicket',
                'token-keyword': 'ev-boundary',
                'token-comment': 'ev-system',
            }
            _SPAN_RE = re.compile(r'<span[^>]*class="([^"]*)"[^>]*>(.*?)</span>', re.DOTALL)
            entry_lines = []
            for raw in commentary_log:
                m = _SPAN_RE.search(raw)
                if m:
                    token_class = m.group(1).strip().split()[0]
                    text = re.sub(r'<[^>]+>', '', m.group(2)).strip()
                    css_cls = TOKEN_TO_CSS.get(token_class, 'ev-ball')
                else:
                    text    = self._clean_html_for_text(raw).strip()
                    css_cls = self._classify_commentary_entry(text)
                if not text:
                    continue
                entry_lines.append(f'<div class="code-line"><span class="{css_cls}">{html_mod.escape(text)}</span></div>')
            if not entry_lines:
                entry_lines.append('<div class="code-line"><span class="token-string">No commentary available.</span></div>')
            commentary_section = '<div class="commentary-box">\n' + '\n'.join(entry_lines) + '\n</div>'

        return f"""<!DOCTYPE html>
<html lang="en">
<head>
  <meta charset="UTF-8">
  <meta name="viewport" content="width=device-width, initial-scale=1.0">
  <title>{html_mod.escape(self.team_home)} vs {html_mod.escape(self.team_away)} — Match Commentary</title>
  <style>
    *, *::before, *::after {{ box-sizing: border-box; margin: 0; padding: 0; }}

    /* ── Page wrapper ── */
    body {{
      background: #f0f0ec;
      color: #1a1a2e;
      font-family: 'Segoe UI', system-ui, sans-serif;
      max-width: 900px;
      margin: 2rem auto;
      padding: 0 1.25rem 3rem;
      line-height: 1.6;
    }}

    /* ── Match header ── */
    .match-header {{
      background: #fff;
      border: 1px solid #d8d8e0;
      border-radius: 8px;
      padding: 1.25rem 1.5rem;
      margin-bottom: 1rem;
    }}
    .match-title {{
      font-size: 1.5rem;
      font-weight: 700;
      color: #111;
      letter-spacing: 0.02em;
    }}
    .match-result {{
      margin-top: 0.35rem;
      font-size: 0.95rem;
      color: #0055cc;
      font-weight: 500;
    }}

    /* ── Meta grid ── */
    .meta-grid {{
      display: grid;
      grid-template-columns: repeat(auto-fill, minmax(195px, 1fr));
      gap: 0.4rem 1.5rem;
      background: #fff;
      border: 1px solid #d8d8e0;
      border-radius: 8px;
      padding: 0.85rem 1.5rem;
      margin-bottom: 1.25rem;
      font-size: 0.82rem;
      color: #666;
    }}
    .meta-item span {{ color: #111; font-weight: 600; }}

    /* ── Section label ── */
    .section-label {{
      font-size: 0.7rem;
      text-transform: uppercase;
      letter-spacing: 0.13em;
      color: #999;
      margin-bottom: 0.5rem;
      padding-bottom: 0.35rem;
      border-bottom: 1px solid #ddd;
    }}

    /* ══════════════════════════════════════════════════════════════
       Commentary box — exact copy of the live match CSS
       (VS Code dark editor look, identical to the live match page)
    ══════════════════════════════════════════════════════════════ */
    .commentary-box {{
      background: #1e1e1e;
      border: 1px solid #333;
      border-radius: 8px;
      padding: 1rem;
      color: #d4d4d4;
      font-family: 'JetBrains Mono', 'Fira Code', 'Cascadia Code',
                   'Consolas', 'Courier New', monospace;
      font-size: 0.9rem;
      line-height: 1.6;
      overflow-x: auto;
    }}

    /* code-line — one entry row */
    .commentary-box .code-line {{
      display: flex;
      gap: 1rem;
      padding: 0.1rem 0;
    }}

    /* Token colours — identical to match_detail.html */
    .commentary-box .token-comment  {{ color: #6a9955; }}  /* green  — over-end, innings, separators */
    .commentary-box .token-keyword  {{ color: #569cd6; }}  /* blue   — FOUR / SIX / TARGET REACHED   */
    .commentary-box .token-string   {{ color: #ce9178; }}  /* orange — normal ball commentary         */
    .commentary-box .token-error    {{ color: #f48771; }}  /* red    — wickets / OUT                  */

    /* Fallback classes used when raw HTML is unavailable */
    .commentary-box .ev-ball     {{ color: #ce9178; }}
    .commentary-box .ev-boundary {{ color: #569cd6; }}
    .commentary-box .ev-wicket   {{ color: #f48771; }}
    .commentary-box .ev-system   {{ color: #6a9955; }}

    /* ── Footer ── */
    footer {{
      margin-top: 2rem;
      padding-top: 0.75rem;
      border-top: 1px solid #ddd;
      font-size: 0.75rem;
      color: #bbb;
      text-align: center;
    }}

    @media print {{
      body {{ background: #fff; max-width: 100%; }}
      .commentary-box {{ border-color: #ccc; }}
    }}
  </style>
</head>
<body>

  <div class="match-header">
    <div class="match-title">{html_mod.escape(self.team_home)} vs {html_mod.escape(self.team_away)}</div>
    {f'<div class="match-result">{html_mod.escape(result_text)}</div>' if result_text else ''}
  </div>

  <div class="meta-grid">
    <div class="meta-item">Stadium: <span>{stadium}</span></div>
    <div class="meta-item">Pitch: <span>{pitch}</span></div>
    <div class="meta-item">Match type: <span>{match_type}</span></div>
    <div class="meta-item">Weather: <span>{weather}</span></div>
    <div class="meta-item">Toss: <span>{html_mod.escape(toss_line)}</span></div>
    <div class="meta-item">Date: <span>{html_mod.escape(self.timestamp)}</span></div>
    <div class="meta-item">Simulated by: <span>{html_mod.escape(self.username)}</span></div>
  </div>

  <div class="section-label">Ball-by-ball commentary</div>

  {commentary_section}

  <footer>SimCricketX &mdash; Match ID: {html_mod.escape(self.match_id)} &mdash; Generated: {generated_at}</footer>

</body>
</html>"""

    def _clean_html_for_text(self, html_string: str) -> str:
        """Clean HTML for text output with improved formatting"""
        if not html_string:
            return ""
        
        # First fix end-of-over formatting issues
        cleaned = self._fix_end_of_over_formatting(html_string)
        
        # Convert common HTML elements to text equivalents
        replacements = {
            '<br>': '\n',
            '<br/>': '\n',
            '<br />': '\n',
            '<strong>': '',
            '</strong>': '',
            '<b>': '',
            '</b>': '',
            '<em>': '',
            '</em>': '',
            '<i>': '',
            '</i>': '',
            '&nbsp;': ' ',
            '&amp;': '&',
            '&lt;': '<',
            '&gt;': '>',
            '&quot;': '"',
            '&#39;': "'"
        }
        
        for html_entity, replacement in replacements.items():
            cleaned = cleaned.replace(html_entity, replacement)
        
        # Remove remaining HTML tags
        cleaned = re.sub(r'<[^>]+>', '', cleaned)
        
        # Clean up excessive whitespace
        cleaned = re.sub(r'\n{3,}', '\n\n', cleaned)  # Max 2 consecutive newlines
        cleaned = re.sub(r' {2,}', ' ', cleaned)      # Max 1 space between words
        
        return cleaned.strip()

    def _fix_end_of_over_formatting(self, text: str) -> str:
        """Fix end-of-over statistics formatting issues"""
        if "End of over" not in text:
            return text
        
        # Pattern fixes for end-of-over formatting
        patterns = [
            (r'(\*\*End of over \d+\*\* \([^)]+\))([A-Z][a-z])', r'\1\n\2'),
            (r'(\]\s*)([A-Z][a-z]+\s+[A-Z])', r'\1\n\2'),
            (r'(\])([A-Z][a-z]+)', r'\1\n\2'),
            (r'(\]\s*)([A-Z][a-z]+[^0-9]*\d+\.\d+-\d+-\d+-\d+)', r'\1\n\2'),
            (r'(\d\])([A-Z][a-z]+)', r'\1\n\2'),
            (r'(\)\s*\[[^\]]+\])([A-Z][a-z]+)', r'\1\n\2')
        ]
        
        for pattern, replacement in patterns:
            text = re.sub(pattern, replacement, text)
        
        return text

    def _create_zip_archive(self) -> str:
        """
        Create a ZIP archive containing all files in self.created_files.
        The resulting ZIP is written to <PROJECT_ROOT>/data/<zip_name>.
        Returns the absolute path to the ZIP file as a string.
        Raises MatchArchiverError on any failure.
        """
        # Determine destination folder and filename
        zip_name = self.filenames['zip']  # e.g. "playing_TeamA_vs_TeamB_user_20250531215311.zip"
        zip_dir = Path(PROJECT_ROOT) / "data"
        zip_dir.mkdir(parents=True, exist_ok=True)

        zip_path = zip_dir / zip_name
        try:
            self.logger.debug(f"🐛 DEBUG: Starting ZIP creation at {zip_path}")

            # Create the ZIP with moderate compression
            with zipfile.ZipFile(zip_path, mode='w', compression=zipfile.ZIP_DEFLATED, compresslevel=6) as zipf:
                for file_path in self.created_files:
                    if file_path.exists() and file_path.is_file():
                        arcname = file_path.name
                        zipf.write(file_path, arcname)
                        self.logger.debug(f"🐛 DEBUG: Added to ZIP: {arcname}")
                    else:
                        self.logger.warning(f"⚠️ WARNING: Skipping missing or invalid file: {file_path}")

                # After writing, check that at least one file of each expected type is present
                namelist = set(zipf.namelist())
                expected_exts = {'.json', '.txt', '.csv'}
                for ext in expected_exts:
                    if not any(name.endswith(ext) for name in namelist):
                        self.logger.warning(f"⚠️ WARNING: ZIP archive missing files with extension: {ext}")

            # Integrity check: test for any corrupted entries
            self.logger.debug("🐛 DEBUG: Verifying ZIP integrity via testzip()")
            with zipfile.ZipFile(zip_path, mode='r') as zipf:
                bad_file = zipf.testzip()
                if bad_file:
                    raise MatchArchiverError(f"Corrupted member in ZIP: {bad_file!r}")

            # Final validation: ensure it's recognized as a zipfile
            if not zipfile.is_zipfile(zip_path):
                raise MatchArchiverError("Resulting file is not a valid ZIP archive")

            size_bytes = zip_path.stat().st_size
            self.logger.info(f"✅ INFO: ZIP archive created successfully at {zip_path} ({size_bytes} bytes)")
            return str(zip_path)

        except Exception as e:
            log_exception(e)
            msg = f"❌ ERROR: Failed to create ZIP archive at {zip_path}: {e}"
            self.logger.error(msg)
            raise MatchArchiverError(msg)

    def _validate_archive(self, zip_path: str) -> bool:
        """Comprehensive archive validation"""
        try:
            # Check ZIP file exists and is valid
            if not os.path.exists(zip_path):
                self.logger.error("ZIP file does not exist")
                return False
            
            if not zipfile.is_zipfile(zip_path):
                self.logger.error("File is not a valid ZIP archive")
                return False
            
            # Check ZIP contents
            with zipfile.ZipFile(zip_path, 'r') as zipf:
                files_in_zip = zipf.namelist()
                
                # Verify minimum required files
                required_patterns = [r'\.json$', r'\.txt$', r'\.csv$']
                for pattern in required_patterns:
                    if not any(re.search(pattern, f) for f in files_in_zip):
                        self.logger.error(f"ZIP missing files matching pattern: {pattern}")
                        return False
                
                # Test ZIP integrity
                zipf.testzip()
            
            # Check file size is reasonable
            zip_size = os.path.getsize(zip_path)
            if zip_size < 1024:  # Less than 1KB is suspicious
                self.logger.warning(f"ZIP file unusually small: {zip_size} bytes")
            elif zip_size > self.MAX_FILE_SIZE:
                self.logger.warning(f"ZIP file very large: {zip_size} bytes")
            
            self.logger.info(f"Archive validation passed: {zip_size:,} bytes")
            return True
            
        except Exception as e:
            log_exception(e)
            self.logger.error(f"Archive validation failed: {e}")
            return False
        
    
    def _cleanup_temporary_files(self) -> None:
        """
        Comprehensive cleanup of all temporary files and directories.
        Uses multiple strategies to ensure complete cleanup even in edge cases.
        """
        cleanup_success = True
        
        # ========== PHASE 1: MAIN ARCHIVE DIRECTORY CLEANUP ==========
        try:
            self.logger.debug(f"🧹 Phase 1: Starting cleanup of main archive directory")
            self.logger.debug(f"Target directory: {self.archive_path}")
            
            if self.archive_path.exists():
                self.logger.debug(f"Directory exists with {len(list(self.archive_path.iterdir()))} items")
                
                # Strategy 1: Standard removal
                try:
                    shutil.rmtree(self.archive_path)
                    self.logger.info(f"✅ Successfully removed archive directory: {self.archive_path}")
                    
                except PermissionError as pe:
                    log_exception(pe)
                    self.logger.warning(f"⚠️ Permission error during standard cleanup: {pe}")
                    cleanup_success = False
                    
                    # Strategy 2: Force permission change and retry
                    try:
                        self.logger.debug("🔧 Attempting permission fix and retry...")
                        self._force_remove_directory(self.archive_path)
                        self.logger.info(f"✅ Force removal successful: {self.archive_path}")
                        cleanup_success = True
                        
                    except Exception as force_error:
                        log_exception(force_error)
                        self.logger.error(f"❌ Force removal failed: {force_error}")
                        
                except Exception as std_error:
                    log_exception(std_error)
                    self.logger.warning(f"⚠️ Standard removal failed: {std_error}")
                    cleanup_success = False
                    
                    # Strategy 3: Individual file removal
                    try:
                        self.logger.debug("🔧 Attempting individual file removal...")
                        self._remove_directory_contents_individually(self.archive_path)
                        self.logger.info(f"✅ Individual removal successful: {self.archive_path}")
                        cleanup_success = True
                        
                    except Exception as individual_error:
                        log_exception(individual_error)
                        self.logger.error(f"❌ Individual removal failed: {individual_error}")
            else:
                self.logger.debug("Directory does not exist, skipping archive cleanup")
                
        except Exception as phase1_error:
            log_exception(phase1_error)
            self.logger.error(f"❌ Phase 1 cleanup failed completely: {phase1_error}")
            cleanup_success = False

        # ========== PHASE 2: TRACKED TEMP FILES CLEANUP ==========
        try:
            self.logger.debug(f"🧹 Phase 2: Cleaning tracked temp files ({len(self.temp_files)} files)")
            
            for temp_file in self.temp_files:
                try:
                    if os.path.exists(temp_file):
                        os.remove(temp_file)
                        self.logger.debug(f"✅ Removed tracked file: {temp_file}")
                    else:
                        self.logger.debug(f"Tracked file already gone: {temp_file}")
                        
                except Exception as file_error:
                    log_exception(file_error)
                    self.logger.warning(f"⚠️ Failed to remove tracked file {temp_file}: {file_error}")
                    cleanup_success = False
                    
        except Exception as phase2_error:
            log_exception(phase2_error)
            self.logger.error(f"❌ Phase 2 cleanup failed: {phase2_error}")
            cleanup_success = False

        # ========== PHASE 3: SCORECARD IMAGES CLEANUP ==========
        try:
            self.logger.debug(f"🧹 Phase 3: Cleaning scorecard images for match {self.match_id}")
            temp_dir = PROJECT_ROOT / "data" / "temp_scorecard_images"

            if temp_dir.exists():
                user_dir = temp_dir / secure_filename(str(self.username))
                match_images = []
                for source_dir in (user_dir, temp_dir):
                    if source_dir.exists():
                        match_images.extend(
                            path for path in source_dir.glob(f"{self.match_id}_*")
                            if path.is_file()
                        )

                images_removed = 0
                for img_path in match_images:
                    try:
                        if img_path.exists():
                            img_path.unlink()
                            images_removed += 1
                            self.logger.debug(f"✅ Removed scorecard image: {img_path.name}")
                        else:
                            self.logger.debug(f"Scorecard image not found: {img_path.name}")
                            
                    except Exception as img_error:
                        log_exception(img_error)
                        self.logger.warning(f"⚠️ Failed to remove image {img_path.name}: {img_error}")
                        cleanup_success = False
                
                self.logger.debug(f"Removed {images_removed} scorecard images for this match")
                
                # Clean up old images (older than 2 hours) to prevent accumulation
                self._cleanup_old_scorecard_images(temp_dir)

                # Remove empty user directories, then the root if empty.
                self._cleanup_empty_temp_directory(temp_dir)
                
            else:
                self.logger.debug("Scorecard temp directory does not exist")
                
        except Exception as phase3_error:
            log_exception(phase3_error)
            self.logger.error(f"❌ Phase 3 cleanup failed: {phase3_error}")
            cleanup_success = False

        # ========== PHASE 4: FINAL VALIDATION & REPORTING ==========
        try:
            self.logger.debug("🧹 Phase 4: Final validation and reporting")
            
            # Check if main directory still exists
            if self.archive_path.exists():
                remaining_items = list(self.archive_path.iterdir())
                self.logger.warning(f"⚠️ Archive directory still exists with {len(remaining_items)} items: {[item.name for item in remaining_items]}")
                cleanup_success = False
            
            # Report overall status
            if cleanup_success:
                self.logger.info(f"🎉 Complete cleanup successful for match {self.match_id}")
            else:
                self.logger.warning(f"⚠️ Partial cleanup completed with some issues for match {self.match_id}")
                
        except Exception as phase4_error:
            log_exception(phase4_error)
            self.logger.error(f"❌ Phase 4 validation failed: {phase4_error}")

    def _force_remove_directory(self, directory_path: Path) -> None:
        """
        Force remove directory by changing permissions and retrying.
        Handles Windows and Unix permission issues.
        """
        import stat
        
        def handle_remove_readonly(func, path, exc):
            """Error handler for permission issues"""
            if os.path.exists(path):
                # Change permissions and retry
                os.chmod(path, stat.S_IWRITE | stat.S_IREAD)
                func(path)
        
        try:
            # Try with error handler for read-only files
            shutil.rmtree(directory_path, onerror=handle_remove_readonly)
            
        except Exception as e:
            log_exception(e)
            self.logger.debug(f"Force removal attempt failed: {e}")
            raise

    def _remove_directory_contents_individually(self, directory_path: Path) -> None:
        """
        Remove directory contents file by file, then remove empty directories.
        Last resort cleanup method.
        """
        if not directory_path.exists():
            return
        
        files_removed = 0
        dirs_removed = 0
        
        # First pass: Remove all files
        for item in directory_path.rglob('*'):
            if item.is_file():
                try:
                    item.unlink()
                    files_removed += 1
                    self.logger.debug(f"Individually removed file: {item.name}")
                except Exception as e:
                    log_exception(e)
                    self.logger.debug(f"Failed to remove file {item.name}: {e}")
                    # Try force removal for this file
                    try:
                        import stat
                        item.chmod(stat.S_IWRITE)
                        item.unlink()
                        files_removed += 1
                        self.logger.debug(f"Force removed file: {item.name}")
                    except Exception as force_e:
                        log_exception(force_e)
                        self.logger.warning(f"Could not force remove file {item.name}: {force_e}")
        
        # Second pass: Remove empty directories (bottom-up)
        for item in sorted(directory_path.rglob('*'), key=lambda p: len(str(p)), reverse=True):
            if item.is_dir() and item != directory_path:
                try:
                    item.rmdir()  # Only works if empty
                    dirs_removed += 1
                    self.logger.debug(f"Removed empty directory: {item.name}")
                except OSError:
                    log_exception(source="backend")
                    pass  # Directory not empty, skip
        
        # Finally remove the main directory
        try:
            directory_path.rmdir()
            dirs_removed += 1
            self.logger.debug(f"Removed main directory: {directory_path.name}")
        except OSError as e:
            log_exception(e)
            remaining = list(directory_path.iterdir()) if directory_path.exists() else []
            self.logger.warning(f"Could not remove main directory: {e}. Remaining items: {[item.name for item in remaining]}")
        
        self.logger.debug(f"Individual cleanup: {files_removed} files, {dirs_removed} directories removed")

    def _cleanup_old_scorecard_images(self, temp_dir: Path) -> None:
        """Clean up scorecard images older than 2 hours to prevent accumulation"""
        try:
            import time
            current_time = time.time()
            two_hours_ago = current_time - 7200  # 2 hours in seconds
            
            old_files_removed = 0
            allowed_suffixes = {".png", ".jpg", ".webp"}
            for file_path in temp_dir.rglob("*"):
                try:
                    if file_path.is_file() and file_path.suffix.lower() in allowed_suffixes:
                        file_age = file_path.stat().st_mtime
                        if file_age < two_hours_ago:
                            file_path.unlink()
                            old_files_removed += 1
                            self.logger.debug(f"Removed old scorecard image: {file_path.name}")
                except Exception as old_cleanup_error:
                    log_exception(old_cleanup_error)
                    self.logger.debug(f"Error removing old file {file_path.name}: {old_cleanup_error}")
            
            if old_files_removed > 0:
                self.logger.debug(f"Cleaned up {old_files_removed} old scorecard images")
                
        except Exception as e:
            log_exception(e)
            self.logger.debug(f"Error during old image cleanup: {e}")

    def _cleanup_empty_temp_directory(self, temp_dir: Path) -> None:
        """Remove empty user directories, followed by the empty root."""
        try:
            if temp_dir.exists():
                child_dirs = sorted(
                    (path for path in temp_dir.rglob("*") if path.is_dir()),
                    key=lambda path: len(path.parts),
                    reverse=True,
                )
                for child_dir in child_dirs:
                    try:
                        child_dir.rmdir()
                    except OSError:
                        pass
                try:
                    temp_dir.rmdir()
                except OSError:
                    contents = [item.name for item in temp_dir.iterdir()]
                    self.logger.debug(
                        "Temp directory not empty, contains: %s", contents
                    )
                else:
                    self.logger.debug(f"✅ Removed empty temp directory: {temp_dir}")
        except Exception as e:
            log_exception(e)
            self.logger.debug(f"Could not remove temp directory: {e}")


    def _cleanup_on_error(self) -> None:
        """Clean up files created before error occurred"""
        try:
            self._cleanup_temporary_files()
            
            # Also remove any partial ZIP file
            zip_path = Path("data") / self.filenames['zip']
            if zip_path.exists():
                zip_path.unlink()
                self.logger.debug("Removed partial ZIP file after error")
                
        except Exception as e:
            log_exception(e)
            self.logger.warning(f"Error cleanup failed (non-critical): {e}")

    def get_archive_info(self) -> Dict[str, Any]:
        """Get information about the created archive"""
        zip_path = Path("data") / self.filenames['zip']
        
        if not zip_path.exists():
            return {"error": "Archive not found"}
        
        try:
            with zipfile.ZipFile(zip_path, 'r') as zipf:
                files_info = []
                total_size = 0
                
                for file_info in zipf.filelist:
                    files_info.append({
                        "filename": file_info.filename,
                        "size": file_info.file_size,
                        "compressed_size": file_info.compress_size,
                        "compression_ratio": f"{(1 - file_info.compress_size / file_info.file_size) * 100:.1f}%" if file_info.file_size > 0 else "0%"
                    })
                    total_size += file_info.file_size
                
                return {
                    "zip_path": str(zip_path),
                    "zip_size": os.path.getsize(zip_path),
                    "total_uncompressed_size": total_size,
                    "file_count": len(files_info),
                    "files": files_info,
                    "created": datetime.fromtimestamp(os.path.getctime(zip_path)).isoformat(),
                    "match_id": self.match_id,
                    "teams": f"{self.team_home} vs {self.team_away}"
                }
                
        except Exception as e:
            log_exception(e)
            return {"error": f"Failed to read archive info: {e}"}


def find_original_json_file(match_id: str, base_path: str = "data/matches") -> Optional[str]:
    """
    Find the original JSON file for a given match_id with enhanced error handling
    
    Args:
        match_id: The match identifier to search for
        base_path: Directory to search in (default: "data/matches")
        
    Returns:
        str: Path to the JSON file if found, None otherwise
    """
    logger = logging.getLogger(__name__)
    
    try:
        base_path = Path(base_path)
        
        if not base_path.exists():
            logger.warning(f"Base path does not exist: {base_path}")
            return None
        
        if not base_path.is_dir():
            logger.warning(f"Base path is not a directory: {base_path}")
            return None

        # D1: O(1) direct lookup by match_id filename first
        direct_path = base_path / f"match_{match_id}.json"
        if direct_path.is_file():
            try:
                with open(direct_path, 'r', encoding='utf-8') as f:
                    data = json.load(f)
                if data.get('match_id') == match_id:
                    logger.debug(f"Found match file (direct): {direct_path}")
                    return str(direct_path)
            except (json.JSONDecodeError, IOError) as e:
                log_exception(e, source="backend")
                logger.warning(f"Error reading {direct_path}: {e}")

        # Fallback: O(N) scan for legacy files
        json_files = list(base_path.glob("*.json"))

        for json_file in json_files:
            try:
                with open(json_file, 'r', encoding='utf-8') as f:
                    data = json.load(f)

                if data.get('match_id') == match_id:
                    logger.debug(f"Found match file: {json_file}")
                    return str(json_file)

            except (json.JSONDecodeError, IOError) as e:
                log_exception(e)
                logger.warning(f"Error reading {json_file}: {e}")
                continue

        logger.warning(f"No JSON file found for match_id: {match_id}")
        return None
        
    except Exception as e:
        log_exception(e)
        logger.error(f"Error searching for match file: {e}")
        return None


# Production-level utility functions
def validate_archive_environment() -> Dict[str, Any]:
    """Validate the environment is ready for archiving"""
    logger = logging.getLogger(__name__)
    issues = []
    
    # Check data directory
    data_dir = Path("data")
    if not data_dir.exists():
        issues.append("Data directory does not exist")
    elif not os.access(data_dir, os.W_OK):
        issues.append("Data directory is not writable")
    
    # Check required modules
    required_modules = ['json', 'csv', 'zipfile', 'tabulate']
    for module in required_modules:
        try:
            __import__(module)
        except ImportError:
            log_exception(source="backend")
            issues.append(f"Required module missing: {module}")
    
    # Check disk space (if more than 100MB available)
    try:
        statvfs = os.statvfs(data_dir)
        free_space = statvfs.f_frsize * statvfs.f_bavail
        if free_space < 100 * 1024 * 1024:  # Less than 100MB
            issues.append(f"Low disk space: {free_space / 1024 / 1024:.1f}MB available")
    except (AttributeError, OSError):
        log_exception(source="backend")
        # os.statvfs not available on Windows
        pass
    
    return {
        "ready": len(issues) == 0,
        "issues": issues,
        "data_directory": str(data_dir.absolute()),
        "timestamp": datetime.now().isoformat()
    }
