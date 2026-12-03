"""Idempotent mobile push and email delivery from the local SQLite outbox."""
from __future__ import annotations

import json
import argparse
import logging
import os
import secrets
import smtplib
import ssl
import time
import urllib.error
import urllib.parse
import urllib.request
from datetime import datetime, timezone
from email.message import EmailMessage
from email.utils import formatdate, parseaddr
from pathlib import Path
from typing import Any, Callable

from dotenv import load_dotenv

from src.agents import application_agent

LOG = logging.getLogger(__name__)
URGENT_EVENTS = {"human_intervention_required", "application_blocked"}
ORDINARY_EVENTS = {"offer_compatible", "offer_potential", "cv_ready", "application_ready",
                   "application_confirmation", "automation_run_summary"}


def _now() -> str:
    return datetime.now(timezone.utc).isoformat()


def _tables(db) -> None:
    db.executescript("""
    CREATE TABLE IF NOT EXISTS mobile_notification_state (
      offer_id TEXT PRIMARY KEY, last_status TEXT NOT NULL, updated_at TEXT NOT NULL
    );
    CREATE TABLE IF NOT EXISTS mobile_notification_dedupe (
      dedupe_key TEXT PRIMARY KEY, notification_id TEXT NOT NULL
    );
    CREATE TABLE IF NOT EXISTS mobile_notification_attempts (
      notification_id TEXT PRIMARY KEY, attempts INTEGER NOT NULL DEFAULT 0,
      last_attempt_at TEXT, last_error_type TEXT
    );
    """)


