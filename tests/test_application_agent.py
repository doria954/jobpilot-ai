import json
import threading
from email.parser import BytesParser
from email.policy import default
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from types import SimpleNamespace

import pytest
import yaml

from src.agents import application_agent as app
from src.agents import orchestrator
from src.agents.matching import LocalProfile, Project


def _profile_files(tmp_path: Path) -> tuple[Path, Path]:
    profile = {
        "candidate": {
            "full_name": "Alex Exemple", "location": "Bordeaux",
            "mobility": {"geographic_area": "Gironde"}, "target_role": "Data Analyst",
            "target_schedule": {"company_weeks": 3, "school_weeks": 1},
            "professional_summary": "Profil fictif orienté analyse de données et qualité.",
            "source_document": "CV fictif",
        },
        "education": [{"qualification": "Master 1", "institution": "Université Exemple"}],
        "experience": [{"role": "Data analyst", "employer": "Entreprise Exemple", "period": "2025",
                         "responsibilities": ["Création de tableaux de bord SQL"]}],
        "skills": {"data": ["SQL", "Python"]},
        "languages": [{"language": "français", "level": "courant"}],
    }
    projects = {"projects": [{"id": "demo", "name": "Projet Qualité", "domain": "data",
                               "summary": "Contrôles de qualité sur des données fictives.",
                               "contributions": ["Création de règles de validation"],
                               "technologies": ["Python", "SQL"]}]}
    profile_path, projects_path = tmp_path / "profile.yaml", tmp_path / "projects.yaml"
    profile_path.write_text(yaml.safe_dump(profile, allow_unicode=True), encoding="utf-8")
    projects_path.write_text(yaml.safe_dump(projects, allow_unicode=True), encoding="utf-8")
    return profile_path, projects_path


class _Field:
    def __init__(self, label: str, *, kind: str = "text", required: bool = True, tag: str = "input"):
        self.label, self.kind, self.required, self.tag = label, kind, required, tag
        self.value = ""
        self.uploaded = None

    def is_visible(self):
        return True

    def get_attribute(self, key):
        return {"aria-label": self.label, "type": self.kind,
                "required": "required" if self.required else None,
                "aria-required": None}.get(key)

    def locator(self, _selector):
        return _EmptyLabel()

    def input_value(self):
        return self.value

    def evaluate(self, _script):
        return self.tag

    def fill(self, value):
        self.value = value

    def set_input_files(self, path):
        self.uploaded = path


class _EmptyLabel:
    def count(self): return 0


class _Fields:
    def __init__(self, fields): self.fields = fields
    def count(self): return len(self.fields)
    def nth(self, index): return self.fields[index]


class _Button:
    def __init__(self, page, label): self.page, self.label = page, label
    @property
    def first(self): return self
    def count(self): return 1
    def is_visible(self): return True
    def click(self, **_kwargs):
        self.page.clicks += 1
        self.page.body = "Thank you for applying."


class _NoButton:
    @property
    def first(self): return self
    def count(self): return 0
    def is_visible(self): return False


class _Page:
    def __init__(self):
        self.url = "about:blank"
        self.body = ""
        self.clicks = 0
        self.fields = [
            _Field("Full name"), _Field("Email address"),
            _Field("Resume", kind="file"),
            _Field("Cover letter", tag="textarea"),
        ]

    def set_default_timeout(self, _timeout): pass
    def goto(self, url, **_kwargs): self.url = url
    def wait_for_load_state(self, *_args, **_kwargs): pass
    def locator(self, selector):
        if selector == "body": return SimpleNamespace(inner_text=lambda **_kw: self.body)
        if selector.startswith("input[type="): return _Fields([])
        return _Fields(self.fields)
    def get_by_role(self, _role, name):
        if name.search("submit") or name.search("apply") or name.search("postuler"):
            return _Button(self, "Submit")
        return _NoButton()


