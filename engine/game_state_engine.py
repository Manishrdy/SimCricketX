"""
Game State Momentum Engine (GSME)
==================================

Computes a holistic game-state adjustment vector from the last 18 balls of
match history and applies it to raw outcome probability weights.

Inputs consumed
───────────────
• ball_history      : list[dict] – circular window of last ≤18 deliveries.
                      Each entry produced by _make_ball_event() in match.py:
                        {
                          'label':       str,   # 'Dot','Single','Double','Three',
                                                 # 'Four','Six','Wicket',
                                                 # 'Wide','NoBall','Byes','LegBye'
                          'runs':        int,   # bat-runs on the delivery
                          'is_wicket':   bool,
                          'is_boundary': bool,  # Four or Six (not extra)
                          'is_six':      bool,
                          'is_dot':      bool,  # zero bat-runs, not extra
                          'is_extra':    bool,
                        }
• score             : int   – current batting score
• current_over      : int   – 0-indexed over number (0–19)
• current_ball      : int   – 0-indexed ball within over (0–5)
• wickets           : int   – wickets fallen so far (0–10)
• innings           : int   – 1 or 2
• target            : int   – 2nd innings only; runs required to win
• pitch             : str   – 'Green'|'Dry'|'Hard'|'Flat'|'Dead'

Returns
───────
apply_game_state_to_probs() returns a new raw_weights dict with GSME
multipliers applied.  All values are clamped to a safe positive range.

Design principles
─────────────────
• GSME is a multiplicative post-processor; it cannot zero any outcome.
• Local multipliers are clamped to [MULT_MIN, MULT_MAX] = [0.35, 3.00].
  T20/ListA pooled wicket risk is composed once across layers by the caller.
• Extras are never adjusted – they reflect bowler error, not game state.
• All existing layers (pitch matrices, player ratings, phase boosts, pressure
  engine, scenario engine) remain intact and execute after GSME.
• The 18-ball window uses exponential decay (MOMENTUM_DECAY = 0.88) so the
  most-recent delivery carries the most weight.
"""

import logging

from engine.psychological_risk import WicketRisk, collapse_recovery

from engine.format_config import FormatConfig  # noqa: F401 — used in type hints

logger = logging.getLogger(__name__)

# ---------------------------------------------------------------------------
# T20 par score curve – cumulative runs expected after N complete overs.
# Based on IPL / international T20 first-innings averages (neutral pitch).
# ---------------------------------------------------------------------------
_PAR_SCORES: dict = {
    0:   0.0,
    1:   7.0,
    2:  14.5,
    3:  22.0,
    4:  30.5,
    5:  38.5,
    6:  48.0,   # End of powerplay
    7:  55.5,
    8:  63.5,
    9:  72.0,
    10: 81.0,
    11: 90.0,
    12: 99.0,
    13: 108.0,
    14: 116.5,
    15: 125.5,
    16: 135.5,
    17: 146.5,
    18: 157.5,
    19: 167.5,
    20: 176.0,
}

# Per-pitch par-score adjustment factors (1.0 = neutral, >1 = high-scoring)
_PITCH_PAR_FACTOR: dict = {
    "Green": 0.88,
    "Dry":   0.88,
    "Hard":  1.00,
    "Flat":  1.14,
    "Dead":  1.22,
}

# Pitch-aware RRR baseline (Feature 15) — T20 fallback only.
# The authoritative baselines now live in FormatConfig.rrr_baseline so that
# each format uses correctly calibrated values.  This dict is only consulted
# when no FormatConfig is provided (legacy / unit-test paths).
# T20 values: Hard ≈ 8.5 RPO is neutral on a good pitch.
_PITCH_RRR_BASELINE: dict = {
    "Green": 7.5,
    "Dry":   7.5,
    "Hard":  8.5,
    "Flat":  10.5,
    "Dead":  11.5,
}

# ---------------------------------------------------------------------------
# Momentum delta per outcome label
# ---------------------------------------------------------------------------
_MOMENTUM_DELTA: dict = {
    "Six":     25.0,
    "Four":    15.0,
    "Three":    8.0,
    "Double":   5.0,
    "Single":   2.0,
    "Dot":     -5.0,
    "Wicket": -30.0,
    "Wide":     3.0,   # Free ball — batting advantage
    "NoBall":   3.0,
    "Byes":     1.0,
    "LegBye":   1.0,
}

MOMENTUM_DECAY = 0.88   # Weight of most-recent ball = 1.0; 18th-back ≈ 0.10
BALL_HISTORY_WINDOW = 18

# ---------------------------------------------------------------------------
# Safety clamp limits for all GSME multipliers
# ---------------------------------------------------------------------------
MULT_MIN = 0.35
MULT_MAX = 3.00

# ---------------------------------------------------------------------------
# Super Over calibration — deliberately NOT pitch-varying and NOT
# per-innings: product decision (2026-08-09) is a single neutral RPO judged
# identically for the side setting the target and the side chasing it, so
# neither team gets a friendlier baseline. 12 RPO (2 runs/ball) is a
# first-pass estimate for "a brisk but unremarkable" Super Over rate — like
# the rest of this module's tuning constants, expect this to move after
# playtesting/calibration data comes in.
# ---------------------------------------------------------------------------
SUPER_OVER_NEUTRAL_RPO = 12.0


# ---------------------------------------------------------------------------
# Private helpers
# ---------------------------------------------------------------------------

