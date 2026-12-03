"""Sequential, checkpointed daily JobPilot pipeline and schedule status."""
from __future__ import annotations

import argparse
import csv
import json
import logging
import os
import subprocess
import sys
import time
import uuid
from datetime import datetime, time as wall_time, timedelta
from pathlib import Path
from typing import Any, Callable
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

from dotenv import load_dotenv

from src.agents import application_agent

LOG = logging.getLogger(__name__)
DEFAULT_ZONE = "Europe/Paris"
DEFAULT_TIMES = "08:00,13:00,18:00"
DEFAULT_WORKSPACE = application_agent.PROJECT_ROOT
_PROCESSED_STATES = {
    "MANUAL_REQUIRED", "WAITING_HUMAN", "WAITING_APPROVAL", "APPROVED", "SUBMITTING",
    "SUBMITTED", "SENT_UNVERIFIED", "SENT_MANUALLY", "SUBMISSION_UNCERTAIN", "DECLINED",
}
_PROCESSED_MATCHING_STATES = {"NOT_RECOMMENDED", "REVIEW_REQUIRED"}
_STAGE_ORDER = (
    "collecte", "normalisation_dedoublonnage", "criteres_et_shortlist",
    "verification_incrementale", "matching_cv_et_preparation", "notifications",
)

try:  # WSL/Debian and native Windows use their respective file-lock APIs.
    import fcntl as _file_lock
except ImportError:  # pragma: no cover - exercised on native Windows.
    import msvcrt as _file_lock


def _lock_file(handle) -> None:
    if hasattr(_file_lock, "flock"):
        _file_lock.flock(handle.fileno(), _file_lock.LOCK_EX | _file_lock.LOCK_NB)
    else:
        handle.seek(0)
        if handle.read(1) == b"":
            handle.seek(0)
            handle.write(b"0")
            handle.flush()
        handle.seek(0)
        try:
            _file_lock.locking(handle.fileno(), _file_lock.LK_NBLCK, 1)
        except OSError as exc:
            raise BlockingIOError from exc


def _unlock_file(handle) -> None:
    if hasattr(_file_lock, "flock"):
        _file_lock.flock(handle.fileno(), _file_lock.LOCK_UN)
    else:  # pragma: no cover - exercised on native Windows.
        handle.seek(0)
        _file_lock.locking(handle.fileno(), _file_lock.LK_UNLCK, 1)


def _integer(name: str, default: int, lower: int, upper: int) -> int:
    try:
        value = int(os.getenv(name, str(default)))
        return min(upper, max(lower, value))
    except ValueError:
        return default


def _parse_time(value: str) -> wall_time:
    try:
        hour, minute = (int(part) for part in value.split(":", 1))
        if not (0 <= hour < 24 and 0 <= minute < 60):
            raise ValueError
        return wall_time(hour, minute)
    except ValueError as exc:
        raise ValueError("Heures invalides: utiliser le format HH:MM.") from exc


def _settings() -> dict[str, Any]:
    load_dotenv()
    zone_name = os.getenv("JOBPILOT_AUTOMATION_TIMEZONE", DEFAULT_ZONE).strip()
    try:
        zone = ZoneInfo(zone_name)
    except ZoneInfoNotFoundError as exc:
        raise ValueError("JOBPILOT_AUTOMATION_TIMEZONE doit être un fuseau IANA valide.") from exc
    raw = os.getenv("JOBPILOT_AUTOMATION_TIMES", DEFAULT_TIMES)
    times = sorted({_parse_time(value.strip()) for value in raw.split(",") if value.strip()})
    if not times:
        raise ValueError("JOBPILOT_AUTOMATION_TIMES doit contenir au moins une heure.")
    return {
        "zone_name": zone_name, "zone": zone, "times": times,
        "collection_limit": _integer("JOBPILOT_AUTOMATION_COLLECTION_LIMIT", 25, 1, 150),
        "review_batch": _integer("JOBPILOT_AUTOMATION_REVIEW_BATCH_SIZE", 25, 1, 25),
        "review_budget": _integer("JOBPILOT_AUTOMATION_REVIEW_BUDGET_SECONDS", 240, 30, 300),
    }


def _json(value: Any) -> str:
    try:
        return json.dumps(value, ensure_ascii=False, separators=(",", ":"), default=str)
    except (TypeError, ValueError):
        return "{}"


def _ensure_schema(db) -> None:
    db.executescript("""
    CREATE TABLE IF NOT EXISTS automation_runs (
      run_id TEXT PRIMARY KEY, trigger_type TEXT NOT NULL, scheduled_for TEXT,
      slot_key TEXT, status TEXT NOT NULL, current_stage TEXT,
      started_at TEXT NOT NULL, finished_at TEXT, summary_json TEXT NOT NULL DEFAULT '{}', error_type TEXT
    );
    CREATE INDEX IF NOT EXISTS idx_automation_runs_started ON automation_runs(started_at DESC);
    CREATE TABLE IF NOT EXISTS automation_run_events (
      event_id INTEGER PRIMARY KEY AUTOINCREMENT, run_id TEXT NOT NULL, stage TEXT NOT NULL,
      status TEXT NOT NULL, started_at TEXT NOT NULL, finished_at TEXT,
      summary_json TEXT NOT NULL DEFAULT '{}', error_type TEXT,
      FOREIGN KEY(run_id) REFERENCES automation_runs(run_id)
    );
    CREATE TABLE IF NOT EXISTS automation_schedule_slots (
      slot_key TEXT PRIMARY KEY, run_id TEXT NOT NULL, status TEXT NOT NULL, updated_at TEXT NOT NULL,
      FOREIGN KEY(run_id) REFERENCES automation_runs(run_id)
    );
    """)


