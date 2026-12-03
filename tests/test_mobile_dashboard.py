import json
import os
import re
import sqlite3
import time
import base64
import asyncio
from datetime import datetime, timedelta, timezone
from email.parser import BytesParser
from email.policy import default
from pathlib import Path

import httpx

from src.agents import application_agent as applications
from src.mobile import dashboard, notifications


class _ASGIClient:
    def __init__(self, app, headers=None):
        self.app = app
        self.headers = headers or {}

    def request(self, method, path, **kwargs):
        async def send():
            transport = httpx.ASGITransport(app=self.app)
            async with httpx.AsyncClient(transport=transport, base_url="http://testserver",
                                         headers=self.headers) as client:
                return await client.request(method, path, **kwargs)
        return asyncio.run(send())

    def get(self, path, **kwargs):
        return self.request("GET", path, **kwargs)

    def post(self, path, **kwargs):
        return self.request("POST", path, **kwargs)


def _mobile_fixture(tmp_path, monkeypatch):
    monkeypatch.setenv("MOBILE_DASHBOARD_USERNAME", "candidate")
    monkeypatch.setenv("MOBILE_DASHBOARD_PASSWORD", "test-dashboard-password-123")
    monkeypatch.setenv("MOBILE_BASE_URL", "https://jobpilot.tailnet.ts.net")
    monkeypatch.setenv("APPLICATION_SMTP_HOST", "smtp.fake.invalid")
    monkeypatch.setenv("APPLICATION_SMTP_PORT", "587")
    monkeypatch.setenv("APPLICATION_SMTP_USERNAME", "test-account")
    monkeypatch.setenv("APPLICATION_SMTP_PASSWORD", "test-smtp-password")
    monkeypatch.setenv("APPLICATION_EMAIL_FROM", "jobpilot@example.invalid")
    monkeypatch.setenv("MOBILE_NOTIFICATION_EMAIL", "candidate@example.invalid")
    monkeypatch.setenv("MOBILE_NOTIFICATION_PROVIDER", "smtp")
    db_file = tmp_path / "applications.sqlite3"
    docs_root = tmp_path / "documents"
    (docs_root / "candidatures").mkdir(parents=True)
    cv = docs_root / "candidatures" / "candidate.pdf"
    cv.write_bytes(b"fictional private PDF")
    letter = docs_root / "candidatures" / "letter.txt"
    letter.write_text("Lettre fictive", encoding="utf-8")
    queue = tmp_path / "queue.json"
    queue.write_text(json.dumps({"offers": [{
        "offer_id": "mobile-1", "company": "Entreprise Fictive", "title": "Data Analyst",
        "location": "Bordeaux", "application_url": "https://jobs.example.invalid/role/1",
    }]}), encoding="utf-8")
    state = tmp_path / "orchestrator_state.json"
    state.write_text(json.dumps({"offers": {"mobile-1": {
        "matching_score": 82, "matching_recommendation": "recommander",
        "reservations": ["Rythme école à confirmer"],
        "pdf_path": str(cv), "docx_path": str(cv),
    }}}), encoding="utf-8")
    applications.initialize_application({"offer_id": "mobile-1", "company": "Entreprise Fictive",
                                         "title": "Data Analyst", "application_url": "https://jobs.example.invalid/role/1"},
                                        {"cv_pdf": str(cv), "cover_letter": str(letter), "channel": "web"},
                                        db_file=db_file)
    db = applications._connect(db_file)
    try:
        db.execute("UPDATE applications SET status='WAITING_APPROVAL',updated_at=? WHERE offer_id='mobile-1'",
                   (datetime.now(timezone.utc).isoformat(),))
        db.execute("INSERT INTO application_answers(offer_id,answers_json,updated_at) VALUES(?,?,?)",
                   ("mobile-1", json.dumps({"email": "candidate@example.invalid", "Do you require sponsorship?": "No"}),
                    datetime.now(timezone.utc).isoformat()))
        db.commit()
    finally:
        db.close()
    app = dashboard.create_app(db_file=db_file, queue_file=queue, state_file=state,
                               documents_root=docs_root, start_notification_worker=False)
    auth_header = base64.b64encode(b"candidate:test-dashboard-password-123").decode()
    return _ASGIClient(app, headers={"Authorization": f"Basic {auth_header}"}), db_file, docs_root


def _csrf(response):
    return re.search(r"name=csrf value='([^']+)'", response.text).group(1)


def test_dashboard_displays_safe_auto_apply_controls(tmp_path):
    db_file = tmp_path / "applications.sqlite3"
    panel = dashboard._automation_status_html(db_file)
    assert "Mode de candidature autonome : Désactivé" in panel
    assert "ACTIVER AUTO_APPLY" in panel
    assert "name=action value=disable" not in panel
    assert "Tentatives restantes aujourd’hui" in panel
    assert "Synchronisation Gmail" in panel and "AUTO_APPLY est bloqué" in panel
    assert applications.auto_apply_settings(db_file=db_file)["enabled"] is False