def _par_score_at(over: int, ball: int, pitch: str = "Hard", fmt=None) -> float:
    """
    Interpolate pitch-adjusted expected score at an exact over.ball point.

    When *fmt* is a FormatConfig instance its own par_scores and
    pitch_par_factors are used (supports both T20 and ListA curves).
    Passing fmt=None falls back to the built-in T20 tables above.
    """
    if fmt is not None and fmt.name != "T20":
        par_table    = fmt.par_scores
        pitch_table  = fmt.pitch_par_factors
        _max_over    = fmt.overs
    else:
        par_table    = fmt.par_scores if fmt is not None else _PAR_SCORES
        pitch_table  = _PITCH_PAR_FACTOR
        _max_over    = fmt.overs if fmt is not None else 20

    base_at    = par_table.get(over,         par_table[_max_over])
    base_next  = par_table.get(over + 1,     par_table[_max_over])
    fraction   = ball / getattr(fmt, "balls_per_over", 6)
    base_score = base_at + fraction * (base_next - base_at)
    factor     = pitch_table.get(pitch, 1.0)
    return base_score * factor


def get_par_score(over: int, fmt, pitch: str = "Hard") -> float:
    """
    Public helper: pitch-adjusted expected cumulative score at the start of
    *over* (ball 0).  Dispatches to T20 or ListA par curve via FormatConfig.

    Usage in match.py or templates:
        from engine.game_state_engine import get_par_score
        par = get_par_score(self.current_over, self.fmt, self.pitch)
    """
    return _par_score_at(over, 0, pitch, fmt)


def _compute_momentum(history: list) -> float:
    """
    Weighted momentum score from up to the last BALL_HISTORY_WINDOW deliveries.
    Most-recent delivery has weight 1.0; oldest has weight MOMENTUM_DECAY^(n-1).
    Returns a value in [−100, +100].
    """
    if not history:
        return 0.0

    raw = 0.0
    max_possible = 0.0
    min_possible = 0.0
    n = len(history)

    for i, event in enumerate(history):
        age    = n - 1 - i                      # 0 = most recent
        weight = MOMENTUM_DECAY ** age
        label  = event.get("label", "Dot")
        delta  = _MOMENTUM_DELTA.get(label, 0.0)
        raw          += delta  * weight
        max_possible += 25.0   * weight          # best possible = all sixes
        min_possible -= 30.0   * weight          # worst possible = all wickets

    # Normalise to [-100, +100]
    if raw >= 0 and max_possible > 0:
        score = (raw / max_possible) * 100.0
    elif raw < 0 and min_possible < 0:
        score = (raw / abs(min_possible)) * 100.0
    else:
        score = 0.0

    return max(-100.0, min(100.0, score))


def _count_tail(history: list, labels: set, window: int = BALL_HISTORY_WINDOW) -> int:
    """
    Count consecutive matching events at the END (tail) of the history window.
    Stops at the first non-matching entry.
    """
    tail  = history[-window:] if len(history) >= window else history
    count = 0
    for event in reversed(tail):
        if event.get("label") in labels:
            count += 1
        else:
            break
    return count


def _count_in_window(history: list, labels: set,
                     window: int = BALL_HISTORY_WINDOW) -> int:
    """Total occurrences of any label from `labels` in the last `window` balls."""
    tail = history[-window:] if len(history) >= window else history
    return sum(1 for e in tail if e.get("label") in labels)


def _clamp(value: float, lo: float, hi: float) -> float:
    return max(lo, min(hi, value))


def _apply_momentum_multipliers(mults: dict, momentum: float) -> None:
    """
    Mutates `mults` in place with the momentum layer. Shared by the
    full-innings GSME (apply_game_state_to_probs) and the Super Over
    micro-GSME (apply_super_over_momentum) — momentum-from-recent-balls is
    scale-independent, unlike par curves / resource_index / partnership
    tiers which are calibrated to a full 120/300-ball innings.
    """
    mom = momentum / 100.0       # [-1.0, +1.0]

    if mom > 0:
        # Batting in flow: more runs flow freely, wicket risk eases slightly
        mults["Four"]   *= 1.0 + mom * 0.25      # up to +25 %
        mults["Six"]    *= 1.0 + mom * 0.32      # sixes amplify a touch more
        mults["Double"] *= 1.0 + mom * 0.12
        mults["Single"] *= 1.0 + mom * 0.06
        mults["Wicket"] *= 1.0 - mom * 0.10      # up to -10 %
        mults["Dot"]    *= 1.0 - mom * 0.14      # up to -14 %
    else:
        # Batting out of rhythm: dots accumulate, wicket danger rises
        mults["Four"]   *= 1.0 + mom * 0.22      # mom<0 → reduction
        mults["Six"]    *= 1.0 + mom * 0.22
        mults["Wicket"] *= 1.0 - mom * 0.20      # mom<0 → increase
        mults["Dot"]    *= 1.0 - mom * 0.16      # mom<0 → increase


# ---------------------------------------------------------------------------
# Public: build the game-state descriptor
# ---------------------------------------------------------------------------

