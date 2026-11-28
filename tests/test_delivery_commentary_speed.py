"""Speed is presentation metadata: bounded, resumable and cricket-neutral."""
import copy
import json
import random
from collections import Counter

import pytest

from engine.bowling_speed import attach_speed, new_state, validate_config
from engine.delivery_commentary import delivery_heading, outcome_label
from engine.match import Match
from tests.test_bowler_consecutive_guards import _build_match_data


@pytest.mark.parametrize('runs,label', enumerate(['No Runs', 'ONE', 'TWO', 'THREE', 'FOUR', 'FIVE', 'SIX', 'SEVEN']))
def test_run_labels(runs, label):
    assert delivery_heading({'runs': runs, 'delivery_speed_kph': 138.7}) == f'{label}, 138.7 Km/h, '


@pytest.mark.parametrize('outcome,label', [
    ({'runs': 1, 'is_extra': True, 'extra_type': 'Wide'}, 'WIDE'),
    ({'runs': 2, 'is_extra': True, 'extra_type': 'Wide'}, 'TWO WIDES'),
    ({'runs': 1, 'is_extra': True, 'extra_type': 'Byes'}, 'ONE BYE'),
    ({'runs': 2, 'is_extra': True, 'extra_type': 'Leg Bye'}, 'TWO LEG BYES'),
    ({'runs': 5, 'is_extra': True, 'extra_type': 'No Ball', 'bat_runs': 4}, 'NO BALL + FOUR'),
    ({'runs': 3, 'is_extra': True, 'extra_type': 'No Ball', 'extra_components': {'No Ball': 1, 'Byes': 2}}, 'NO BALL + TWO BYES'),
    ({'batter_out': True, 'wicket_type': 'Bowled'}, 'OUT'),
    ({'batter_out': True, 'wicket_type': 'Run Out', 'runs': 1}, 'OUT, ONE completed'),
    ({'batter_out': True, 'wicket_type': 'Run Out', 'delivery': {'completed_runs': 0}}, 'OUT'),
])
def test_special_labels(outcome, label):
    assert outcome_label(outcome) == label


def sample(state, style='Fast-medium', pitch='Hard', fmt='T20', n=1):
    events = []
    for _ in range(n):
        event = {}
        attach_speed(state, event, 'away:42', style, pitch, fmt)
        events.append(event)
    return events


@pytest.mark.parametrize('style', ['Fast', 'Fast-medium', 'Medium-fast', 'Medium', 'Off spin', 'Leg spin', 'Finger spin', 'Wrist spin'])
def test_bounded_clustered_distribution(style):
    state = new_state('distribution')
    events = sample(state, style, n=3000)
    profile = state['config']['styles'][style]
    for event in events:
        lo, hi = profile[event['delivery_variation']]
        assert lo <= event['delivery_speed_kph'] <= hi
    stock = [e['delivery_speed_kph'] for e in events if e['delivery_variation'] == 'stock']
    baseline = next(iter(state['bowlers'].values()))['baseline']
    assert abs(sum(stock) / len(stock) - baseline) < 1
    assert len(stock) > 2000
    assert len(set(stock)) > 30


def test_pitch_and_format_affect_variation_not_bounds():
    green = Counter(e['delivery_variation'] for e in sample(new_state('same'), pitch='Green', n=5000))
    dead = Counter(e['delivery_variation'] for e in sample(new_state('same'), pitch='Dead', n=5000))
    fc = Counter(e['delivery_variation'] for e in sample(new_state('same'), fmt='FC', n=5000))
    assert dead['slower'] > green['slower'] + 250
    assert green['slower'] > fc['slower']


def test_rng_isolation_idempotence_and_json_resume():
    before = random.getstate()
    state = new_state(before)
    event = sample(state)[0]
    saved = json.loads(json.dumps(state))
    attach_speed(state, event, 'away:42', 'Fast-medium', 'Hard', 'T20')
    assert state == saved
    assert sample(state, n=50) == sample(saved, n=50)
    assert random.getstate() == before


def test_unknown_style_and_configuration_validation():
    state = new_state('test')
    assert sample(state, style=None) == [{}]
    assert sample(state, style='Unknown') == [{}]
    config = copy.deepcopy(state['config'])
    config['styles']['Fast']['stock'] = [153, 140]
    with pytest.raises(ValueError):
        validate_config(config)
    config = copy.deepcopy(state['config'])
    config['formats']['T20'] = [.9, .9]
    with pytest.raises(ValueError):
        validate_config(config)


@pytest.mark.parametrize('fmt', ['T20', 'T10', 'ListA', 'Hundred', 'FC'])
def test_match_results_unchanged_by_speeds(fmt, monkeypatch):
    monkeypatch.setattr('engine.match.print', lambda *a, **kw: None)
    def run(enabled):
        random.seed(735)
        match = Match(_build_match_data(fmt))
        match.bowling_speed_state['config']['enabled'] = enabled
        cricket = []
        for _ in range(45):
            result = match.next_ball()
            cricket.append((match.score, match.wickets, match.current_over, match.current_ball,
                            copy.deepcopy(match.batsman_stats), copy.deepcopy(match.bowler_stats)))
        return cricket, match, result
    enabled, match, result = run(True)
    disabled, _, _ = run(False)
    assert enabled == disabled
    assert 'Km/h' in result['commentary']
    assert 'run(s)' not in result['commentary']


