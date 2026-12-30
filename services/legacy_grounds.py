"""Stadium records for the text-only home grounds of older teams.

A legacy ground is one ``stadiums`` row (kind ``legacy``) per legacy team, so
tournaments can refer to it by ID. Only its name and pitch are real: matches
there keep the original engine path, without boundaries, outfield speed or
temperature. The other profile fields hold neutral values nothing reads.
"""
from datetime import datetime
from uuid import NAMESPACE_URL, uuid5

from database import db
from database.models import Stadium, StadiumRevision, Team
from engine.format_catalog import SUPPORTED_FORMATS
from engine.ground_config import get_pitch_options

SLUG = 'legacy-team-'


def pitch_choices():
    return [option['key'] for option in get_pitch_options('T20')]


def _profile(name, pitch):
    from services.stadiums import neutral_profile, validate_profile
    return validate_profile({**neutral_profile(name), 'pitch_defaults': {fmt: pitch for fmt in SUPPORTED_FORMATS}})


def ensure_legacy_grounds():
    """Create missing records. Teams are only read, so reruns change nothing."""
    known = {slug for (slug,) in db.session.query(Stadium.slug).filter(Stadium.slug.like(SLUG + '%'))}
    created = 0
    teams = db.session.query(Team.id, Team.user_id, Team.home_ground, Team.pitch_preference).filter(
        Team.venue_mode == 'legacy', Team.is_placeholder.isnot(True), Team.user_id.isnot(None)).all()
    for team_id, user_id, name, pitch in teams:
        slug = f'{SLUG}{team_id}'
        if slug in known or not (name or '').strip():
            continue
        profile = _profile(name, pitch if pitch in pitch_choices() else 'Hard')
        ident = str(uuid5(NAMESPACE_URL, 'simcricketx:' + slug))
        db.session.add(Stadium(id=ident, slug=slug, owner_user_id=user_id, kind='legacy'))
        db.session.flush()
        db.session.add(StadiumRevision(stadium_id=ident, revision=1, **profile))
        created += 1
    db.session.commit()
    return created


def _belongs(ground, team):
    # SQLite reuses the IDs of deleted teams. A real owner predates its ground.
    return bool(ground and team and ground.owner_user_id == team.user_id
        and not (team.created_at and ground.created_at and team.created_at > ground.created_at))


def team_ground(team):
    ground = Stadium.query.filter_by(slug=f'{SLUG}{team.id}', kind='legacy').first()
    return ground if _belongs(ground, team) else None


def ground_team(ground):
    team = db.session.get(Team, int(ground.slug[len(SLUG):]))
    return team if _belongs(ground, team) else None


def ground_label(stadium):
    """Tell same-named grounds apart in pickers. Takes a stadium_dict()."""
    if stadium['kind'] != 'legacy':
        return stadium['name']
    return ' · '.join(filter(None, (stadium['name'], 'Legacy', stadium['team_name'], stadium['pitch_defaults']['T20'])))


def edit_ground(ground, expected, name, pitch):
    """Save a new revision and keep the team that still plays there in step."""
    if pitch not in pitch_choices():
        raise ValueError('Choose a valid pitch.')
    profile = _profile(name, pitch)
    changed = Stadium.query.filter_by(id=ground.id, kind='legacy', status='active', current_revision=expected).update(
        {'current_revision': expected + 1, 'updated_at': datetime.utcnow()}, synchronize_session=False)
    if not changed:
        raise ValueError('This ground changed. Reload before saving.')
    db.session.add(StadiumRevision(stadium_id=ground.id, revision=expected + 1, **profile))
    team = ground_team(ground)
    if team and team.venue_mode == 'legacy':
        team.home_ground, team.pitch_preference = profile['name'], pitch
        team.updated_at = datetime.utcnow()


def retire_team_ground(team):
    """Hide a deleted team's ground, unless a tournament or tour still needs it."""
    from services.stadium_tuning import stadium_usage
    ground = team_ground(team)
    if ground and not stadium_usage(ground)['tournaments']:
        ground.status = 'retired'
