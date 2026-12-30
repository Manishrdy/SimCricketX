"""Stadium identity, access, immutable revisions and simple profile validation."""
from copy import deepcopy
from functools import lru_cache
import json
import math
from pathlib import Path
import re
import unicodedata
from uuid import uuid4, uuid5, NAMESPACE_URL

from database import db
from database.models import Stadium, StadiumRevision
from engine.format_catalog import SUPPORTED_FORMATS
from engine.ground_config import get_pitch_options

PROFILE_FIELDS = ('name', 'pitch_defaults', 'outfield_speed', 'dimensions_m', 'average_temperature_c')
BOUNDARIES = ('straight_a', 'straight_b', 'square_a', 'square_b')


def neutral_profile(name='Custom stadium', pitch='Hard'):
    return {
        'name': name,
        'pitch_defaults': {fmt: pitch if pitch in [p['key'] for p in get_pitch_options(fmt)] else 'Hard'
                           for fmt in SUPPORTED_FORMATS},
        'outfield_speed': 1.0,
        'dimensions_m': {key: 70.0 for key in BOUNDARIES},
        'average_temperature_c': 22.0,
    }


def number(value, low, high, label):
    if isinstance(value, bool) or not isinstance(value, (float, int)) or not math.isfinite(value) or not low <= value <= high:
        raise ValueError(f'{label} must be a finite number between {low} and {high}.')
    return value


def temperature_wear_multiplier(temperature):
    return max(.85, min(1.15, 1 + .01 * (temperature - 22)))



def validate_profile(profile):
    if not isinstance(profile, dict):
        raise ValueError('Stadium profile must be an object.')
    unknown = set(profile) - set(PROFILE_FIELDS)
    if unknown:
        raise ValueError('Unsupported stadium fields: ' + ', '.join(sorted(unknown)) + '.')
    try:
        name = profile['name']
        if not isinstance(name, str) or not 1 <= len(name.strip()) <= 100:
            raise ValueError('Stadium name must contain 1–100 characters.')
        pitches = profile['pitch_defaults']
        if not isinstance(pitches, dict) or set(pitches) != set(SUPPORTED_FORMATS):
            raise ValueError('A default pitch is required for every format.')
        for fmt, pitch in pitches.items():
            if not isinstance(pitch, str) or pitch not in [p['key'] for p in get_pitch_options(fmt)]:
                raise ValueError(f'Invalid default pitch for {fmt}.')
        dimensions = profile['dimensions_m']
        if not isinstance(dimensions, dict) or set(dimensions) != set(BOUNDARIES):
            raise ValueError('Four fixed boundary distances are required.')
        for key in BOUNDARIES:
            number(dimensions[key], 40, 100, key)
        number(profile['outfield_speed'], .9, 1.1, 'Outfield speed')
        number(profile['average_temperature_c'], -20, 55, 'Average temperature')
    except (KeyError, TypeError) as exc:
        raise ValueError('Incomplete or invalid stadium profile.') from exc
    result = deepcopy(profile)
    result['name'] = name.strip()
    return result


def visible_stadiums(user_id, active=True):
    query = Stadium.query.filter(db.or_(Stadium.kind == 'official', Stadium.owner_user_id == user_id))
    if active:
        query = query.filter_by(status='active')
    return query


def accessible_stadium(stadium_id, user_id, active=True):
    row = visible_stadiums(user_id, active).filter_by(id=str(stadium_id)).first()
    if row is None:
        raise ValueError('Choose an accessible, active stadium.')
    return row


def current_profile(stadium):
    from services.stadium_tuning import revision_record
    if stadium.current_profile_version not in (2, 3):
        raise ValueError('Unsupported stadium profile version.')
    row = revision_record(stadium) if stadium.current_profile_version == 3 else db.session.get(StadiumRevision, (stadium.id, stadium.current_revision))
    if row is None:
        raise ValueError('Stadium profile is unavailable.')
    fields = (*PROFILE_FIELDS, 'format_settings') if stadium.current_profile_version == 3 else PROFILE_FIELDS
    return {key: deepcopy(getattr(row, key)) for key in fields}