def test_fc_and_hundred_speed_checkpoint_roundtrip(monkeypatch):
    monkeypatch.setattr('engine.match.print', lambda *a, **kw: None)
    from engine.hundred_snapshot import serialize, restore
    for fmt in ('FC', 'Hundred'):
        match = Match(_build_match_data(fmt))
        for _ in range(8):
            match.next_ball()
        snap = match.serialize_fc_snapshot() if fmt == 'FC' else serialize(match)
        snap = json.loads(json.dumps(snap))
        resumed = Match(_build_match_data(fmt))
        if fmt == 'FC':
            resumed.restore_fc_snapshot(snap)
        else:
            restore(resumed, snap)
        assert sample(match.bowling_speed_state, n=30) == sample(resumed.bowling_speed_state, n=30)


def test_commentary_variation_filter():
    from engine.commentary_engine import CommentaryEngine
    engine = CommentaryEngine()
    engine.events = {'dot': [{'text': 'A slower ball.'}, {'text': 'A quicker one.'}, {'text': 'Defended.'}]}
    for _ in range(20):
        assert engine._select_template('dot', {'delivery_variation': 'stock'}) == 'Defended.'


@pytest.mark.parametrize('fmt', ['T20', 'Hundred'])
def test_super_over_speed_and_checkpoint(fmt, monkeypatch):
    from tests.test_captaincy import match_data, quiet_match
    monkeypatch.setattr('engine.match.print', lambda *a, **kw: None)
    data = match_data(fmt)
    data['is_knockout'] = True
    match = quiet_match(data)
    match.innings = 4
    match._setup_super_over()
    match.start_super_over('home')
    first = match.next_super_over_ball()
    assert 'Km/h' in first['commentary']
    assert 'run(s)' not in first['commentary']
    snapshot = json.loads(json.dumps(match.serialize_super_over_snapshot()))
    restored = quiet_match(data)
    restored.restore_super_over_snapshot(snapshot)
    expected = match.next_super_over_ball()
    actual = restored.next_super_over_ball()
    assert actual['commentary'] == expected['commentary']
    assert restored.bowling_speed_state == match.bowling_speed_state


def test_legacy_fc_snapshot_initializes_speed_without_rewriting_log(monkeypatch):
    monkeypatch.setattr('engine.match.print', lambda *a, **kw: None)
    match = Match(_build_match_data('FC'))
    match.next_ball()
    snapshot = match.serialize_fc_snapshot()
    snapshot.pop('bowling_speed_state')
    original_log = list(snapshot['commentary'])
    restored = Match(_build_match_data('FC'))
    restored.restore_fc_snapshot(snapshot)
    assert restored.commentary == original_log
    assert 'Km/h' in restored.next_ball()['commentary']


@pytest.mark.parametrize('event,label', [
    ({'runs': 0}, 'No Runs'),
    ({'runs': 2}, 'TWO'),
    ({'runs': 1, 'is_extra': True, 'extra_type': 'Wide'}, 'WIDE'),
    ({'runs': 2, 'is_extra': True, 'extra_type': 'Byes'}, 'TWO BYES'),
    ({'runs': 1, 'is_extra': True, 'extra_type': 'No Ball'}, 'NO BALL + FOUR'),
    ({'runs': 0, 'batter_out': True, 'wicket_type': 'Bowled'}, 'OUT'),
])
def test_resolved_delivery_heading(event, label, monkeypatch):
    monkeypatch.setattr('engine.match.print', lambda *a, **kw: None)
    def outcome(**kwargs):
        result = {'runs': 4 if kwargs.get('allow_extras') is False else 0,
                  'batter_out': False, 'is_extra': False, 'description': 'Played.'}
        if kwargs.get('allow_extras') is not False:
            result.update(event)
        return result
    monkeypatch.setattr('engine.match.calculate_outcome', outcome)
    match = Match(_build_match_data())
    result = match.next_ball()
    assert f' - {label}, ' in result['commentary']
    assert 'Km/h' in result['commentary']
    assert 'run(s)' not in result['commentary']
    assert match.bowling_speed_state['sequence'] == 1


def test_hundred_no_ball_penalty_label():
    assert outcome_label({'runs': 6, 'bat_runs': 4, 'is_extra': True,
                          'extra_type': 'No Ball'}) == 'TWO NO BALLS + FOUR'



def test_frozen_configuration_and_structured_delivery():
    state = new_state('frozen')
    config = copy.deepcopy(state['config'])
    frozen = new_state('frozen', config)
    config['styles']['Fast']['stock'] = [150, 155]
    assert frozen['config'] == state['config']
    outcome = {'delivery': {'total_runs': 2}}
    attach_speed(state, outcome, 'away:42', 'Fast', 'Hard', 'T20')
    assert outcome['delivery']['delivery_speed_kph'] == outcome['delivery_speed_kph']
    assert outcome['delivery']['total_runs'] == 2
