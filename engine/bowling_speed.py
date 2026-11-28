"""Presentation-only speed sampling; all state is JSON checkpoint compatible.

Hash-derived private streams never consume the simulation or commentary RNG.
The match freezes presets and keeps baselines plus a gently drifting spell pace.
"""
import copy
import hashlib
import logging
import math
from pathlib import Path
import random

import yaml

from engine.player import BOWLING_TYPES

logger = logging.getLogger(__name__)


def validate_config(config):
    if config.get('version') != 1 or not isinstance(config.get('enabled'), bool):
        raise ValueError('Unsupported bowling speed configuration')
    if set(config['styles']) != set(BOWLING_TYPES):
        raise ValueError('Speed profiles must cover every bowling style')
    for profile in config['styles'].values():
        for kind in ('stock', 'slower', 'quicker'):
            lo, hi = profile[kind]
            if not all(math.isfinite(v) for v in (lo, hi)) or not 40 <= lo < hi <= 165:
                raise ValueError('Invalid speed bounds')
        if not 0 < profile['deviation'] <= 5 or not 0 < profile['reduction'] <= 30:
            raise ValueError('Invalid speed variation')
    if set(config['formats']) != {'T20', 'T10', 'Hundred', 'ListA', 'FC'}:
        raise ValueError('Speed probabilities must cover every match format')
    for base in config['formats'].values():
        for delta in [(0, 0), *config['pitches'].values()]:
            probabilities = [a + b for a, b in zip(base, delta)]
            if len(base) != 2 or len(delta) != 2 or not all(math.isfinite(p) and 0 <= p <= 1 for p in probabilities) or sum(probabilities) > 1:
                raise ValueError('Invalid delivery variation probabilities')
    return config


def new_state(seed, config=None):
    if config is None:
        path = Path(__file__).resolve().parents[1] / 'config/bowling_speed_defaults.yaml'
        config = yaml.safe_load(path.read_text())
    return {'config': copy.deepcopy(validate_config(config)),
            'seed': hashlib.sha256(str(seed).encode()).hexdigest(),
            'sequence': 0, 'bowlers': {}, 'unknown_styles': []}


def attach_speed(state, outcome, bowler_key, bowling_type, pitch, match_format):
    if 'delivery_speed_kph' in outcome:
        return  # A no-ball's secondary calculation is not a second delivery.
    config = state['config']
    if not config['enabled']:
        return
    style = (bowling_type or '').strip()
    profile = config['styles'].get(style)
    if profile is None:
        if style not in state['unknown_styles']:
            logger.warning('Omitting delivery speed for unknown bowling style %r', style)
            state['unknown_styles'].append(style)
        return
    key = str(bowler_key) + ':' + style
    rng = random.Random(hashlib.sha256(f"{state['seed']}:{key}:{state['sequence']}".encode()).digest())
    state['sequence'] += 1
    lo, hi = profile['stock']
    if key not in state['bowlers']:
        baseline_rng = random.Random(hashlib.sha256(f"{state['seed']}:{key}:baseline".encode()).digest())
        margin = min(2, (hi - lo) / 4)
        state['bowlers'][key] = {
            'baseline': baseline_rng.triangular(lo + margin, hi - margin), 'drift': 0.0}
    bowler = state['bowlers'][key]
    bowler['drift'] = max(-1.5, min(1.5, bowler['drift'] * .9 + rng.uniform(-.3, .3)))
    slow, quick = config['formats'].get(match_format, [0.04, 0.05])
    ds, dq = config['pitches'].get(pitch, [0, 0])
    roll = rng.random()
    kind = 'slower' if roll < slow + ds else 'quicker' if roll < slow + ds + quick + dq else 'stock'
    target = bowler['baseline'] + bowler['drift']
    target += -profile['reduction'] if kind == 'slower' else 4 if kind == 'quicker' else 0
    lo, hi = profile[kind]
    margin = min(.5, (hi - lo) / 4)
    target = max(lo + margin, min(hi - margin, target))
    # Rejection sampling avoids piles of identical values at clipped endpoints.
    speed = target
    for _ in range(100):
        speed = rng.gauss(target, profile['deviation'])
        if lo <= speed <= hi:
            break
    outcome['delivery_speed_kph'] = round(max(lo, min(hi, speed)), 1)
    outcome['delivery_variation'] = kind

    if isinstance(outcome.get('delivery'), dict):
        outcome['delivery'].update(delivery_speed_kph=outcome['delivery_speed_kph'],
                                   delivery_variation=kind)