def enqueue_state_changes(*, db_file: str | Path = application_agent.DB_FILE,
                          orchestrator_file: str | Path | None = None) -> int:
    db = application_agent._connect(db_file)
    try:
        _tables(db)
        orchestrator_offers: dict[str, Any] = {}
        if orchestrator_file is not None:
            try:
                orchestrator_state = json.loads(Path(orchestrator_file).read_text(encoding="utf-8"))
            except (OSError, json.JSONDecodeError):
                orchestrator_state = {}
            value = orchestrator_state.get("offers", {}) if isinstance(orchestrator_state, dict) else {}
            orchestrator_offers = value if isinstance(value, dict) else {}
        rows = db.execute("SELECT offer_id,company,title,status,updated_at,error_type FROM applications").fetchall()
        created = 0
        for row in rows:
            previous = db.execute("SELECT last_status FROM mobile_notification_state WHERE offer_id=?",
                                  (row["offer_id"],)).fetchone()
            if previous and previous["last_status"] == row["status"]:
                continue
            status = row["status"]
            if status == "WAITING_APPROVAL":
                event = "application_ready"
                reason = "Une candidature est prête à valider."
            elif status == "WAITING_HUMAN":
                event = "human_intervention_required"
                latest = db.execute("SELECT reason,intervention_id FROM human_interventions "
                                    "WHERE offer_id=? AND state='OPEN' ORDER BY created_at DESC LIMIT 1",
                                    (row["offer_id"],)).fetchone()
                reason = latest["reason"] if latest else "Une intervention humaine est requise."
            elif status in {"FAILED", "SUBMISSION_UNCERTAIN", "MANUAL_REQUIRED"}:
                event = "application_blocked"
                reason = ("La soumission doit être vérifiée manuellement." if status == "SUBMISSION_UNCERTAIN"
                          else "Le site exige un parcours manuel." if status == "MANUAL_REQUIRED"
                          else "Une erreur bloquante est survenue.")
            elif status in {"SUBMITTED", "SENT_UNVERIFIED"}:
                event = "application_confirmation"
                reason = ("Confirmation explicite observée." if status == "SUBMITTED"
                          else "Le serveur SMTP a accepté le message; sa réception n'est pas vérifiée.")
            else:
                event = ""
                reason = ""
            db.execute("INSERT INTO mobile_notification_state(offer_id,last_status,updated_at) VALUES(?,?,?) "
                       "ON CONFLICT(offer_id) DO UPDATE SET last_status=excluded.last_status,updated_at=excluded.updated_at",
                       (row["offer_id"], status, row["updated_at"]))
            if not event:
                continue
            state_entry = orchestrator_offers.get(row["offer_id"], {})
            matching_score = state_entry.get("matching_score") if isinstance(state_entry, dict) else None
            if event == "human_intervention_required":
                existing_event = db.execute("SELECT notification_id,payload_json FROM notification_outbox WHERE offer_id=? "
                                            "AND event_type=? AND state IN ('PENDING','SENT') LIMIT 1",
                                            (row["offer_id"], event)).fetchone()
                if existing_event:
                    # The application agent creates the intervention outbox row
                    # in its own transaction; enrich its safe display metadata here.
                    try:
                        existing_payload = json.loads(existing_event["payload_json"])
                    except (TypeError, json.JSONDecodeError):
                        existing_payload = {}
                    existing_payload.update({"company": row["company"], "title": row["title"], "status": status})
                    if isinstance(matching_score, (int, float)):
                        existing_payload["matching_score"] = matching_score
                    db.execute("UPDATE notification_outbox SET payload_json=? WHERE notification_id=? AND state='PENDING'",
                               (json.dumps(existing_payload, ensure_ascii=False), existing_event["notification_id"]))
                    continue
            dedupe_key = f"{row['offer_id']}|{status}|{row['updated_at']}"
            notification_id = secrets.token_hex(12)
            cursor = db.execute("INSERT OR IGNORE INTO mobile_notification_dedupe(dedupe_key,notification_id) VALUES(?,?)",
                                (dedupe_key, notification_id))
            if cursor.rowcount != 1:
                continue
            payload = {"offer_id": row["offer_id"], "company": row["company"], "title": row["title"],
                       "status": status, "reason": reason}
            if isinstance(matching_score, (int, float)):
                payload["matching_score"] = matching_score
            db.execute("INSERT INTO notification_outbox(notification_id,offer_id,event_type,payload_json,state,created_at) "
                       "VALUES(?,?,?,?,?,?)", (notification_id, row["offer_id"], event,
                                                 json.dumps(payload, ensure_ascii=False), "PENDING", _now()))
            created += 1
        if orchestrator_file is not None:
            for offer_id, entry in orchestrator_offers.items():
                if not isinstance(entry, dict):
                    continue
                app_row = db.execute("SELECT company,title,status,submitted_at FROM applications WHERE offer_id=?",
                                     (offer_id,)).fetchone()
                if app_row and (app_row["submitted_at"] or app_row["status"] in {
                    "SENT_MANUALLY", "SENT_UNVERIFIED", "SUBMITTED", "SUBMISSION_UNCERTAIN",
                    "RECRUITER_RESPONSE", "INTERVIEW", "REJECTED_BY_EMPLOYER", "DECLINED",
                }):
                    continue
                company = app_row["company"] if app_row else entry.get("company")
                title = app_row["title"] if app_row else entry.get("title")
                state = entry.get("status")
                candidates = []
                if (state in {"MATCHED", "READY_FOR_HUMAN_VALIDATION"}
                        and entry.get("matching_recommendation") == "recommander"):
                    candidates.append(("offer_compatible", "Offre compatible avec le profil."))
                elif (state in {"MATCHED", "REVIEW_REQUIRED", "READY_FOR_HUMAN_VALIDATION"}
                      and entry.get("matching_recommendation") == "à examiner"):
                    candidates.append(("offer_potential", "Offre potentiellement pertinente; réserves à examiner."))
                if state == "READY_FOR_HUMAN_VALIDATION" and entry.get("cv_generated") is True:
                    candidates.append(("cv_ready", "Le CV personnalisé est prêt."))
                if entry.get("application_form_status") == "BLOCKED_OR_FAILED":
                    candidates.append(("application_blocked", "Préparation de candidature interrompue; consulter le tableau."))
                elif state in {"MATCHING_FAILED", "CV_FAILED"}:
                    candidates.append(("application_blocked", "Une erreur importante a interrompu la préparation; consulter le tableau."))
                for event, reason in candidates:
                    key = f"orchestrator|{offer_id}|{event}"
                    notification_id = secrets.token_hex(12)
                    inserted = db.execute("INSERT OR IGNORE INTO mobile_notification_dedupe(dedupe_key,notification_id) VALUES(?,?)",
                                          (key, notification_id))
                    if inserted.rowcount != 1:
                        continue
                    payload = {"offer_id": offer_id, "company": company, "title": title,
                               "matching_score": entry.get("matching_score"), "status": state,
                               "reason": reason}
                    db.execute("INSERT INTO notification_outbox(notification_id,offer_id,event_type,payload_json,state,created_at) "
                               "VALUES(?,?,?,?,?,?)", (notification_id, offer_id, event,
                                                         json.dumps(payload, ensure_ascii=False), "PENDING", _now()))
                    created += 1
        db.commit()
        return created
    finally:
        db.close()