def test_local_fictional_form_upload_approval_and_resume(monkeypatch, tmp_path):
    profile_path, projects_path = _profile_files(tmp_path)
    cv_dir = tmp_path / "cv"
    cv_dir.mkdir()
    source_cv = cv_dir / "source.pdf"
    source_cv.write_bytes(b"fake local CV")
    tailored_cv = tmp_path / "tailored.pdf"
    tailored_cv.write_bytes(b"fake tailored CV")
    letter = tmp_path / "letter.txt"
    letter.write_text("Lettre fictive " * 50, encoding="utf-8")
    cv_bytes = b"fake tailored CV uploaded to local fixture"
    tailored_cv.write_bytes(cv_bytes)

    class LocalApplicationHandler(BaseHTTPRequestHandler):
        def log_message(self, *_args):
            pass

        def do_GET(self):
            self.send_response(200)
            self.send_header("Content-Type", "text/html; charset=utf-8")
            self.end_headers()
            self.wfile.write(b'''<!doctype html><form method="post" enctype="multipart/form-data">
                <label>Full name <input name="full_name" aria-label="Full name" required></label>
                <label>Email address <input name="email" type="email" aria-label="Email address" required></label>
                <label>Resume <input name="resume" type="file" aria-label="Resume" required></label>
                <label>Cover letter <textarea name="cover_letter" aria-label="Cover letter" required></textarea></label>
                <button type="submit">Submit Application</button></form>''')

        def do_POST(self):
            content_type = self.headers.get("Content-Type", "")
            body = self.rfile.read(int(self.headers.get("Content-Length", "0")))
            message = BytesParser(policy=default).parsebytes(
                b"MIME-Version: 1.0\r\nContent-Type: " + content_type.encode() + b"\r\n\r\n" + body
            )
            submission = {}
            for part in message.iter_parts():
                name = part.get_param("name", header="content-disposition")
                filename = part.get_filename()
                payload = part.get_payload(decode=True) or b""
                submission[name] = {"filename": filename, "content": payload} if filename else payload.decode()
            self.server.submissions.append(submission)
            self.send_response(200)
            self.send_header("Content-Type", "text/html; charset=utf-8")
            self.end_headers()
            self.wfile.write(b"<html><body>Thank you for applying.</body></html>")

    server = ThreadingHTTPServer(("127.0.0.1", 0), LocalApplicationHandler)
    server.submissions = []
    server_thread = threading.Thread(target=server.serve_forever, daemon=True)
    server_thread.start()
    application_url = f"http://127.0.0.1:{server.server_port}/apply"
    queue = tmp_path / "queue.json"
    offer = {"offer_id": "local-demo", "company": "Entreprise Fictive", "title": "Data Analyst",
             "application_url": application_url, "queue_category": "READY",
             "application_status": "ouverte"}
    queue.write_text(json.dumps({"offers": [offer]}), encoding="utf-8")
    orchestrator_root = tmp_path / "orchestrator"
    (orchestrator_root / "local-demo").mkdir(parents=True)
    (orchestrator_root / "orchestrator_state.json").write_text(json.dumps({"offers": {"local-demo": {
        "status": "READY_FOR_HUMAN_VALIDATION", "pdf_path": str(tailored_cv),
        "docx_path": str(tmp_path / "tailored.docx"), "cv_control_report": "unused.json"}}}), encoding="utf-8")
    db_file = tmp_path / "applications.sqlite3"

    monkeypatch.setattr(app, "_make_letter", lambda *_a, **_k: letter)
    monkeypatch.setattr(app, "_prepared_files", lambda *_a, **_k: {"cv_pdf": str(tailored_cv), "cv_docx": "unused.docx"})
    monkeypatch.setattr(app, "_extract_local_contacts", lambda *_a, **_k: SimpleNamespace(
        name="Alex Exemple", email="alex@example.invalid", phone=None, location="Bordeaux",
        linkedin_url=None, github_url=None))
    profile, projects = app.load_profile_knowledge(profile_path, projects_path)
    monkeypatch.setattr(app, "load_profile_knowledge", lambda *_a, **_k: (profile, projects))
    try:
        result = app.prepare_application(
            "local-demo", db_file=db_file, queue_file=queue, local_test=True,
            profile_file=profile_path, projects_file=projects_path, cv_dir=cv_dir,
            orchestrator_root=orchestrator_root, letter_dir=tmp_path,
        )
        assert result["status"] == "WAITING_APPROVAL"
        assert result["submitted"] is False
        assert server.submissions == []
        identified = app.list_application_form_questions("local-demo", db_file=db_file)
        assert "Full name" in identified and "Email address" in identified

        assert app.approve_applications(["local-demo"], db_file=db_file) == 1
        resumed = app.resume_approved(
            "local-demo", db_file=db_file, queue_file=queue, local_test=True,
            profile_file=profile_path, projects_file=projects_path, cv_dir=cv_dir,
        )
        assert resumed["status"] == "SUBMITTED"
        assert len(server.submissions) == 1
        submission = server.submissions[0]
        assert submission["full_name"] == "Alex Exemple"
        assert submission["email"] == "alex@example.invalid"
        assert submission["cover_letter"].startswith("Lettre fictive")
        assert submission["resume"]["filename"] == tailored_cv.name
        assert submission["resume"]["content"] == cv_bytes
        assert app.list_applications(db_file=db_file)[0]["status"] == "SUBMITTED"
    finally:
        server.shutdown()
        server.server_close()
        server_thread.join(timeout=3)


def test_letter_generation_uses_verified_profile_facts(monkeypatch, tmp_path):
    profile_path, projects_path = _profile_files(tmp_path)
    profile, projects = app.load_profile_knowledge(profile_path, projects_path)
    body = "Je souhaite contribuer à l'analyse des données et à leur qualité. " * 12
    facts = [profile.candidate.professional_summary,
             "Data analyst: Création de tableaux de bord SQL",
             "Création de règles de validation"]
    content = json.dumps({"language": "fr", "body": body, "source_facts": facts}, ensure_ascii=False)

    class Response:
        status_code = 200
        ok = True
        headers = {}
        def json(self): return {"choices": [{"message": {"content": content}}]}

    calls = []
    monkeypatch.setenv("GROQ_API_KEY", "fake-test-key")
    monkeypatch.setenv("GROQ_MIN_REQUEST_INTERVAL_SECONDS", "0")
    monkeypatch.setattr(app.requests, "post", lambda *a, **k: (calls.append((a, k)) or Response()))
    target = app._make_letter(
        {"offer_id": "letter-demo", "company": "Fictive", "title": "Data analyst",
         "description": "Analyse des données"}, profile_file=profile_path,
        projects_file=projects_path, cache_file=tmp_path / "cache.sqlite3", letter_dir=tmp_path,
    )
    assert target.read_text(encoding="utf-8") == body
    assert calls and calls[0][1]["timeout"] > 0
    request_payload = calls[0][1]["json"]
    response_schema = request_payload["response_format"]["json_schema"]
    assert request_payload["reasoning_effort"] == "low"
    assert response_schema["strict"] is True
    assert set(response_schema["schema"]["required"]) == {"language", "body", "source_facts"}