def compute_game_state_vector(
    ball_history:     list,
    score:            int,
    current_over:     int,
    current_ball:     int,
    wickets:          int,
    innings:          int,
    target:           int  = 0,
    pitch:            str  = "Hard",
    partnership_balls: int = 0,
    partnership_runs:  int = 0,
    scenario_phase:   str  = "inactive",
    format_config            = None,   # FormatConfig | None — defaults to T20
    ground_config:    dict = None,     # per-match ground config snapshot
    rebuilding: bool = False,
) -> dict:
    """
    Compute the full game-state descriptor for the CURRENT delivery.
    `ball_history` contains the previous ≤18 deliveries (NOT the current one).

    Returns a dict with all intermediate values for transparency / logging.
    """
    history = ball_history or []

    # Resolve format — used for par-curve selection and resource denominator.
    _fmt        = format_config           # FormatConfig | None
    _total_overs = _fmt.overs if _fmt is not None else 20
    _total_balls = _total_overs * getattr(_fmt, "balls_per_over", 6)       # 120 for T20, 300 for ListA

    if _fmt is not None:
        history = history[-getattr(_fmt, "momentum_window", BALL_HISTORY_WINDOW):]

    # ── 1. Momentum ──────────────────────────────────────────────────────────
    momentum = _compute_momentum(history)

    # ── 2. Run-rate context ──────────────────────────────────────────────────
    par = _par_score_at(current_over, current_ball, pitch, _fmt)

    # First innings: how the team is doing relative to par
    rr_ratio = (score / par) if par > 0.0 else 1.0   # >1 ahead, <1 behind

    # Second innings: required-run-rate based aggression index
    balls_remaining = (_total_overs - current_over) * getattr(_fmt, "balls_per_over", 6) - current_ball
    if innings == 2 and balls_remaining > 0 and target > 0:
        runs_needed        = max(0, target - score)
        overs_left         = balls_remaining / getattr(_fmt, "balls_per_over", 6)
        rrr                = runs_needed / overs_left
        # Feature 15: pitch-aware RRR baseline — different pitches have
        # different "neutral" run rates, so we scale the aggression index
        # relative to what's achievable on that surface.
        # FormatConfig.rrr_baseline is the authoritative source, adjusted for a
        # user's custom run factor so a re-tuned pitch is judged against its own
        # scoring level rather than the stock one. The module-level
        # _PITCH_RRR_BASELINE is a T20-only fallback for legacy / no-format paths.
        rrr_baseline = None
        if _fmt is not None and hasattr(_fmt, "rrr_baseline"):
            from engine.ground_config import get_rrr_baseline as _gc_rrr_baseline
            rrr_baseline = _gc_rrr_baseline(pitch, _fmt, config=ground_config)
        if not rrr_baseline:
            rrr_baseline = _PITCH_RRR_BASELINE.get(pitch, 9.0)
        required_aggression = rrr / rrr_baseline
    else:
        rrr                 = 0.0
        required_aggression = 1.0

    # ── 3. Resources remaining ───────────────────────────────────────────────
    balls_remaining_clamped = max(0, balls_remaining)
    wickets_in_hand         = max(0, 10 - wickets)
    # resource_index ≈ 1.0 at match start, → 0 as wickets/balls exhaust
    # _total_balls is 120 (T20) or 300 (ListA) — set above from format_config
    resource_index = (balls_remaining_clamped / _total_balls) * (wickets_in_hand / 10.0)

    # ── 4. Collapse risk from the 18-ball window ─────────────────────────────
    recent_wickets_18  = _count_in_window(history, {"Wicket"}, BALL_HISTORY_WINDOW)
    _collapse_table    = {0: 1.00, 1: 1.135, 2: 1.315, 3: 1.495, 4: 1.630, 5: 1.765}
    collapse_multiplier = _collapse_table.get(min(recent_wickets_18, 5), 1.85)

    # ── 5. Tail-pattern detectors (run on the full 18-ball window) ────────────
    consecutive_dots        = _count_tail(history, {"Dot"},          BALL_HISTORY_WINDOW)
    consecutive_wickets     = _count_tail(history, {"Wicket"},       BALL_HISTORY_WINDOW)
    consecutive_boundaries  = _count_tail(history, {"Four", "Six"},  BALL_HISTORY_WINDOW)

    # Count dot-ball ratio in the window (heat-map of bowler domination)
    window_size  = len(history[-BALL_HISTORY_WINDOW:]) if history else 1
    dot_count    = _count_in_window(history, {"Dot"}, BALL_HISTORY_WINDOW)
    dot_ratio    = dot_count / window_size if window_size > 0 else 0.0

    _is_lista = (_fmt is not None and _fmt.name == "ListA")
    _is_short = bool(_fmt is not None and getattr(_fmt, "strict_short_bowling", False))
    _is_death_fn = getattr(_fmt, "is_death", None)
    _in_death = bool(callable(_is_death_fn) and _is_death_fn(current_over))

    state = {
        # Core momentum
        "momentum":               momentum,

        # Run-rate context
        "rr_ratio":               rr_ratio,
        "required_aggression":    required_aggression,
        "rrr":                    rrr,

        # Resources
        "resource_index":         resource_index,
        "balls_remaining":        balls_remaining_clamped,
        "wickets_in_hand":        wickets_in_hand,

        # Collapse/cluster risk
        "collapse_multiplier":    collapse_multiplier,
        "collapse_recovery":      collapse_recovery(history, rebuilding),
        "_hybrid_risk":           _fmt is None or _fmt.name in ("T20", "ListA"),
        "recent_wickets_18":      recent_wickets_18,

        # Tail patterns
        "consecutive_dots":       consecutive_dots,
        "consecutive_wickets":    consecutive_wickets,
        "consecutive_boundaries": consecutive_boundaries,
        "dot_ratio":              dot_ratio,

        # Context
        "innings":                innings,
        "pitch":                  pitch,

        # Feature 6: current partnership length (balls and runs together)
        "partnership_balls":      partnership_balls,
        "partnership_runs":       partnership_runs,

        # Scenario steering phase — used to dampen collapse layers during convergence
        "scenario_phase":         scenario_phase,

        # Format flag — drives ListA-specific thresholds in apply_game_state_to_probs
        "_is_lista":              _is_lista,
        # Short-format (T10) flags. The collapse and partnership layers below
        # suppress boundaries as well as raising wicket risk, over windows
        # sized for a 120/300-ball innings; across 60 balls that reads as a
        # side that stops playing shots rather than one under pressure.
        "_is_short":              _is_short,
        "_in_death":              _in_death,
        "_dot_thresholds": getattr(_fmt, "dot_thresholds", (2, 4, 6, 8)),
        "_partnership_thresholds": getattr(_fmt, "partnership_thresholds", (25, 50, 75, 100)),
    }

    logger.debug(
        "GSME state | momentum=%.1f  rr_ratio=%.2f  req_agg=%.2f  "
        "resource=%.2f  collapse=%.2f  c_dots=%d  c_W=%d  c_bdry=%d",
        momentum, rr_ratio, required_aggression, resource_index,
        collapse_multiplier, consecutive_dots, consecutive_wickets,
        consecutive_boundaries,
    )

    return state