def test_dashboard_auto_apply_control_route_uses_authenticated_csrf_and_phrase(tmp_path, monkeypatch):
    from urllib.parse import urlencode

    client, db_file, _ = _mobile_fixture(tmp_path, monkeypatch)

    async def request(path, method="GET", body=b""):
        scope = {
            "type": "http", "asgi": {"version": "3.0"}, "http_version": "1.1",
            "method": method, "scheme": "http", "path": path, "raw_path": path.encode(),
            "query_string": b"", "root_path": "", "server": ("testserver", 80),
            "client": ("127.0.0.1", 1),
            "headers": [(b"host", b"testserver"),
                        (b"authorization", client.headers["Authorization"].encode())]
                       + ([(b"content-type", b"application/x-www-form-urlencoded"),
                           (b"content-length", str(len(body)).encode())] if body else []),
        }
        received = False
        messages = []

        async def receive():
            nonlocal received
            if not received:
                received = True
                return {"type": "http.request", "body": body, "more_body": False}
            return {"type": "http.disconnect"}

        async def send(message):
            messages.append(message)

        await client.app(scope, receive, send)
        status = next(message["status"] for message in messages if message["type"] == "http.response.start")
        response_body = b"".join(message.get("body", b"") for message in messages
                                  if message["type"] == "http.response.body")
        return status, response_body

    status, page = asyncio.run(request("/"))
    assert status == 200 and b"ACTIVER AUTO_APPLY" in page
    token = re.search(rb"name=csrf value='([^']+)'", page).group(1).decode()
    body = urlencode({"csrf": token, "action": "enable", "daily_limit": "2",
                      "confirmation": "ACTIVER AUTO_APPLY"}).encode()
    status, _ = asyncio.run(request("/actions/auto-apply", "POST", body))
    assert status == 303
    assert applications.auto_apply_settings(db_file=db_file) == {"enabled": True, "daily_limit": 2}
    settings = client.get("/?tab=settings").text
    assert "Mode de candidature autonome : ACTIVÉ" in settings
    assert "ACTIVER AUTO_APPLY" not in settings
    assert "name=action value=disable" in settings


def test_mobile_tabs_are_independent_and_auto_apply_persists_in_new_app(tmp_path, monkeypatch):
    client, db_file, _ = _mobile_fixture(tmp_path, monkeypatch)
    search = client.get("/?tab=search").text
    todo = client.get("/?tab=todo").text
    tracking = client.get("/?tab=tracking").text
    assert "Fiches incomplètes" in search
    assert "<h2>Candidatures à traiter</h2>" not in search
    assert "Entreprise Fictive" in todo
    assert "Historique Gmail" in tracking
    assert "Entreprise Fictive" not in tracking

    applications.configure_auto_apply(enabled=True, daily_limit=4,
                                      confirmation="ACTIVER AUTO_APPLY", db_file=db_file)
    app = dashboard.create_app(db_file=db_file, queue_file=tmp_path / "queue.json",
                               state_file=tmp_path / "orchestrator_state.json",
                               documents_root=tmp_path / "documents", start_notification_worker=False)
    restarted_client = _ASGIClient(app, headers=client.headers)
    settings = restarted_client.get("/?tab=settings").text
    assert "Mode de candidature autonome : ACTIVÉ" in settings
    assert "Tentatives restantes aujourd’hui : 4 / 4" in settings
    assert "ACTIVER AUTO_APPLY" not in settings


def test_amsterdam_internship_is_excluded_from_mobile_search(tmp_path, monkeypatch):
    from src.search_scope import location_scope

    client, _, _ = _mobile_fixture(tmp_path, monkeypatch)
    queue_path = tmp_path / "queue.json"
    queue = json.loads(queue_path.read_text(encoding="utf-8"))
    queue["offers"].append({
        "offer_id": "doctolib-amsterdam-intern", "company": "Doctolib",
        "title": "Software Engineer Intern Full Stack", "contract_type": "Internship",
        "location": "Amsterdam", "description": "Internship contributing to analytics data pipelines and reporting.",
        "application_url": "https://jobs.example.invalid/doctolib", "queue_category": "READY",
        "application_status": "ouverte", "eligibility_status": "compatible",
        "review_state": "complete",
    })
    queue_path.write_text(json.dumps(queue), encoding="utf-8")
    assert location_scope("Amsterdam") == "outside"
    assert "Doctolib" not in client.get("/?tab=search").text


def test_mobile_consultation_documents_and_authentication(tmp_path, monkeypatch):
    client, _, _ = _mobile_fixture(tmp_path, monkeypatch)
    assert client.get("/").status_code == 200
    assert "Accueil" in client.get("/").text
    assert "/?tab=tracking" in client.get("/").text
    assert "Recherche" in client.get("/?tab=search").text
    assert "Entreprise Fictive" in client.get("/?tab=todo").text
    assert "jobs.example.invalid/role/1" in client.get("/?tab=todo").text
    assert "Recherche quotidienne" in client.get("/").text
    assert "Prochaine exécution" in client.get("/").text

    detail = client.get("/applications/mobile-1")
    assert detail.status_code == 200
    assert "Bordeaux" in detail.text
    assert "82 / 100" in detail.text
    assert "Rythme école à confirmer" in detail.text
    assert "Do you require sponsorship?" in detail.text
    assert "Lettre de motivation" in detail.text
    assert "Adresse e-mail" in detail.text
    assert "Champs identifiés sur le formulaire officiel (0)" in detail.text
    assert "réponses affichées sont génériques" in detail.text
    assert "Accès distant configuré" not in client.get("/").text
    assert "Tailscale requis" not in client.get("/").text

    cv = client.get("/documents/mobile-1/cv-pdf")
    assert cv.status_code == 200
    assert cv.content == b"fictional private PDF"
    assert cv.headers["cache-control"] == "no-store, private"
    assert client.get("/documents/mobile-1/../profile.yaml").status_code in {404, 422}
    assert _ASGIClient(client.app).get("/").status_code == 401
    wrong = base64.b64encode(b"candidate:wrong-password-123").decode()
    assert _ASGIClient(client.app, headers={"Authorization": f"Basic {wrong}"}).get("/").status_code == 401
    assert client.post("/applications/mobile-1/approve", data={"csrf": "bad"}).status_code == 403


def test_pending_application_explains_blockers_and_disables_bulk_approval(tmp_path, monkeypatch):
    client, db_file, _ = _mobile_fixture(tmp_path, monkeypatch)
    db = applications._connect(db_file)
    try:
        db.execute("UPDATE applications SET status='PENDING',form_state_json='{}' WHERE offer_id='mobile-1'")
        db.commit()
    finally:
        db.close()

    index = client.get("/")
    assert index.status_code == 200
    assert "Approuver les candidatures sélectionnées" not in index.text
    assert "type=checkbox" not in index.text
    assert "Aucune autorisation" in index.text and "automatisation documentée" in index.text

    detail = client.get("/applications/mobile-1")
    assert detail.status_code == 200
    assert "Préparation du formulaire non exécutée" in detail.text
    assert "Aucune autorisation" in detail.text and "automatisation documentée" in detail.text
    assert "<details>" in detail.text
    assert "script-src 'self'" not in detail.headers.get("content-security-policy", "")