def test_letter_generation_falls_back_to_local_source_bound_draft(monkeypatch, tmp_path):
    profile_path, projects_path = _profile_files(tmp_path)
    class InvalidStructuredResponse:
        status_code = 400
        ok = False
        headers = {}
        text = "structured response rejected"
        def json(self): return {"error": {"message": "structured response rejected"}}

    monkeypatch.setenv("GROQ_API_KEY", "fake-test-key")
    monkeypatch.setenv("GROQ_MIN_REQUEST_INTERVAL_SECONDS", "0")
    monkeypatch.setattr(app.requests, "post", lambda *_a, **_kw: InvalidStructuredResponse())
    target = app._make_letter(
        {"offer_id": "letter-fallback", "company": "Fictional Co", "title": "Data Analyst Intern",
         "description": "You will analyze and structure business data for reporting."},
        profile_file=profile_path, projects_file=projects_path,
        cache_file=tmp_path / "fallback-cache.sqlite3", letter_dir=tmp_path,
    )
    body = target.read_text(encoding="utf-8")
    assert len(body) >= 500
    assert body.startswith("Dear Hiring Team")
    assert "Fictional Co" in body and "Data Analyst Intern" in body
    assert "statistics internship using R" not in body


def test_generic_application_answers_are_deduplicated_and_localized(monkeypatch, tmp_path):
    profile_path, projects_path = _profile_files(tmp_path)
    profile, _ = app.load_profile_knowledge(profile_path, projects_path)
    contacts = SimpleNamespace(name="Alex Exemple", email="alex@example.invalid", phone=None,
                               location="Bordeaux", linkedin_url=None, github_url=None)
    answers = app._profile_answers(profile, contacts, language="en")
    assert set(answers) == {
        "Nom complet", "Prénom", "Nom", "Adresse e-mail", "Téléphone", "Localisation",
        "Profil LinkedIn", "Profil GitHub", "Formation", "Expérience professionnelle",
        "Compétences", "Langues", "Disponibilité", "Mobilité", "Lettre de motivation",
    }
    assert answers["Disponibilité"] == "Immediately"
    assert answers["Langues"].startswith("French")
    assert answers["Formation"].startswith("First-year Master's degree")
    assert "ingénierie" not in answers["Formation"].casefold()
    assert app._field_value("Email address", answers) == contacts.email
    assert app._field_value("Full name", answers) == contacts.name

    old_answers = {
        "name": "Alex Exemple", "full name": "Alex Exemple", "email": contacts.email,
        "courriel": contacts.email, "education": "Master 1 — Université Exemple",
        "formation": "Master 1 — Université Exemple",
    }
    normalized = app.normalize_application_answers(old_answers, language="en")
    assert list(normalized) == ["Nom complet", "Adresse e-mail", "Formation"]
    assert app._field_value("E-mail address", normalized) == contacts.email
    assert "First-year Master's degree" in normalized["Formation"]


def test_french_local_letter_fallback_stays_in_french(monkeypatch, tmp_path):
    profile_path, projects_path = _profile_files(tmp_path)
    class InvalidStructuredResponse:
        status_code = 400
        ok = False
        headers = {}
        def json(self): return {"error": {"message": "invalid generated JSON"}}

    monkeypatch.setenv("GROQ_API_KEY", "fake-test-key")
    monkeypatch.setenv("GROQ_MIN_REQUEST_INTERVAL_SECONDS", "0")
    monkeypatch.setattr(app.requests, "post", lambda *_a, **_kw: InvalidStructuredResponse())
    target = app._make_letter(
        {"offer_id": "letter-fallback-fr", "company": "Entreprise Fictive", "title": "Analyste de données",
         "description": "Vous analyserez des données et contribuerez au suivi des indicateurs de l'équipe."},
        profile_file=profile_path, projects_file=projects_path,
        cache_file=tmp_path / "fallback-cache-fr.sqlite3", letter_dir=tmp_path,
    )
    body = target.read_text(encoding="utf-8")
    assert body.startswith("Madame, Monsieur")
    assert "Je vous adresse ma candidature" in body
    assert "Dear Hiring Team" not in body and "Kind regards" not in body


