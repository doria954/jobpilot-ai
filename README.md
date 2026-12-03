# JobPilot AI

JobPilot AI is a local-first job-search and application-workflow assistant for data and AI roles. It collects opportunities from configured, authorized sources, normalizes and deduplicates them, checks availability and eligibility, compares them with a candidate profile, prepares application materials, and tracks outcomes in SQLite.

Search criteria are configurable. The repository should contain only the anonymized search-criteria example; candidate identity, contact details, source CVs, and generated documents remain local.

## What the project does

- Collects listings from public career-board APIs, La bonne alternance, and read-only Gmail job-alert imports.
- Keeps raw source records in Bronze and normalized, deduplicated listings in Silver (Parquet).
- Separates offer availability from candidate eligibility and retains evidence and uncertainty.
- Applies deterministic criteria before local/AI-assisted matching; a missing field is not treated as proof of incompatibility.
- Prepares tailored CVs, cover letters, and application answers from verified profile evidence.
- Tracks applications, documents, checkpoints, and recruiter events in SQLite.
- Provides an authenticated mobile dashboard, Telegram notifications, and scheduled runs for Windows/WSL.
- Supports an opt-in AUTO_APPLY mode with daily limits and strict site, freshness, duplicate, completeness, and human-intervention gates. No site is automated unless its authorization is explicitly recorded.

Scheduled runs do not approve applications. The normal workflow requires candidate approval before submission. CAPTCHA, authentication, unknown questions, uncertain submission results, and other blockers stop the affected application; they are not bypassed.

## Architecture

```text
Authorized sources
       ↓
Collectors → Bronze (source records)
       ↓
Silver (normalized and deduplicated Parquet)
       ↓
Availability checks → eligibility rules → profile matching
       ↓
Application documents and checkpoints → SQLite ledger
       ↓
Private mobile dashboard · Telegram outbox · daily scheduler
```

| Area | Implementation |
| --- | --- |
| Collection | Python, Requests, BeautifulSoup, Gmail read-only OAuth |
| Data layers | JSON Bronze, DuckDB/Parquet Silver |
| Eligibility and matching | Python rules, profile-backed local/AI matching |
| Application tracking | SQLite, persistent checkpoints and idempotent state transitions |
| Dashboard | FastAPI, authenticated server-rendered mobile pages |
| Scheduling and notifications | Windows Task Scheduler/WSL scripts, Telegram outbox |

## Repository map

- `src/collectors/` — authorized source connectors and Bronze persistence.
- `src/silver/` — normalization, deduplication, and compatibility attributes.
- `src/agents/` — verification, matching, CV generation, orchestration, application history, and application tracking.
- `src/mobile/` — private mobile dashboard and notification worker.
- `src/automation.py` — sequential scheduled pipeline, run history, and restart checkpoints.
- `config/` — anonymized search-criteria example, sources, career boards, and site-authorization registry.
- `scripts/` — dashboard startup and Windows scheduled-task setup.
- `config/sources.yaml` and `config/application_sites.yaml` — source and application-site policy examples.

## Requirements and local setup

The project targets Debian 13/WSL2, Python 3.13, and Windows Task Scheduler. Use a private local profile and never commit candidate documents or secrets.

```bash
python3 -m venv .venv
source .venv/bin/activate
python -m pip install -r requirements.txt
cp .env.example .env
```

Set only the credentials needed for the sources you choose in the local `.env`. Gmail uses OAuth with the `gmail.readonly` scope. Profile files, CVs, generated materials, databases, tokens, and collected records are intentionally excluded from Git.

## Run the pipeline

Collect a small bounded sample from configured sources:

```bash
python -m src.collectors --source all --limit 1
```

Build Silver from existing Bronze records and run the verifier:

```bash
python -m src.silver --input data/bronze --output data/silver
python -m src.agents.verifier
```

Inspect scheduler commands before running them:

```bash
python -m src.automation --help
python -m src.automation status
```

Run the authenticated dashboard locally:

```bash
python -m src.mobile.dashboard
```

It binds to loopback by default. Keep remote access behind the existing private network and authentication configuration; do not expose the dashboard publicly.

## Measured results

No single benchmark score is claimed for JobPilot. Collection counts depend on the date, configured sources, API limits, source permissions, and current search criteria. Each run stores its stage results and errors in SQLite so selected offers, persisted applications, and existing documents can be counted separately.

## Privacy and publication boundaries

This repository contains application code and anonymized configuration examples only. Do not commit `.env`, OAuth credentials, Telegram tokens, candidate profile data, CVs, generated letters, SQLite databases, job-history records, raw emails, or local data exports. Public visibility must be preceded by an audit of both the working tree and every Git commit reachable from published refs.

No project license is declared. Publishing this repository does not grant permission to use third-party source data, platform APIs, or candidate documents.

## Current limitations

- Collection breadth and availability checks depend on public APIs and the user’s configured sources; they do not prove that every job listing has been found.
- Gmail OAuth consent and source credentials must be configured locally.
- Matching is evidence-based assistance, not a hiring decision or guarantee of eligibility.
- Automated form filling and submission remain disabled unless the relevant domain is explicitly authorized and every submission gate passes.
- Generated documents are local artifacts and are not included in this repository.