def _next_scheduled(now: datetime | None = None) -> datetime:
    settings = _settings()
    current = (now or datetime.now(settings["zone"])).astimezone(settings["zone"])
    today = [datetime.combine(current.date(), item, tzinfo=settings["zone"]) for item in settings["times"]]
    later = [item for item in today if item > current]
    if later:
        return min(later)
    return datetime.combine(current.date() + timedelta(days=1), settings["times"][0], tzinfo=settings["zone"])


def automation_overview(*, db_file: str | Path | None = None) -> dict[str, Any]:
    settings = _settings()
    db = application_agent._connect(db_file or application_agent.DB_FILE)
    try:
        _ensure_schema(db)
        row = db.execute("SELECT run_id,trigger_type,status,current_stage,started_at,finished_at,summary_json,error_type "
                         "FROM automation_runs ORDER BY started_at DESC LIMIT 1").fetchone()
        history = db.execute("SELECT status,started_at,finished_at FROM automation_runs "
                             "ORDER BY started_at DESC LIMIT 5").fetchall()
    finally:
        db.close()
    last = dict(row) if row else None
    if last:
        try:
            last["summary"] = json.loads(last.pop("summary_json") or "{}")
        except json.JSONDecodeError:
            last["summary"] = {}
    return {"timezone": settings["zone_name"],
            "times": [item.strftime("%H:%M") for item in settings["times"]],
            "next_run": _next_scheduled().isoformat(), "last_run": last,
            "history": [dict(item) for item in history]}


def _run_collectors(root: Path, settings: dict[str, Any]) -> dict[str, Any]:
    process = subprocess.Popen(
        [sys.executable, "-m", "src.collectors", "--source", "all", "--limit",
         str(settings["collection_limit"]), "--budget-seconds", "300"],
        cwd=root, stdout=subprocess.PIPE, stderr=subprocess.STDOUT, text=True,
        encoding="utf-8", errors="replace", bufsize=1,
    )
    assert process.stdout is not None
    for line in process.stdout:
        marker = " automation_progress "
        if marker in line:
            # Collector log records may contain source error details; print only
            # the explicit, metadata-only progress events.
            print(f"[collecte] {line.split(marker, 1)[1].strip()}", flush=True)
    return_code = process.wait()
    return {"return_code": return_code, "partial": return_code != 0,
            "error_type": "CollectorSubprocessError" if return_code else None}


def _progress_metrics(summary: dict[str, Any]) -> dict[str, Any]:
    allowed = {
        "return_code", "bronze_files", "bronze_records", "silver_offers", "duplicates_removed",
        "read_error_count", "offers_selected", "priority", "needs_review", "shortlist_total",
        "new_offers_detected", "silver_id_delta", "new_first_seen_by_source",
        "verification_candidates", "source_breakdown", "processed_this_run", "deferred_this_run",
        "remaining_after_run", "fresh_cache_before_batch",
        "stale_cache_before_batch", "fresh_cache_after_run", "cache_ttl_hours", "outcomes_this_run",
        "selected_count", "rechecked", "prepared", "persisted", "newly_persisted", "documents_ready",
        "matching_failed", "cv_failed", "form_failed", "blocked", "review_required",
        "failed", "skipped_processed", "enqueued", "sent", "pending", "delivery_failures",
    }
    return {key: value for key, value in summary.items() if key in allowed}


def _run_silver(root: Path, run_started_at: str | None = None) -> dict[str, Any]:
    from src.silver.pipeline import run_silver
    silver_file = root / "data/silver/offers.parquet"
    previous_ids: set[str] = set()
    had_previous = silver_file.is_file()
    silver_id_delta = 0
    new_offers = 0
    new_first_seen_by_source: dict[str, int] = {}
    if had_previous:
        try:
            import duckdb
            with duckdb.connect() as connection:
                previous_ids = {str(row[0]) for row in connection.execute(
                    "SELECT offer_id FROM read_parquet(?) WHERE offer_id IS NOT NULL", [str(silver_file)]
                ).fetchall()}
        except Exception:
            # Keep Silver processing available if the previous snapshot cannot
            # be read; report the count as unknown rather than inventing it.
            previous_ids = set()
            had_previous = False
    stats = run_silver(root / "data/bronze", root / "data/silver")
    new_offers = int(stats.get("silver_offers", 0))
    if had_previous:
        try:
            import duckdb
            with duckdb.connect() as connection:
                current_ids = {str(row[0]) for row in connection.execute(
                    "SELECT offer_id FROM read_parquet(?) WHERE offer_id IS NOT NULL", [str(silver_file)]
                ).fetchall()}
            silver_id_delta = len(current_ids - previous_ids)
        except Exception:
            silver_id_delta = 0
    if run_started_at:
        try:
            import duckdb
            with duckdb.connect() as connection:
                result = connection.execute(
                    "SELECT COALESCE(source, 'unknown'), COUNT(*) "
                    "FROM read_parquet(?) WHERE TRY_CAST(first_seen_at AS TIMESTAMPTZ) >= CAST(? AS TIMESTAMPTZ) "
                    "GROUP BY 1 ORDER BY 1",
                    [str(silver_file), run_started_at],
                ).fetchall()
            new_first_seen_by_source = {str(source): int(count) for source, count in result}
            new_offers = sum(new_first_seen_by_source.values())
        except Exception:
            # Keep collection results usable when an older Silver schema lacks
            # first_seen_at; the identity delta remains separately reported.
            new_offers = 0
    read_errors = stats.get("read_errors", [])
    return {"bronze_files": stats.get("bronze_files", 0), "bronze_records": stats.get("bronze_records", 0),
            "silver_offers": stats.get("silver_offers", 0),
            "new_offers_detected": new_offers,
            "silver_id_delta": silver_id_delta,
            "new_first_seen_by_source": new_first_seen_by_source,
            "duplicates_removed": stats.get("duplicates_removed", 0),
            "read_error_count": len(read_errors), "partial": bool(read_errors),
            "error_type": "BronzeReadError" if read_errors else None}