def test_mobile_groups_real_form_fields_separately_and_deduplicates_conditions(tmp_path, monkeypatch):
    client, db_file, _ = _mobile_fixture(tmp_path, monkeypatch)
    assert dashboard._dedupe_texts("Rythme école à confirmer.") == ["Rythme école à confirmer."]
    db = applications._connect(db_file)
    try:
        db.execute("UPDATE applications SET missing_info_json=? WHERE offer_id='mobile-1'",
                   (json.dumps(["Éligibilité à confirmer : Rythme école à confirmer", "rythme école à confirmer."]),))
        db.execute("INSERT INTO application_form_questions(offer_id,question_key,question_text,created_at) VALUES(?,?,?,?)",
                   ("mobile-1", "Adresse e-mail", "Email address", datetime.now(timezone.utc).isoformat()))
        db.commit()
    finally:
        db.close()
    detail = client.get("/applications/mobile-1")
    assert "Champs identifiés sur le formulaire officiel (1)" in detail.text
    assert "Réponses générales préparées" in detail.text
    assert "Adresse e-mail" in detail.text and "Email address" in detail.text
    assert detail.text.count("Rythme école à confirmer") == 1


def test_assisted_mobile_copy_manual_send_and_follow_up_are_persisted(tmp_path, monkeypatch):
    client, db_file, _ = _mobile_fixture(tmp_path, monkeypatch)
    db = applications._connect(db_file)
    try:
        docs = json.loads(db.execute("SELECT documents_json FROM applications WHERE offer_id='mobile-1'").fetchone()[0])
        docs["channel"] = "manual"
        db.execute("UPDATE applications SET status='MANUAL_REQUIRED',documents_json=? WHERE offer_id='mobile-1'",
                   (json.dumps(docs),))
        db.commit()
    finally:
        db.close()

    detail = client.get("/applications/mobile-1")
    assert "Candidature assistée prête" in detail.text
    assert "Mode : Assistée" in detail.text
    assert "jobs.example.invalid/role/1" in detail.text
    assert "name='answer:" in detail.text
    assert "appuyez longuement" in detail.text
    assert "script-src 'self'" not in detail.headers.get("content-security-policy", "")
    assert "Candidatures à traiter" in client.get("/?tab=todo").text

    sent = client.post("/applications/mobile-1/manual-sent", data={"csrf": _csrf(detail)}, follow_redirects=False)
    assert sent.status_code == 303
    assert sent.headers["location"].endswith("?saved=sent")
    db = applications._connect(db_file)
    try:
        row = db.execute("SELECT status,submitted_at,verification_status FROM applications WHERE offer_id='mobile-1'").fetchone()
        assert row["status"] == "SENT_MANUALLY"
        assert row["submitted_at"] and row["verification_status"] == "MANUAL_CANDIDATE_DECLARED"
        assert db.execute("SELECT COUNT(*) FROM application_events WHERE offer_id='mobile-1' AND event_type='SENT_MANUALLY'").fetchone()[0] == 1
    finally:
        db.close()

    detail = client.get("/applications/mobile-1")
    assert "Envoyée — En attente de réponse" in detail.text
    assert "Mode : Assistée — envoyée manuellement" in detail.text
    assert "Envoi manuel enregistré dans SQLite" in client.get(sent.headers["location"]).text
    assert "Choisir un suivi…" in detail.text and "value='' selected disabled" in detail.text
    home = client.get("/?tab=sent")
    assert "Candidatures envoyées" in home.text and "Entreprise Fictive" in home.text
    assert "Candidature assistée prête" not in home.text
    assert "Candidatures à traiter</h2><p>Aucune candidature à traiter." in home.text

    queue_file = tmp_path / "queue.json"
    queue_payload = json.loads(queue_file.read_text(encoding="utf-8"))
    queue_payload["offers"][0].update({"queue_category": "PREPARE_WITH_RESERVATIONS",
                                       "accessible_to_matching_and_cv": True,
                                       "application_status": "ouverte",
                                       "eligibility_status": "compatible",
                                       "review_state": "complete"})
    queue_file.write_text(json.dumps(queue_payload), encoding="utf-8")
    retry_prepare = client.post("/applications/mobile-1/prepare-assisted", data={
        "csrf": _csrf(detail),
    }, follow_redirects=False)
    assert retry_prepare.status_code == 409
    assert "Préparation refusée" in retry_prepare.text
    db = applications._connect(db_file)
    try:
        assert db.execute("SELECT status FROM applications WHERE offer_id='mobile-1'").fetchone()[0] == "SENT_MANUALLY"
        assert db.execute("SELECT COUNT(*) FROM application_events WHERE offer_id='mobile-1'").fetchone()[0] == 1
    finally:
        db.close()

    tracked = client.post("/applications/mobile-1/outcome", data={
        "csrf": _csrf(detail), "outcome": "interview", "note": "Entretien téléphonique fictif",
    }, follow_redirects=False)
    assert tracked.status_code == 303
    assert tracked.headers["location"].endswith("?saved=followup")
    assert "Suivi enregistré dans l’historique SQLite" in client.get(tracked.headers["location"]).text
    db = applications._connect(db_file)
    try:
        assert db.execute("SELECT status FROM applications WHERE offer_id='mobile-1'").fetchone()[0] == "INTERVIEW"
        event = db.execute("SELECT event_type,note FROM application_events WHERE offer_id='mobile-1' ORDER BY created_at DESC LIMIT 1").fetchone()
        assert event["event_type"] == "INTERVIEW" and event["note"] == "Entretien téléphonique fictif"
    finally:
        db.close()

    detail = client.get("/applications/mobile-1")
    waiting = client.post("/applications/mobile-1/outcome", data={
        "csrf": _csrf(detail), "outcome": "waiting", "note": "En attente de réponse",
    }, follow_redirects=False)
    assert waiting.status_code == 303
    db = applications._connect(db_file)
    try:
        assert db.execute("SELECT status FROM applications WHERE offer_id='mobile-1'").fetchone()[0] == "SENT_MANUALLY"
        event = db.execute("SELECT event_type,note FROM application_events WHERE offer_id='mobile-1' ORDER BY created_at DESC LIMIT 1").fetchone()
        assert event["event_type"] == "WAITING_FOR_RESPONSE" and event["note"] == "En attente de réponse"
    finally:
        db.close()

    detail = client.get("/applications/mobile-1")
    failed = client.post("/applications/mobile-1/outcome", data={
        "csrf": _csrf(detail), "outcome": "unknown", "note": "test",
    }, follow_redirects=False)
    assert failed.status_code == 409
    assert "Suivi non enregistré : Type de suivi inconnu." in failed.text

    monkeypatch.setattr(applications, "record_application_outcome",
                        lambda *_args, **_kwargs: (_ for _ in ()).throw(sqlite3.OperationalError("disk error")))
    sqlite_failure = client.post("/applications/mobile-1/outcome", data={
        "csrf": _csrf(detail), "outcome": "response", "note": "test",
    }, follow_redirects=False)
    assert sqlite_failure.status_code == 500
    assert "Erreur SQLite : le suivi n’a pas été confirmé comme enregistré" in sqlite_failure.text


