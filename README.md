<div align="center">

<a href="https://simcricketx.app/">
  <picture>
    <source media="(prefers-color-scheme: dark)" srcset="docs/assets/logo-lockup-dark.svg">
    <source media="(prefers-color-scheme: light)" srcset="docs/assets/logo-lockup-light.svg">
    <img alt="SimCricketX" src="docs/assets/logo-lockup-light.svg" width="560">
  </picture>
</a>

### **Build a squad. Read the pitch. Play every ball.**

*The browser-based cricket simulator that plays five formats, runs full tournaments, and keeps a career — delivery by delivery.*

<br/>

[![Live App](https://img.shields.io/badge/▶%20Play%20Now-simcricketx.app-10b981?style=for-the-badge&logo=googlechrome&logoColor=white)](https://simcricketx.app/)
[![CI](https://img.shields.io/github/actions/workflow/status/ManishYelam/SimCricketX/ci.yml?style=for-the-badge&label=CI&logo=githubactions&logoColor=white)](https://github.com/ManishYelam/SimCricketX/actions/workflows/ci.yml)
[![License: Apache-2.0](https://img.shields.io/badge/License-Apache%202.0-f59e0b?style=for-the-badge)](LICENSE)
[![Python](https://img.shields.io/badge/Python-3.11-3b82f6?style=for-the-badge&logo=python&logoColor=white)](https://www.python.org/)

<br/>

</div>

---

## 🎮 What is SimCricketX?

SimCricketX is a **full-featured cricket simulation platform** you run in your browser. Pick your teams, set the conditions, and watch a match unfold ball by ball — with real commentary, live scorecards, tactical decisions, and stats that persist across your entire career.

No downloads. No installs. Just cricket.

<br/>

---

## 📸 Screenshots

<div align="center">

![SimCricketX Landing](docs/screenshots/landing.jpg)

</div>

<br/>

<div align="center">

| 🏠 Dashboard | 🏆 Tours & Tournaments |
|:---:|:---:|
| ![Dashboard](docs/screenshots/dashboard.jpg) | ![Tournaments](docs/screenshots/tournament.jpg) |

| 💬 Community Board | 🏏 Live match |
|:---:|:---:|
| ![Community](docs/screenshots/community.jpg) | ![Live match](docs/screenshots/live-match.jpg) |

</div>

**→ [Try it live at simcricketx.app](https://simcricketx.app/)**

<br/>

---

## 🏟️ Five Formats. One Engine.

<table>
<tr>
<td align="center" width="20%">

### ⚡ T10
*10 overs per side*

Three-over powerplay. Two-over bowling limits. Every ball is a match-defining moment.

</td>
<td align="center" width="20%">

### 🔥 T20
*20 overs per side*

Powerplay strategy, death-over pressure, Impact Player calls, and four-over quotas.

</td>
<td align="center" width="20%">

### 🏅 List A
*40 or 50 overs*

Longer innings construction, fielding phases, and the patience to build or chase a total.

</td>
<td align="center" width="20%">

### 💯 The Hundred
*100 balls per side*

Five-ball sets, end changes, manual fielding timeouts, and 25-ball powerplay windows.

</td>
<td align="center" width="20%">

### 🎩 First-Class
*4–5 day matches*

Sessions, declarations, follow-ons, pitch wear, weather, and the possibility of a draw.

</td>
</tr>
</table>

Stats are kept separate per format — a Hundred appearance never counts as a T20 career match.

<br/>

---

## ✨ Feature Highlights

<table>
<tr>
<td width="50%">

### 🧑‍🤝‍🧑 Build Teams With Real Depth
- Format-specific squad profiles (T20, List A, T10, Hundred, FC)
- Per-player batting, bowling & fielding ratings
- Custom bowling styles, roles, batting orders
- Shared **player pool** with master players + overrides
- Bulk import via JSON or CSV

</td>
<td width="50%">

### 🌦️ Shape the Match Before Ball One
- **5 pitch types** — Green · Dry · Hard · Flat · Dead
- Day and Day/Night settings
- Ground condition configuration per format
- Pitch wear, dew, and weather during play
- Rain interruptions with D/L target revisions

</td>
</tr>
<tr>
<td width="50%">

### 📺 Live Match Experience
- Ball-by-ball commentary with delivery speed & variation
- Batting and bowling figures updating in real time
- Wagon wheel, Manhattan chart, partnerships
- Innings comparison curves
- **Manual or auto** tactical decisions

</td>
<td width="50%">

### 🏆 Full Tournament Engine
- Single / double round-robin leagues
- Knockout brackets with byes
- Round-robin → semis → final
- IPL-style playoffs (Q1 · Eliminator · Q2 · Final)
- Custom two-team series
- Re-simulate any fixture — standings auto-update

</td>
</tr>
<tr>
<td width="50%">

### 🌍 Multi-Format Tours
- Chain multiple series between two teams
- Mix formats in one tour schedule
- Track results and leaders across the full tour
- Validate squad readiness before play

</td>
<td width="50%">

### 📊 Persistent Career Stats
- Full scorecards — batting, bowling, partnerships, FoW
- Player profiles with cross-format career records
- Team head-to-head history
- List A stats filterable by scheduled length
- Scorecard image exports & data exports

</td>
</tr>
</table>

<br/>

---

## 🎬 Dramatic Scenarios & Story Packs

Enable **dramatic mode** for pressure-driven matches, or load a **historical story pack** to recreate iconic moments with your own teams.

> 🇮🇳🆚🇵🇰 **Included:** India–Pakistan 2022 T20 World Cup tension arc — your teams, their pressure corridors.

Story packs steer score and wicket corridors rather than replaying a fixed scorecard — the drama is real, the result is yours.

<br/>

---

## 👥 Community & Platform

| Feature | Description |
|---|---|
| 💬 **Community Board** | Post, comment, vote, mention players, share screenshots |
| 🔔 **Notifications** | @-mention alerts, match updates |
| 🧭 **Guided Walkthroughs** | First-time tours for every major part of the app |
| 🔐 **Accounts** | Sessions, profile settings, password management |

<br/>

---

## 🚀 Get Started

### ▶️ Play Online — No Setup Needed

**[simcricketx.app →](https://simcricketx.app/)**  
Create a free account and start your first match in under a minute.

<br/>

### 💻 Run Locally

Requires **Python 3.11**.

```bash
git clone https://github.com/ManishYelam/SimCricketX.git
cd SimCricketX
python3.11 -m venv .venv
source .venv/bin/activate        # Windows: .venv\Scripts\Activate.ps1
pip install -r requirements.txt
python app.py
```

Open **[localhost:7860](http://localhost:7860)** — the app creates a local database and runs setup automatically.

Configuration lives in `config/config.yaml` and optional environment variables. See [`.env.example`](.env.example) for email and webhook settings.

<br/>

---

## 🛠️ For Developers

<details>
<summary><b>Stack & Architecture</b></summary>

<br/>

SimCricketX is a **Flask modular monolith** — Jinja templates, plain JavaScript, and a Python simulation engine with no separate frontend build step.

| Layer | Stack |
|---|---|
| 🌐 Web | Flask, Jinja2, JavaScript, Chart.js |
| 🎲 Simulation | Python, NumPy, Pandas, YAML config |
| 🗄️ Persistence | SQLAlchemy, SQLite, match JSON files |
| ⚡ Live delivery | Flask-SocketIO, gevent WebSocket worker |
| 🔒 Auth & security | Flask-Login, Flask-WTF, Flask-Limiter |
| 🧪 Testing | pytest, Node test runner |
| 🚢 Deployment | Gunicorn, Docker, GitHub Actions, systemd |

The delivery model, match lifecycle, and all format logic live in `engine/`. Routes are in `routes/`. See [T10 notes](docs/t10.md) and [Hundred rules](docs/HUNDRED.md) for format-specific details.

</details>

<details>
<summary><b>Running Tests</b></summary>

<br/>

```bash
# Full Python suite
python -m pytest

# Focused rules & delivery-recovery checks
python -m pytest -o addopts='' \
  tests/test_cricket_math.py tests/test_match_delivery.py \
  tests/test_t10.py tests/test_hundred.py

# JavaScript regressions
node --test tests/*.test.cjs tests/js/*.test.cjs
```

</details>

<details>
<summary><b>Contributing</b></summary>

<br/>

- **Engine changes** — add regressions for the affected rule; use seeded benchmarks for scoring changes
- **Persistence changes** — include migration verification
- **Live interactions** — consider both HTTP and WebSocket paths, retries, and resume behaviour

Open an [issue](https://github.com/ManishYelam/SimCricketX/issues) or pull request describing the behaviour changed and the validation performed. See [AGENTS.md](AGENTS.md) for local dev conventions and test account setup.

</details>

<br/>

---

<div align="center">

Made with ❤️ for cricket fans · [Apache-2.0 License](LICENSE) · [Report an issue](https://github.com/ManishYelam/SimCricketX/issues)

</div>