def enqueue_automation_summary(run_id: str, summary: dict[str, Any], *,
                               db_file: str | Path = application_agent.DB_FILE) -> bool:
    """Queue one deduplicated, metadata-only summary for an automatic run."""
    run_id = str(run_id or "").strip()
    if not run_id or len(run_id) > 80:
        return False
    payload = {
        "run_status": str(summary.get("run_status") or "COMPLETE")[:24],
        "new_offers": max(0, int(summary.get("new_offers") or 0)),
        "compatible_offers": max(0, int(summary.get("compatible_offers") or 0)),
        "potential_offers": max(0, int(summary.get("potential_offers") or 0)),
        "prepared_applications": max(0, int(summary.get("prepared_applications") or 0)),
        "auto_sent": max(0, int(summary.get("auto_sent") or 0)),
        "previously_sent_skipped": max(0, int(summary.get("previously_sent_skipped") or 0)),
        "gmail_review_skipped": max(0, int(summary.get("gmail_review_skipped") or 0)),
        "recruiter_responses": max(0, int(summary.get("recruiter_responses") or 0)),
        "gmail_history": {
            "imported": max(0, int((summary.get("gmail_history") or {}).get("imported") or 0)),
            "needs_confirmation": max(0, int((summary.get("gmail_history") or {}).get("needs_confirmation") or 0)),
        },
        "potential_items": [
            {"company": str(item.get("company") or "Entreprise")[:80],
             "title": str(item.get("title") or "Poste")[:120],
             "reservations": str(item.get("reservations") or "Informations à vérifier")[:180]}
            for item in (summary.get("potential_items") or [])[:5] if isinstance(item, dict)
        ],
        "errors": [str(value)[:100] for value in (summary.get("errors") or [])[:5]],
        "interventions": [],
        "note": str(summary.get("note") or "")[:180],
        "next_search": str(summary.get("next_search") or "non planifiée")[:80],
    }
    private_base = _dashboard_link()
    for item in (summary.get("interventions") or [])[:5]:
        if not isinstance(item, dict):
            continue
        link = str(item.get("link") or "")
        payload["interventions"].append({
            "company": str(item.get("company") or "Entreprise")[:80],
            "title": str(item.get("title") or "Poste")[:120],
            "reason": str(item.get("reason") or "Intervention requise")[:120],
            "link": link if private_base and link.startswith(private_base + "/applications/") else "",
        })
    db = application_agent._connect(db_file)
    try:
        _tables(db)
        dedupe_key = f"automation_run_summary|{run_id}"
        notification_id = secrets.token_hex(12)
        cursor = db.execute(
            "INSERT OR IGNORE INTO mobile_notification_dedupe(dedupe_key,notification_id) VALUES(?,?)",
            (dedupe_key, notification_id),
        )
        if cursor.rowcount != 1:
            return False
        db.execute(
            "INSERT INTO notification_outbox(notification_id,offer_id,event_type,payload_json,state,created_at) "
            "VALUES(?,?,?,?,?,?)",
            (notification_id, f"automation-{run_id}", "automation_run_summary",
             json.dumps(payload, ensure_ascii=False), "PENDING", _now()),
        )
        db.commit()
        return True
    finally:
        db.close()


def _smtp_configuration() -> dict[str, Any] | None:
    load_dotenv()
    try:
        port = int(os.getenv("APPLICATION_SMTP_PORT", "587"))
    except ValueError:
        return None
    host = os.getenv("APPLICATION_SMTP_HOST", "").strip()
    username = os.getenv("APPLICATION_SMTP_USERNAME", "").strip()
    password = os.getenv("APPLICATION_SMTP_PASSWORD", "")
    sender = os.getenv("APPLICATION_EMAIL_FROM", "").strip()
    recipient = os.getenv("MOBILE_NOTIFICATION_EMAIL", "").strip()
    _, sender_address = parseaddr(sender)
    _, recipient_address = parseaddr(recipient)
    if (not host or not username or not password or not sender_address or not recipient_address
            or "@" not in sender_address or "@" not in recipient_address or not 1 <= port <= 65535):
        return None
    return {"host": host, "port": port, "username": username, "password": password,
            "sender": sender_address, "recipient": recipient_address}


def _dashboard_link() -> str:
    load_dotenv()
    base = os.getenv("MOBILE_BASE_URL", "").strip().rstrip("/")
    parsed = urllib.parse.urlsplit(base)
    if (parsed.scheme == "https" and parsed.hostname and parsed.hostname.casefold().endswith(".ts.net")
            and parsed.username is None and parsed.password is None and not parsed.query and not parsed.fragment):
        return base
    return ""


