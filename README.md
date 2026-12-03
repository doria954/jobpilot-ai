# JobPilot AI

JobPilot is a local-first assistant for finding and managing data and AI job applications. It collects from configured, authorized sources, checks offer availability and eligibility, matches evidence against a profile, prepares application materials, and tracks progress locally.

## Recruiter overview

### The challenge
A job search involves fragmented listings, duplicate offers, incomplete requirements, tailored documents, and follow-up. JobPilot brings those steps into one traceable workflow while keeping candidate data local.

### My contribution
I built the collection and normalization pipeline, compatibility and matching flow, SQLite application ledger, private mobile dashboard, Telegram notification outbox, and Windows/WSL scheduler integration.

### Skills
Python · APIs and email ingestion · data quality · Bronze/Silver pipelines · SQLite · matching · FastAPI · mobile dashboard · Telegram · Windows Task Scheduler · privacy-by-design

### Measured outcomes
Execution and stage counters are stored in SQLite, but depend on changing sources and candidate settings. No fixed benchmark score or public application history is claimed. Candidate documents, search results, and personal records are kept out of this public repository.

### Dashboard preview
The dashboard uses private candidate data, and no sanitized screenshot is available in this repository.

## Technical overview

### Architecture
```mermaid
flowchart LR
  A[Authorized APIs and Gmail alerts] --> B[Collectors]
  B --> C[Bronze source records]
  C --> D[Silver normalize and deduplicate]
  D --> E[Availability and eligibility checks]
  E --> F[Profile-backed matching]
  F --> G[Document preparation]
  G --> H[(SQLite application ledger)]
  H --> I[Authenticated mobile dashboard]
  H --> J[Telegram outbox]
  K[Windows Task Scheduler / WSL] --> L[Sequential checkpointed pipeline]
  L --> A
  L --> H
```

### Technologies and repository structure
- Python, Requests, BeautifulSoup, and Gmail read-only OAuth.
- Bronze JSON and Silver DuckDB/Parquet processing.
- Evidence-based deterministic criteria with local or optional AI-assisted matching.
- SQLite tracking with idempotent transitions and checkpoints.
- FastAPI mobile dashboard, Telegram notifications, and Windows Task Scheduler/WSL.
- `src/collectors/`: authorized source connectors and Bronze persistence.
- `src/silver/`: normalization, deduplication, and compatibility attributes.
- `src/agents/`: verification, matching, document preparation, application history, and tracking.
- `src/mobile/`: authenticated dashboard and notification worker.
- `src/automation.py`: sequential scheduled pipeline and run history.
- `config/`: anonymized criteria example, sources, career boards, and site authorization.
- `scripts/`: dashboard startup and Windows task installation.

### Setup, tests, and operation
Targets Python 3.13, Debian/WSL2, and Windows Task Scheduler.
```bash
python3 -m venv .venv
source .venv/bin/activate
python -m pip install -r requirements.txt
cp .env.example .env
pytest -q
```
Configure only credentials required for authorized sources in the local `.env`. Keep the profile, CVs, generated materials, SQLite databases, and collected records local.
```bash
python -m src.automation --help
python -m src.automation status
python -m src.mobile.dashboard
```

Scheduled runs do not approve or submit applications. Submission requires an individual human approval and explicit authorization for the relevant site. CAPTCHA, authentication, and unknown required questions are not bypassed.

### Limitations and privacy
Coverage depends on configured sources, source access, and rate limits. Matching is decision support, not a hiring decision or guarantee. No universal performance number is meaningful across changing listings and criteria. No application submissions, recruiter history, CVs, profile files, generated letters, OAuth credentials, Telegram tokens, SQLite databases, or raw email are included. Project code has no declared license.