def test_manual_send_is_not_available_before_assisted_documents(tmp_path):
    db_file = tmp_path / "applications.sqlite3"
    cv = tmp_path / "candidate.pdf"
    cv.write_bytes(b"fictional CV")
    applications.initialize_application({"offer_id": "assisted", "company": "Fictive", "title": "Data Analyst",
                                         "application_url": "https://example.invalid/apply"},
                                        {"cv_pdf": str(cv), "channel": "manual"}, db_file=db_file)
    try:
        applications.record_manual_submission("assisted", db_file=db_file)
        assert False, "PENDING application must not be recorded as sent"
    except applications.ApplicationError:
        pass


def test_mobile_assisted_prepare_action_calls_guarded_application_workflow(tmp_path, monkeypatch):
    client, db_file, _ = _mobile_fixture(tmp_path, monkeypatch)
    db = applications._connect(db_file)
    try:
        db.execute("UPDATE applications SET status='PENDING',form_state_json='{}' WHERE offer_id='mobile-1'")
        db.commit()
    finally:
        db.close()
    calls = []
    monkeypatch.setattr(applications, "prepare_assisted_application", lambda offer_id, **kwargs:
                       calls.append((offer_id, kwargs)) or {"status": "MANUAL_REQUIRED", "submitted": False})
    detail = client.get("/applications/mobile-1")
    assert "Préparer le dossier assisté" in detail.text
    result = client.post("/applications/mobile-1/prepare-assisted", data={"csrf": _csrf(detail)},
                         follow_redirects=False)
    assert result.status_code == 303
    assert calls and calls[0][0] == "mobile-1"
    assert calls[0][1]["db_file"] == db_file


def test_bulk_approval_and_substantial_edit_resets_approval(tmp_path, monkeypatch):
    client, db_file, _ = _mobile_fixture(tmp_path, monkeypatch)
    db = applications._connect(db_file)
    try:
        db.execute("INSERT INTO applications(offer_id,company,title,application_url,canonical_url,status,updated_at) "
                   "VALUES(?,?,?,?,?,?,?)", ("mobile-2", "Fictive 2", "Data Engineer", "https://example.invalid/2",
                                                "https://example.invalid/2", "WAITING_APPROVAL", datetime.now(timezone.utc).isoformat()))
        db.commit()
    finally:
        db.close()
    csrf = _csrf(client.get("/"))
    rejected = client.post("/actions/approve-bulk", data={"csrf": csrf, "offer_id": ["mobile-1", "missing"]},
                           follow_redirects=False)
    assert rejected.status_code == 409
    db = applications._connect(db_file)
    try:
        assert db.execute("SELECT status FROM applications WHERE offer_id='mobile-1'").fetchone()[0] == "WAITING_APPROVAL"
    finally:
        db.close()
    csrf = _csrf(client.get("/"))
    response = client.post("/actions/approve-bulk", data={"csrf": csrf, "offer_id": ["mobile-1", "mobile-2"]},
                           follow_redirects=False)
    assert response.status_code == 303
    db = applications._connect(db_file)
    try:
        assert {row[0] for row in db.execute("SELECT status FROM applications WHERE offer_id IN ('mobile-1','mobile-2')")} == {"APPROVED"}
        db.execute("UPDATE applications SET status='APPROVED',approved_at='now',approved_by='candidate' WHERE offer_id='mobile-1'")
        db.commit()
    finally:
        db.close()
    detail = client.get("/applications/mobile-1")
    csrf = _csrf(detail)
    response = client.post("/applications/mobile-1/answers", data={
        "csrf": csrf, "answer:email": "candidate@example.invalid",
        "answer:Do you require sponsorship?": "Yes",
    }, follow_redirects=False)
    assert response.status_code == 303
    row = applications._connect(db_file).execute(
        "SELECT status,approved_at,approved_by FROM applications WHERE offer_id='mobile-1'").fetchone()
    assert row["status"] == "WAITING_APPROVAL"
    assert row["approved_at"] is None and row["approved_by"] is None
    assert applications.get_application_answers("mobile-1", db_file=db_file)["Do you require sponsorship?"] == "Yes"