def _notification_provider() -> str:
    load_dotenv()
    provider = os.getenv("MOBILE_NOTIFICATION_PROVIDER", "telegram").strip().casefold()
    return provider if provider in {"telegram", "smtp"} else ""


def _telegram_configuration() -> dict[str, str] | None:
    load_dotenv()
    token = os.getenv("MOBILE_TELEGRAM_BOT_TOKEN", "").strip()
    chat_id = os.getenv("MOBILE_TELEGRAM_CHAT_ID", "").strip()
    if not token or not chat_id or any(ch.isspace() for ch in token):
        return None
    return {"token": token, "chat_id": chat_id}


def _telegram_text(payloads: list[dict[str, Any]]) -> str:
    test = len(payloads) == 1 and payloads[0]["event_type"] == "mobile_test"
    lines = ["JobPilot AI — notification de test" if test else "JobPilot AI — mises à jour"]
    labels = {"offer_compatible": "Nouvelle offre compatible",
              "offer_potential": "Nouvelle offre potentiellement pertinente", "cv_ready": "CV prêt",
              "application_ready": "Candidature à approuver", "human_intervention_required": "Intervention requise",
              "application_blocked": "Erreur importante", "application_confirmation": "Candidature confirmée",
              "mobile_test": "Test de notification"}
    for item in payloads:
        payload = item["payload"]
        if item["event_type"] == "automation_run_summary":
            errors = payload.get("errors") or []
            lines.extend((
                f"Bilan de recherche automatique · {payload.get('run_status', 'COMPLETE')}",
                f"Nouvelles offres détectées : {payload.get('new_offers', 0)}",
                f"Nouvelles offres pertinentes : {int(payload.get('compatible_offers', 0)) + int(payload.get('potential_offers', 0))}",
                f"Offres compatibles : {payload.get('compatible_offers', 0)}",
                f"Offres à vérifier : {payload.get('potential_offers', 0)}",
                *(["À examiner :"] + [
                    f"• {item.get('company', 'Entreprise')} — {item.get('title', 'Poste')} · "
                    f"Réserves : {item.get('reservations', 'à confirmer')}"
                    for item in payload.get("potential_items", [])[:5]
                ] if payload.get("potential_items") else []),
                f"Candidatures préparées : {payload.get('prepared_applications', 0)}",
                f"Candidatures envoyées automatiquement et confirmées : {payload.get('auto_sent', 0)}",
                f"Déjà envoyées, ignorées : {payload.get('previously_sent_skipped', 0)}",
                f"Doublons possibles non préparés, à confirmer : {payload.get('gmail_review_skipped', 0)}",
                f"Réponses recruteur détectées : {payload.get('recruiter_responses', 0)}",
                f"Historique Gmail importé : {(payload.get('gmail_history') or {}).get('imported', 0)} confirmation(s), "
                f"{(payload.get('gmail_history') or {}).get('needs_confirmation', 0)} rapprochement(s) à confirmer",
                *( ["Interventions requises :"] + [
                    f"• {item.get('company', 'Entreprise')} — {item.get('title', 'Poste')} : "
                    f"{item.get('reason', 'à traiter')}" + (f" · {item['link']}" if item.get('link') else "")
                    for item in payload.get('interventions', [])[:5]
                ] if payload.get('interventions') else ["Interventions requises : aucune"]),
                *([f"Précision : {payload['note']}"] if payload.get("note") else []),
                "Erreurs : " + ("; ".join(str(value) for value in errors) if errors else "aucune"),
                f"Prochaine recherche : {payload.get('next_search', 'non planifiée')}",
            ))
            continue
        company = str(payload.get("company") or "Entreprise")
        title = str(payload.get("title") or "Poste")
        score = payload.get("matching_score")
        score_text = f" · Compatibilité : {score}/100" if isinstance(score, (int, float)) else ""
        label = labels.get(item["event_type"], "Mise à jour")
        lines.extend((f"{label} · {company} — {title}{score_text}",
                      str(payload.get("reason") or "Consulter le tableau de bord.")))
    link = _dashboard_link()
    lines.append(f"Ouvrir Job Pilot : {link}" if link else "Ouvrir Job Pilot lorsque le téléphone est connecté à Tailscale.")
    # Telegram's sendMessage limit is 4096 characters; keep notifications concise.
    return "\n".join(lines)[:4000]