# ---------------------------------------------------------------------------
# Public: apply game-state multipliers to raw outcome weights
# ---------------------------------------------------------------------------

# How much of the collapse and consecutive-wicket WICKET escalation a short
# format keeps. Both layers trigger on wickets and produce wickets, so over 60
# balls they form a spiral with nothing to break it: a side five down reached a
# 0.68 chance of losing a wicket to the very next delivery, and real innings
# ended ten wickets down inside twenty-one balls. Halving the escalation keeps
# clustering — wickets genuinely do come in bunches — without the runaway.
# Both innings are damped, so this does not hand the chase an easy ride.
SHORT_COLLAPSE_DAMPEN = 0.4


def apply_game_state_to_probs(raw_weights: dict, state: dict, wicket_risk=None) -> dict:
    """
    Apply GSME multipliers to a raw_weights dict and return the adjusted dict.

    The original dict is NOT mutated. Local multipliers are clamped to
    [MULT_MIN, MULT_MAX]. With a shared wicket_risk ledger, positive collapse
    and urgency wicket boosts are collected there instead of applied here;
    calculate_outcome composes them with pressure and limits the final odds.
    Standalone calls compose and clamp locally. Weights are floored at 1e-9.

    Application order (all multiplicative):
      A. Momentum              (Four, Six, Wicket, Dot)
      B. Collapse risk         (Wicket ↑; boundary ↓; Dot ↑)
      C. Run-rate pressure     (1st innings: catch-up vs ahead-of-par)
      D. Required aggression   (2nd innings: rrr-driven slog vs grind)
      E. Pattern overrides
           E1. Frustration dots  (batsman tempted to explode)
           E2. Boundary streak   (bowler counter-adjustment / field change)
           E3. Consecutive wickets (psychological collapse amplifier)
      F. Resource conservatism (protect wickets when resources are thin)
      G. Partnership bonus     (Feature 6 — set partnership confidence boost)
    """
    OUTCOMES = ("Dot", "Single", "Double", "Three", "Four", "Six",
                "Wicket", "Extras")

    # Initialise all multipliers at 1.0 (identity)
    mults: dict = {o: 1.0 for o in OUTCOMES}

    # Unpack state values (safe defaults for every key)
    momentum              = state.get("momentum",              0.0)
    rr_ratio              = state.get("rr_ratio",              1.0)
    required_aggression   = state.get("required_aggression",   1.0)
    resource_index        = state.get("resource_index",        0.5)
    collapse_multiplier   = state.get("collapse_multiplier",   1.0)
    consecutive_dots      = state.get("consecutive_dots",      0)
    consecutive_wickets   = state.get("consecutive_wickets",   0)
    consecutive_boundaries= state.get("consecutive_boundaries",0)
    innings               = state.get("innings",               1)
    wickets_in_hand       = state.get("wickets_in_hand",       10)
    rrr                   = state.get("rrr",                   0.0)
    scenario_phase        = state.get("scenario_phase",        "inactive")
    _is_lista             = state.get("_is_lista",             False)
    _is_short             = state.get("_is_short",             False)
    _in_death             = state.get("_in_death",             False)

    # Remove pooled wicket boosts from the local product before its clamp.
    # A caller can share the ledger with pressure/mode effects; standalone
    # callers receive the same grouping locally.
    hybrid = state.get("_hybrid_risk", not _is_short)
    risk = (wicket_risk if wicket_risk is not None else WicketRisk()) if hybrid else None
    recovery = state.get("collapse_recovery", 1.0)

    def collect(before, group, recover=False):
        if risk is None:
            return
        if recover:
            for key in mults:
                ratio = mults[key] / before[key]
                mults[key] = before[key] * (1.0 + (ratio - 1.0) * recovery)
        factor = mults["Wicket"] / before["Wicket"]
        if factor > 1.0:
            risk.add(group, factor)
            mults["Wicket"] = before["Wicket"]

    # ── A. MOMENTUM ──────────────────────────────────────────────────────────
    _apply_momentum_multipliers(mults, momentum)

    # ── B. COLLAPSE RISK ─────────────────────────────────────────────────────
    # During scenario convergence (overs 15–17), cap the collapse multiplier so
    # the scenario engine's wicket steering can operate without being overwhelmed.
    before = dict(mults)
    _effective_cm = collapse_multiplier
    if scenario_phase == "convergence":
        _effective_cm = min(collapse_multiplier, 1.20)
    if _effective_cm > 1.0:
        excess = _effective_cm - 1.0             # 0.0 → 0.85 range
        mults["Wicket"] *= (1.0 + excess * SHORT_COLLAPSE_DAMPEN) if _is_short else _effective_cm
        if _is_short:
            # Wickets still cluster — that part is real — but a T10 side does
            # not stop hitting because it lost two. The window here is 12
            # balls, a fifth of the innings, so the full T20 suppression
            # (Four to 0.50, Six to 0.45) was flattening whole phases.
            mults["Dot"]    *= 1.0 + excess * 0.15
            mults["Four"]   *= _clamp(1.0 - excess * 0.12, 0.80, 1.0)
            mults["Six"]    *= _clamp(1.0 - excess * 0.14, 0.78, 1.0)
        else:
            mults["Dot"]    *= 1.0 + excess * 0.40
            mults["Four"]   *= _clamp(1.0 - excess * 0.32, 0.50, 1.0)
            mults["Six"]    *= _clamp(1.0 - excess * 0.38, 0.45, 1.0)

    collect(before, "collapse", recover=True)

    # ── C. RUN-RATE PRESSURE — FIRST INNINGS ─────────────────────────────────
    # _agg_w (defined with section D below) damps the wicket cost of
    # acceleration for short formats. It is applied in BOTH sections on
    # purpose: if only the chase got cheap acceleration, a side batting
    # second could push whenever it fell behind for less risk than the side
    # batting first, which showed up as a 68% chase win rate on Flat.
    _agg_w = (lambda m: 1.0 + (m - 1.0) * 0.40) if _is_short else (lambda m: m)
    if innings == 1:
        if rr_ratio < 0.72:
            # Well behind par — desperate acceleration
            mults["Four"]   *= 1.28
            mults["Six"]    *= 1.40
            mults["Wicket"] *= _agg_w(1.14)   # Risk being taken
            mults["Dot"]    *= 0.83
            mults["Single"] *= 0.92   # Fewer dot-and-a-single, go big
        elif rr_ratio < 0.88:
            # Slightly behind — nudge the rate up
            mults["Four"]   *= 1.14
            mults["Six"]    *= 1.20
            mults["Wicket"] *= _agg_w(1.07)
            mults["Dot"]    *= 0.91
        elif rr_ratio > 1.30:
            # Comfortably ahead — bat conservatively, keep wickets
            mults["Four"]   *= 0.86
            mults["Six"]    *= 0.82
            mults["Wicket"] *= 0.88
            mults["Dot"]    *= 1.10
            mults["Single"] *= 1.08
        elif rr_ratio > 1.15:
            # Slightly ahead — modest conservatism
            mults["Four"]   *= 0.93
            mults["Six"]    *= 0.90
            mults["Wicket"] *= 0.93
            mults["Dot"]    *= 1.04

    # ── D. REQUIRED AGGRESSION — SECOND INNINGS ──────────────────────────────
    #
    # Short formats damp the WICKET side of these bands to 40% of its excess,
    # leaving every boundary/dot/single term untouched. Section C above is the
    # first innings' equivalent and tops out at Wicket x1.14; this one reaches
    # x1.55, so over 60 balls the two innings were paying very different
    # prices for the same shot. Measured on Hard, a T10 chase was losing 74%
    # more wickets than the first innings in overs 4-7 — the middle-over bleed
    # that left it with no batting for a death surge. The chase still takes
    # more risk than a side setting a total; it no longer gets out for it.
    before = dict(mults)
    if innings == 2:
        if required_aggression < 0.67:
            # Very comfortable chase (rrr < ~6) — rotate and grind
            mults["Wicket"] *= 0.86
            mults["Four"]   *= 0.92
            mults["Six"]    *= 0.88
            mults["Single"] *= 1.10
            mults["Dot"]    *= 0.94

        elif required_aggression < 0.89:
            # Comfortable (rrr 6–8) — normal, light touch
            mults["Wicket"] *= 0.94
            mults["Four"]   *= 0.96
            mults["Single"] *= 1.05

        elif required_aggression < 1.11:
            # Neutral zone (rrr ~8–10) — no adjustment
            pass

        elif required_aggression < 1.34:
            # Moderate pressure (rrr ~10–12) — step on the gas
            mults["Four"]   *= 1.12
            mults["Six"]    *= 1.18
            mults["Wicket"] *= _agg_w(1.10)
            mults["Dot"]    *= 0.90
            mults["Single"] *= 0.94

        elif required_aggression < 1.67:
            # High pressure (rrr ~12–15) — full aggression
            mults["Four"]   *= 1.26
            mults["Six"]    *= 1.38
            mults["Wicket"] *= _agg_w(1.22)
            mults["Dot"]    *= 0.80
            mults["Single"] *= 0.85
            mults["Double"] *= 0.92

        elif required_aggression < 2.00:
            # Near-impossible (rrr ~15–18) — swinging for the fences
            mults["Six"]    *= 1.60
            mults["Four"]   *= 1.38
            mults["Wicket"] *= _agg_w(1.38)
            mults["Dot"]    *= 0.70
            mults["Single"] *= 0.76
            mults["Double"] *= 0.88

        else:
            # Absolutely impossible (rrr 18+) — last-gasp slog-fest
            mults["Six"]    *= 1.90
            mults["Four"]   *= 1.50
            mults["Wicket"] *= _agg_w(1.55)
            mults["Dot"]    *= 0.62
            mults["Single"] *= 0.68

    collect(before, "urgency")

    # ── E. PATTERN OVERRIDES ─────────────────────────────────────────────────

    # E1. Frustration dots — batsman tempted to break free.
    # ListA middle-over bowling routinely produces 4+ dot-ball runs; the
    # thresholds are therefore higher so that normal tight spells don't
    # trigger unrealistic "desperate slog" behaviour.
    # T20 tiers : 2 / 4 / 6 / 8  consecutive dots
    # ListA tiers: 4 / 7 / 10 / 14 consecutive dots
    if _is_lista:
        _dot_t1, _dot_t2, _dot_t3, _dot_t4 = 4, 7, 10, 14
    else:
        _dot_t1, _dot_t2, _dot_t3, _dot_t4 = state.get("_dot_thresholds", (2, 4, 6, 8))

    if consecutive_dots >= _dot_t4:
        # Extended dot-ball siege → desperate wild swing
        mults["Six"]    *= 1.60
        mults["Four"]   *= 1.35
        mults["Wicket"] *= 1.35
        mults["Dot"]    *= 0.72
    elif consecutive_dots >= _dot_t3:
        mults["Six"]    *= 1.40
        mults["Four"]   *= 1.24
        mults["Wicket"] *= 1.24
        mults["Dot"]    *= 0.80
    elif consecutive_dots >= _dot_t2:
        mults["Four"]   *= 1.14
        mults["Six"]    *= 1.20
        mults["Wicket"] *= 1.14
        mults["Dot"]    *= 0.88
    elif consecutive_dots >= _dot_t1:
        mults["Four"]   *= 1.06
        mults["Six"]    *= 1.08
        mults["Wicket"] *= 1.04
        mults["Dot"]    *= 0.95

    # E2. Boundary streak — bowler counter-adjusts, field changes
    # NOTE: 2-consecutive boundary penalty is already in compute_weighted_prob();
    #       GSME extends it beyond 2 consecutive boundaries.
    if consecutive_boundaries >= 5:
        mults["Four"]   *= 0.60
        mults["Six"]    *= 0.58
        mults["Wicket"] *= 1.42
        mults["Dot"]    *= 1.30
    elif consecutive_boundaries >= 4:
        mults["Four"]   *= 0.68
        mults["Six"]    *= 0.65
        mults["Wicket"] *= 1.36
        mults["Dot"]    *= 1.22
    elif consecutive_boundaries >= 3:
        mults["Four"]   *= 0.78
        mults["Six"]    *= 0.75
        mults["Wicket"] *= 1.26
        mults["Dot"]    *= 1.12

    # E3. Consecutive wickets — psychological collapse amplifier
    # During scenario convergence, halve the excess so scenario steering can steer
    # wicket count without being overwhelmed by the cascade.
    before = dict(mults)
    _cw_dampen = 0.5 if scenario_phase == "convergence" else 1.0
    # Short formats keep the full wicket escalation but almost none of the
    # shot suppression: in a 10-over game the reply to losing a couple is the
    # next batter coming out swinging, not four overs of rebuilding that the
    # innings has no room for.
    _cw_dot, _cw_four, _cw_six = (
        (1.00, 0.92, 0.90) if _is_short else (1.32, 0.68, 0.62))
    if _is_short:
        _cw_dampen *= SHORT_COLLAPSE_DAMPEN
    if consecutive_wickets >= 4:
        mults["Wicket"] *= 1.0 + 0.495 * _cw_dampen   # normal: 1.495 | convergence: 1.248
        mults["Dot"]    *= _cw_dot
        mults["Four"]   *= _cw_four
        mults["Six"]    *= _cw_six
    elif consecutive_wickets >= 3:
        mults["Wicket"] *= 1.0 + 0.405 * _cw_dampen   # normal: 1.405 | convergence: 1.203
        mults["Dot"]    *= 1.00 if _is_short else 1.25
        mults["Four"]   *= 0.90 if _is_short else 0.74
        mults["Six"]    *= 0.88 if _is_short else 0.70
    elif consecutive_wickets >= 2:
        mults["Wicket"] *= 1.0 + 0.270 * _cw_dampen   # normal: 1.270 | convergence: 1.135
        mults["Dot"]    *= 1.00 if _is_short else 1.16
        mults["Four"]   *= 0.94 if _is_short else 0.82
        mults["Six"]    *= 0.92 if _is_short else 0.78
    elif consecutive_wickets == 1:
        # New batsman just in — small additional collapse-fear on top of
        # the new-batter vulnerability already in compute_weighted_prob()
        mults["Wicket"] *= 1.0 + 0.108 * _cw_dampen   # normal: 1.108 | convergence: 1.054

    collect(before, "collapse", recover=True)

    # ── F. RESOURCE CONSERVATISM ─────────────────────────────────────────────
    # When resources are very thin (tail in, or near the end), protect wickets
    # UNLESS the game situation demands all-out aggression.
    if resource_index < 0.12 and wickets_in_hand <= 3:
        # Tail exposed, or virtually all-out
        survival_needed = (innings == 1) or (innings == 2 and required_aggression < 1.40)
        if survival_needed:
            mults["Wicket"] *= 0.78
            mults["Six"]    *= 0.80
            mults["Single"] *= 1.18
            mults["Dot"]    *= 1.08

    elif resource_index < 0.25 and wickets_in_hand <= 5:
        if innings == 1 or (innings == 2 and required_aggression < 1.25):
            mults["Wicket"] *= 0.86
            mults["Single"] *= 1.10

    # ── G. PARTNERSHIP DYNAMICS ───────────────────────────────────────────────
    # Partnership runs (not just balls) drive confidence more accurately.
    # Real cricket: new partnerships are dangerous; established ones flow.
    #
    # ListA openers routinely build 80-120 run partnerships; a 50-run stand is
    # "settling in", not "dominant". T20 thresholds (25/50/75/100) are halved
    # in terms of significance relative to a 300-ball innings.
    # ListA tiers : 50 / 100 / 150 / 200 runs
    # T20 tiers   : 25 /  50 /  75 / 100 runs
    p_runs  = state.get("partnership_runs", 0)
    p_balls = state.get("partnership_balls", 0)

    if _is_lista:
        _p_growing, _p_established, _p_strong, _p_dominant = 50, 100, 150, 200
    else:
        _p_growing, _p_established, _p_strong, _p_dominant = state.get("_partnership_thresholds", (25, 50, 75, 100))

    before = dict(mults)
    if p_balls <= 3 and p_runs < 4:
        # NEW PARTNERSHIP — danger zone: both batters still reading conditions,
        # one uncertain end, increased wicket risk and cautious shot selection.
        mults["Wicket"] *= 1.12
        if not (_is_short and _in_death):
            mults["Four"]   *= 0.90
            mults["Six"]    *= 0.88
            mults["Dot"]    *= 1.08
        # A No. 7 walking in at over 9 of a T10 is swinging from the first
        # ball he faces; he is not reading conditions. Keeping the caution
        # here is what flattened overs 9-10 relative to over 8 in BOTH
        # innings — every death wicket quietly cost the next 3-4 balls of
        # scoring, which is the opposite of what the last overs should look
        # like. The wicket bump stays: a new batter is still the easier out.

    elif p_runs >= _p_dominant:
        # DOMINANT PARTNERSHIP — batters completely in control, reading every
        # ball, running well, and attacking with full confidence.
        mults["Four"]   *= 1.20
        mults["Six"]    *= 1.22
        mults["Double"] *= 1.12
        mults["Wicket"] *= 0.85

    elif p_runs >= _p_strong:
        # STRONG PARTNERSHIP — batters well-set, bowling under pressure.
        mults["Four"]   *= 1.15
        mults["Six"]    *= 1.16
        mults["Double"] *= 1.08
        mults["Wicket"] *= 0.88

    elif p_runs >= _p_established:
        # WELL-ESTABLISHED PARTNERSHIP — bowlers struggling to break through.
        mults["Four"]   *= 1.10
        mults["Six"]    *= 1.10
        mults["Double"] *= 1.05
        mults["Wicket"] *= 0.92

    elif p_runs >= _p_growing:
        # GROWING PARTNERSHIP — batters settling, modest boundary boost.
        mults["Four"]   *= 1.05
        mults["Six"]    *= 1.05
        mults["Wicket"] *= 0.96

    elif p_balls >= 30:
        # Settled by time at the crease even without many runs (slow pitch/tight bowling).
        mults["Four"]   *= 1.04
        mults["Wicket"] *= 0.97

    if p_balls <= 3 and p_runs < 4:
        collect(before, "collapse", recover=True)
    if risk is not None and wicket_risk is None:
        mults["Wicket"] *= risk.multiplier()

    # ── SAFETY: hard-clamp every multiplier ───────────────────────────────────
    for key in mults:
        mults[key] = _clamp(mults[key], MULT_MIN, MULT_MAX)

    # Apply to raw_weights (floor each adjusted weight at tiny positive value)
    adjusted: dict = {}
    for outcome, weight in raw_weights.items():
        mult              = mults.get(outcome, 1.0)
        adjusted[outcome] = max(weight * mult, 1e-9)

    logger.debug(
        "GSME mults | Dot=%.3f  1=%.3f  2=%.3f  3=%.3f  4=%.3f  "
        "6=%.3f  W=%.3f  X=%.3f",
        mults["Dot"], mults["Single"], mults["Double"], mults["Three"],
        mults["Four"], mults["Six"], mults["Wicket"], mults["Extras"],
    )

    return adjusted