def test_temporary_intervention_resolution_returns_to_approval_and_resume(tmp_path, monkeypatch):
    client, db_file, _ = _mobile_fixture(tmp_path, monkeypatch)
    db = applications._connect(db_file)
    try:
        expires = (datetime.now(timezone.utc) + timedelta(hours=1)).isoformat()
        expired = (datetime.now(timezone.utc) - timedelta(hours=1)).isoformat()
        db.execute("UPDATE applications SET status='WAITING_HUMAN' WHERE offer_id='mobile-1'")
        db.execute("INSERT INTO human_interventions(intervention_id,offer_id,reason,state,created_at,expires_at) "
                   "VALUES('intervention-safe-id','mobile-1','Authentification requise','OPEN',?,?)",
                   (datetime.now(timezone.utc).isoformat(), expires))
        db.execute("INSERT INTO human_interventions(intervention_id,offer_id,reason,state,created_at,expires_at) "
                   "VALUES('intervention-expired','mobile-1','Expired','OPEN',?,?)",
                   (datetime.now(timezone.utc).isoformat(), expired))
        db.execute("INSERT INTO human_interventions(intervention_id,offer_id,reason,state,created_at,expires_at) "
                   "VALUES('intervention-revocable','mobile-1','Revocable','OPEN',?,?)",
                   (datetime.now(timezone.utc).isoformat(), expires))
        db.commit()
    finally:
        db.close()
    page = client.get("/interventions/intervention-safe-id")
    assert page.status_code == 200
    assert "Ne contournez pas les protections" in page.text
    assert client.get("/interventions/intervention-expired").status_code == 410
    revoke_page = client.get("/interventions/intervention-revocable")
    revoke = client.post("/interventions/intervention-revocable/revoke", data={"csrf": _csrf(revoke_page)},
                         follow_redirects=False)
    assert revoke.status_code == 303
    assert client.get("/interventions/intervention-revocable").status_code == 410
    response = client.post("/interventions/intervention-safe-id/resolve", data={"csrf": _csrf(page)},
                           follow_redirects=False)
    assert response.status_code == 303
    row = applications._connect(db_file).execute(
        "SELECT status,approved_at FROM applications WHERE offer_id='mobile-1'").fetchone()
    assert row["status"] == "WAITING_APPROVAL" and row["approved_at"] is None
    assert client.get("/interventions/intervention-safe-id").status_code == 410
    detail = client.get("/applications/mobile-1")
    approve = client.post("/applications/mobile-1/approve", data={"csrf": _csrf(detail)}, follow_redirects=False)
    assert approve.status_code == 303
    resumed = []
    monkeypatch.setattr(dashboard.applications, "resume_approved", lambda offer_id, **_kwargs:
                        resumed.append(offer_id) or {"status": "WAITING_HUMAN"})
    detail = client.get("/applications/mobile-1")
    response = client.post("/applications/mobile-1/resume", data={"csrf": _csrf(detail)}, follow_redirects=False)
    assert response.status_code == 303
    assert resumed == ["mobile-1"]


def test_live_remote_intervention_requests_same_session_resume(tmp_path, monkeypatch):
    client, db_file, _ = _mobile_fixture(tmp_path, monkeypatch)
    db = applications._connect(db_file)
    try:
        expires = (datetime.now(timezone.utc) + timedelta(minutes=15)).isoformat()
        db.execute("UPDATE applications SET status='WAITING_HUMAN',form_state_json=? WHERE offer_id='mobile-1'",
                   (json.dumps({"remote_browser_pid": os.getpid()}),))
        db.execute("INSERT INTO human_interventions(intervention_id,offer_id,reason,state,created_at,expires_at) "
                   "VALUES('remote-live','mobile-1','Authentification requise','OPEN',?,?)",
                   (datetime.now(timezone.utc).isoformat(), expires))
        db.commit()
    finally:
        db.close()
    page = client.get("/interventions/remote-live")
    assert "/novnc/vnc.html" in page.text
    assert "password=" not in page.text
    response = client.post("/interventions/remote-live/resolve", data={"csrf": _csrf(page)},
                           follow_redirects=False)
    assert response.status_code == 303
    db = applications._connect(db_file)
    try:
        assert db.execute("SELECT state FROM human_interventions WHERE intervention_id='remote-live'").fetchone()[0] == "RESOLUTION_REQUESTED"
        assert db.execute("SELECT status FROM applications WHERE offer_id='mobile-1'").fetchone()[0] == "WAITING_HUMAN"
        assert db.execute("SELECT COUNT(*) FROM application_checkpoints WHERE phase='REMOTE_RESOLUTION_REQUESTED'").fetchone()[0] == 1
    finally:
        db.close()


def test_orchestrator_blocking_error_enters_existing_outbox(tmp_path, monkeypatch):
    _, db_file, _ = _mobile_fixture(tmp_path, monkeypatch)
    db = applications._connect(db_file)
    try:
        db.execute("UPDATE applications SET status='WAITING_HUMAN',updated_at=? WHERE offer_id='mobile-1'",
                   (datetime.now(timezone.utc).isoformat(),))
        db.execute("INSERT INTO notification_outbox(notification_id,offer_id,event_type,payload_json,state,created_at) "
                   "VALUES('existing-intervention','mobile-1','human_intervention_required',?,'PENDING',?)",
                   (json.dumps({"offer_id": "mobile-1", "reason": "CAPTCHA détecté"}),
                    datetime.now(timezone.utc).isoformat()))
        db.commit()
    finally:
        db.close()
    orchestrator_file = tmp_path / "orchestrator_state.json"
    state = json.loads(orchestrator_file.read_text(encoding="utf-8"))
    state["offers"]["mobile-1"].update({
        "application_form_status": "BLOCKED_OR_FAILED",
        "application_form_error_type": "ApplicationError",
        "application_form_updated_at": datetime.now(timezone.utc).isoformat(),
    })
    orchestrator_file.write_text(json.dumps(state), encoding="utf-8")
    assert notifications.enqueue_state_changes(db_file=db_file, orchestrator_file=orchestrator_file) == 1
    db = applications._connect(db_file)
    try:
        row = db.execute("SELECT event_type,payload_json FROM notification_outbox "
                         "WHERE event_type='application_blocked'").fetchone()
        assert row is not None
        assert json.loads(row["payload_json"])["reason"].startswith("Préparation de candidature")
        intervention = db.execute("SELECT payload_json FROM notification_outbox "
                                  "WHERE notification_id='existing-intervention'").fetchone()
        payload = json.loads(intervention["payload_json"])
        assert payload["company"] == "Entreprise Fictive"
        assert payload["title"] == "Data Analyst"
        assert payload["matching_score"] == 82
    finally:
        db.close()