def _send_telegram(payloads: list[dict[str, Any]], config: dict[str, str], *,
                   opener: Callable[..., Any] = urllib.request.urlopen) -> None:
    url = f"https://api.telegram.org/bot{config['token']}/sendMessage"
    body = urllib.parse.urlencode({"chat_id": config["chat_id"], "text": _telegram_text(payloads),
                                   "disable_web_page_preview": "true"}).encode()
    request = urllib.request.Request(url, data=body, headers={"Content-Type": "application/x-www-form-urlencoded"})
    with opener(request, timeout=20) as response:
        if response.status != 200:
            raise RuntimeError("notification_provider_rejected")
        result = json.loads(response.read().decode("utf-8"))
        if not result.get("ok"):
            raise RuntimeError("notification_provider_rejected")


def _send_email(payloads: list[dict[str, Any]], config: dict[str, Any], *,
                smtp_factory: Callable[..., Any] = smtplib.SMTP) -> None:
    urgent = any(item["event_type"] in URGENT_EVENTS for item in payloads)
    message = EmailMessage()
    message["From"] = config["sender"]
    message["To"] = config["recipient"]
    message["Subject"] = ("JobPilot AI — intervention requise" if urgent else
                          "JobPilot AI — notification de test" if len(payloads) == 1 and
                          payloads[0]["event_type"] == "mobile_test" else
                          f"JobPilot AI — {len(payloads)} mise(s) à jour candidature(s)")
    message["Date"] = formatdate(localtime=False)
    link = _dashboard_link()
    lines = (["Ceci est une notification de test JobPilot AI. Aucun dossier ni candidature n'a été créé.", ""]
             if len(payloads) == 1 and payloads[0]["event_type"] == "mobile_test" else
             ["JobPilot AI a des mises à jour de candidature.", ""])
    for item in payloads:
        payload = item["payload"]
        label = " — ".join(value for value in (str(payload.get("company") or "Entreprise"),
                                               str(payload.get("title") or "Poste")) if value)
        lines.extend((f"• {label} — {payload.get('status', item['event_type'])}",
                      f"  {payload.get('reason', 'Voir le tableau de bord.')}", ""))
    lines.append(f"Consulter le tableau de bord : {link}" if link else
                 "Ouvrir le tableau de bord JobPilot sur le réseau privé Tailscale.")
    message.set_content("\n".join(lines))
    if config["port"] == 465:
        connection = smtplib.SMTP_SSL(config["host"], config["port"], timeout=20,
                                       context=ssl.create_default_context())
    else:
        connection = smtp_factory(config["host"], config["port"], timeout=20)
    with connection:
        if config["port"] != 465:
            connection.starttls(context=ssl.create_default_context())
        connection.login(config["username"], config["password"])
        refused = connection.send_message(message)
        if refused:
            raise smtplib.SMTPRecipientsRefused(refused)