# ---------------------------------------------------------------------------
# Public: Super Over micro-GSME
# ---------------------------------------------------------------------------

def apply_super_over_momentum(raw_weights: dict, so_state: dict) -> dict:
    """
    Super Over analog of apply_game_state_to_probs(): same shape (momentum,
    wicket-scarcity risk, required-aggression) and the same clamp/floor
    discipline, but every constant is rebuilt for a 6-ball / 2-wicket
    contest instead of a full 120/300-ball innings.

    Do NOT feed Super Over state into apply_game_state_to_probs() directly —
    its resource_index (divides by a full innings' ball count), partnership
    tiers (25-100+ runs), and 18-ball momentum window all misfire at n=6:
    e.g. resource_index would read ~0.05 on ball 1 of a Super Over and
    trigger full-innings "protect the tail" conservatism, backwards for a
    shootout that hasn't lost a wicket yet.

    so_state keys
    -------------
    history         : list[dict] — this Super Over's own deliveries so far
                      (make_ball_event() output), NOT the main innings' —
                      the whole point is a fresh, small window.
    wickets_down    : int, 0 or 1 (the over ends at 2).
    so_innings      : 1 (setting) or 2 (chasing).
    balls_remaining : int, 1-6.
    runs_needed     : int | None — innings 2 only.
    score_so_far    : int — this Super Over innings' score so far.
    """
    OUTCOMES = ("Dot", "Single", "Double", "Three", "Four", "Six",
                "Wicket", "Extras")
    mults: dict = {o: 1.0 for o in OUTCOMES}

    # ── A. MOMENTUM ── reuse the shared, scale-independent momentum shape.
    momentum = _compute_momentum(so_state.get("history", []))
    _apply_momentum_multipliers(mults, momentum)

    # ── B. WICKET SCARCITY ── losing 1 of only 2 wickets is far more costly
    # than losing 1 of 10 in a full innings — no gentle multi-tier table
    # needed, there are only two states.
    if so_state.get("wickets_down", 0) >= 1:
        mults["Wicket"] *= 1.45
        mults["Dot"]    *= 1.15
        mults["Four"]   *= 0.90
        mults["Six"]    *= 0.86

    # ── C/D. RATE vs NEUTRAL BASELINE ── same SUPER_OVER_NEUTRAL_RPO for
    # both sides (product decision) — the chasing side is judged on required
    # rate, the setting side on its rate-so-far, against the identical
    # neutral number.
    balls_remaining = max(1, so_state.get("balls_remaining", 6))
    so_innings = so_state.get("so_innings", 1)

    if so_innings == 2 and so_state.get("runs_needed") is not None:
        runs_needed = max(0, so_state["runs_needed"])
        required_rr = runs_needed / (balls_remaining / 6.0)
        ratio = required_rr / SUPER_OVER_NEUTRAL_RPO

        if ratio >= 2.2:
            mults["Six"] *= 1.55; mults["Four"] *= 1.30
            mults["Wicket"] *= 1.30; mults["Dot"] *= 0.65
        elif ratio >= 1.5:
            mults["Six"] *= 1.30; mults["Four"] *= 1.16
            mults["Wicket"] *= 1.16; mults["Dot"] *= 0.80
        elif ratio >= 1.1:
            mults["Six"] *= 1.12; mults["Four"] *= 1.06
            mults["Wicket"] *= 1.06; mults["Dot"] *= 0.92
        elif ratio <= 0.5:
            # Chase is essentially already won — ease off the throttle.
            mults["Wicket"] *= 0.85; mults["Six"] *= 0.90
            mults["Single"] *= 1.10
        elif ratio <= 0.8:
            mults["Wicket"] *= 0.93; mults["Single"] *= 1.05

    elif so_innings == 1:
        balls_bowled = 6 - balls_remaining
        if balls_bowled >= 2:   # give it a couple of balls before judging pace
            score_so_far = so_state.get("score_so_far", 0)
            current_rr = score_so_far / (balls_bowled / 6.0)
            ratio = current_rr / SUPER_OVER_NEUTRAL_RPO
            if ratio < 0.6:
                mults["Six"] *= 1.15; mults["Four"] *= 1.08; mults["Dot"] *= 0.90
            elif ratio > 1.6:
                mults["Wicket"] *= 1.08; mults["Dot"] *= 1.06

    # ── SAFETY: hard-clamp every multiplier ───────────────────────────────
    for key in mults:
        mults[key] = _clamp(mults[key], MULT_MIN, MULT_MAX)

    adjusted: dict = {}
    for outcome, weight in raw_weights.items():
        mult = mults.get(outcome, 1.0)
        adjusted[outcome] = max(weight * mult, 1e-9)

    logger.debug(
        "[SuperOverGSME] mom=%.1f wkts_down=%d so_innings=%d mults=%s",
        momentum, so_state.get("wickets_down", 0), so_innings, mults,
    )

    return adjusted