def test_explicit_email_route_waits_for_approval_then_sends_prepared_message(monkeypatch, tmp_path):
    profile_path, projects_path = _profile_files(tmp_path)
    profile, projects = app.load_profile_knowledge(profile_path, projects_path)
    cv_dir = tmp_path / "cv"
    cv_dir.mkdir()
    (cv_dir / "source.pdf").write_bytes(b"fake source")
    tailored_cv = tmp_path / "tailored.pdf"
    cv_bytes = b"fake tailored CV for email"
    tailored_cv.write_bytes(cv_bytes)
    letter = tmp_path / "letter.txt"
    letter.write_text("Lettre adaptée à l'offre fictive. " * 30, encoding="utf-8")
    queue = tmp_path / "queue.json"
    offer = {
        "offer_id": "email-demo", "company": "Entreprise Fictive", "title": "Data Analyst",
        "application_url": "https://jobs.restricted.example/apply", "queue_category": "READY",
        "application_status": "ouverte",
        "description": "Veuillez envoyer votre candidature et votre CV à recruit@example.invalid.",
    }
    queue.write_text(json.dumps({"offers": [offer]}), encoding="utf-8")
    db_file = tmp_path / "applications.sqlite3"
    smtp_calls = []

    class FakeSMTP:
        def __init__(self, host, port, **_kwargs):
            smtp_calls.append({"host": host, "port": port, "message": None})
        def __enter__(self): return self
        def __exit__(self, *_args): pass
        def starttls(self, **_kwargs): pass
        def login(self, username, password):
            assert username == "test-account"
            assert password == "test-password-placeholder"
        def send_message(self, message):
            smtp_calls[-1]["message"] = message
            return {}

    monkeypatch.setenv("APPLICATION_SMTP_HOST", "smtp.invalid")
    monkeypatch.setenv("APPLICATION_SMTP_PORT", "587")
    monkeypatch.setenv("APPLICATION_SMTP_USERNAME", "test-account")
    monkeypatch.setenv("APPLICATION_SMTP_PASSWORD", "test-password-placeholder")
    monkeypatch.setenv("APPLICATION_EMAIL_FROM", "alex@example.invalid")
    monkeypatch.setattr(app.smtplib, "SMTP", FakeSMTP)
    monkeypatch.setattr(app, "_make_letter", lambda *_a, **_k: letter)
    monkeypatch.setattr(app, "_prepared_files", lambda *_a, **_k: {"cv_pdf": str(tailored_cv)})
    monkeypatch.setattr(app, "_extract_local_contacts", lambda *_a, **_k: SimpleNamespace(
        name="Alex Exemple", email="alex@example.invalid", phone=None, location="Bordeaux",
        linkedin_url=None, github_url=None))
    monkeypatch.setattr(app, "load_profile_knowledge", lambda *_a, **_k: (profile, projects))

    prepared = app.prepare_application(
        "email-demo", db_file=db_file, queue_file=queue, profile_file=profile_path,
        projects_file=projects_path, cv_dir=cv_dir, letter_dir=tmp_path,
        email_draft_dir=tmp_path / "email-drafts",
    )
    assert prepared["status"] == "WAITING_APPROVAL"
    assert prepared["channel"] == "email"
    assert smtp_calls == []
    draft_path = Path(prepared["email_draft_path"])
    draft = BytesParser(policy=default).parsebytes(draft_path.read_bytes())
    assert draft["To"] == "recruit@example.invalid"
    assert draft["Subject"] == "Candidature — Data Analyst — Entreprise Fictive"
    assert next(draft.iter_attachments()).get_payload(decode=True) == cv_bytes

    assert app.approve_applications(["email-demo"], db_file=db_file) == 1
    sent = app.resume_approved("email-demo", db_file=db_file, queue_file=queue,
                               profile_file=profile_path, projects_file=projects_path, cv_dir=cv_dir)
    assert sent["status"] == "SENT_UNVERIFIED"
    assert len(smtp_calls) == 1
    assert app.list_applications(db_file=db_file)[0]["status"] == "SENT_UNVERIFIED"
    with pytest.raises(app.ApplicationError, match="déjà en état SENT_UNVERIFIED"):
        app.prepare_application("email-demo", db_file=db_file, queue_file=queue)
    app.initialize_application({**offer}, {"cv_pdf": "replacement.pdf"}, db_file=db_file)
    db = app._connect(db_file)
    try:
        row = db.execute(
            "SELECT documents_json,status FROM applications WHERE offer_id='email-demo'"
        ).fetchone()
    finally:
        db.close()
    assert row["status"] == "SENT_UNVERIFIED"
    assert json.loads(row["documents_json"])["channel"] == "email"
    assert len(smtp_calls) == 1


def test_duplicate_urls_and_interrupted_submission_are_fail_closed(tmp_path):
    db_file = tmp_path / "applications.sqlite3"
    base = {"title": "Data Analyst", "application_url": "https://example.invalid/apply"}
    app.initialize_application({**base, "offer_id": "first"}, {}, db_file=db_file)
    with pytest.raises(app.ApplicationError, match="Doublon"):
        app.initialize_application({**base, "offer_id": "second"}, {}, db_file=db_file)

    db = app._connect(db_file)
    try:
        db.execute("UPDATE applications SET status='SUBMITTING',form_state_json=? WHERE offer_id='first'",
                   (json.dumps({"phase": "SUBMISSION_CLICKING"}),))
        db.commit()
    finally:
        db.close()
    app._recover_interrupted_submission(db_file)
    assert app.list_applications(db_file=db_file)[0]["status"] == "SUBMISSION_UNCERTAIN"
    db = app._connect(db_file)
    try:
        assert db.execute("SELECT COUNT(*) FROM human_interventions WHERE offer_id='first'").fetchone()[0] == 1
    finally:
        db.close()