def _run_shortlist(root: Path) -> dict[str, Any]:
    from src.agents.matching import build_shortlist, write_shortlist_csv
    rows = build_shortlist(root / "data/silver/offers.parquet", root / "config/search_criteria.yaml")
    path = write_shortlist_csv(rows, root / "data/exports/shortlist.csv")
    return {"offers_selected": len(rows),
            "priority": sum(item["shortlist_category"] == "prioritaire" for item in rows),
            "needs_review": sum(item["shortlist_category"] != "prioritaire" for item in rows),
            "criteria_file": "config/search_criteria.yaml", "output": str(path.relative_to(root))}


def _run_review(root: Path, settings: dict[str, Any]) -> dict[str, Any]:
    from src.agents.verifier import OfferVerifier
    verifier = OfferVerifier(root / "data/silver/offers.parquet", root / "data/bronze",
                             root / "config/career_sites.yaml", root / "data/exports", timeout_seconds=8)
    result = verifier.run_incremental(settings["review_batch"], settings["review_budget"])
    summary = {key: result.get(key) for key in (
        "shortlist_total", "verification_candidates", "source_breakdown",
        "processed_this_run", "deferred_this_run", "remaining_after_run",
        "outcomes_this_run", "already_complete_before_batch", "fresh_cache_before_batch",
        "stale_cache_before_batch", "fresh_cache_after_run", "cache_ttl_hours",
        "elapsed_seconds", "budget_seconds",
    )}
    summary["partial"] = int(result.get("remaining_after_run") or 0) > 0
    return summary


