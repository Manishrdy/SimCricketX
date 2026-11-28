# SimCricketX

**The cricket simulator that plays every ball.**

SimCricketX lets you build a squad, set the conditions, and watch a full match unfold — delivery by delivery — with real tactical decisions, live scorecards, and stats that persist across your career. Five formats. Full tournaments. Your teams. Your rules.

[**Play now →**](https://simcricketx.app/) · [Report an issue](https://github.com/ManishYelam/SimCricketX/issues) · [MIT License](LICENSE)

[![CI](https://github.com/ManishYelam/SimCricketX/actions/workflows/ci.yml/badge.svg)](https://github.com/ManishYelam/SimCricketX/actions/workflows/ci.yml)

---

## What you can do

### Play five formats of cricket

| Format | Structure | The experience |
|---|---|---|
| **T20** | 20 overs per side | Powerplay aggression, death-over pressure, Impact Player calls, and four-over bowling limits. |
| **T10** | 10 overs per side | Maximum intensity — three-over powerplay, two-over bowling quotas, and every ball matters from ball one. |
| **List A** | 40 or 50 overs | Longer innings construction, fielding phases, and the patience to build a total or pace a chase. |
| **The Hundred** | 100 balls per side | Five-ball sets, end changes, manual fielding timeouts, and 25-ball powerplay windows. |
| **First-Class** | 4–5 day matches | Sessions, declarations, follow-ons, pitch wear, weather, and the possibility of a draw. |

Each format has its own tactical logic, scoring behaviour, and presentation. Stats are kept separate — a Hundred appearance does not count as a T20 match in your career records.

---

### Build teams with real depth

Create squads with batting, bowling, and fielding ratings. Assign roles, bowling styles, batting orders, and playing-XI selections. Format profiles keep your T20 and List A squads independent — the same player can have different ratings and selections in each.

The **player pool** separates shared master players from your own custom players and rating overrides. Import players in bulk from JSON or CSV, search and filter by role or format, and reuse player identities across multiple teams without linking their stats.

---

### Shape the match before the first ball

Set the **pitch** — Green, Dry, Hard, Flat, or Dead — and choose your ground conditions. Pick between day and day/night play. Every choice feeds into the simulation: a Green surface rewards seam bowling early; a Dead pitch turns a First-Class match into a run feast. Conditions evolve as the game progresses — pitch wear, dew, and weather can change the contest.

Before the first ball is bowled, you have already made decisions that matter.

---

### Watch it unfold, ball by ball

The live match screen gives you:

- **Ball-by-ball commentary** as each delivery plays out
- **Live batting and bowling figures** updating in real time
- **Partnerships, wagon wheel, Manhattan chart, and innings comparison curves**
- **Tactical prompts** — in manual mode, you choose the batting approach and select your bowlers; in auto mode, the captain handles it

Rain interruptions reduce allocations and revise targets using an embedded D/L Standard Edition approximation. Tied limited-overs games go to Super Overs or Hundred Super Fives depending on the format and competition rules.

For a different kind of match, enable **dramatic scenarios** or load a **historical story pack** — including an India–Pakistan 2022 T20 World Cup tension arc — that steers the pressure without replaying a fixed scorecard.

---

### Run full tournaments and tours

The tournament engine supports seven competition structures:

- Single and double round-robin leagues
- Knockout brackets with byes
- Round-robin into semifinals and final
- IPL-style playoffs (Q1, Eliminator, Q2, Final)
- Custom two-team series

Fixtures, standings, and player statistics all connect to the match engine. Re-simulate any fixture and the result propagates — standings, net run rate, and dependent playoff ties all update automatically.

**Tours** bring multiple series between two teams into one schedule. Mix formats, validate squad readiness, reorder series before play starts, and track results and leaders across the full tour.

---

### Keep a career

Every match you play is archived. After the final ball:

- Full scorecard with batting, bowling, partnerships, and fall of wickets
- Player profiles with career statistics across all formats
- Team head-to-head records and format comparisons
- Cross-format player comparisons filtered by what was actually played
- List A stats filterable by original scheduled length (40 or 50 overs), even after rain reductions
- Scorecard image exports and match data exports

Your career is a living record. It grows with every match, tournament, and tour.

---

### A community and platform around the game

- **Community board** — post, comment, vote, mention other players, and share screenshots. Posts are visible to the community; mentions send notifications.
- **Guided walkthroughs** — first-time tours for every major part of the app, so you are never left guessing.
- **Account management** — sessions, notifications, password, and profile settings.

---

## Get started

### Play online

No setup needed. Create an account and start playing at [simcricketx.app](https://simcricketx.app/).

### Run locally

Requires Python 3.11.

```bash
git clone https://github.com/ManishYelam/SimCricketX.git
cd SimCricketX
python3.11 -m venv .venv
source .venv/bin/activate
pip install -r requirements.txt
python app.py
```

Open [localhost:7860](http://localhost:7860). The app creates a local database (`cricket_sim.db`) and runs any pending setup automatically.

Configuration lives in `config/config.yaml` and optional environment variables. See [`.env.example`](.env.example) for available settings including email and webhook integration.

---

## For developers

SimCricketX is a **Flask modular monolith** — Jinja templates, plain JavaScript, and a Python simulation engine with no separate frontend build step.

| Layer | Stack |
|---|---|
| Web | Flask, Jinja2, JavaScript, Chart.js |
| Simulation | Python, NumPy, Pandas, YAML config |
| Persistence | SQLAlchemy, SQLite, match JSON files |
| Live delivery | Flask-SocketIO, gevent WebSocket worker |
| Auth & security | Flask-Login, Flask-WTF, Flask-Limiter |
| Testing | pytest, Node test runner |
| Deployment | Gunicorn, Docker, GitHub Actions, systemd |

The delivery model, match lifecycle, and all format logic live in `engine/`. Routes are in `routes/`. See [the architecture notes](docs/) and format-specific docs for [T10](docs/t10.md) and [The Hundred](docs/HUNDRED.md).

The test suite covers bowling allocations, free hits, rain interruptions, innings transitions, snapshot restoration, fixture reversal, delivery transport parity, and authentication — not just route responses.

```bash
# Full test suite
python -m pytest

# JavaScript regressions
node --test tests/*.test.cjs tests/js/*.test.cjs
```

Pull requests should include regressions for affected rules and seeded calibration benchmarks for any scoring changes. See [AGENTS.md](AGENTS.md) for local development conventions and test account setup.

---

## License

SimCricketX is available under the [MIT License](LICENSE).