def test_fake_smtp_batches_regular_notifications_and_sends_blockers(tmp_path, monkeypatch):
    _, db_file, _ = _mobile_fixture(tmp_path, monkeypatch)
    db = applications._connect(db_file)
    try:
        db.execute("INSERT INTO applications(offer_id,company,title,application_url,canonical_url,status,updated_at) "
                   "VALUES(?,?,?,?,?,?,?)", ("mobile-2", "Entreprise Fictive 2", "Data Engineer",
                                                "https://jobs.example.invalid/role/2", "https://jobs.example.invalid/role/2",
                                                "WAITING_APPROVAL", datetime.now(timezone.utc).isoformat()))
        db.commit()
    finally:
        db.close()
    notifications.enqueue_state_changes(db_file=db_file)
    db = applications._connect(db_file)
    try:
        expires = (datetime.now(timezone.utc) + timedelta(hours=1)).isoformat()
        db.execute("UPDATE applications SET status='WAITING_HUMAN',updated_at=? WHERE offer_id='mobile-1'",
                   (datetime.now(timezone.utc).isoformat(),))
        db.execute("INSERT INTO human_interventions(intervention_id,offer_id,reason,state,created_at,expires_at) "
                   "VALUES('smtp-intervention','mobile-1','CAPTCHA détecté','OPEN',?,?)",
                   (datetime.now(timezone.utc).isoformat(), expires))
        db.execute("INSERT INTO notification_outbox(notification_id,offer_id,event_type,payload_json,state,created_at) "
                   "VALUES('urgent-event','mobile-1','human_intervention_required',?,'PENDING',?)",
                   (json.dumps({"offer_id": "mobile-1", "company": "Entreprise Fictive", "title": "Data Analyst",
                                "reason": "CAPTCHA détecté"}), datetime.now(timezone.utc).isoformat()))
        db.commit()
    finally:
        db.close()

    sent = []
    class FakeSMTP:
        def __init__(self, host, port, **kwargs):
            assert host == "smtp.fake.invalid" and port == 587
        def __enter__(self): return self
        def __exit__(self, *_args): pass
        def starttls(self, **_kwargs): pass
        def login(self, username, password):
            assert username == "test-account" and password == "test-smtp-password"
        def send_message(self, message):
            sent.append(BytesParser(policy=default).parsebytes(message.as_bytes()))
            return {}

    urgent = notifications.dispatch_outbox(db_file=db_file, now_epoch=time.time(), smtp_factory=FakeSMTP)
    assert urgent["sent"] == 1
    assert len(sent) == 1
    assert "intervention requise" in sent[0]["Subject"]
    db = applications._connect(db_file)
    try:
        assert db.execute("SELECT COUNT(*) FROM notification_outbox WHERE event_type='application_ready' AND state='PENDING'").fetchone()[0] == 2
    finally:
        db.close()
    ordinary = notifications.dispatch_outbox(db_file=db_file, now_epoch=time.time(),
                                             force_regular=True, smtp_factory=FakeSMTP)
    assert ordinary["sent"] == 2
    assert len(sent) == 2
    body = sent[0].get_body(preferencelist=("plain",)).get_content()
    assert "CAPTCHA détecté" in body
    assert "test-smtp-password" not in body
    ordinary_body = sent[1].get_body(preferencelist=("plain",)).get_content()
    assert "https://jobpilot.tailnet.ts.net" in ordinary_body
    assert ordinary_body.count(" — ") >= 2
    db = applications._connect(db_file)
    try:
        assert db.execute("SELECT COUNT(*) FROM notification_outbox WHERE state='SENT'").fetchone()[0] == 3
    finally:
        db.close()


def test_synthetic_notification_test_only_sends_its_own_outbox_item(tmp_path, monkeypatch):
    _, db_file, _ = _mobile_fixture(tmp_path, monkeypatch)
    db = applications._connect(db_file)
    try:
        db.execute("INSERT INTO notification_outbox(notification_id,offer_id,event_type,payload_json,state,created_at) "
                   "VALUES('unrelated-pending','mobile-1','application_ready',?,'PENDING',?)",
                   (json.dumps({"company": "Entreprise Fictive", "title": "Data Analyst"}),
                    datetime.now(timezone.utc).isoformat()))
        db.commit()
    finally:
        db.close()
    messages = []

    class FakeSMTP:
        def __init__(self, host, port, **kwargs): pass
        def __enter__(self): return self
        def __exit__(self, *_args): pass
        def starttls(self, **_kwargs): pass
        def login(self, *_args): pass
        def send_message(self, message):
            messages.append(BytesParser(policy=default).parsebytes(message.as_bytes()))
            return {}

    result = notifications.send_test_notification(db_file=db_file, smtp_factory=FakeSMTP)
    assert result["sent"] == 1
    assert len(messages) == 1
    assert messages[0]["Subject"] == "JobPilot AI — notification de test"
    body = messages[0].get_body(preferencelist=("plain",)).get_content()
    assert "Aucun dossier ni candidature n'a été créé" in body
    db = applications._connect(db_file)
    try:
        assert db.execute("SELECT state FROM notification_outbox WHERE notification_id='unrelated-pending'").fetchone()[0] == "PENDING"
        assert db.execute("SELECT status FROM applications WHERE offer_id='mobile-1'").fetchone()[0] == "WAITING_APPROVAL"
    finally:
        db.close()