def _run_applications(root: Path, db_file: Path, settings: dict[str, Any], run_id: str) -> dict[str, Any]:
    from src.agents.orchestrator import offer_content_fingerprint, run_orchestrator
    gmail_history = {"fetched": 0, "imported": 0, "matched": 0, "duplicate_history": 0,
                     "needs_confirmation": 0, "ignored": 0}
    gmail_history_error = None
    try:
        from src.agents.application_history import import_gmail_history
        gmail_history = import_gmail_history(db_file=str(db_file), max_messages=100, incremental=True)
    except Exception as exc:
        gmail_history_error = type(exc).__name__
    source = root / "data/exports/matching_cv_queue.json"
    try:
        payload = json.loads(source.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError):
        return {"prepared": 0, "reason": "Aucune file de préparation lisible.",
                "gmail_history": gmail_history, "gmail_history_error": gmail_history_error,
                "partial": bool(gmail_history_error),
                "error_type": "GmailHistoryImportError" if gmail_history_error else None}
    all_offers = payload.get("offers", []) if isinstance(payload, dict) else []
    if not isinstance(all_offers, list):
        all_offers = []
    db = application_agent._connect(db_file)
    try:
        existing_apps = {row["offer_id"]: row["status"] for row in
                         db.execute("SELECT offer_id,status FROM applications").fetchall()}
    finally:
        db.close()
    state_path = root / "data/exports/orchestrator/orchestrator_state.json"
    try:
        previous = json.loads(state_path.read_text(encoding="utf-8")).get("offers", {})
    except (OSError, json.JSONDecodeError):
        previous = {}
    previous = previous if isinstance(previous, dict) else {}
    selected, recheck, skipped, blocked_rechecked, previously_sent_skipped, gmail_review_skipped = [], [], 0, 0, 0, 0
    for offer in all_offers:
        if not isinstance(offer, dict):
            continue
        offer_id = str(offer.get("offer_id") or "")
        if not offer_id:
            continue
        state = previous.get(offer_id, {})
        if not isinstance(state, dict):
            state = {}
        fingerprint = offer_content_fingerprint(offer)
        prior_fingerprint = state.get("offer_fingerprint")
        if offer.get("queue_category") == "BLOCKED":
            if not prior_fingerprint or prior_fingerprint != fingerprint:
                previous[offer_id] = {
                    **state, "offer_id": offer_id, "offer_fingerprint": fingerprint,
                    "status": "BLOCKED", "blocking_reasons": list(offer.get("reservations") or offer.get("eligibility_reasons") or []),
                    "human_validation_required": True, "submission_performed": False,
                }
                if prior_fingerprint:
                    blocked_rechecked += 1
            continue
        if offer.get("queue_category") not in {"READY", "PREPARE_WITH_RESERVATIONS"}:
            continue
        if offer.get("accessible_to_matching_and_cv") is False:
            continue
        if offer.get("queue_category") == "READY" and not (
            offer.get("application_status") == "ouverte"
            and offer.get("eligibility_status") == "compatible"
            and offer.get("review_state") == "complete"
        ):
            continue
        fingerprint = offer_content_fingerprint(offer)
        previous_fingerprint = state.get("offer_fingerprint") if isinstance(state, dict) else None
        # Older completed state files have no fingerprint. Establish their
        # baseline without skipping genuinely new offers or retryable failures.
        baseline_needed = not previous_fingerprint and (
            (offer_id in previous and state.get("status") not in {"MATCHING_FAILED", "CV_FAILED", "PAUSED_QUOTA"})
            or existing_apps.get(offer_id) in _PROCESSED_STATES
        )
        if baseline_needed:
            state["offer_fingerprint"] = fingerprint
            previous[offer_id] = state
            skipped += 1
            continue
        content_changed = bool(previous_fingerprint and previous_fingerprint != fingerprint)
        app_status = existing_apps.get(offer_id)
        if app_status in _PROCESSED_STATES:
            if (content_changed and app_status not in {"SENT_MANUALLY", "SUBMITTED", "SENT_UNVERIFIED",
                                                       "SUBMISSION_UNCERTAIN", "DECLINED"}):
                recheck.append(offer)
            else:
                skipped += 1
                if app_status in {"SENT_MANUALLY", "SUBMITTED", "SENT_UNVERIFIED",
                                  "SUBMISSION_UNCERTAIN", "RECRUITER_RESPONSE", "INTERVIEW",
                                  "REJECTED_BY_EMPLOYER"}:
                    previously_sent_skipped += 1
            continue
        if isinstance(state, dict) and state.get("status") in _PROCESSED_MATCHING_STATES:
            if not content_changed:
                skipped += 1
                continue
        if (isinstance(state, dict) and state.get("status") == "READY_FOR_HUMAN_VALIDATION"
                and state.get("cv_generated") is True
                and state.get("application_form_status") in _PROCESSED_STATES):
            if content_changed:
                recheck.append(offer)
            else:
                skipped += 1
            continue
        history_db = application_agent._connect(db_file)
        try:
            gmail_prior = application_agent._same_gmail_history_role(
                history_db, str(offer.get("company") or ""), str(offer.get("title") or ""))
        finally:
            history_db.close()
        if gmail_prior:
            if gmail_prior["certain"]:
                previously_sent_skipped += 1
            else:
                gmail_review_skipped += 1
            skipped += 1
            continue
        selected.append(offer)
    if previous:
        state_path.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
        state_path.write_text(_json({"schema_version": 1, "offers": previous}), encoding="utf-8")
        try:
            state_path.chmod(0o600)
        except OSError:
            pass
    if not selected and not recheck and not blocked_rechecked:
        return {"selected_count": 0, "prepared": 0, "persisted": 0, "newly_persisted": 0,
                "documents_ready": 0, "matching_failed": 0, "cv_failed": 0, "form_failed": 0,
                "blocked": 0, "review_required": 0, "failed": 0, "skipped_processed": skipped,
                "submission_performed": False, "reason": "Aucune nouvelle offre à préparer.",
                "previously_sent_skipped": previously_sent_skipped,
                "gmail_review_skipped": gmail_review_skipped,
                "gmail_history": gmail_history, "gmail_history_error": gmail_history_error,
                "partial": bool(gmail_history_error),
                "error_type": "GmailHistoryImportError" if gmail_history_error else None}

    queue_path = root / "data/exports/orchestrator" / f"automation_queue_{run_id}.json"
    queue_path.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
    result = {"selected_count": 0, "results": []}
    try:
        if selected:
            queue_path.write_text(_json({**payload, "offers": selected}), encoding="utf-8")
            queue_path.chmod(0o600)
            result = run_orchestrator(
                limit=len(selected), queue_file=queue_path, silver_file=root / "data/silver/offers.parquet",
                matching_cache=root / "data/cache/matching.sqlite3", cv_dir=root / "documents/cv",
                profile_file=root / "documents/profile/profile.yaml", projects_file=root / "documents/profile/projects.yaml",
                output_root=root / "data/exports/orchestrator", prepare_forms=True,
                application_site_config=root / "config/application_sites.yaml",
            )
        for offer in recheck:
            queue_path.write_text(_json({**payload, "offers": [offer]}), encoding="utf-8")
            queue_path.chmod(0o600)
            checked = run_orchestrator(
                limit=1, queue_file=queue_path, silver_file=root / "data/silver/offers.parquet",
                matching_cache=root / "data/cache/matching.sqlite3", cv_dir=root / "documents/cv",
                profile_file=root / "documents/profile/profile.yaml", projects_file=root / "documents/profile/projects.yaml",
                output_root=root / "data/exports/orchestrator", matching_only=True,
                prepare_forms=False,
            )
            result.setdefault("recheck_results", []).extend(checked.get("results", []))
    finally:
        queue_path.unlink(missing_ok=True)
    result_rows = (result.get("results", []) + result.get("recheck_results", [])) if isinstance(result, dict) else []
    result_rows = [item for item in result_rows if isinstance(item, dict)]
    outcomes = {str(item.get("offer_id")): item for item in result_rows if item.get("offer_id")}
    auto_apply_results = []
    if application_agent.auto_apply_settings(db_file=db_file)["enabled"]:
        for offer in selected:
            recommendation = outcomes.get(str(offer.get("offer_id")), {}).get("matching_recommendation")
            if recommendation == "recommander":
                auto_apply_results.append(application_agent.auto_apply_offer(
                    offer, recommendation, db_file=db_file,
                    site_config=root / "config/application_sites.yaml",
                    queue_file=root / "data/exports/matching_cv_queue.json"))
    selected_ids = [str(item.get("offer_id")) for item in selected]
    db = application_agent._connect(db_file)
    try:
        persisted_rows = {row["offer_id"]: dict(row) for row in db.execute(
            "SELECT offer_id,status,documents_json FROM applications WHERE offer_id IN (" +
            ",".join("?" for _ in selected_ids) + ")", selected_ids,
        ).fetchall()} if selected_ids else {}
    finally:
        db.close()

    def documents_ready(row: dict[str, Any]) -> bool:
        try:
            documents = json.loads(row.get("documents_json") or "{}")
        except (TypeError, json.JSONDecodeError):
            return False
        def exists(key: str) -> bool:
            raw = documents.get(key)
            if not raw:
                return False
            path = Path(str(raw))
            if not path.is_absolute():
                path = root / path
            return path.is_file()
        return (exists("cv_pdf") and exists("cv_docx")
                and (exists("cover_letter") or exists("email_draft_path")))

    document_ready_ids = {offer_id for offer_id, row in persisted_rows.items() if documents_ready(row)}
    prepared_states = {"MANUAL_REQUIRED", "WAITING_HUMAN", "WAITING_APPROVAL"}
    prepared_ids = {offer_id for offer_id in document_ready_ids
                    if persisted_rows[offer_id]["status"] in prepared_states}
    outcome_states = [str(item.get("status") or "") for item in outcomes.values()]
    matching_failed = sum(item.get("status") == "MATCHING_FAILED" for item in outcomes.values())
    cv_failed = sum(item.get("status") == "CV_FAILED" for item in outcomes.values())
    form_failed = sum(item.get("application_form_status") == "BLOCKED_OR_FAILED" for item in outcomes.values())
    blocked = sum(item in {"BLOCKED", "BLOCKED_AFTER_MATCHING"} for item in outcome_states)
    review_required = sum(item == "REVIEW_REQUIRED" for item in outcome_states)
    failed = matching_failed + cv_failed + form_failed
    auto_apply_failed = sum(item.get("status") == "TECHNICAL_FAILURE" for item in auto_apply_results)
    failed += auto_apply_failed
    newly_persisted = sum(offer_id not in existing_apps for offer_id in persisted_rows)
    selected_count = int(result.get("selected_count", len(selected)))
    return {"selected_count": selected_count, "rechecked": len(recheck) + blocked_rechecked,
            "prepared": len(prepared_ids),
            "persisted": len(persisted_rows), "newly_persisted": newly_persisted,
            "documents_ready": len(document_ready_ids), "matching_failed": matching_failed,
            "cv_failed": cv_failed, "form_failed": form_failed, "blocked": blocked,
            "review_required": review_required, "failed": failed, "auto_apply_failed": auto_apply_failed,
            "submission_performed": any(item.get("status") == "SUBMITTED" for item in auto_apply_results),
            "auto_apply_results": auto_apply_results, "skipped_processed": skipped,
            "previously_sent_skipped": previously_sent_skipped,
            "gmail_review_skipped": gmail_review_skipped,
            "gmail_history": gmail_history, "gmail_history_error": gmail_history_error,
            "partial": bool(failed or gmail_history_error),
            "error_type": "OfferPreparationError" if failed else "GmailHistoryImportError" if gmail_history_error else None}