def dispatch_outbox(*, db_file: str | Path = application_agent.DB_FILE,
                    now_epoch: float | None = None, force_regular: bool = False,
                    smtp_factory: Callable[..., Any] = smtplib.SMTP,
                    only_notification_id: str | None = None) -> dict[str, int]:
    provider = _notification_provider()
    telegram_config = _telegram_configuration() if provider == "telegram" else None
    smtp_config = _smtp_configuration() if provider == "smtp" else None
    if not telegram_config and not smtp_config:
        return {"sent": 0, "pending": 0, "configured": 0}
    load_dotenv()
    now = time.time() if now_epoch is None else now_epoch
    try:
        digest_minutes = max(1, min(1440, int(os.getenv("MOBILE_NOTIFICATION_DIGEST_MINUTES", "15"))))
    except ValueError:
        digest_minutes = 15
    cutoff = datetime.fromtimestamp(now - digest_minutes * 60, timezone.utc).isoformat()
    db = application_agent._connect(db_file)
    try:
        _tables(db)
        query = ("SELECT o.notification_id,o.event_type,o.payload_json,o.created_at "
                          "FROM notification_outbox o LEFT JOIN mobile_notification_attempts a "
                          "ON o.notification_id=a.notification_id WHERE o.state='PENDING' "
                          "AND (a.last_attempt_at IS NULL OR a.last_attempt_at<?)")
        params: list[Any] = [datetime.fromtimestamp(now - 300, timezone.utc).isoformat()]
        if only_notification_id:
            query += " AND o.notification_id=?"
            params.append(only_notification_id)
        query += " ORDER BY o.created_at"
        rows = db.execute(query, params).fetchall()
    finally:
        db.close()
    ready: list[dict[str, Any]] = []
    for row in rows:
        try:
            payload = json.loads(row["payload_json"])
        except (TypeError, json.JSONDecodeError):
            payload = {}
        item = {"notification_id": row["notification_id"], "event_type": row["event_type"],
                "payload": payload, "created_at": row["created_at"]}
        if row["event_type"] in URGENT_EVENTS or force_regular or row["created_at"] <= cutoff:
            ready.append(item)
    if not ready:
        return {"sent": 0, "pending": len(rows), "configured": 1}
    try:
        if provider == "telegram":
            _send_telegram(ready, telegram_config or {})
        else:
            _send_email(ready, smtp_config or {}, smtp_factory=smtp_factory)
    except Exception as exc:
        db = application_agent._connect(db_file)
        try:
            for item in ready:
                db.execute("INSERT INTO mobile_notification_attempts(notification_id,attempts,last_attempt_at,last_error_type) "
                           "VALUES(?,1,?,?) ON CONFLICT(notification_id) DO UPDATE SET "
                           "attempts=attempts+1,last_attempt_at=excluded.last_attempt_at,last_error_type=excluded.last_error_type",
                           (item["notification_id"], _now(), type(exc).__name__))
            db.commit()
        finally:
            db.close()
        LOG.warning("mobile_notification_send_failed type=%s count=%s", type(exc).__name__, len(ready))
        return {"sent": 0, "pending": len(rows), "configured": 1}
    db = application_agent._connect(db_file)
    try:
        db.executemany("UPDATE notification_outbox SET state='SENT' WHERE notification_id=? AND state='PENDING'",
                       [(item["notification_id"],) for item in ready])
        db.executemany("INSERT INTO mobile_notification_attempts(notification_id,attempts,last_attempt_at,last_error_type) "
                       "VALUES(?,1,?,NULL) ON CONFLICT(notification_id) DO UPDATE SET "
                       "attempts=attempts+1,last_attempt_at=excluded.last_attempt_at,last_error_type=NULL",
                       [(item["notification_id"], _now()) for item in ready])
        db.commit()
    finally:
        db.close()
    return {"sent": len(ready), "pending": max(0, len(rows) - len(ready)), "configured": 1}


def notification_tick(*, db_file: str | Path = application_agent.DB_FILE,
                      orchestrator_file: str | Path | None = None,
                      force_regular: bool = False,
                      automation_summary: tuple[str, dict[str, Any]] | None = None) -> dict[str, int]:
    enqueued = enqueue_state_changes(db_file=db_file, orchestrator_file=orchestrator_file)
    if automation_summary is not None:
        enqueued += int(enqueue_automation_summary(
            automation_summary[0], automation_summary[1], db_file=db_file,
        ))
    result = dispatch_outbox(db_file=db_file, force_regular=force_regular)
    return {**result, "enqueued": enqueued}


def send_test_notification(*, db_file: str | Path = application_agent.DB_FILE,
                           smtp_factory: Callable[..., Any] = smtplib.SMTP) -> dict[str, int]:
    """Queue and deliver one synthetic message without touching application records."""
    notification_id = secrets.token_hex(12)
    db = application_agent._connect(db_file)
    try:
        db.execute("INSERT INTO notification_outbox(notification_id,offer_id,event_type,payload_json,state,created_at) "
                   "VALUES(?,?,?,?,?,?)", (notification_id, "mobile-notification-test", "mobile_test",
                                             json.dumps({"company": "Test fictif", "title": "Vérification des notifications",
                                                         "status": "TEST", "reason": "Aucun envoi de candidature."}),
                                             "PENDING", _now()))
        db.commit()
    finally:
        db.close()
    return dispatch_outbox(db_file=db_file, force_regular=True, smtp_factory=smtp_factory,
                           only_notification_id=notification_id)


def main() -> int:
    parser = argparse.ArgumentParser(description="Notifications mobiles JobPilot AI")
    parser.add_argument("command", choices=["test"])
    parser.parse_args()
    result = send_test_notification()
    print("Notification de test envoyée." if result["sent"] else
          "Notification non envoyée; vérifiez la configuration locale du canal choisi sans afficher les secrets.")
    return 0 if result["sent"] == 1 else 1


if __name__ == "__main__":
    raise SystemExit(main())