def test_hellowork_tracking_redirects_keep_distinct_job_identities(tmp_path):
    db_file = tmp_path / "applications.sqlite3"
    first = "https://r.holeest.com/redirect?jd_token=one&from=https%3A%2F%2Fwww.hellowork.com%2Ffr-fr%2Femplois%2F85913926.html%3Futm_source%3Dx"
    second = "https://r.holeest.com/redirect?jd_token=two&from=https%3A%2F%2Fwww.hellowork.com%2Ffr-fr%2Femplois%2F84711906.html%3Futm_source%3Dy"
    assert app._canonical_url(first) == "https://www.hellowork.com/fr-fr/emplois/85913926.html"
    assert app._canonical_url(second) == "https://www.hellowork.com/fr-fr/emplois/84711906.html"
    assert app._canonical_url(first) != app._canonical_url(second)


def test_sent_role_cannot_be_prepared_again_from_a_different_source_url(tmp_path):
    db_file = tmp_path / "applications.sqlite3"
    app.initialize_application({
        "offer_id": "sii-manual", "company": "SII Nord",
        "title": "Data Engineer en alternance (F/H)",
        "application_url": "https://sii-group.com/fr-FR/offers/energie/data-engineer-en-alternance-fh",
    }, {}, db_file=db_file)
    db = app._connect(db_file)
    try:
        db.execute("UPDATE applications SET status='SENT_MANUALLY' WHERE offer_id='sii-manual'")
        db.commit()
    finally:
        db.close()
    with pytest.raises(app.ApplicationError, match="déjà envoyé ou suivi"):
        app.initialize_application({
            "offer_id": "sii-from-lba", "company": "SII Nord",
            "title": "Alternance Data Engineer H/F",
            "application_url": "https://labonnealternance.apprentissage.beta.gouv.fr/emploi/sii-offer",
        }, {}, db_file=db_file)


def test_sent_role_guard_does_not_block_a_different_specialty_at_same_employer(tmp_path):
    db_file = tmp_path / "applications.sqlite3"
    app.initialize_application({
        "offer_id": "ubisoft-compositing", "company": "Ubisoft",
        "title": "R&D Assistant - Neural Compositing for Real-Time Graphics - Internship",
        "application_url": "https://careers.example.invalid/ubisoft/compositing",
    }, {}, db_file=db_file)
    db = app._connect(db_file)
    try:
        db.execute("UPDATE applications SET status='SENT_MANUALLY' WHERE offer_id='ubisoft-compositing'")
        db.commit()
    finally:
        db.close()
    assert app.initialize_application({
        "offer_id": "ubisoft-appearance", "company": "Ubisoft",
        "title": "R&D Assistant - Neural Appearance for Real-Time Graphics - Internship",
        "application_url": "https://careers.example.invalid/ubisoft/appearance",
    }, {}, db_file=db_file) == "ubisoft-appearance"


def test_unapproved_or_uncertain_application_cannot_resume(tmp_path, monkeypatch):
    db_file = tmp_path / "applications.sqlite3"
    queue = tmp_path / "queue.json"
    queue.write_text('{"offers": []}', encoding="utf-8")
    app.initialize_application({"offer_id": "uncertain", "title": "Fictive",
                                 "application_url": "https://example.invalid/apply"}, {}, db_file=db_file)
    db = app._connect(db_file)
    try:
        db.execute("UPDATE applications SET status='SUBMISSION_UNCERTAIN' WHERE offer_id='uncertain'")
        db.commit()
    finally:
        db.close()
    monkeypatch.setattr(app, "_browser_session", lambda **_kw: pytest.fail("browser should not launch"))
    with pytest.raises(app.ApplicationError, match="approbation humaine explicite absente"):
        app.resume_approved("uncertain", db_file=db_file, queue_file=queue)


def test_unknown_required_form_answer_pauses_for_human(tmp_path):
    page = _Page()
    page.fields.append(_Field("Do you require visa sponsorship?"))
    cv_path, letter_path = tmp_path / "cv.pdf", tmp_path / "letter.txt"
    cv_path.write_bytes(b"local fake CV")
    letter_path.write_text("local fake letter", encoding="utf-8")
    missing, moved = app._fill_current_page(
        page, {"name": "Alex Exemple", "email": "alex@example.invalid", "cover letter": "Lettre fictive"},
        cv_path, letter_path,
    )
    assert not moved
    assert missing == ["Do you require visa sponsorship?"]
    assert page.fields[-1].value == ""