def _run_notifications(root: Path, db_file: Path, *, run_id: str | None = None,
                       trigger: str = "manual", stage_summaries: dict[str, Any] | None = None,
                       run_status: str = "COMPLETE") -> dict[str, Any]:
    from src.mobile.notifications import _dashboard_link, notification_tick
    stage_summaries = stage_summaries or {}
    automation_summary = None
    if trigger != "manual" and run_id:
        silver = stage_summaries.get("normalisation_dedoublonnage", {})
        shortlist = stage_summaries.get("criteres_et_shortlist", {})
        matching = stage_summaries.get("matching_cv_et_preparation", {})
        errors: list[str] = []
        gmail_history = matching.get("gmail_history") or {"imported": 0, "needs_confirmation": 0}
        gmail_history_error = bool(matching.get("gmail_history_error"))
        if gmail_history_error:
            errors.append(f"gmail_history:{matching['gmail_history_error']}")
        db = application_agent._connect(db_file)
        try:
            run_row = db.execute("SELECT started_at FROM automation_runs WHERE run_id=?", (run_id,)).fetchone()
            run_started = run_row[0] if run_row else ""
            failures = db.execute(
                "SELECT stage,error_type FROM automation_run_events WHERE run_id=? "
                "AND error_type IS NOT NULL ORDER BY event_id", (run_id,),
            ).fetchall()
            errors.extend(f"{row['stage']}:{row['error_type']}" for row in failures)
            intervention_rows = db.execute(
                "SELECT offer_id,company,title,status FROM applications WHERE updated_at>=? "
                "AND status IN ('MANUAL_REQUIRED','WAITING_HUMAN','FAILED','SUBMISSION_UNCERTAIN') "
                "ORDER BY updated_at DESC LIMIT 5", (run_started,)
            ).fetchall() if run_started else []
            recruiter_responses = db.execute(
                "SELECT COUNT(*) FROM application_events WHERE created_at>=? AND event_type IN "
                "('RECRUITER_RESPONSE','INTERVIEW','REJECTED_BY_EMPLOYER')", (run_started,)
            ).fetchone()[0] if run_started else 0
        finally:
            db.close()
        for key in ("matching_failed", "cv_failed", "form_failed", "auto_apply_failed"):
            count = int(matching.get(key) or 0)
            if count:
                errors.append(f"{key}={count}")
        next_time = _next_scheduled()
        private_dashboard = _dashboard_link()
        potential_items: list[dict[str, str]] = []
        shortlist_path = root / "data/exports/shortlist.csv"
        sent_check_db = application_agent._connect(db_file)
        try:
            with shortlist_path.open(encoding="utf-8-sig", newline="") as stream:
                rows = csv.DictReader(stream)
                for row in rows:
                    company, title = str(row.get("company") or "").strip(), str(row.get("title") or "").strip()
                    if not title:
                        continue
                    if application_agent._same_previously_sent_role(sent_check_db, company, title):
                        continue
                    gmail_prior = application_agent._same_gmail_history_role(sent_check_db, company, title)
                    if gmail_prior and gmail_prior["certain"]:
                        continue
                    potential_items.append({
                        "company": company or "Entreprise non renseignée",
                        "title": title,
                        "reservations": (str(row.get("shortlist_reasons") or "Informations à vérifier")
                                         + ("; doublon Gmail possible à confirmer" if gmail_prior else "")),
                    })
                    if len(potential_items) == 5:
                        break
        except OSError:
            potential_items = []
        finally:
            sent_check_db.close()
        automation_summary = (run_id, {
            "run_status": run_status,
            "new_offers": int(silver.get("new_offers_detected") or 0),
            "compatible_offers": int(shortlist.get("priority") or 0),
            "potential_offers": int(shortlist.get("needs_review") or 0),
            "potential_items": potential_items,
            "note": "Réserves selon les annonces : statut, localisation, niveau, durée ou rythme. Détail dans le tableau.",
            "prepared_applications": int(matching.get("prepared") or 0),
            "auto_sent": sum(item.get("status") == "SUBMITTED" for item in matching.get("auto_apply_results", [])),
            "previously_sent_skipped": int(matching.get("previously_sent_skipped") or 0),
            "gmail_review_skipped": int(matching.get("gmail_review_skipped") or 0),
            "recruiter_responses": int(recruiter_responses),
            "gmail_history": gmail_history,
            "interventions": [{
                "company": row["company"] or "Entreprise", "title": row["title"] or "Poste",
                "reason": {"MANUAL_REQUIRED": "Site sans autorisation de soumission",
                           "WAITING_HUMAN": "Informations ou intervention humaine requises",
                           "FAILED": "Échec technique", "SUBMISSION_UNCERTAIN": "Résultat d'envoi à vérifier"}.get(row["status"], "Intervention requise"),
                "link": (private_dashboard + "/applications/" + str(row["offer_id"])) if private_dashboard else "",
            } for row in intervention_rows],
            "errors": errors,
            "next_search": next_time.strftime("%d/%m/%Y à %H:%M Europe/Paris"),
        })
    result = notification_tick(db_file=db_file,
                               orchestrator_file=root / "data/exports/orchestrator/orchestrator_state.json",
                               force_regular=True, automation_summary=automation_summary)
    summary = {key: result.get(key, 0) for key in ("enqueued", "sent", "pending", "configured")}
    db = application_agent._connect(db_file)
    try:
        summary["delivery_failures"] = db.execute(
            "SELECT COUNT(*) FROM notification_outbox o JOIN mobile_notification_attempts a "
            "ON a.notification_id=o.notification_id WHERE o.state='PENDING' AND a.last_error_type IS NOT NULL"
        ).fetchone()[0]
    finally:
        db.close()
    if not result.get("configured"):
        summary["partial"] = True
        summary["message"] = "Canal de notification non configuré."
        summary["error_type"] = "NotificationChannelNotConfigured"
    elif summary["delivery_failures"]:
        summary["partial"] = True
        summary["message"] = "Certaines notifications restent à livrer; les tentatives sont historisées."
        summary["error_type"] = "NotificationDeliveryError"
    elif automation_summary and gmail_history_error:
        summary["partial"] = True
        summary["message"] = "Synchronisation Gmail des confirmations/réponses incomplète; le bilan de recherche a été envoyé."
        summary["error_type"] = "GmailHistoryImportError"
    return summary


