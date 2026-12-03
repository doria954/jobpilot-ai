import base64
from datetime import datetime, timezone
from email.message import EmailMessage

import pytest

from src.agents import application_agent as app
from src.agents.application_history import import_gmail_history, import_gmail_history_metadata


class _FakeGmail:
    api_root = "https://gmail.example.test/users/me"

    def __init__(self, messages):
        self.messages = messages
        self.fetched = set()

    def _access_token(self):
        return "test-only"

    def _get(self, url, _headers, _params):
        if url.endswith("/messages"):
            return {"messages": [{"id": key} for key in self.messages]}
        message_id = url.rsplit("/", 1)[-1]
        self.fetched.add(message_id)
        return {"id": message_id, "raw": self.messages[message_id]}


def _raw(subject, body, date="Tue, 01 Dec 2026 10:00:00 +0000"):
    message = EmailMessage()
    message["From"] = "recruiting@example.invalid"
    message["To"] = "candidate@example.invalid"
    message["Subject"] = subject
    message["Date"] = date
    message.set_content(body)
    return base64.urlsafe_b64encode(message.as_bytes()).decode().rstrip("=")


def test_auto_apply_is_default_off_and_requires_explicit_activation(tmp_path):
    db_file = tmp_path / "applications.sqlite3"
    assert app.auto_apply_settings(db_file=db_file) == {"enabled": False, "daily_limit": 3}
    with pytest.raises(app.ApplicationError, match="Activation refusée"):
        app.configure_auto_apply(enabled=True, db_file=db_file)
    enabled = app.configure_auto_apply(enabled=True, confirmation="ACTIVER AUTO_APPLY",
                                       daily_limit=2, db_file=db_file)
    assert enabled == {"enabled": True, "daily_limit": 2}
    assert app.configure_auto_apply(enabled=False, db_file=db_file)["enabled"] is False


def test_auto_apply_never_submits_without_registered_site_permission(tmp_path):
    db_file = tmp_path / "applications.sqlite3"
    cv, letter = tmp_path / "cv.pdf", tmp_path / "letter.txt"
    cv.write_bytes(b"cv fixture")
    letter.write_text("letter fixture", encoding="utf-8")
    offer = {"offer_id": "auto-safe", "company": "Example Co", "title": "Data Engineer",
             "application_url": "https://jobs.example.invalid/role", "queue_category": "READY",
             "eligibility_status": "compatible", "application_status": "ouverte",
             "last_verified_at": datetime.now(timezone.utc).isoformat()}
    app.initialize_application(offer, {"cv_pdf": str(cv), "cover_letter": str(letter), "channel": "web"},
                               db_file=db_file)
    db = app._connect(db_file)
    db.execute("UPDATE applications SET status='WAITING_APPROVAL' WHERE offer_id='auto-safe'")
    db.commit()
    db.close()
    app.configure_auto_apply(enabled=True, confirmation="ACTIVER AUTO_APPLY", db_file=db_file)
    site_config = tmp_path / "sites.yaml"
    site_config.write_text("authorized_sites: []\n", encoding="utf-8")
    db = app._connect(db_file)
    db.execute("INSERT INTO gmail_application_history(message_id,company,title,received_at,message_kind,import_state,created_at) "
               "VALUES('old-mail','Example Co','Data Engineer','2026-01-01T10:00:00+00:00','APPLICATION_CONFIRMATION','IMPORTED','2026-01-01')")
    db.commit()
    db.close()
    blockers = app.auto_apply_preflight(offer, "recommander", db_file=db_file, site_config=site_config)
    assert any("Gmail" in blocker for blocker in blockers)

    result = app.auto_apply_offer(offer, "recommander", db_file=db_file, site_config=site_config)

    assert result["status"] == "MANUAL_REQUIRED"
    assert "soumission non autorisée pour le domaine" in result["blockers"]
    db = app._connect(db_file)
    try:
        assert db.execute("SELECT status FROM applications WHERE offer_id='auto-safe'").fetchone()[0] == "WAITING_APPROVAL"
        assert db.execute("SELECT COUNT(*) FROM auto_apply_attempts").fetchone()[0] == 0
    finally:
        db.close()


def test_gmail_history_import_is_idempotent_and_keeps_distinct_roles(tmp_path):
    db_file = tmp_path / "applications.sqlite3"
    messages = {
        "gmail-1": _raw("Your application for Data Engineer at ACME", "Thank you for applying. Reference: JB-1234."),
        "gmail-2": _raw("Your application for Data Analyst at ACME", "We received your application."),
        "gmail-3": _raw("Your application for Data Engineer at ACME", "Application received. Reference: JB-1234."),
    }
    fake = _FakeGmail(messages)
    first = import_gmail_history(db_file=str(db_file), collector=fake)
    second = import_gmail_history(db_file=str(db_file), collector=fake)
    assert first == {"fetched": 3, "imported": 2, "matched": 0, "duplicate_history": 1,
                     "needs_confirmation": 0, "ignored": 0}
    assert second == {"fetched": 3, "imported": 0, "matched": 0, "duplicate_history": 0,
                      "needs_confirmation": 0, "ignored": 0}
    db = app._connect(db_file)
    try:
        rows = db.execute("SELECT company,title,reference_id,import_state FROM gmail_application_history ORDER BY message_id").fetchall()
        assert [(row["company"], row["title"]) for row in rows] == [
            ("ACME", "Data Engineer"), ("ACME", "Data Analyst"), ("ACME", "Data Engineer")]
        assert [row["import_state"] for row in rows] == ["IMPORTED", "IMPORTED", "DUPLICATE_HISTORY"]
        assert all(row["reference_id"] == "JB-1234" for row in rows[::2])
        assert "Thank you for applying" not in str([dict(row) for row in rows])
        certain = app._same_gmail_history_role(db, "ACME", "Data Engineer")
        uncertain = app._same_gmail_history_role(db, "ACME", "Data Product Owner")
        assert certain and certain["certain"] is True
        assert uncertain and uncertain["certain"] is False
    finally:
        db.close()


def test_metadata_import_keeps_uncertain_records_pending_and_does_not_claim_full_sync(tmp_path):
    db_file = tmp_path / "applications.sqlite3"
    result = import_gmail_history_metadata([
        {"message_id": "connector-1", "company": "Example", "title": "Data Analyst",
         "received_at": "2026-12-01T10:00:00+00:00", "message_kind": "APPLICATION_CONFIRMATION"},
        {"message_id": "connector-2", "company": None, "title": "Data Engineer",
         "received_at": "2026-12-02T10:00:00+00:00", "message_kind": "APPLICATION_CONFIRMATION"},
    ], db_file=str(db_file))
    assert result["imported"] == 1
    assert result["needs_confirmation"] == 1
    db = app._connect(db_file)
    try:
        states = dict(db.execute("SELECT message_id,import_state FROM gmail_application_history"))
        assert states == {"connector-1": "IMPORTED", "connector-2": "NEEDS_CONFIRMATION"}
        assert db.execute("SELECT 1 FROM application_runtime_settings WHERE setting_key='gmail_history_last_sync'").fetchone() is None
    finally:
        db.close()