def test_reviewed_platforms_remain_denied_without_candidate_permission():
    register = yaml.safe_load(app.SITE_CONFIG.read_text(encoding="utf-8"))
    assert register["authorized_sites"] == []
    assert {"Flatchr", "Greenhouse", "Lever", "Ashby", "SmartRecruiters"} <= {
        row["platform"] for row in register["reviewed_platforms"]
    }
    assert all(not row["automation_allowed"] and not row["submission_allowed"]
               for row in register["reviewed_platforms"])
    assert all(row["automation_allowed"] is False and row["submission_allowed"] is False
               for row in register["reviewed_platforms"])
    with pytest.raises(app.ApplicationError, match="Aucune autorisation documentée"):
        app._host_allowed("https://jobs.lever.co/example/123")


def test_unauthorized_site_is_classified_for_manual_application(monkeypatch, tmp_path):
    profile_path, projects_path = _profile_files(tmp_path)
    profile, projects = app.load_profile_knowledge(profile_path, projects_path)
    cv_dir = tmp_path / "cv"
    cv_dir.mkdir()
    (cv_dir / "source.pdf").write_bytes(b"fake source")
    tailored_cv = tmp_path / "tailored.pdf"
    tailored_cv.write_bytes(b"fake tailored CV")
    letter = tmp_path / "letter.txt"
    letter.write_text("Lettre adaptée à l'offre fictive. " * 30, encoding="utf-8")
    queue = tmp_path / "queue.json"
    offer = {"offer_id": "manual-demo", "company": "Entreprise Fictive", "title": "Data Analyst",
             "application_url": "https://jobs.restricted.example/apply", "queue_category": "READY",
             "application_status": "ouverte", "description": "Une offre fictive."}
    queue.write_text(json.dumps({"offers": [offer]}), encoding="utf-8")
    orchestrator_root = tmp_path / "orchestrator"
    orchestrator_root.mkdir()
    (orchestrator_root / "orchestrator_state.json").write_text(json.dumps({"offers": {"manual-demo": {
        "status": "READY_FOR_HUMAN_VALIDATION", "pdf_path": str(tailored_cv),
        "docx_path": str(tmp_path / "tailored.docx"), "cv_control_report": "unused.json"}}}), encoding="utf-8")
    monkeypatch.setattr(app, "_make_letter", lambda *_a, **_k: letter)
    monkeypatch.setattr(app, "_prepared_files", lambda *_a, **_k: {"cv_pdf": str(tailored_cv), "cv_docx": "unused.docx"})
    monkeypatch.setattr(app, "_extract_local_contacts", lambda *_a, **_k: SimpleNamespace(
        name="Alex Exemple", email="alex@example.invalid", phone=None, location="Bordeaux",
        linkedin_url=None, github_url=None))
    monkeypatch.setattr(app, "load_profile_knowledge", lambda *_a, **_k: (profile, projects))
    monkeypatch.setattr(app, "_browser_session", lambda **_kw: pytest.fail("unauthorized browser must not launch"))

    result = app.prepare_assisted_application(
        "manual-demo", db_file=tmp_path / "applications.sqlite3", queue_file=queue,
        profile_file=profile_path, projects_file=projects_path, cv_dir=cv_dir,
        orchestrator_root=orchestrator_root, letter_dir=tmp_path,
    )
    assert result["status"] == "MANUAL_REQUIRED"
    assert result["channel"] == "manual"
    assert result["submitted"] is False
    assert Path(result["documents"]["cover_letter"]).is_file()


def test_unresolved_eligibility_reservations_cannot_reach_approval(monkeypatch, tmp_path):
    profile_path, projects_path = _profile_files(tmp_path)
    cv_dir = tmp_path / "cv"
    cv_dir.mkdir()
    (cv_dir / "source.pdf").write_bytes(b"fictional source CV")
    tailored_cv = tmp_path / "tailored.pdf"
    tailored_docx = tmp_path / "tailored.docx"
    tailored_cv.write_bytes(b"fictional tailored CV")
    tailored_docx.write_bytes(b"fictional tailored DOCX")
    letter = tmp_path / "letter.txt"
    letter.write_text("Lettre fictive adaptée. " * 30, encoding="utf-8")
    offer = {"offer_id": "reserved-demo", "company": "Entreprise Fictive", "title": "Data Analyst",
             "application_url": "https://jobs.example.invalid/apply", "queue_category": "PREPARE_WITH_RESERVATIONS",
             "application_status": "ouverte", "eligibility_status": "potentiellement compatible",
             "eligibility_reasons": ["Niveau demandé à confirmer"]}
    queue = tmp_path / "queue.json"
    queue.write_text(json.dumps({"offers": [offer]}), encoding="utf-8")
    root = tmp_path / "orchestrator"
    root.mkdir()
    (root / "orchestrator_state.json").write_text(json.dumps({"offers": {"reserved-demo": {
        "status": "READY_FOR_HUMAN_VALIDATION", "pdf_path": str(tailored_cv),
        "docx_path": str(tailored_docx), "cv_control_report": "unused.json"}}}), encoding="utf-8")
    profile, projects = app.load_profile_knowledge(profile_path, projects_path)
    monkeypatch.setattr(app, "_make_letter", lambda *_a, **_k: letter)
    monkeypatch.setattr(app, "_prepared_files", lambda *_a, **_k: {
        "cv_pdf": str(tailored_cv), "cv_docx": str(tailored_docx)})
    monkeypatch.setattr(app, "_extract_local_contacts", lambda *_a, **_k: SimpleNamespace(
        name="Alex Exemple", email="alex@example.invalid", phone=None, location="Bordeaux",
        linkedin_url=None, github_url=None))
    monkeypatch.setattr(app, "load_profile_knowledge", lambda *_a, **_k: (profile, projects))
    monkeypatch.setattr(app, "_browser_session", lambda **_kwargs: pytest.fail("eligibility confirmation must block browser work"))

    result = app.prepare_application(
        "reserved-demo", db_file=tmp_path / "applications.sqlite3", queue_file=queue,
        profile_file=profile_path, projects_file=projects_path, cv_dir=cv_dir,
        orchestrator_root=root, letter_dir=tmp_path,
    )
    assert result["status"] == "MANUAL_REQUIRED"
    assert result["submitted"] is False
    assert result["missing_conditions"] == ["Niveau demandé à confirmer"]
    record = app._connect(tmp_path / "applications.sqlite3")
    try:
        row = record.execute("SELECT status,documents_json,missing_info_json FROM applications WHERE offer_id='reserved-demo'").fetchone()
        assert row["status"] == "MANUAL_REQUIRED"
        assert Path(json.loads(row["documents_json"])["cv_pdf"]).is_file()
        assert json.loads(row["missing_info_json"]) == ["Niveau demandé à confirmer"]
    finally:
        record.close()