def run_daily_pipeline(*, trigger: str = "manual", scheduled_slot: datetime | None = None,
                       db_file: str | Path | None = None, workspace: str | Path = DEFAULT_WORKSPACE,
                       stage_handlers: dict[str, Callable[[], dict[str, Any]]] | None = None) -> dict[str, Any]:
    """Run the existing pipeline sequentially under one process lock."""
    root = Path(workspace).resolve()
    db_path = Path(db_file or application_agent.DB_FILE)
    if not db_path.is_absolute():
        db_path = root / db_path
    lock_path = root / "data/automation/automation.lock"
    lock_path.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
    lock = lock_path.open("a+b")
    try:
        try:
            lock_path.chmod(0o600)
        except OSError:
            pass
        try:
            _lock_file(lock)
        except BlockingIOError:
            return _record_busy(db_path, scheduled_slot)

        settings = _settings()
        db = application_agent._connect(db_path)
        try:
            _ensure_schema(db)
            now = datetime.now(settings["zone"]).isoformat()
            interrupted = db.execute("SELECT run_id FROM automation_runs WHERE status='RUNNING'").fetchall()
            for old in interrupted:
                db.execute("UPDATE automation_runs SET status='INTERRUPTED',finished_at=?,error_type='ProcessInterrupted' WHERE run_id=?",
                           (now, old["run_id"]))
                db.execute("UPDATE automation_schedule_slots SET status='INTERRUPTED',updated_at=? WHERE run_id=?",
                           (now, old["run_id"]))
                db.execute("UPDATE automation_run_events SET status='INTERRUPTED',finished_at=?,error_type='ProcessInterrupted' "
                           "WHERE run_id=? AND status='RUNNING'", (now, old["run_id"]))
            db.commit()
            previous_run = db.execute(
                "SELECT run_id,status FROM automation_runs ORDER BY started_at DESC LIMIT 1"
            ).fetchone()
            resumable_statuses = {"INTERRUPTED", "PARTIAL", "FAILED"}
            resume_run_id = (previous_run["run_id"] if previous_run
                             and previous_run["status"] in resumable_statuses else None)
            resume_results: dict[str, dict[str, Any]] = {}
            if resume_run_id:
                previous_events = db.execute(
                    "SELECT stage,status,summary_json FROM automation_run_events WHERE run_id=?",
                    (resume_run_id,),
                ).fetchall()
                event_by_stage = {event["stage"]: event for event in previous_events}
                # Only reuse a completed prefix. A partial/failed stage can
                # change its outputs when retried, invalidating every later stage.
                for stage_name in _STAGE_ORDER:
                    event = event_by_stage.get(stage_name)
                    if not event or event["status"] != "COMPLETE":
                        break
                    try:
                        cached_summary = json.loads(event["summary_json"] or "{}")
                    except json.JSONDecodeError:
                        break
                    # A completed bounded verification batch is not a complete
                    # verification checkpoint while stale candidates remain.
                    # Replay from that stage on resume, without recollecting or
                    # rebuilding Silver and the shortlist.
                    if (stage_name == "verification_incrementale"
                            and int(cached_summary.get("remaining_after_run") or 0) > 0):
                        break
                    resume_results[stage_name] = cached_summary
            slot_key = scheduled_slot.isoformat() if scheduled_slot else None
            if slot_key:
                slot = db.execute("SELECT status FROM automation_schedule_slots WHERE slot_key=?", (slot_key,)).fetchone()
                if slot and slot["status"] != "INTERRUPTED":
                    return {"status": "ALREADY_RECORDED", "scheduled_for": slot_key}
            run_id = uuid.uuid4().hex
            started = datetime.now(settings["zone"]).isoformat()
            db.execute("INSERT INTO automation_runs(run_id,trigger_type,scheduled_for,slot_key,status,started_at) "
                       "VALUES(?,?,?,?,?,?)", (run_id, trigger, slot_key, slot_key, "RUNNING", started))
            if slot_key:
                db.execute("INSERT OR REPLACE INTO automation_schedule_slots(slot_key,run_id,status,updated_at) "
                           "VALUES(?,?,?,?)", (slot_key, run_id, "RUNNING", started))
            db.commit()
        finally:
            db.close()

        stages = [
            ("collecte", lambda: _run_collectors(root, settings), True),
            ("normalisation_dedoublonnage", lambda: _run_silver(root, started), False),
            ("criteres_et_shortlist", lambda: _run_shortlist(root), False),
            ("verification_incrementale", lambda: _run_review(root, settings), False),
            ("matching_cv_et_preparation", lambda: _run_applications(root, db_path, settings, run_id), False),
            ("notifications", lambda: _run_notifications(
                root, db_path, run_id=run_id, trigger=trigger,
                stage_summaries=summaries, run_status=overall,
            ), True),
        ]
        if stage_handlers is not None:
            stages = [(name, stage_handlers.get(name, lambda: {"skipped": True}), optional)
                      for name, _operation, optional in stages]
        summaries: dict[str, Any] = {}
        if resume_run_id:
            summaries["resumed_from"] = resume_run_id
        overall, dependencies_ok = "COMPLETE", True
        for stage, operation, continues_on_error in stages:
            stage_started = time.monotonic()
            print(f"[pipeline] étape={stage} statut=démarrée", flush=True)
            db = application_agent._connect(db_path)
            try:
                timestamp = datetime.now(settings["zone"]).isoformat()
                cursor = db.execute("INSERT INTO automation_run_events(run_id,stage,status,started_at) VALUES(?,?,?,?)",
                                    (run_id, stage, "RUNNING", timestamp))
                event_id = int(cursor.lastrowid)
                db.execute("UPDATE automation_runs SET current_stage=? WHERE run_id=?", (stage, run_id))
                db.commit()
            finally:
                db.close()
            if not dependencies_ok and stage != "notifications":
                summary = {"reason": "Étape précédente en échec."}
                _finish_event(db_path, event_id, "SKIPPED", summary)
                print(f"[pipeline] étape={stage} statut=ignorée durée_s={time.monotonic()-stage_started:.2f}", flush=True)
                continue
            if stage in resume_results:
                summaries[stage] = resume_results[stage]
                _finish_event(db_path, event_id, "SKIPPED", {
                    "reason": "Étape déjà terminée avant l'interruption; checkpoint réutilisé.",
                    "reused_from_run": resume_run_id,
                })
                print(f"[pipeline] étape={stage} statut=reprise_checkpoint durée_s={time.monotonic()-stage_started:.2f} "
                      f"compteurs={_json(_progress_metrics(resume_results[stage]))}", flush=True)
                continue
            try:
                summary = operation() or {}
                partial = bool(summary.pop("partial", False))
                error_type = summary.pop("error_type", None)
                stage_status = "PARTIAL" if partial else "COMPLETE"
                summaries[stage] = summary
                if partial:
                    overall = "PARTIAL"
                _finish_event(db_path, event_id, stage_status, summary, error_type)
                print(f"[pipeline] étape={stage} statut={stage_status.lower()} "
                      f"durée_s={time.monotonic()-stage_started:.2f} "
                      f"compteurs={_json(_progress_metrics(summary))}", flush=True)
            except Exception as exc:
                summary = {"message": "Étape interrompue; les checkpoints locaux sont conservés."}
                summaries[stage] = summary
                _finish_event(db_path, event_id, "FAILED", summary, type(exc).__name__)
                overall = "PARTIAL"
                if not continues_on_error and stage != "notifications":
                    dependencies_ok = False
                LOG.warning("automation_stage_failed stage=%s error_type=%s", stage, type(exc).__name__)
                print(f"[pipeline] étape={stage} statut=échec type={type(exc).__name__} "
                      f"durée_s={time.monotonic()-stage_started:.2f}", flush=True)

        finished = datetime.now(settings["zone"]).isoformat()
        db = application_agent._connect(db_path)
        try:
            db.execute("UPDATE automation_runs SET status=?,current_stage=NULL,finished_at=?,summary_json=? WHERE run_id=?",
                       (overall, finished, _json(summaries), run_id))
            if scheduled_slot:
                db.execute("UPDATE automation_schedule_slots SET status=?,updated_at=? WHERE slot_key=?",
                           (overall, finished, scheduled_slot.isoformat()))
            db.commit()
        finally:
            db.close()
        return {"run_id": run_id, "status": overall, "summary": summaries}
    finally:
        try:
            _unlock_file(lock)
        except OSError:
            pass
        lock.close()