def stadium_dict(stadium):
    result = {'id': stadium.id, 'kind': stadium.kind, 'status': stadium.status,
              'revision': stadium.current_revision, 'schema_version': stadium.current_profile_version, **current_profile(stadium)}
    if stadium.kind == 'legacy':
        from services.legacy_grounds import ground_team
        team = ground_team(stadium)
        result.update(team_id=team.id if team else None, team_name=team.name if team else '')
    return result


def create_custom(user_id, profile):
    profile = validate_profile(profile)
    ident = str(uuid4())
    stadium = Stadium(id=ident, slug='custom-' + ident, owner_user_id=user_id, kind='custom')
    db.session.add(stadium)
    db.session.flush()
    db.session.add(StadiumRevision(stadium_id=ident, revision=1, **profile))
    return stadium


def team_venue_error(team, user_id):
    if team.venue_mode == 'legacy':
        return None
    try:
        accessible_stadium(team.stadium_id, user_id)
    except ValueError as exc:
        return str(exc)
    return None


def official_id(slug):
    return str(uuid5(NAMESPACE_URL, 'simcricketx:stadium:' + slug))


@lru_cache(maxsize=1)
def official_locations():
    """Browsing-only country/city data keyed by official stadium ID.

    Kept apart from stadium_catalogue.json, whose contents are pinned by the
    hash in scripts/append_official_stadiums.py. Never feeds match conditions.
    """
    path = Path(__file__).resolve().parent.parent / 'config/stadium_locations.json'
    entries = json.loads(path.read_text(encoding='utf-8'))
    return {official_id(slug): {**entry, 'slug': slug} for slug, entry in entries.items()}


@lru_cache(maxsize=1)
def _country_maps():
    path = Path(__file__).resolve().parent.parent / 'config/stadium_maps.json'
    return json.loads(path.read_text(encoding='utf-8'))


def country_map(country, locations):
    """Outline ID and one marker per city, or None for a country without a map."""
    outline = _country_maps().get(country)
    if not outline:
        return None
    left, x_scale, top, y_scale = outline['place']
    cities = {}
    for location in locations:
        if location.get('at'):
            lat, lon = location['at']
            city = cities.setdefault(location['city'], {'city': location['city'], 'count': 0,
                'x': round(left + lon * x_scale, 1), 'y': round(top - lat * y_scale, 1)})
            city['count'] += 1
    return {'id': outline['id'], 'cities': list(cities.values())}


def search_words(text):
    """Fold accents, case and punctuation. Mirrored in stadium_catalogue.js."""
    text = unicodedata.normalize('NFKD', text)
    text = ''.join(c for c in text if not unicodedata.combining(c)).lower()
    return re.sub(r'[^a-z0-9]+', ' ', re.sub("['\u2019]", '', text)).strip()


def stadium_search_text(name, location=None):
    location = location or {}
    text = search_words(' '.join([name, *(location.get(k, '') for k in ('city', 'country', 'aliases', 'slug'))]))
    # "M. A. Chidambaram" should also be found by typing "MA Chidambaram".
    initials = [run.replace(' ', '') for run in re.findall(r'\b[a-z](?: [a-z])+\b', text)]
    return ' '.join([text, *initials])


def stadium_matches(search_text, query):
    """Every typed word must start a word in the stadium's search text."""
    return all(f' {word}' in f' {search_text}' for word in search_words(query).split())


def seed_catalogue():
    """Seed reviewed identity data and explicitly labelled estimated profiles."""
    path = Path(__file__).resolve().parent.parent / 'config/stadium_catalogue.json'
    if not path.exists():
        return
    for entry in json.loads(path.read_text()):
        ident = official_id(entry['slug'])
        if db.session.get(Stadium, ident):
            continue
        profile = validate_profile(entry['profile'])
        db.session.add(Stadium(id=ident, slug=entry['slug'], kind='official'))
        db.session.flush()
        db.session.add(StadiumRevision(stadium_id=ident, revision=1, **profile))
    db.session.commit()


def team_stadium_name(team):
    if team.venue_mode != 'stadium' or not team.stadium_id:
        return team.home_ground
    row = db.session.get(Stadium, team.stadium_id)
    if row is None:
        return team.home_ground
    return current_profile(row)['name']