def test_telegram_push_uses_private_metadata_and_records_outbox_history(tmp_path, monkeypatch):
    _, db_file, _ = _mobile_fixture(tmp_path, monkeypatch)
    monkeypatch.setenv("MOBILE_NOTIFICATION_PROVIDER", "telegram")
    monkeypatch.setenv("MOBILE_TELEGRAM_BOT_TOKEN", "test-token-do-not-log")
    monkeypatch.setenv("MOBILE_TELEGRAM_CHAT_ID", "123456")
    sent = []
    monkeypatch.setattr(notifications, "_send_telegram", lambda payloads, config: sent.append((payloads, config)))
    result = notifications.send_test_notification(db_file=db_file)
    assert result["sent"] == 1
    assert sent[0][1] == {"token": "test-token-do-not-log", "chat_id": "123456"}
    text = notifications._telegram_text(sent[0][0])
    assert "notification de test" in text
    assert "https://jobpilot.tailnet.ts.net" in text
    assert "test-token-do-not-log" not in text
    db = applications._connect(db_file)
    try:
        assert db.execute("SELECT state FROM notification_outbox WHERE event_type='mobile_test'").fetchone()[0] == "SENT"
        assert db.execute("SELECT attempts FROM mobile_notification_attempts").fetchone()[0] == 1
    finally:
        db.close()


def test_automation_summary_outbox_is_deduplicated_and_contains_required_fields(tmp_path, monkeypatch):
    _, db_file, _ = _mobile_fixture(tmp_path, monkeypatch)
    payload = {"run_status": "COMPLETE", "new_offers": 22, "compatible_offers": 0, "potential_offers": 3,
               "potential_items": [{"company": "Example", "title": "Data Analyst",
                                    "reservations": "Rythme à confirmer"}],
               "note": "Une annonce déjà envoyée est exclue.",
               "prepared_applications": 0, "auto_sent": 1, "previously_sent_skipped": 2,
               "gmail_review_skipped": 1,
               "recruiter_responses": 1,
               "interventions": [{"company": "Example", "title": "Data Analyst",
                                   "reason": "Site sans autorisation de soumission",
                                   "link": "https://jobpilot.tailnet.ts.net/applications/a1"}],
               "errors": [], "next_search": "01/12/2026 à 13:00 Europe/Paris"}
    assert notifications.enqueue_automation_summary("run-123", payload, db_file=db_file) is True
    assert notifications.enqueue_automation_summary("run-123", payload, db_file=db_file) is False
    db = applications._connect(db_file)
    try:
        rows = db.execute("SELECT event_type,payload_json,state FROM notification_outbox "
                          "WHERE offer_id='automation-run-123'").fetchall()
        assert len(rows) == 1
        stored = json.loads(rows[0]["payload_json"])
        assert rows[0]["event_type"] == "automation_run_summary"
        assert rows[0]["state"] == "PENDING"
    finally:
        db.close()
    message = notifications._telegram_text([{"event_type": "automation_run_summary", "payload": stored}])
    assert "Nouvelles offres détectées : 22" in message
    assert "Offres compatibles : 0" in message
    assert "Offres à vérifier : 3" in message
    assert "Example — Data Analyst" in message and "Rythme à confirmer" in message
    assert "Une annonce déjà envoyée est exclue." in message
    assert "Candidatures envoyées automatiquement et confirmées : 1" in message
    assert "Déjà envoyées, ignorées : 2" in message
    assert "Doublons possibles non préparés, à confirmer : 1" in message
    assert "Réponses recruteur détectées : 1" in message
    assert "Site sans autorisation de soumission" in message
    assert "https://jobpilot.tailnet.ts.net/applications/a1" in message
    assert "Candidatures préparées : 0" in message
    assert "Erreurs : aucune" in message
    assert "01/12/2026 à 13:00 Europe/Paris" in message


def test_orchestrator_compatible_offer_and_cv_ready_events_are_deduplicated(tmp_path, monkeypatch):
    _, db_file, docs_root = _mobile_fixture(tmp_path, monkeypatch)
    sent_cv = docs_root / "candidatures" / "sent.pdf"
    applications.initialize_application(
        {"offer_id": "already-sent", "company": "Example Employer", "title": "Data Role",
         "application_url": "https://jobs.example.invalid/already-sent"},
        {"cv_pdf": str(sent_cv)}, db_file=db_file,
    )
    db = applications._connect(db_file)
    try:
        db.execute("UPDATE applications SET status='SENT_MANUALLY',submitted_at=? WHERE offer_id='already-sent'",
                   (datetime.now(timezone.utc).isoformat(),))
        db.commit()
    finally:
        db.close()
    state_file = tmp_path / "orchestrator_state.json"
    state_file.write_text(json.dumps({"offers": {
        "offer-new": {
            "status": "READY_FOR_HUMAN_VALIDATION", "matching_recommendation": "recommander",
            "matching_score": 87, "cv_generated": True, "company": "Société Fictive", "title": "Data Engineer",
        },
        "potential-new": {
            "status": "REVIEW_REQUIRED", "matching_recommendation": "à examiner",
            "matching_score": 74, "company": "Société Potentielle", "title": "Data Analyst",
        },
        "already-sent": {
            "status": "READY_FOR_HUMAN_VALIDATION", "matching_recommendation": "à examiner",
            "matching_score": 90, "cv_generated": True, "company": "Example Employer", "title": "Data Role",
        },
    }}), encoding="utf-8")
    assert notifications.enqueue_state_changes(db_file=db_file, orchestrator_file=state_file) == 4
    assert notifications.enqueue_state_changes(db_file=db_file, orchestrator_file=state_file) == 0
    db = applications._connect(db_file)
    try:
        rows = db.execute("SELECT event_type,payload_json FROM notification_outbox WHERE offer_id='offer-new' ORDER BY event_type").fetchall()
        assert {row["event_type"] for row in rows} == {"offer_compatible", "cv_ready"}
        assert all(json.loads(row["payload_json"])["matching_score"] == 87 for row in rows)
        potential = db.execute("SELECT event_type FROM notification_outbox WHERE offer_id='potential-new'").fetchone()
        assert potential[0] == "offer_potential"
        assert db.execute("SELECT COUNT(*) FROM notification_outbox WHERE offer_id='already-sent' AND event_type IN ('offer_compatible','offer_potential','cv_ready')").fetchone()[0] == 0
        assert "potentiellement pertinente" in notifications._telegram_text([{
            "event_type": potential[0], "payload": {"company": "Société Potentielle", "title": "Data Analyst"},
        }])
    finally:
        db.close()


