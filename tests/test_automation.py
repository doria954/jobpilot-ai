from datetime import datetime
import fcntl
import json
from pathlib import Path
from types import SimpleNamespace
from zoneinfo import ZoneInfo

import pytest

from src import automation
from src.automation import (_ensure_schema, _next_scheduled, _run_applications,
                            _run_collectors, _scheduled_for_today, automation_overview,
                            run_daily_pipeline)
from src.agents import application_agent


def _set_schedule(monkeypatch):
    monkeypatch.setenv("JOBPILOT_AUTOMATION_TIMEZONE", "Europe/Paris")
    monkeypatch.setenv("JOBPILOT_AUTOMATION_TIMES", "08:00,13:00,18:00")


def test_next_daily_slot_uses_paris_timezone_and_rolls_over(monkeypatch):
    _set_schedule(monkeypatch)
    zone = ZoneInfo("Europe/Paris")
    assert _next_scheduled(datetime(2026, 6, 1, 12, 59, tzinfo=zone)).strftime("%H:%M") == "13:00"
    next_day = _next_scheduled(datetime(2026, 6, 1, 18, 1, tzinfo=zone))
    assert next_day.date().isoformat() == "2026-06-02"
    assert next_day.strftime("%H:%M") == "08:00"
    with pytest.raises(ValueError, match="ne figure pas"):
        _scheduled_for_today("09:00")


def test_pipeline_records_order_and_deduplicates_a_schedule_slot(tmp_path, monkeypatch):
    _set_schedule(monkeypatch)
    names = ("collecte", "normalisation_dedoublonnage", "criteres_et_shortlist",
             "verification_incrementale", "matching_cv_et_preparation", "notifications")
    called = []
    handlers = {name: (lambda name=name: called.append(name) or {"count": 1}) for name in names}
    db_file = tmp_path / "applications.sqlite3"
    slot = datetime(2026, 6, 1, 8, 0, tzinfo=ZoneInfo("Europe/Paris"))
    result = run_daily_pipeline(trigger="scheduled", scheduled_slot=slot, db_file=db_file,
                                workspace=tmp_path, stage_handlers=handlers)
    assert result["status"] == "COMPLETE"
    assert called == list(names)
    duplicate = run_daily_pipeline(trigger="scheduled", scheduled_slot=slot, db_file=db_file,
                                   workspace=tmp_path, stage_handlers=handlers)
    assert duplicate["status"] == "ALREADY_RECORDED"
    assert called == list(names)
    db = application_agent._connect(db_file)
    try:
        assert db.execute("SELECT COUNT(*) FROM automation_runs").fetchone()[0] == 1
        assert db.execute("SELECT COUNT(*) FROM automation_run_events WHERE status='COMPLETE'").fetchone()[0] == len(names)
    finally:
        db.close()
    overview = automation_overview(db_file=db_file)
    assert overview["last_run"]["status"] == "COMPLETE"
    assert datetime.fromisoformat(overview["next_run"]).tzinfo is not None


def test_pipeline_keeps_history_and_runs_notifications_after_dependency_failure(tmp_path, monkeypatch):
    _set_schedule(monkeypatch)
    called = []
    def fail():
        raise TimeoutError("private error detail must not be stored")
    handlers = {"collecte": lambda: {"count": 1},
                "normalisation_dedoublonnage": fail,
                "notifications": lambda: called.append("notifications") or {"sent": 0}}
    db_file = tmp_path / "applications.sqlite3"
    result = run_daily_pipeline(db_file=db_file, workspace=tmp_path, stage_handlers=handlers)
    assert result["status"] == "PARTIAL"
    assert called == ["notifications"]
    db = application_agent._connect(db_file)
    try:
        row = db.execute("SELECT error_type,summary_json FROM automation_run_events "
                         "WHERE stage='normalisation_dedoublonnage'").fetchone()
        assert row["error_type"] == "TimeoutError"
        assert "private error detail" not in row["summary_json"]
        assert db.execute("SELECT status FROM automation_run_events WHERE stage='criteres_et_shortlist'").fetchone()[0] == "SKIPPED"
    finally:
        db.close()