def test_orchestrator_calls_application_agent_only_when_requested(monkeypatch, tmp_path):
    fit = SimpleNamespace(recommendation="recommander", score=80, mandatory_criteria=[])
    matching_result = SimpleNamespace(fit=fit, skill_assessments=[], skill_corrections=[])
    matching = SimpleNamespace(results=[matching_result], cache_hits=0, api_calls=0)
    cv_report = SimpleNamespace(
        docx_path=str(tmp_path / "candidate.docx"), pdf_path=str(tmp_path / "candidate.pdf"),
        estimated_keyword_coverage_percent=80, covered_keywords=[], missing_keywords=[], notes=[],
        ad_quality_status="ok", keyword_coverage_sufficient=True, personal_data_fidelity=True,
        skill_valuation_ok=True, experience_relevance_ok=True, project_relevance_ok=True,
        document_readability=True,
    )
    item = {"offer_id": "orchestrated-demo", "company": "Fictive", "title": "Data Analyst",
            "application_url": "https://example.invalid/apply", "queue_category": "PREPARE_WITH_RESERVATIONS"}
    form_calls = []
    monkeypatch.setattr(orchestrator, "_load_queue", lambda _path: [item])
    monkeypatch.setattr(orchestrator, "_explicit_incompatibility", lambda _item: [])
    monkeypatch.setattr(orchestrator, "_load_matching", lambda *_args: matching)
    monkeypatch.setattr(orchestrator, "_exact_offer_keywords", lambda *_args: [])
    monkeypatch.setattr(orchestrator, "generate_cv", lambda **_kwargs: cv_report)
    monkeypatch.setattr(app, "initialize_application", lambda offer, docs: offer["offer_id"])
    monkeypatch.setattr(app, "prepare_application", lambda offer_id, **kwargs: (
        form_calls.append((offer_id, kwargs)) or {"status": "WAITING_APPROVAL", "submitted": False}
    ))

    result = orchestrator.run_orchestrator(
        queue_file=tmp_path / "queue.json", silver_file=tmp_path / "offers.parquet",
        output_root=tmp_path / "orchestrator", prepare_forms=True,
    )
    assert len(form_calls) == 1
    assert form_calls[0][0] == "orchestrated-demo"
    assert result["submission_performed"] is False
    assert result["results"][0]["application_form_status"] == "WAITING_APPROVAL"


def test_orchestrator_accepts_only_verified_ready_queue_entries(tmp_path):
    queue = tmp_path / "queue.json"
    queue.write_text(json.dumps({"offers": [
        {"offer_id": "ready", "queue_category": "READY", "application_status": "ouverte",
         "eligibility_status": "compatible", "review_state": "complete"},
        {"offer_id": "invalid-ready", "queue_category": "READY", "application_status": "non vérifiable",
         "eligibility_status": "potentiellement compatible", "review_state": "complete"},
        {"offer_id": "review", "queue_category": "PREPARE_WITH_RESERVATIONS"},
    ]}), encoding="utf-8")
    assert {row["offer_id"] for row in orchestrator._load_queue(queue)} == {"ready", "review"}


