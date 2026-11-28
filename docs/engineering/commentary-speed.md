# Delivery commentary and simulated bowling speeds

Delivery headings use words (`No Runs`, `ONE`, `TWO`, etc.), explicit extras
and `OUT`. Speeds appear between the outcome and description, with one decimal
place and the unit `Km/h`. Main innings and Super Overs share the formatter.
Numerical scores and scorecards remain unchanged.

## Configuration

`config/bowling_speed_defaults.yaml` contains versioned simulation presets, not
measured player data. Fast-medium is configured faster than Medium-fast. All
eight existing bowling styles are supported, including spin. Missing/unknown
styles omit speed and log one diagnostic per style per match.

Each style has stock, slower and quicker bounds, a normal sampling deviation
and a slower-delivery target reduction. A bowler's baseline is chosen once per
match, keyed by side and player ID (XI position for legacy players). A small,
bounded drift models consistent pace across deliveries. Slower balls target the
baseline minus the configured reduction; quicker balls target baseline + 4.
Samples are concentrated around the target and bounded by variation type.

Format probabilities and pitch adjustments select the variation. Pitch changes
delivery selection, not the release speed via scoring/wicket multipliers.
Unknown pitches are neutral. No weather, skill-rating or fatigue multiplier is
applied. The presets are copied into each match; edits apply to new matches.
Set `enabled: false` to omit speed for new matches.

## Randomness and persistence

The speed seed is derived from a read of the existing RNG state without drawing
from it. Hash-derived private generators use this seed, bowler identity and a
physical-delivery sequence. Neither scoring nor commentary RNG is consumed.
A no-ball secondary batting calculation does not generate another speed.
Speed/variation are attached to the outcome and rolling delivery history;
rendered logs retain the exact displayed speed for replay and export.

FC and Super Over JSON checkpoints explicitly save the speed state. Hundred's
existing object-graph checkpoint saves the plain dictionary automatically.
Restored matches retain their frozen presets, baselines, drift and sequence.
Old checkpoints without speed state start using the new model for future balls;
existing commentary is not rewritten. This feature does not add new durable
resume support to formats that did not already have it.

Commentary selection excludes slower/quicker wording inconsistent with the
sampled variation, including older pack entries with incomplete tags.

## Deployment and migrations

No database schema or data migration is required. No production SQL or migration
command is needed. Deploy the Python changes together with the YAML file through
the existing deployment process. Historical match logs remain unchanged.

## Verification

`tests/test_delivery_commentary_speed.py` checks labels, extras, style bounds,
distributions, pitch/format variation, private randomness, idempotence, JSON
round-trips, older checkpoints and scoring equivalence across all five formats.
Existing commentary, FC resume, Hundred/free-hit, captaincy and delivery suites
provide regression coverage.

Validation on November 27, 2026: the broader regression run passed 180 checks
with one unrelated failure in Hundred manual-match opening announcements. That
same failure was reproduced against the unchanged HEAD engine. Browser visual
QA was not performed; frontend rendering is unchanged.