def test_mobile_shows_potential_offers_and_allows_preparation_or_refusal(tmp_path, monkeypatch):
    client, db_file, _ = _mobile_fixture(tmp_path, monkeypatch)
    monkeypatch.setattr(dashboard, "_publication_dates", lambda _offer_ids: {})
    queue_file = tmp_path / "queue.json"
    offers = [
        {"offer_id": "potential-prepare", "company": "Entreprise Potentielle",
         "title": "Data Analyst en alternance", "location": "Bordeaux, Gironde",
         "published_at": "2026-11-30", "source_url": "https://jobs.example.invalid/role/prepare",
         "application_url": "https://jobs.example.invalid/role/prepare",
         "description": "Python, SQL et analyse de données. " * 30,
         "contract_type": "alternance", "duration_months": 12, "education_level": None,
         "application_status": "ouverte", "eligibility_status": "potentiellement compatible",
         "review_state": "complete", "queue_category": "PREPARE_WITH_RESERVATIONS",
         "accessible_to_matching_and_cv": True, "missions": [], "skills": [],
         "verification_evidence": [], "source_urls": [], "source_platforms": [],
         "source_lists": [], "eligibility_reasons": ["Niveau à confirmer"],
         "reservations": ["Niveau Master 1/Bac+4 à confirmer"]},
        {"offer_id": "potential-decline", "company": "Entreprise Refusée",
         "title": "Data Engineer en alternance", "location": "Bordeaux, Gironde",
         "source_url": "https://jobs.example.invalid/role/decline",
         "application_url": "https://jobs.example.invalid/role/decline",
         "description": "Python, SQL et analyse de données. " * 30,
         "contract_type": "alternance", "duration_months": 12, "education_level": None,
         "application_status": "ouverte", "eligibility_status": "potentiellement compatible",
         "review_state": "complete", "queue_category": "PREPARE_WITH_RESERVATIONS",
         "accessible_to_matching_and_cv": True, "missions": [], "skills": [],
         "verification_evidence": [], "source_urls": [], "source_platforms": [],
         "source_lists": [], "eligibility_reasons": ["Rythme à confirmer"],
         "reservations": ["Rythme à confirmer"]},
        {"offer_id": "potential-incomplete", "company": "",
         "title": "Alternant Data Analyst", "location": "Paris, France",
         "application_url": "https://jobs.example.invalid/role/incomplete",
         "contract_type": "alternance", "application_status": "non vérifiable",
         "eligibility_status": "potentiellement compatible", "review_state": "complete",
         "queue_category": "BLOCKED", "accessible_to_matching_and_cv": False,
         "eligibility_reasons": ["Description trop courte", "Rythme à confirmer"],
         "reservations": ["Entreprise et description à confirmer"]},
    ]
    queue_file.write_text(json.dumps({"offers": offers}), encoding="utf-8")
    state_file = tmp_path / "orchestrator_state.json"
    state_file.write_text(json.dumps({"offers": {"potential-prepare": {"matching_score": 78}}}), encoding="utf-8")
    app = dashboard.create_app(db_file=db_file, queue_file=queue_file, state_file=state_file,
                               documents_root=tmp_path / "documents", start_notification_worker=False)
    auth_header = base64.b64encode(b"candidate:test-dashboard-password-123").decode()
    client = _ASGIClient(app, headers={"Authorization": f"Basic {auth_header}"})

    home = client.get("/?tab=sent")
    assert "Opportunités compatibles ou à confirmer" in home.text
    assert "Potentiellement compatible — réserves à confirmer" in home.text
    assert "78 / 100" in home.text and "Entreprise Potentielle" in home.text
    assert "Data Analyst en alternance" in home.text and "Bordeaux, Gironde" in home.text
    assert "Publiée : 2026-11-30" in home.text and "jobs.example.invalid/role/prepare" in home.text
    assert "Niveau Master 1/Bac+4 à confirmer" in home.text
    assert "À vérifier — informations insuffisantes" in home.text
    assert "Alternant Data Analyst" in home.text
    assert "Fiche incomplète : aucune préparation ne sera lancée" in home.text
    assert "Entreprise et description à confirmer" in home.text

    from src.agents import orchestrator
    prepare_calls = []

    def fake_prepare(**kwargs):
        prepare_calls.append(kwargs)
        applications.initialize_application(offers[0], {"cv_pdf": "local-only.pdf"}, db_file=db_file)
        return {"results": [{"offer_id": offers[0]["offer_id"], "status": "READY_FOR_HUMAN_VALIDATION"}]}

    monkeypatch.setattr(orchestrator, "run_orchestrator", fake_prepare)
    prepared = client.post("/opportunities/potential-prepare/prepare",
                           data={"csrf": _csrf(home)}, follow_redirects=False)
    assert prepared.status_code == 303 and "saved=prepared" in prepared.headers["location"]
    assert prepare_calls[0]["offer_id"] == "potential-prepare"
    assert prepare_calls[0]["local_only"] is True and prepare_calls[0]["prepare_forms"] is True
    assert "Dossier préparé localement" in client.get(prepared.headers["location"]).text

    home = client.get("/")
    declined = client.post("/opportunities/potential-decline/decline",
                           data={"csrf": _csrf(home)}, follow_redirects=False)
    assert declined.status_code == 303 and declined.headers["location"] == "/?action=declined"
    declined_home = client.get(declined.headers["location"]).text
    assert "Offre refusée" in declined_home and "Offres refusées" in declined_home
    processing = declined_home.split("Candidatures à traiter</h2>", 1)[1].split("</section>", 1)[0]
    assert "Entreprise Refusée" not in processing
    db = applications._connect(db_file)
    try:
        assert db.execute("SELECT status FROM applications WHERE offer_id='potential-decline'").fetchone()[0] == "DECLINED"
        event = db.execute("SELECT event_type FROM application_events WHERE offer_id='potential-decline'").fetchone()
        assert event[0] == "DECLINED"
    finally:
        db.close()