def test_pipeline_lock_skips_a_second_concurrent_run(tmp_path, monkeypatch):
    _set_schedule(monkeypatch)
    lock_path = tmp_path / "data/automation/automation.lock"
    lock_path.parent.mkdir(parents=True)
    with lock_path.open("a+b") as held_lock:
        fcntl.flock(held_lock.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
        result = run_daily_pipeline(workspace=tmp_path, db_file=tmp_path / "applications.sqlite3",
                                    stage_handlers={})
    assert result["status"] == "SKIPPED_BUSY"
    db = application_agent._connect(tmp_path / "applications.sqlite3")
    try:
        assert db.execute("SELECT status FROM automation_runs").fetchone()[0] == "SKIPPED_BUSY"
    finally:
        db.close()


def test_pipeline_marks_interrupted_checkpoints_and_resumes(tmp_path, monkeypatch):
    _set_schedule(monkeypatch)
    db_file = tmp_path / "applications.sqlite3"
    application_agent._connect(db_file).close()
    db = application_agent._connect(db_file)
    try:
        _ensure_schema(db)
        db.execute("INSERT INTO automation_runs(run_id,trigger_type,status,current_stage,started_at) "
                   "VALUES('old-run','scheduled','RUNNING','verification','2026-06-01T08:00:00+02:00')")
        db.execute("INSERT INTO automation_run_events(run_id,stage,status,started_at) "
                   "VALUES('old-run','verification','RUNNING','2026-06-01T08:01:00+02:00')")
        db.commit()
    finally:
        db.close()
    names = ("collecte", "normalisation_dedoublonnage", "criteres_et_shortlist",
             "verification_incrementale", "matching_cv_et_preparation", "notifications")
    handlers = {name: (lambda: {"resumed": True}) for name in names}
    result = run_daily_pipeline(trigger="resume", db_file=db_file, workspace=tmp_path,
                                stage_handlers=handlers)
    assert result["status"] == "COMPLETE"
    db = application_agent._connect(db_file)
    try:
        assert db.execute("SELECT status FROM automation_runs WHERE run_id='old-run'").fetchone()[0] == "INTERRUPTED"
        assert db.execute("SELECT status FROM automation_run_events WHERE run_id='old-run'").fetchone()[0] == "INTERRUPTED"
    finally:
        db.close()


def test_pipeline_resumes_only_incomplete_stages_after_process_interruption(tmp_path, monkeypatch):
    _set_schedule(monkeypatch)
    names = ("collecte", "normalisation_dedoublonnage", "criteres_et_shortlist",
             "verification_incrementale", "matching_cv_et_preparation", "notifications")
    first_calls = []

    def interrupt():
        raise KeyboardInterrupt()

    first_handlers = {name: (lambda name=name: first_calls.append(name) or {"count": 1}) for name in names}
    first_handlers["criteres_et_shortlist"] = interrupt
    db_file = tmp_path / "applications.sqlite3"
    with pytest.raises(KeyboardInterrupt):
        run_daily_pipeline(db_file=db_file, workspace=tmp_path, stage_handlers=first_handlers)

    resumed_calls = []
    resumed_handlers = {name: (lambda name=name: resumed_calls.append(name) or {"count": 1}) for name in names}
    result = run_daily_pipeline(trigger="resume", db_file=db_file, workspace=tmp_path,
                                stage_handlers=resumed_handlers)
    assert result["status"] == "COMPLETE"
    assert result["summary"]["resumed_from"]
    assert resumed_calls == list(names[2:])
    db = application_agent._connect(db_file)
    try:
        prior_run = result["summary"]["resumed_from"]
        assert db.execute("SELECT status FROM automation_run_events WHERE run_id=? AND stage='collecte'",
                          (result["run_id"],)).fetchone()[0] == "SKIPPED"
        assert db.execute("SELECT status FROM automation_runs WHERE run_id=?", (prior_run,)).fetchone()[0] == "INTERRUPTED"
    finally:
        db.close()


def test_pipeline_rechecks_stale_verification_checkpoint_without_recollecting(tmp_path, monkeypatch):
    _set_schedule(monkeypatch)
    names = ("collecte", "normalisation_dedoublonnage", "criteres_et_shortlist",
             "verification_incrementale", "matching_cv_et_preparation", "notifications")
    first_calls = []

    def handler(name, *, stale=False):
        def run():
            first_calls.append(name)
            if name == "verification_incrementale":
                return {"verification_candidates": 55, "remaining_after_run": 6 if stale else 1}
            if name == "matching_cv_et_preparation" and stale:
                return {"failed": 1, "partial": True}
            return {"count": 1}
        return run

    db_file = tmp_path / "applications.sqlite3"
    first_handlers = {name: handler(name, stale=True) for name in names}
    result = run_daily_pipeline(db_file=db_file, workspace=tmp_path, stage_handlers=first_handlers)
    assert result["status"] == "PARTIAL"

    resumed_calls = []
    resumed_handlers = {
        name: (lambda name=name: resumed_calls.append(name) or
               ({"verification_candidates": 55, "remaining_after_run": 0}
                if name == "verification_incrementale" else {"count": 1}))
        for name in names
    }
    resumed = run_daily_pipeline(trigger="resume", db_file=db_file, workspace=tmp_path,
                                 stage_handlers=resumed_handlers)
    assert resumed["status"] == "COMPLETE"
    assert resumed_calls == list(names[3:])


def test_review_batch_defaults_to_25_and_marks_unfinished_backlog_partial(tmp_path, monkeypatch):
    monkeypatch.delenv("JOBPILOT_AUTOMATION_REVIEW_BATCH_SIZE", raising=False)
    assert automation._settings()["review_batch"] == 25

    class Verifier:
        def __init__(self, *_args, **_kwargs):
            pass
        def run_incremental(self, batch, budget):
            assert batch == 25
            assert budget == 240
            return {"verification_candidates": 55, "processed_this_run": 25,
                    "remaining_after_run": 30, "elapsed_seconds": 40.0}

    monkeypatch.setattr("src.agents.verifier.OfferVerifier", Verifier)
    summary = automation._run_review(tmp_path, {"review_batch": 25, "review_budget": 240})
    assert summary["partial"] is True
    assert summary["remaining_after_run"] == 30


def test_pipeline_retries_partial_stage_and_invalidates_later_checkpoints(tmp_path, monkeypatch):
    _set_schedule(monkeypatch)
    names = ("collecte", "normalisation_dedoublonnage", "criteres_et_shortlist",
             "verification_incrementale", "matching_cv_et_preparation", "notifications")
    db_file = tmp_path / "applications.sqlite3"
    first_handlers = {name: (lambda name=name: {"partial": True} if name == "collecte" else {"done": True})
                      for name in names}
    result = run_daily_pipeline(db_file=db_file, workspace=tmp_path, stage_handlers=first_handlers)
    assert result["status"] == "PARTIAL"

    retried = []
    retry_handlers = {name: (lambda name=name: retried.append(name) or {"done": True}) for name in names}
    resumed = run_daily_pipeline(trigger="resume", db_file=db_file, workspace=tmp_path,
                                 stage_handlers=retry_handlers)
    assert resumed["status"] == "COMPLETE"
    assert retried == list(names)


def test_pipeline_and_dashboard_resolve_the_same_database_outside_repo_cwd(tmp_path, monkeypatch):
    from src.mobile.dashboard import create_app

    monkeypatch.chdir(tmp_path)
    expected = application_agent.PROJECT_ROOT / "data/applications/applications.sqlite3"
    assert application_agent.resolve_db_path() == expected.resolve()
    app = create_app(start_notification_worker=False)
    assert app.state.db_file == expected.resolve()


def test_application_summary_counts_persisted_complete_dossiers_not_selected_offers(tmp_path, monkeypatch):
    root = tmp_path
    db_file = root / "applications.sqlite3"
    queue = root / "data/exports/matching_cv_queue.json"
    queue.parent.mkdir(parents=True)
    offer_ids = ["offer-prepared", "offer-blocked", "offer-failed"]
    offers = [{"offer_id": offer_id, "company": "Example", "title": "Data Analyst",
               "application_url": f"https://example.invalid/{offer_id}",
               "queue_category": "PREPARE_WITH_RESERVATIONS", "accessible_to_matching_and_cv": True,
               "application_status": "non vérifiable", "eligibility_status": "potentiellement compatible",
               "review_state": "complete"} for offer_id in offer_ids]
    queue.write_text(json.dumps({"offers": offers}), encoding="utf-8")
    docs_dir = root / "documents"
    docs_dir.mkdir()
    cv_pdf, cv_docx, letter = (docs_dir / name for name in ("cv.pdf", "cv.docx", "letter.txt"))
    for path in (cv_pdf, cv_docx, letter):
        path.write_bytes(b"local fixture")

    def fake_orchestrator(**_kwargs):
        application_agent.initialize_application(
            offers[0], {"cv_pdf": str(cv_pdf), "cv_docx": str(cv_docx), "cover_letter": str(letter)},
            db_file=db_file,
        )
        db = application_agent._connect(db_file)
        try:
            db.execute("UPDATE applications SET status='MANUAL_REQUIRED' WHERE offer_id=?", (offer_ids[0],))
            db.commit()
        finally:
            db.close()
        return {"selected_count": 3, "failed_count": 1, "submission_performed": False,
                "results": [{"offer_id": offer_ids[0], "status": "READY_FOR_HUMAN_VALIDATION",
                             "application_form_status": "MANUAL_REQUIRED"},
                            {"offer_id": offer_ids[1], "status": "BLOCKED"},
                            {"offer_id": offer_ids[2], "status": "MATCHING_FAILED"}]}

    monkeypatch.setattr("src.agents.orchestrator.run_orchestrator", fake_orchestrator)
    summary = _run_applications(root, db_file, {"max_offers": 3}, "run-1")
    assert summary["selected_count"] == 3
    assert summary["prepared"] == summary["persisted"] == summary["newly_persisted"] == 1
    assert summary["documents_ready"] == 1
    assert summary["matching_failed"] == summary["failed"] == 1
    assert summary["blocked"] == 1
    assert summary["submission_performed"] is False


def test_automation_prepares_all_admissible_queue_offers_without_daily_cap(tmp_path, monkeypatch):
    root = tmp_path
    db_file = root / "applications.sqlite3"
    queue = root / "data/exports/matching_cv_queue.json"
    queue.parent.mkdir(parents=True)
    offers = [{
        "offer_id": f"uncapped-{index}", "company": "Example", "title": f"Data Analyst {index}",
        "application_url": f"https://example.invalid/{index}",
        "queue_category": "PREPARE_WITH_RESERVATIONS", "accessible_to_matching_and_cv": True,
        "application_status": "non vérifiable", "eligibility_status": "potentiellement compatible",
        "review_state": "complete",
    } for index in range(7)]
    queue.write_text(json.dumps({"offers": offers}), encoding="utf-8")
    monkeypatch.setattr("src.agents.application_history.import_gmail_history",
                        lambda **_kwargs: {"fetched": 0, "imported": 0, "matched": 0})
    limits = []

    def fake_orchestrator(**kwargs):
        limits.append(kwargs["limit"])
        return {"selected_count": kwargs["limit"], "failed_count": 0,
                "submission_performed": False, "results": []}

    monkeypatch.setattr("src.agents.orchestrator.run_orchestrator", fake_orchestrator)
    summary = _run_applications(root, db_file, {"max_offers": 1}, "uncapped-run")
    assert limits == [7]
    assert summary["selected_count"] == 7
    assert summary["submission_performed"] is False


def test_changed_prepared_offer_is_rechecked_without_regenerating_dossier(tmp_path, monkeypatch):
    from src.agents.orchestrator import offer_content_fingerprint

    root = tmp_path
    db_file = root / "applications.sqlite3"
    offer = {"offer_id": "changed-offer", "company": "Example", "title": "Data Analyst",
             "description": "Updated offer details", "application_url": "https://example.invalid/job",
             "queue_category": "PREPARE_WITH_RESERVATIONS", "accessible_to_matching_and_cv": True,
             "application_status": "non vérifiable", "eligibility_status": "potentiellement compatible",
             "review_state": "complete", "reservations": ["availability not stated"]}
    queue = root / "data/exports/matching_cv_queue.json"
    queue.parent.mkdir(parents=True)
    queue.write_text(json.dumps({"offers": [offer]}), encoding="utf-8")
    application_agent.initialize_application(offer, {}, db_file=db_file)
    db = application_agent._connect(db_file)
    try:
        db.execute("UPDATE applications SET status='MANUAL_REQUIRED' WHERE offer_id=?", (offer["offer_id"],))
        db.commit()
    finally:
        db.close()
    state_dir = root / "data/exports/orchestrator"
    state_dir.mkdir(parents=True)
    old_offer = {**offer, "description": "Old offer details"}
    (state_dir / "orchestrator_state.json").write_text(json.dumps({"offers": {
        offer["offer_id"]: {"status": "READY_FOR_HUMAN_VALIDATION", "cv_generated": True,
                            "offer_fingerprint": offer_content_fingerprint(old_offer)}
    }}), encoding="utf-8")
    calls = []

    def fake_orchestrator(**kwargs):
        calls.append(kwargs)
        return {"selected_count": 1, "results": [{"offer_id": offer["offer_id"], "status": "MATCHED"}]}

    monkeypatch.setattr("src.agents.orchestrator.run_orchestrator", fake_orchestrator)
    result = _run_applications(root, db_file, {"max_offers": 3}, "recheck-run")
    assert result["rechecked"] == 1
    assert result["prepared"] == 0
    assert calls[0]["matching_only"] is True
    assert calls[0]["prepare_forms"] is False
    assert calls[0]["limit"] == 1


def test_changed_prepared_offer_that_becomes_blocked_is_tracked_and_can_return(tmp_path, monkeypatch):
    from src.agents.orchestrator import offer_content_fingerprint

    root = tmp_path
    db_file = root / "applications.sqlite3"
    base = {"offer_id": "eligibility-change", "company": "Example", "title": "Data Analyst",
            "description": "Offer facts", "application_url": "https://example.invalid/job",
            "queue_category": "PREPARE_WITH_RESERVATIONS", "accessible_to_matching_and_cv": True,
            "application_status": "non vérifiable", "eligibility_status": "potentiellement compatible",
            "review_state": "complete", "reservations": []}
    queue = root / "data/exports/matching_cv_queue.json"
    queue.parent.mkdir(parents=True)
    application_agent.initialize_application(base, {}, db_file=db_file)
    db = application_agent._connect(db_file)
    try:
        db.execute("UPDATE applications SET status='MANUAL_REQUIRED' WHERE offer_id=?", (base["offer_id"],))
        db.commit()
    finally:
        db.close()
    state_dir = root / "data/exports/orchestrator"
    state_dir.mkdir(parents=True)
    (state_dir / "orchestrator_state.json").write_text(json.dumps({"offers": {
        base["offer_id"]: {"status": "READY_FOR_HUMAN_VALIDATION",
                           "offer_fingerprint": offer_content_fingerprint(base)}
    }}), encoding="utf-8")
    calls = []
    monkeypatch.setattr("src.agents.orchestrator.run_orchestrator",
                        lambda **kwargs: calls.append(kwargs) or {"selected_count": 1, "results": []})

    blocked = {**base, "queue_category": "BLOCKED", "eligibility_status": "incompatible",
               "reservations": ["Contrat CDI"]}
    queue.write_text(json.dumps({"offers": [blocked]}), encoding="utf-8")
    first = _run_applications(root, db_file, {"max_offers": 3}, "blocked-run")
    assert first["rechecked"] == 1
    assert calls == []

    eligible_again = {**base, "description": "Offer facts updated"}
    queue.write_text(json.dumps({"offers": [eligible_again]}), encoding="utf-8")
    second = _run_applications(root, db_file, {"max_offers": 3}, "eligible-run")
    assert second["rechecked"] == 1
    assert calls[0]["matching_only"] is True
    assert calls[0]["prepare_forms"] is False


def test_scheduled_run_summary_includes_counts_errors_and_next_search(tmp_path, monkeypatch):
    captured = []
    db_file = tmp_path / "applications.sqlite3"
    shortlist_dir = tmp_path / "data/exports"
    shortlist_dir.mkdir(parents=True)
    (shortlist_dir / "shortlist.csv").write_text(
        "shortlist_category,offer_id,company,title,shortlist_reasons\n"
        "à enrichir,offer-1,Entreprise Test,Data Analyst,Rythme à confirmer\n", encoding="utf-8"
    )
    db = application_agent._connect(db_file)
    try:
        _ensure_schema(db)
        from src.mobile.notifications import _tables
        _tables(db)
        db.commit()
    finally:
        db.close()
    monkeypatch.setattr("src.mobile.notifications.notification_tick", lambda **kwargs:
                        captured.append(kwargs) or {"enqueued": 1, "sent": 1, "pending": 0, "configured": 1})
    from src.automation import _run_notifications
    summary = _run_notifications(
        tmp_path, db_file, run_id="scheduled-run",
        trigger="scheduled", run_status="PARTIAL",
        stage_summaries={
            "normalisation_dedoublonnage": {"new_offers_detected": 22},
            "criteres_et_shortlist": {"priority": 3, "needs_review": 39},
            "matching_cv_et_preparation": {"prepared": 1, "matching_failed": 1,
                                           "gmail_history": {"fetched": 0, "imported": 0}},
        },
    )
    assert summary["sent"] == 1
    run_id, payload = captured[0]["automation_summary"]
    assert run_id == "scheduled-run"
    assert payload["run_status"] == "PARTIAL"
    assert payload["new_offers"] == 22
    assert payload["compatible_offers"] == 3
    assert payload["potential_offers"] == 39
    assert payload["prepared_applications"] == 1
    assert payload["gmail_history"]["fetched"] == 0
    assert payload["errors"] == ["matching_failed=1"]
    assert payload["potential_items"] == [{"company": "Entreprise Test", "title": "Data Analyst",
                                           "reservations": "Rythme à confirmer"}]
    assert payload["next_search"]


def test_silver_summary_separates_new_ids_from_newly_seen_offers(tmp_path, monkeypatch):
    import duckdb
    silver = tmp_path / "data/silver/offers.parquet"
    silver.parent.mkdir(parents=True)
    with duckdb.connect() as connection:
        connection.execute("COPY (SELECT * FROM (VALUES ('old-1'),('old-2')) t(offer_id)) TO ? (FORMAT PARQUET)",
                           [str(silver)])

    def fake_run_silver(_bronze, _silver_dir):
        with duckdb.connect() as connection:
            connection.execute("COPY (SELECT * FROM (VALUES "
                                "('old-1','2026-06-01T05:50:00Z','career_ashby'),"
                                "('old-2','2026-06-01T05:50:00Z','career_ashby'),"
                                "('new-1','2026-06-01T06:01:00Z','career_ashby'),"
                                "('new-2','2026-06-01T06:02:00Z','gmail_alerts'),"
                                "('new-3','2026-06-01T05:59:00Z','career_ashby')) "
                                "t(offer_id,first_seen_at,source)) TO ? (FORMAT PARQUET)",
                               [str(silver)])
        return {"bronze_files": 2, "bronze_records": 9, "silver_offers": 5,
                "duplicates_removed": 4, "read_errors": []}

    monkeypatch.setattr("src.silver.pipeline.run_silver", fake_run_silver)
    from src.automation import _run_silver
    result = _run_silver(tmp_path, "2026-06-01T08:00:00+02:00")
    assert result["silver_offers"] == 5
    assert result["silver_id_delta"] == 3
    assert result["new_offers_detected"] == 2
    assert result["new_first_seen_by_source"] == {"career_ashby": 1, "gmail_alerts": 1}


def test_collector_progress_stream_is_safe_and_realtime(monkeypatch, capsys, tmp_path):
    class Process:
        stdout = [
            "2026-01-01 INFO logger automation_progress source_started name=gmail_alerts index=1 total=1\n",
            "2026-01-01 ERROR logger collection_error source=gmail_alerts error=private-token-detail\n",
            "2026-01-01 INFO logger automation_progress source_finished name=gmail_alerts offers=4 duration_seconds=1.25 status=ok\n",
        ]
        def wait(self): return 0

    monkeypatch.setattr(automation.subprocess, "Popen", lambda *_a, **_kw: Process())
    result = _run_collectors(tmp_path, {"collection_limit": 25})
    output = capsys.readouterr().out
    assert result["return_code"] == 0
    assert "source_started name=gmail_alerts" in output
    assert "offers=4 duration_seconds=1.25" in output
    assert "private-token-detail" not in output