def test_orchestrator_does_not_generate_cv_when_matching_does_not_recommend(monkeypatch, tmp_path):
    fit = SimpleNamespace(recommendation="ne pas recommander", score=20, mandatory_criteria=[])
    matching = SimpleNamespace(
        results=[SimpleNamespace(fit=fit, skill_assessments=[], skill_corrections=[])],
        cache_hits=0, api_calls=0,
    )
    item = {"offer_id": "not-recommended", "company": "Fictive", "title": "Data Analyst",
            "application_url": "https://example.invalid/apply", "queue_category": "PREPARE_WITH_RESERVATIONS"}
    monkeypatch.setattr(orchestrator, "_load_queue", lambda _path: [item])
    monkeypatch.setattr(orchestrator, "_explicit_incompatibility", lambda _item: [])
    monkeypatch.setattr(orchestrator, "_load_matching", lambda *_args: matching)
    monkeypatch.setattr(orchestrator, "_exact_offer_keywords", lambda *_args: [])
    monkeypatch.setattr(orchestrator, "generate_cv", lambda **_kwargs: pytest.fail("CV generation should be skipped"))
    result = orchestrator.run_orchestrator(
        queue_file=tmp_path / "queue.json", silver_file=tmp_path / "offers.parquet",
        output_root=tmp_path / "orchestrator",
    )
    assert result["results"][0]["status"] == "NOT_RECOMMENDED"
    state = json.loads((tmp_path / "orchestrator/orchestrator_state.json").read_text())
    assert state["offers"]["not-recommended"]["cv_generated"] is False


def test_orchestrator_prepares_potential_match_with_reservations_locally(monkeypatch, tmp_path):
    fit = SimpleNamespace(recommendation="à examiner", score=75, mandatory_criteria=[],
                          relevant_projects=[])
    matching = SimpleNamespace(
        results=[SimpleNamespace(fit=fit, skill_assessments=[], skill_corrections=[])],
        cache_hits=0, api_calls=0,
    )
    item = {"offer_id": "potential-demo", "company": "Fictive", "title": "Data Analyst",
            "application_url": "https://example.invalid/apply",
            "queue_category": "PREPARE_WITH_RESERVATIONS",
            "reservations": ["Rythme à confirmer"]}
    cv_report = SimpleNamespace(
        docx_path=str(tmp_path / "candidate.docx"), pdf_path=str(tmp_path / "candidate.pdf"),
        estimated_keyword_coverage_percent=80, covered_keywords=[], missing_keywords=[], notes=[],
        ad_quality_status="ok", keyword_coverage_sufficient=True, personal_data_fidelity=True,
        skill_valuation_ok=True, experience_relevance_ok=True, project_relevance_ok=True,
        document_readability=True,
    )
    observed = {}
    monkeypatch.setattr(orchestrator, "_load_queue", lambda _path: [item])
    monkeypatch.setattr(orchestrator, "_explicit_incompatibility", lambda _item: [])
    monkeypatch.setattr(orchestrator, "_load_matching", lambda *_args: matching)
    monkeypatch.setattr(orchestrator, "_exact_offer_keywords", lambda *_args: [])

    def generate(**_kwargs):
        observed["api_key"] = __import__("os").environ.get("GROQ_API_KEY")
        observed["model"] = __import__("os").environ.get("GROQ_MODEL")
        return cv_report

    monkeypatch.setattr(orchestrator, "generate_cv", generate)
    monkeypatch.setattr(app, "initialize_application", lambda offer, docs: offer["offer_id"])
    result = orchestrator.run_orchestrator(
        queue_file=tmp_path / "queue.json", silver_file=tmp_path / "offers.parquet",
        output_root=tmp_path / "orchestrator", local_only=True,
    )
    assert result["results"][0]["status"] == "READY_FOR_HUMAN_VALIDATION"
    assert observed == {"api_key": "", "model": "jobpilot-local-only"}
    state = json.loads((tmp_path / "orchestrator/orchestrator_state.json").read_text())
    assert state["offers"]["potential-demo"]["matching_recommendation"] == "à examiner"
    assert state["offers"]["potential-demo"]["cv_generated"] is True


def test_unknown_availability_and_nonexclusive_master_two_are_reservable(tmp_path):
    queue = tmp_path / "queue.json"
    potential = {"offer_id": "availability-unknown", "title": "Data Analyst",
                 "application_url": "https://example.invalid/apply",
                 "queue_category": "PREPARE_WITH_RESERVATIONS",
                 "application_status": "non vérifiable",
                 "eligibility_status": "potentiellement compatible"}
    master_two = {"offer_id": "master-two", "title": "Data Analyst Apprentice",
                  "company": "Example", "application_url": "https://example.invalid/m2",
                  "location": "Paris, France", "contract_type": "apprentissage",
                  "education_level": "Master 2 / Bac+5", "duration_months": 12,
                  "application_status": "ouverte", "eligibility_status": "potentiellement compatible",
                  "queue_category": "PREPARE_WITH_RESERVATIONS"}
    queue.write_text(json.dumps({"offers": [potential, master_two]}), encoding="utf-8")
    assert app._offer_from_queue("availability-unknown", queue)["application_status"] == "non vérifiable"
    assert app._offer_from_queue("master-two", queue)["education_level"] == "Master 2 / Bac+5"
    master_two_only = {**master_two, "offer_id": "master-two-only",
                       "education_level": "Master 2 requis exclusivement"}
    queue.write_text(json.dumps({"offers": [potential, master_two, master_two_only]}), encoding="utf-8")
    with pytest.raises(app.ApplicationError, match="Master 2"):
        app._offer_from_queue("master-two-only", queue)
    ready = tmp_path / "ready.json"
    ready.write_text(json.dumps({"offers": [{**potential, "queue_category": "READY"}]}), encoding="utf-8")
    with pytest.raises(app.ApplicationError, match="réserves"):
        app._offer_from_queue("availability-unknown", ready)