def _finish_event(db_file: Path, event_id: int, status: str, summary: dict[str, Any],
                  error_type: str | None = None) -> None:
    finished_at = datetime.now(_settings()["zone"]).isoformat()
    db = application_agent._connect(db_file)
    try:
        db.execute("UPDATE automation_run_events SET status=?,finished_at=?,summary_json=?,error_type=? WHERE event_id=?",
                   (status, finished_at, _json(summary), error_type, event_id))
        db.commit()
    finally:
        db.close()


def _record_busy(db_file: Path, slot: datetime | None) -> dict[str, Any]:
    db = application_agent._connect(db_file)
    try:
        _ensure_schema(db)
        run_id = uuid.uuid4().hex
        now = datetime.now().astimezone().isoformat()
        slot_key = slot.isoformat() if slot else None
        db.execute("INSERT INTO automation_runs(run_id,trigger_type,scheduled_for,slot_key,status,started_at,finished_at,summary_json,error_type) "
                   "VALUES(?,?,?,?,?,?,?,?,?)", (run_id, "scheduled" if slot else "manual", slot_key, slot_key,
                   "SKIPPED_BUSY", now, now, _json({"message": "Une autre exécution est en cours."}), "AlreadyRunning"))
        if slot_key:
            db.execute("INSERT OR IGNORE INTO automation_schedule_slots(slot_key,run_id,status,updated_at) VALUES(?,?,?,?)",
                       (slot_key, run_id, "SKIPPED_BUSY", now))
        db.commit()
    finally:
        db.close()
    return {"run_id": run_id, "status": "SKIPPED_BUSY"}