# ---------------------------------------------------------------------------
# Factory: build a ball event dict from a resolved ball outcome
# Used by match.py to append to self.ball_history after each delivery.
# ---------------------------------------------------------------------------

def make_ball_event(outcome: dict) -> dict:
    """
    Convert a resolved ball outcome dict (from calculate_outcome / match.py)
    into the lightweight event format stored in Match.ball_history.

    Parameters
    ----------
    outcome : dict  – the outcome dict returned by calculate_outcome().
                      Expected keys: 'runs', 'batter_out', 'is_extra',
                      'extra_type' (optional).

    Returns
    -------
    dict with keys: label, runs, is_wicket, is_boundary, is_six,
                    is_dot, is_extra
    """
    runs       = outcome.get("runs", 0)
    is_wicket  = bool(outcome.get("batter_out", False))
    is_extra   = bool(outcome.get("is_extra",   False))
    extra_type = outcome.get("extra_type", "")

    # Determine the canonical label
    if is_wicket:
        label = "Wicket"
    elif is_extra:
        if extra_type == "Wide":
            label = "Wide"
        elif extra_type == "No Ball":
            label = "NoBall"
        elif extra_type == "Byes":
            label = "Byes"
        else:
            label = "LegBye"
    else:
        _run_to_label = {0: "Dot", 1: "Single", 2: "Double",
                         3: "Three", 4: "Four", 6: "Six"}
        label = _run_to_label.get(runs, "Single")   # fallback to Single

    # Bat-runs: for extras, bat_runs may be on the sub-delivery key
    bat_runs   = outcome.get("bat_runs", runs if not is_extra else 0)
    is_boundary = (not is_extra) and (not is_wicket) and (runs in (4, 6))
    is_six      = (not is_extra) and (not is_wicket) and (runs == 6)
    is_dot      = (not is_extra) and (not is_wicket) and (bat_runs == 0)

    return {
        **({key: outcome[key] for key in ('delivery_speed_kph', 'delivery_variation')
            if key in outcome}),
        "label":       label,
        "runs":        bat_runs,
        "is_wicket":   is_wicket,
        "is_boundary": is_boundary,
        "is_six":      is_six,
        "is_dot":      is_dot,
        "is_extra":    is_extra,
        "is_legal":    not (is_extra and extra_type in ("Wide", "No Ball")),
    }