def _scheduled_for_today(value: str | None) -> datetime | None:
    if not value:
        return None
    settings = _settings()
    scheduled_time = _parse_time(value)
    if scheduled_time not in settings["times"]:
        raise ValueError("Ce créneau ne figure pas dans JOBPILOT_AUTOMATION_TIMES; réinstaller les tâches.")
    return datetime.combine(datetime.now(settings["zone"]).date(), scheduled_time, tzinfo=settings["zone"])


def run_scheduler(*, workspace: str | Path = DEFAULT_WORKSPACE) -> None:
    while True:
        slot = _next_scheduled()
        while True:
            seconds = (slot - datetime.now(slot.tzinfo)).total_seconds()
            if seconds <= 0:
                break
            time.sleep(min(60, max(1, seconds)))
        run_daily_pipeline(trigger="scheduled", scheduled_slot=slot, workspace=workspace)


def main() -> int:
    parser = argparse.ArgumentParser(description="Automatisation quotidienne JobPilot AI")
    commands = parser.add_subparsers(dest="command", required=True)
    run = commands.add_parser("run", help="Lancer ou reprendre immédiatement le pipeline.")
    run.add_argument("--trigger", choices=("manual", "scheduled", "resume"), default="manual")
    run.add_argument("--scheduled-time", help="Créneau HH:MM appelé par Task Scheduler ou cron.")
    commands.add_parser("schedule", help="Boucle horaire à laisser active.")
    commands.add_parser("status", help="Afficher la dernière et la prochaine exécution.")
    commands.add_parser("print-times", help="Afficher seulement les heures de planification.")
    args = parser.parse_args()
    load_dotenv()
    if args.command == "print-times":
        print(",".join(item.strftime("%H:%M") for item in _settings()["times"]))
        return 0
    if args.command == "schedule":
        run_scheduler()
        return 0
    if args.command == "status":
        print(json.dumps(automation_overview(), ensure_ascii=False, indent=2))
        return 0
    try:
        slot = _scheduled_for_today(args.scheduled_time) if args.trigger == "scheduled" else None
        if args.trigger == "scheduled" and slot is None:
            raise ValueError("--scheduled-time HH:MM est requis pour un lancement planifié.")
        result = run_daily_pipeline(trigger=args.trigger, scheduled_slot=slot)
        print(json.dumps(result, ensure_ascii=False, indent=2))
        return 0 if result["status"] == "COMPLETE" else 1
    except Exception as exc:
        print(f"Automatisation non terminée ({type(exc).__name__}); consulter l'historique local.", file=sys.stderr)
        return 1


if __name__ == "__main__":
    raise SystemExit(main())
