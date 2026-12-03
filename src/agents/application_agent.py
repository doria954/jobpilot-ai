"""Human-approved, resumable application workflow. Automation is deny-by-default."""
from __future__ import annotations

import argparse
import fcntl
import hashlib
import json
import logging
import os
import re
import secrets
import shutil
import smtplib
import sqlite3
import ssl
import sys
import time
import unicodedata
from contextlib import contextmanager
from datetime import datetime, timedelta, timezone
from email.message import EmailMessage
from email.parser import BytesParser
from email.policy import default as email_policy
from email.utils import formatdate, make_msgid, parseaddr
from functools import wraps
from pathlib import Path
from typing import Any, Literal
from urllib.parse import parse_qs, urlsplit
from zoneinfo import ZoneInfo

import requests
import yaml
from dotenv import load_dotenv
from pydantic import Field, ValidationError

from src.agents.cv_generator import (
    CVControlReport, CVGenerationError, _detect_offer_language, _extract_local_contacts,
    _localized_text,
)
from src.agents.matching import (
    LocalProfile, MatchingCache, MatchingSetupError, QuotaExceededError,
    StrictModel, _groq_remaining_quota, _safe_groq_error_detail,
    load_profile_knowledge,
)

LOG = logging.getLogger(__name__)
EMAIL_RE = re.compile(r"(?<![\w.+-])[\w.+-]+@[\w.-]+\.[A-Za-z]{2,}(?![\w-])")
EMAIL_APPLICATION_VERB_RE = re.compile(
    r"\b(?:send|submit|email|apply|envoy(?:ez|er)|adress(?:er|ez)|transmett(?:re|ez)|postul(?:er|ez))\b",
    re.I,
)
EMAIL_APPLICATION_OBJECT_RE = re.compile(
    r"\b(?:application|candidature|candidatures|cv|résumé|resume|dossier)\b", re.I
)
EMAIL_APPLICATION_NEGATION_RE = re.compile(r"\b(?:do not|don't|ne pas|n'envoyez pas|no applications?)\b", re.I)
DB_FILE = Path("data/applications/applications.sqlite3")
PROJECT_ROOT = Path(__file__).resolve().parents[2]
SITE_CONFIG = Path("config/application_sites.yaml")
CV_DIR = Path("documents/cv")
PROFILE_FILE = Path("documents/profile/profile.yaml")
PROJECTS_FILE = Path("documents/profile/projects.yaml")
QUEUE_FILE = Path("data/exports/matching_cv_queue.json")
ORCHESTRATOR_ROOT = Path("data/exports/orchestrator")


class ApplicationError(RuntimeError):
    """Safe, user-actionable application workflow error."""


class LetterDraft(StrictModel):
    language: Literal["fr", "en"]
    body: str = Field(min_length=500, max_length=4000)
    source_facts: list[str] = Field(min_length=3, max_length=12)


class SiteAuthorization(StrictModel):
    domain: str
    automation_allowed: bool = False
    evidence_url: str | None = None
    evidence_note: str | None = None
    submission_allowed: bool = False
    remote_intervention_allowed: bool = False


def _now() -> str:
    return datetime.now(timezone.utc).isoformat()


def _private_dir(path: Path) -> None:
    path.mkdir(parents=True, exist_ok=True, mode=0o700)
    try:
        path.chmod(0o700)
    except OSError:
        pass


def resolve_db_path(path: str | Path = DB_FILE) -> Path:
    db_path = Path(path)
    return (PROJECT_ROOT / db_path).resolve() if not db_path.is_absolute() else db_path.resolve()


def _connect(path: str | Path = DB_FILE) -> sqlite3.Connection:
    db_path = resolve_db_path(path)
    _private_dir(db_path.parent)
    db = sqlite3.connect(db_path, timeout=15)
    db.row_factory = sqlite3.Row
    db.execute("PRAGMA journal_mode=WAL")
    db.executescript("""
    CREATE TABLE IF NOT EXISTS applications (
      offer_id TEXT PRIMARY KEY, company TEXT, title TEXT, application_url TEXT NOT NULL,
      canonical_url TEXT NOT NULL UNIQUE, status TEXT NOT NULL,
      documents_json TEXT NOT NULL DEFAULT '{}', missing_info_json TEXT NOT NULL DEFAULT '[]',
      form_state_json TEXT NOT NULL DEFAULT '{}', prepared_at TEXT, approved_at TEXT,
      approved_by TEXT, submitted_at TEXT, receipt_evidence TEXT, verification_status TEXT,
      verification_evidence TEXT, error_type TEXT, error_message TEXT,
      attempt_count INTEGER NOT NULL DEFAULT 0, attempt_log_json TEXT NOT NULL DEFAULT '[]',
      updated_at TEXT NOT NULL
    );
    CREATE TABLE IF NOT EXISTS human_interventions (
      intervention_id TEXT PRIMARY KEY, offer_id TEXT NOT NULL, reason TEXT NOT NULL,
      missing_fields_json TEXT NOT NULL DEFAULT '[]', state TEXT NOT NULL DEFAULT 'OPEN',
      created_at TEXT NOT NULL, expires_at TEXT NOT NULL, token_hash TEXT,
      FOREIGN KEY(offer_id) REFERENCES applications(offer_id)
    );
    CREATE TABLE IF NOT EXISTS notification_outbox (
      notification_id TEXT PRIMARY KEY, offer_id TEXT NOT NULL, intervention_id TEXT,
      event_type TEXT NOT NULL, payload_json TEXT NOT NULL, state TEXT NOT NULL DEFAULT 'PENDING',
      created_at TEXT NOT NULL
    );
    CREATE TABLE IF NOT EXISTS application_checkpoints (
      checkpoint_id INTEGER PRIMARY KEY AUTOINCREMENT, offer_id TEXT NOT NULL,
      phase TEXT NOT NULL, state_json TEXT NOT NULL, created_at TEXT NOT NULL,
      FOREIGN KEY(offer_id) REFERENCES applications(offer_id)
    );
    CREATE TABLE IF NOT EXISTS application_answers (
      offer_id TEXT PRIMARY KEY, answers_json TEXT NOT NULL,
      updated_at TEXT NOT NULL,
      FOREIGN KEY(offer_id) REFERENCES applications(offer_id)
    );
    CREATE TABLE IF NOT EXISTS application_events (
      event_id TEXT PRIMARY KEY, offer_id TEXT NOT NULL, event_type TEXT NOT NULL,
      note TEXT NOT NULL DEFAULT '', created_at TEXT NOT NULL,
      FOREIGN KEY(offer_id) REFERENCES applications(offer_id)
    );
    CREATE TABLE IF NOT EXISTS application_form_questions (
      question_id INTEGER PRIMARY KEY AUTOINCREMENT, offer_id TEXT NOT NULL,
      question_key TEXT NOT NULL, question_text TEXT NOT NULL, created_at TEXT NOT NULL,
      UNIQUE(offer_id, question_key),
      FOREIGN KEY(offer_id) REFERENCES applications(offer_id)
    );
    CREATE TABLE IF NOT EXISTS application_runtime_settings (
      setting_key TEXT PRIMARY KEY, setting_value TEXT NOT NULL, updated_at TEXT NOT NULL
    );
    CREATE TABLE IF NOT EXISTS auto_apply_attempts (
      attempt_id TEXT PRIMARY KEY, offer_id TEXT NOT NULL, attempted_at TEXT NOT NULL,
      outcome TEXT NOT NULL, UNIQUE(offer_id, attempted_at)
    );
    CREATE TABLE IF NOT EXISTS gmail_application_history (
      message_id TEXT PRIMARY KEY, company TEXT, title TEXT, received_at TEXT,
      reference_id TEXT, official_url TEXT, message_kind TEXT NOT NULL,
      import_state TEXT NOT NULL, matched_offer_id TEXT, match_reason TEXT,
      created_at TEXT NOT NULL
    );
    """)
    db.execute("INSERT OR IGNORE INTO application_runtime_settings(setting_key,setting_value,updated_at) VALUES('auto_apply_enabled','false',?)", (_now(),))
    db.execute("INSERT OR IGNORE INTO application_runtime_settings(setting_key,setting_value,updated_at) VALUES('auto_apply_daily_limit','3',?)", (_now(),))
    db.commit()
    try:
        db_path.chmod(0o600)
    except OSError:
        pass
    return db


def auto_apply_settings(*, db_file: str | Path = DB_FILE) -> dict[str, Any]:
    db = _connect(db_file)
    try:
        values = {row["setting_key"]: row["setting_value"] for row in db.execute(
            "SELECT setting_key,setting_value FROM application_runtime_settings")}
        return {"enabled": values.get("auto_apply_enabled") == "true",
                "daily_limit": max(1, min(20, int(values.get("auto_apply_daily_limit", "3"))))}
    finally:
        db.close()


def gmail_history_sync_status(*, db_file: str | Path = DB_FILE) -> dict[str, Any]:
    db = _connect(db_file)
    try:
        row = db.execute("SELECT setting_value FROM application_runtime_settings WHERE setting_key='gmail_history_last_sync'").fetchone()
        if not row:
            return {"last_sync": None, "recent": False}
        value = datetime.fromisoformat(row[0])
        if value.tzinfo is None:
            value = value.replace(tzinfo=timezone.utc)
        return {"last_sync": value.isoformat(),
                "recent": datetime.now(timezone.utc) - value.astimezone(timezone.utc) <= timedelta(hours=24)}
    except (TypeError, ValueError):
        return {"last_sync": None, "recent": False}
    finally:
        db.close()


def configure_auto_apply(*, enabled: bool, daily_limit: int = 3,
                         confirmation: str | None = None, db_file: str | Path = DB_FILE) -> dict[str, Any]:
    """Change the global switch. Enabling requires an explicit confirmation phrase."""
    if not 1 <= int(daily_limit) <= 20:
        raise ApplicationError("La limite quotidienne doit être comprise entre 1 et 20.")
    if enabled and confirmation != "ACTIVER AUTO_APPLY":
        raise ApplicationError("Activation refusée: confirmez explicitement avec « ACTIVER AUTO_APPLY ».")
    db = _connect(db_file)
    try:
        now = _now()
        db.execute("INSERT INTO application_runtime_settings VALUES('auto_apply_enabled',?,?) "
                   "ON CONFLICT(setting_key) DO UPDATE SET setting_value=excluded.setting_value,updated_at=excluded.updated_at",
                   ("true" if enabled else "false", now))
        db.execute("INSERT INTO application_runtime_settings VALUES('auto_apply_daily_limit',?,?) "
                   "ON CONFLICT(setting_key) DO UPDATE SET setting_value=excluded.setting_value,updated_at=excluded.updated_at",
                   (str(int(daily_limit)), now))
        db.commit()
    finally:
        db.close()
    return auto_apply_settings(db_file=db_file)


_AUTO_HUMAN_RE = re.compile(
    r"legal|declar|signature|signatur|consent|agree|accept|terms|condition|right to work|"
    r"work authorization|sponsorship|criminal|disability|salary|remuneration|notice period|"
    r"contract|relocat|mobilit|visa|permis de travail|autorisation|droit au travail|"
    r"gender|race|ethnic|veteran|age|nationality|citizenship|religion|marital|sexual orientation|"
    r"personal|demographic|background check|privacy|permission|consentement|signature|condition|"
    r"rémunération|salaire|handicap|casier|déclaration|nationalité|citoyenneté|religion|âge|genre",
    re.I,
)


def auto_apply_preflight(offer: dict[str, Any], recommendation: str, *, db_file: str | Path = DB_FILE,
                         site_config: str | Path = SITE_CONFIG) -> list[str]:
    """Return blockers for autonomous submission; empty means all known gates passed."""
    settings = auto_apply_settings(db_file=db_file)
    blockers: list[str] = []
    if not settings["enabled"]:
        blockers.append("AUTO_APPLY désactivé")
    if recommendation != "recommander":
        blockers.append("matching ne recommande pas explicitement l'offre")
    if offer.get("queue_category") != "READY" or offer.get("eligibility_status") != "compatible":
        blockers.append("offre non classée READY et compatible")
    if offer.get("application_status") != "ouverte":
        blockers.append("ouverture non confirmée")
    verified_at = offer.get("last_verified_at")
    try:
        verified = datetime.fromisoformat(str(verified_at).replace("Z", "+00:00"))
        if verified.tzinfo is None:
            verified = verified.replace(tzinfo=timezone.utc)
        if datetime.now(timezone.utc) - verified.astimezone(timezone.utc) > timedelta(hours=24):
            blockers.append("vérification de disponibilité datant de plus de 24 h")
    except (TypeError, ValueError):
        blockers.append("date de vérification de disponibilité absente ou invalide")
    if not str(offer.get("company") or "").strip():
        blockers.append("entreprise non identifiée")
    if offer.get("reservations") or offer.get("eligibility_reasons"):
        blockers.append("réserves d'éligibilité présentes")
    try:
        _host_allowed(str(offer.get("application_url") or ""), site_config, require_submission=True)
    except (ApplicationError, ValueError, TypeError):
        blockers.append("soumission non autorisée pour le domaine")
    db = _connect(db_file)
    try:
        row = db.execute("SELECT status,missing_info_json,documents_json FROM applications WHERE offer_id=?",
                         (str(offer.get("offer_id") or ""),)).fetchone()
        if not row or row["status"] != "WAITING_APPROVAL":
            blockers.append("dossier préparé et vérifiable absent")
        else:
            if json.loads(row["missing_info_json"] or "[]"):
                blockers.append("réponses ou informations obligatoires manquantes")
            docs = json.loads(row["documents_json"] or "{}")
            if docs.get("channel") != "web":
                blockers.append("canal de soumission web autorisé absent")
            for key in ("cv_pdf", "cover_letter"):
                raw = docs.get(key)
                if not raw or not Path(raw).is_file():
                    blockers.append("documents personnalisés absents")
                    break
            questions = [r[0] for r in db.execute(
                "SELECT question_text FROM application_form_questions WHERE offer_id=?", (str(offer.get("offer_id") or ""),))]
            if any(_AUTO_HUMAN_RE.search(question) for question in questions):
                blockers.append("question juridique, contractuelle ou personnelle à valider")
        if row and _same_previously_sent_role(db, str(offer.get("company") or ""),
                                               str(offer.get("title") or "")):
            prior = _same_previously_sent_role(db, str(offer.get("company") or ""), str(offer.get("title") or ""))
            if prior and prior["offer_id"] != str(offer.get("offer_id") or ""):
                blockers.append("candidature antérieure au même poste détectée")
        gmail_prior = _same_gmail_history_role(db, str(offer.get("company") or ""),
                                               str(offer.get("title") or ""))
        if gmail_prior:
            blockers.append("candidature antérieure ou doublon possible détecté dans Gmail; confirmation humaine requise")
        attempted = db.execute("SELECT 1 FROM auto_apply_attempts WHERE offer_id=? LIMIT 1",
                               (str(offer.get("offer_id") or ""),)).fetchone()
        if attempted:
            blockers.append("tentative antérieure; état à vérifier avant toute reprise")
        sync = db.execute("SELECT setting_value FROM application_runtime_settings WHERE setting_key='gmail_history_last_sync'").fetchone()
        try:
            synced_at = datetime.fromisoformat(sync[0]) if sync else None
            if not synced_at or datetime.now(timezone.utc) - synced_at.astimezone(timezone.utc) > timedelta(hours=24):
                blockers.append("historique Gmail non synchronisé depuis moins de 24 h")
        except (TypeError, ValueError):
            blockers.append("horodatage de synchronisation Gmail invalide")
        today = datetime.now(ZoneInfo("Europe/Paris")).date().isoformat()
        count = db.execute("SELECT COUNT(*) FROM auto_apply_attempts WHERE substr(attempted_at,1,10)=?",
                           (today,)).fetchone()[0]
        if count >= settings["daily_limit"]:
            blockers.append("limite quotidienne d'envois atteinte")
    finally:
        db.close()
    return list(dict.fromkeys(blockers))


def _table_exists(db: sqlite3.Connection, name: str) -> bool:
    return bool(db.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name=?", (name,)).fetchone())


def auto_apply_offer(offer: dict[str, Any], recommendation: str, *, db_file: str | Path = DB_FILE,
                     site_config: str | Path = SITE_CONFIG, queue_file: str | Path = QUEUE_FILE) -> dict[str, Any]:
    """Use global authorization only after strict preflight; never retries a recorded attempt."""
    blockers = auto_apply_preflight(offer, recommendation, db_file=db_file, site_config=site_config)
    if blockers:
        return {"offer_id": offer.get("offer_id"), "status": "MANUAL_REQUIRED", "blockers": blockers,
                "submitted": False}
    offer_id = str(offer["offer_id"])
    db = _connect(db_file)
    try:
        db.execute("BEGIN IMMEDIATE")
        blockers = auto_apply_preflight(offer, recommendation, db_file=db_file, site_config=site_config)
        if blockers:
            db.rollback()
            return {"offer_id": offer_id, "status": "MANUAL_REQUIRED", "blockers": blockers,
                    "submitted": False}
        now = datetime.now(ZoneInfo("Europe/Paris")).isoformat()
        settings = auto_apply_settings(db_file=db_file)
        count = db.execute("SELECT COUNT(*) FROM auto_apply_attempts WHERE substr(attempted_at,1,10)=?",
                           (datetime.now(ZoneInfo("Europe/Paris")).date().isoformat(),)).fetchone()[0]
        if count >= settings["daily_limit"]:
            db.rollback()
            return {"offer_id": offer_id, "status": "MANUAL_REQUIRED",
                    "blockers": ["limite quotidienne d'envois atteinte"], "submitted": False}
        db.execute("INSERT INTO auto_apply_attempts(attempt_id,offer_id,attempted_at,outcome) VALUES(?,?,?,'STARTED')",
                   (secrets.token_hex(12), offer_id, now))
        updated = db.execute("UPDATE applications SET status='APPROVED',approved_at=?,approved_by='auto-apply',updated_at=? "
                             "WHERE offer_id=? AND status='WAITING_APPROVAL'", (now, now, offer_id))
        if updated.rowcount != 1:
            db.rollback()
            return {"offer_id": offer_id, "status": "TECHNICAL_FAILURE", "submitted": False}
        db.commit()
    finally:
        db.close()
    try:
        result = resume_approved(offer_id, db_file=db_file, site_config=site_config, queue_file=queue_file)
    except Exception:
        result = {"offer_id": offer_id, "status": "TECHNICAL_FAILURE", "submitted": False}
    db = _connect(db_file)
    try:
        db.execute("UPDATE auto_apply_attempts SET outcome=? WHERE offer_id=? AND outcome='STARTED'",
                   (str(result.get("status") or "TECHNICAL_FAILURE"), offer_id))
        db.commit()
    finally:
        db.close()
    return result


def _canonical_url(url: str, *, local_test: bool = False) -> str:
    parsed = urlsplit(url.strip())
    if parsed.username is not None or parsed.password is not None:
        raise ApplicationError("Le lien de candidature ne doit pas contenir d'identifiants.")
    loopback_http = local_test and parsed.scheme == "http" and parsed.hostname in {"127.0.0.1", "localhost"}
    if (parsed.scheme != "https" and not loopback_http) or not parsed.hostname:
        raise ApplicationError("Le lien de candidature doit être une URL HTTPS officielle.")
    hostname = parsed.hostname.casefold()
    # HelloWork's job alerts wrap the real listing in a short-lived tracker URL.
    # Dropping its query used to collapse every listing to /redirect and caused
    # unrelated applications to be rejected as duplicates.
    if hostname == "r.holeest.com" and parsed.path.rstrip("/") == "/redirect":
        target = parse_qs(parsed.query).get("from", [""])[0]
        target_parts = urlsplit(target)
        if target_parts.scheme == "https" and target_parts.hostname == "www.hellowork.com":
            parsed = target_parts
            hostname = parsed.hostname.casefold()
    authority = f"[{hostname}]" if ":" in hostname else hostname
    if parsed.port:
        authority += f":{parsed.port}"
    return f"{parsed.scheme}://{authority}{parsed.path.rstrip('/') or '/'}"


def _same_previously_sent_role(db: sqlite3.Connection, company: str, title: str) -> sqlite3.Row | None:
    def tokens(value: str) -> set[str]:
        ignored = {"alternance", "alternant", "apprentissage", "apprentice", "apprenticeship",
                   "stage", "stagiaire", "intern", "internship", "h", "f", "m", "nb",
                   "group", "groupe", "france", "nord", "sud", "est", "ouest", "sas", "sa", "sarl",
                   "assistant", "neural", "real", "time", "graphics", "r", "d", "for", "and", "the"}
        return {part for part in _normalize_field_name(value).split() if part not in ignored}

    company_tokens, title_tokens = tokens(company), tokens(title)
    if not company_tokens or not title_tokens:
        return None
    rows = db.execute(
        "SELECT offer_id,company,title,status FROM applications WHERE status IN "
        "('SENT_MANUALLY','SENT_UNVERIFIED','SUBMITTED','SUBMISSION_UNCERTAIN',"
        "'RECRUITER_RESPONSE','INTERVIEW','REJECTED_BY_EMPLOYER','DECLINED')"
    ).fetchall()
    for row in rows:
        prior_company = tokens(str(row["company"] or ""))
        prior_title = tokens(str(row["title"] or ""))
        company_overlap = len(company_tokens & prior_company) / max(1, min(len(company_tokens), len(prior_company)))
        title_overlap = len(title_tokens & prior_title) / max(1, min(len(title_tokens), len(prior_title)))
        if company_overlap >= 0.8 and title_overlap >= 0.65:
            return row
    return None


def _same_gmail_history_role(db: sqlite3.Connection, company: str, title: str) -> dict[str, Any] | None:
    """Find certain or uncertain prior applications imported from Gmail, without merging distinct roles."""
    if not _table_exists(db, "gmail_application_history"):
        return None
    company_tokens = set(_normalize_field_name(company).split())
    title_tokens = set(_normalize_field_name(title).split())
    best: dict[str, Any] | None = None
    for row in db.execute("SELECT message_id,company,title,reference_id,import_state FROM gmail_application_history "
                          "WHERE message_kind='APPLICATION_CONFIRMATION' "
                          "AND import_state!='DISTINCT_ROLE_CONFIRMED'"):
        if row["import_state"] == "CONFIRMED_PREVIOUSLY_SENT":
            return {"message_id": row["message_id"], "company": row["company"], "title": row["title"],
                    "certain": True, "reason": "Candidature antérieure confirmée par la candidate"}
        prior_company = set(_normalize_field_name(str(row["company"] or "")).split())
        company_overlap = len(company_tokens & prior_company) / max(1, min(len(company_tokens), len(prior_company)))
        if not company_tokens or not prior_company or company_overlap < 0.8:
            continue
        prior_title = set(_normalize_field_name(str(row["title"] or "")).split())
        if not title_tokens or not prior_title:
            return {"message_id": row["message_id"], "company": row["company"], "title": row["title"], "certain": False,
                    "reason": "Confirmation Gmail incomplète à rapprocher"}
        title_overlap = len(title_tokens & prior_title) / max(1, min(len(title_tokens), len(prior_title)))
        if title_overlap >= 0.65:
            return {"message_id": row["message_id"], "company": row["company"], "title": row["title"], "certain": True,
                    "reason": "Confirmation Gmail pour le même poste"}
        if title_overlap >= 0.4:
            best = {"message_id": row["message_id"], "company": row["company"], "title": row["title"], "certain": False,
                    "reason": "Intitulés proches dans la même entreprise; confirmer le poste distinct"}
    return best


def _host_allowed(url: str, config_file: str | Path = SITE_CONFIG, *, local_test: bool = False,
                  require_submission: bool = False) -> SiteAuthorization:
    parsed = urlsplit(url)
    if local_test and parsed.hostname in {"127.0.0.1", "localhost"}:
        return SiteAuthorization(domain=parsed.hostname, automation_allowed=True,
                                 evidence_note="Formulaire fictif loopback uniquement", submission_allowed=True)
    host = (parsed.hostname or "").casefold()
    try:
        data = yaml.safe_load(Path(config_file).read_text(encoding="utf-8")) or {}
    except (OSError, yaml.YAMLError) as exc:
        raise ApplicationError(f"Configuration d'autorisation illisible ({type(exc).__name__}).") from exc
    for raw in data.get("authorized_sites", []):
        try:
            site = SiteAuthorization.model_validate(raw)
        except ValidationError:
            continue
        domain = site.domain.casefold().removeprefix("www.")
        if host == domain or host.endswith("." + domain):
            if not site.automation_allowed or not (site.evidence_url or site.evidence_note):
                break
            if require_submission and not site.submission_allowed:
                raise ApplicationError("Le registre autorise le remplissage, pas la soumission du site.")
            return site
    raise ApplicationError(f"Aucune autorisation documentée pour automatiser {host}; site laissé intact.")


def initialize_application(offer: dict[str, Any], documents: dict[str, str], *, db_file: str | Path = DB_FILE,
                           local_test: bool = False) -> str:
    offer_id, url = str(offer.get("offer_id") or "").strip(), str(offer.get("application_url") or "").strip()
    if not offer_id or not offer.get("title") or not url:
        raise ApplicationError("Offre incomplète: identifiant, intitulé et lien direct requis.")
    if local_test and urlsplit(url).hostname not in {"127.0.0.1", "localhost"}:
        raise ApplicationError("Le mode local-test accepte uniquement une URL loopback.")
    canonical = _canonical_url(url, local_test=local_test)
    db = _connect(db_file)
    try:
        found = db.execute("SELECT offer_id FROM applications WHERE offer_id=? OR canonical_url=?",
                           (offer_id, canonical)).fetchone()
        if found:
            if found["offer_id"] != offer_id:
                raise ApplicationError(f"Doublon de candidature déjà enregistré sous {found['offer_id']}.")
            # The orchestrator may revisit a completed offer. Preserve its
            # approval, channel, tailored letter, and terminal submission state.
            db.execute("UPDATE applications SET documents_json=?,updated_at=? WHERE offer_id=? AND status='PENDING'",
                       (json.dumps(documents), _now(), offer_id))
        else:
            prior_sent = _same_previously_sent_role(db, str(offer.get("company") or ""), str(offer["title"]))
            if prior_sent:
                raise ApplicationError(
                    f"Poste déjà envoyé ou suivi sous une annonce proche ({prior_sent['company']} — {prior_sent['title']}); "
                    "nouveau dossier bloqué."
                )
            gmail_prior = _same_gmail_history_role(db, str(offer.get("company") or ""), str(offer["title"]))
            if gmail_prior:
                qualifier = "candidature antérieure détectée" if gmail_prior["certain"] else "doublon à confirmer"
                raise ApplicationError(
                    f"{qualifier} dans l'historique Gmail ({gmail_prior.get('company')} — "
                    f"{gmail_prior.get('title') or 'intitulé incomplet'}); préparation bloquée jusqu'au rapprochement humain."
                )
            db.execute("INSERT INTO applications(offer_id,company,title,application_url,canonical_url,status,documents_json,updated_at) VALUES(?,?,?,?,?,?,?,?)",
                       (offer_id, offer.get("company"), offer["title"], url, canonical, "PENDING",
                        json.dumps(documents, ensure_ascii=False), _now()))
        db.commit()
    finally:
        db.close()
    return offer_id


def _safe_error(exc: Exception) -> tuple[str, str]:
    return type(exc).__name__, "Détail masqué pour protéger les réponses et données personnelles."


def _update(db: sqlite3.Connection, offer_id: str, **fields: Any) -> None:
    fields["updated_at"] = _now()
    row = db.execute("SELECT attempt_count FROM applications WHERE offer_id=?", (offer_id,)).fetchone()
    fields["attempt_count"] = (row[0] if row else 0) + 1
    old = db.execute("SELECT attempt_log_json FROM applications WHERE offer_id=?", (offer_id,)).fetchone()
    try:
        attempts = json.loads(old[0]) if old else []
    except (TypeError, json.JSONDecodeError):
        attempts = []
    attempts.append({"at": _now(), "status": fields.get("status")})
    fields["attempt_log_json"] = json.dumps(attempts[-100:])
    assignments = ",".join(f"{key}=?" for key in fields)
    db.execute(f"UPDATE applications SET {assignments} WHERE offer_id=?", (*fields.values(), offer_id))
    db.commit()


def _checkpoint(db: sqlite3.Connection, offer_id: str, phase: str, **state: Any) -> None:
    """Persist only resumable workflow metadata; never form values or page contents."""
    db.execute("INSERT INTO application_checkpoints(offer_id,phase,state_json,created_at) VALUES(?,?,?,?)",
               (offer_id, phase, json.dumps(state, ensure_ascii=False), _now()))
    db.execute("UPDATE applications SET form_state_json=?,updated_at=? WHERE offer_id=?",
               (json.dumps({"phase": phase, **state}, ensure_ascii=False), _now(), offer_id))
    db.commit()


def get_application_answers(offer_id: str, *, db_file: str | Path = DB_FILE) -> dict[str, str]:
    db = _connect(db_file)
    try:
        row = db.execute("SELECT answers_json FROM application_answers WHERE offer_id=?", (offer_id,)).fetchone()
        return json.loads(row[0]) if row else {}
    finally:
        db.close()


def replace_application_answers(offer_id: str, answers: dict[str, str], *,
                                db_file: str | Path = DB_FILE) -> bool:
    """Save reviewed local answers; invalidate a prior approval when content changes."""
    if len(answers) > 80 or any(not isinstance(key, str) or not key.strip() or len(key) > 240
                                or not isinstance(value, str) or len(value) > 5000
                                for key, value in answers.items()):
        raise ApplicationError("Réponses invalides ou trop volumineuses.")
    db = _connect(db_file)
    try:
        db.execute("BEGIN IMMEDIATE")
        row = db.execute("SELECT status,documents_json FROM applications WHERE offer_id=?", (offer_id,)).fetchone()
        if not row or row["status"] not in {"WAITING_APPROVAL", "APPROVED", "WAITING_HUMAN", "MANUAL_REQUIRED"}:
            raise ApplicationError("Les réponses ne peuvent pas être modifiées dans cet état.")
        if json.loads(row["documents_json"] or "{}").get("channel") == "email":
            raise ApplicationError("Le message e-mail doit être modifié dans son brouillon avant une nouvelle préparation.")
        previous = db.execute("SELECT answers_json FROM application_answers WHERE offer_id=?", (offer_id,)).fetchone()
        previous_answers = json.loads(previous[0]) if previous else {}
        if previous_answers == answers:
            return False
        db.execute("INSERT INTO application_answers(offer_id,answers_json,updated_at) VALUES(?,?,?) "
                   "ON CONFLICT(offer_id) DO UPDATE SET answers_json=excluded.answers_json,updated_at=excluded.updated_at",
                   (offer_id, json.dumps(answers, ensure_ascii=False), _now()))
        if row["status"] == "APPROVED":
            db.execute("UPDATE applications SET status='WAITING_APPROVAL',approved_at=NULL,approved_by=NULL,updated_at=? WHERE offer_id=?",
                       (_now(), offer_id))
        elif row["status"] == "WAITING_HUMAN":
            db.execute("UPDATE applications SET approved_at=NULL,approved_by=NULL,updated_at=? WHERE offer_id=?",
                       (_now(), offer_id))
        db.execute("INSERT INTO application_checkpoints(offer_id,phase,state_json,created_at) VALUES(?,?,?,?)",
                   (offer_id, "MOBILE_ANSWERS_UPDATED",
                    json.dumps({"answer_count": len(answers), "approval_reset": row["status"] == "APPROVED"}), _now()))
        db.commit()
        return True
    finally:
        db.close()


@contextmanager
def _browser_session(*, ignore_https_errors: bool = False, remote_intervention: bool = False,
                     offer_id: str = ""):
    """Serialize Chromium across processes and close every browser resource explicitly."""
    lock_path = DB_FILE.parent / "chromium.lock"
    _private_dir(lock_path.parent)
    with lock_path.open("a+b") as lock_file:
        try:
            lock_path.chmod(0o600)
        except OSError:
            pass
        fcntl.flock(lock_file.fileno(), fcntl.LOCK_EX)
        from playwright.sync_api import sync_playwright
        playwright = None
        browser = None
        context = None
        page = None
        display = None
        try:
            try:
                playwright = sync_playwright().start()
                if remote_intervention:
                    load_dotenv()
                    from src.mobile.remote_display import RemoteDisplay
                    password_file = os.getenv("REMOTE_VNC_PASSWORD_FILE", "").strip()
                    if not password_file:
                        raise ApplicationError("Intervention distante activée sans fichier de mot de passe VNC configuré.")
                    display = RemoteDisplay(password_file=password_file)
                    display.__enter__()
                if remote_intervention:
                    profile_root = DB_FILE.parent / "browser_profiles"
                    _private_dir(profile_root)
                    cutoff = time.time() - 7 * 24 * 60 * 60
                    for old_profile in profile_root.iterdir():
                        try:
                            if old_profile.is_dir() and old_profile.stat().st_mtime < cutoff:
                                shutil.rmtree(old_profile)
                        except OSError:
                            continue
                    profile_path = profile_root / hashlib.sha256(offer_id.encode()).hexdigest()[:24]
                    _private_dir(profile_path)
                    context = playwright.chromium.launch_persistent_context(
                        str(profile_path), headless=False, ignore_https_errors=ignore_https_errors,
                        accept_downloads=False, args=["--disable-dev-shm-usage"])
                else:
                    browser = playwright.chromium.launch(headless=True, args=["--disable-dev-shm-usage"])
            except Exception as exc:
                if isinstance(exc, ApplicationError):
                    raise
                raise ApplicationError(
                    f"Chromium local indisponible ({type(exc).__name__}); aucun site visité."
                ) from exc
            if context is None:
                context = browser.new_context(ignore_https_errors=ignore_https_errors, accept_downloads=False)
            page = context.new_page()
            page.set_default_timeout(5000)
            yield page, display
        finally:
            if page is not None:
                try:
                    page.close()
                except Exception:
                    pass
            if context is not None:
                try:
                    context.close()
                except Exception:
                    pass
            if browser is not None:
                try:
                    browser.close()
                except Exception:
                    LOG.warning("browser_close_failed")
            try:
                if playwright is not None:
                    playwright.stop()
            finally:
                if display is not None:
                    display.__exit__(None, None, None)
                fcntl.flock(lock_file.fileno(), fcntl.LOCK_UN)


def _wait_for_remote_resolution(db: sqlite3.Connection, intervention_id: str, page,
                                display, validate, *, max_seconds: int = 900) -> bool:
    """Keep the authorized headed session alive briefly; never solve a challenge in code."""
    deadline = time.monotonic() + max_seconds
    while time.monotonic() < deadline:
        try:
            display.ensure_active()
        except Exception:
            db.execute("UPDATE human_interventions SET state='EXPIRED' WHERE intervention_id=? AND state IN ('OPEN','RESOLUTION_REQUESTED')",
                       (intervention_id,)); db.commit()
            db.execute("UPDATE applications SET status='WAITING_APPROVAL',approved_at=NULL,approved_by=NULL,updated_at=? "
                       "WHERE offer_id=(SELECT offer_id FROM human_interventions WHERE intervention_id=?)",
                       (_now(), intervention_id)); db.commit()
            return False
        item = db.execute("SELECT state,expires_at FROM human_interventions WHERE intervention_id=?",
                          (intervention_id,)).fetchone()
        if not item or item["state"] in {"REVOKED", "EXPIRED"}:
            db.execute("UPDATE applications SET status='WAITING_APPROVAL',approved_at=NULL,approved_by=NULL,updated_at=? "
                       "WHERE offer_id=(SELECT offer_id FROM human_interventions WHERE intervention_id=?)",
                       (_now(), intervention_id)); db.commit()
            return False
        if item["state"] == "RESOLUTION_REQUESTED":
            try:
                valid = validate()
            except Exception:
                valid = False
            if not valid:
                db.execute("UPDATE human_interventions SET state='OPEN' WHERE intervention_id=?",
                           (intervention_id,)); db.commit()
            else:
                db.execute("UPDATE human_interventions SET state='RESOLVED' WHERE intervention_id=?",
                           (intervention_id,)); db.commit()
                return True
        if item["expires_at"] <= _now():
            db.execute("UPDATE human_interventions SET state='EXPIRED' WHERE intervention_id=?",
                       (intervention_id,)); db.commit()
            db.execute("UPDATE applications SET status='WAITING_APPROVAL',approved_at=NULL,approved_by=NULL,updated_at=? "
                       "WHERE offer_id=(SELECT offer_id FROM human_interventions WHERE intervention_id=?)",
                       (_now(), intervention_id)); db.commit()
            return False
        page.wait_for_timeout(2000)
    db.execute("UPDATE human_interventions SET state='EXPIRED' WHERE intervention_id=? AND state='OPEN'",
               (intervention_id,)); db.commit()
    db.execute("UPDATE applications SET status='WAITING_APPROVAL',approved_at=NULL,approved_by=NULL,updated_at=? "
               "WHERE offer_id=(SELECT offer_id FROM human_interventions WHERE intervention_id=?)",
               (_now(), intervention_id)); db.commit()
    return False


def _recover_interrupted_submission(db_file: str | Path = DB_FILE) -> None:
    """Recover safe pre-click work; never retry after the submit boundary."""
    db = _connect(db_file)
    try:
        rows = db.execute("SELECT offer_id,form_state_json FROM applications WHERE status='SUBMITTING'").fetchall()
        for row in rows:
            try:
                phase = json.loads(row["form_state_json"]).get("phase")
            except (TypeError, json.JSONDecodeError):
                phase = None
            if phase in {"SUBMISSION_STARTED", "SUBMITTING", "EMAIL_CONNECTING", "EMAIL_AUTHENTICATED"}:
                db.execute("UPDATE applications SET status='APPROVED',updated_at=? WHERE offer_id=?",
                           (_now(), row["offer_id"]))
            else:
                _human_intervention(db, row["offer_id"],
                                    "Interruption autour de la soumission; vérification manuelle requise", [],
                                    application_status="SUBMISSION_UNCERTAIN")
        db.commit()
    finally:
        db.close()


def _single_application(function):
    """Serialize candidate work, including preparation outside the browser."""
    @wraps(function)
    def wrapped(*args, **kwargs):
        lock_path = DB_FILE.parent / "application.lock"
        _private_dir(lock_path.parent)
        with lock_path.open("a+b") as lock_file:
            try:
                lock_path.chmod(0o600)
            except OSError:
                pass
            fcntl.flock(lock_file.fileno(), fcntl.LOCK_EX)
            try:
                _recover_interrupted_submission(kwargs.get("db_file", DB_FILE))
                return function(*args, **kwargs)
            finally:
                fcntl.flock(lock_file.fileno(), fcntl.LOCK_UN)
    return wrapped


def _human_intervention(db: sqlite3.Connection, offer_id: str, reason: str, missing_fields: list[str],
                        *, application_status: str = "WAITING_HUMAN", ttl_minutes: int = 1440) -> str:
    intervention_id = secrets.token_urlsafe(16)
    expires = (datetime.now(timezone.utc) + timedelta(minutes=ttl_minutes)).isoformat()
    # Capability token is hashed and expires; no public remote endpoint exists,
    # so it is not emitted. The notification outbox is ready for a future adapter.
    capability = secrets.token_urlsafe(32)
    db.execute("INSERT INTO human_interventions(intervention_id,offer_id,reason,missing_fields_json,created_at,expires_at,token_hash) VALUES(?,?,?,?,?,?,?)",
               (intervention_id, offer_id, reason, json.dumps(missing_fields), _now(), expires,
                hashlib.sha256(capability.encode()).hexdigest()))
    db.execute("INSERT INTO notification_outbox(notification_id,offer_id,intervention_id,event_type,payload_json,created_at) VALUES(?,?,?,?,?,?)",
               (secrets.token_hex(12), offer_id, intervention_id, "human_intervention_required",
                json.dumps({"offer_id": offer_id, "reason": reason, "missing_fields": missing_fields}), _now()))
    db.execute("UPDATE applications SET status=?,missing_info_json=?,updated_at=? WHERE offer_id=?",
               (application_status, json.dumps(missing_fields, ensure_ascii=False), _now(), offer_id))
    db.commit()
    return intervention_id


def _normalize_field_name(value: str) -> str:
    value = unicodedata.normalize("NFKD", str(value)).encode("ascii", "ignore").decode().casefold()
    return " ".join(re.sub(r"[^a-z0-9]+", " ", value).split())


_FIELD_EQUIVALENTS = {
    "Nom complet": ("full name", "candidate name", "nom complet", "name"),
    "Prénom": ("first name", "given name", "prenom"),
    "Nom": ("last name", "family name", "surname", "nom de famille"),
    "Adresse e-mail": ("email address", "e mail address", "email", "e mail", "courriel", "adresse mail"),
    "Téléphone": ("phone number", "telephone number", "phone", "telephone", "mobile"),
    "Localisation": ("location", "city", "ville", "localisation", "address"),
    "Profil LinkedIn": ("linkedin profile", "linkedin"),
    "Profil GitHub": ("github profile", "github"),
    "Formation": ("education", "degree", "qualification", "formation", "studies"),
    "Expérience professionnelle": ("work experience", "professional experience", "experience", "experiences"),
    "Compétences": ("skills", "competencies", "competences", "technical skills"),
    "Langues": ("languages", "language", "langues"),
    "Disponibilité": ("availability", "available from", "disponibilite"),
    "Mobilité": ("mobility", "willing to relocate", "mobilite"),
    "Lettre de motivation": ("cover letter", "motivation letter", "letter of motivation", "motivation"),
}
_ALIAS_TO_FIELD = {
    _normalize_field_name(alias): field
    for field, aliases in _FIELD_EQUIVALENTS.items()
    for alias in (*aliases, field)
}


def canonical_application_field(label: str) -> str | None:
    return _ALIAS_TO_FIELD.get(_normalize_field_name(label))


def _localized_profile_term(value: str, language: str) -> str:
    if language == "fr":
        return value
    direct = {
        "master 1": "First-year Master's degree",
        "bac+4": "fourth year of higher education",
    }
    if _normalize_field_name(value) in direct:
        return direct[_normalize_field_name(value)]
    try:
        return _localized_text(value, "en")
    except CVGenerationError:
        # Do not leak an untranslated French phrase into English answers.
        return ""


def _profile_answers(profile: LocalProfile, contacts, language: str = "fr") -> dict[str, str]:
    candidate = profile.candidate
    education_parts = []
    for item in profile.education:
        qualification = _localized_profile_term(item.qualification, language)
        if qualification:
            education_parts.append(f"{qualification} — {item.institution}")
    experience_parts = []
    for item in profile.experience:
        role = _localized_profile_term(item.role, language)
        if role:
            experience_parts.append(f"{role}, {item.employer} ({item.period})")
    skills = []
    for group in profile.skills.values():
        for value in group:
            if isinstance(value, str):
                localized = _localized_profile_term(value, language)
                if localized:
                    skills.append(localized)
    language_parts = []
    for row in profile.languages:
        name = _localized_profile_term(str(row.get("language") or ""), language)
        if name:
            language_parts.append(name + (f": {row['level']}" if row.get("level") else ""))
    mobility = str(candidate.mobility.get("geographic_area") or "")
    if language == "en":
        mobility = {"Bordeaux et alentours": "Bordeaux area", "Gironde": "Gironde area",
                    "Gironde ou Île-de-France": "Gironde or Île-de-France"}.get(mobility, mobility)
    return {
        "Nom complet": contacts.name,
        "Prénom": contacts.name.split()[0] if contacts.name else "",
        "Nom": " ".join(contacts.name.split()[1:]) if contacts.name else "",
        "Adresse e-mail": contacts.email or "", "Téléphone": contacts.phone or "",
        "Localisation": contacts.location or "", "Profil LinkedIn": contacts.linkedin_url or "",
        "Profil GitHub": contacts.github_url or "",
        "Formation": "; ".join(education_parts),
        "Expérience professionnelle": "; ".join(experience_parts),
        "Compétences": ", ".join(dict.fromkeys(skills)),
        "Langues": ", ".join(language_parts),
        "Disponibilité": "Immediately" if language == "en" else "Immédiatement",
        "Mobilité": mobility, "Lettre de motivation": "",
    }


def normalize_application_answers(answers: dict[str, str], language: str = "fr") -> dict[str, str]:
    """Deduplicate translated field aliases and show canonical French labels."""
    normalized: dict[str, str] = {}
    for key, raw_value in answers.items():
        if not isinstance(key, str) or not isinstance(raw_value, str) or not raw_value.strip():
            continue
        field = _ALIAS_TO_FIELD.get(_normalize_field_name(key), " ".join(key.split()))
        value = raw_value.strip()
        if field in normalized:
            continue
        normalized[field] = _localize_answer_value(field, value, language)
    return normalized


def _localize_answer_value(field: str, value: str, language: str) -> str:
    if language != "en":
        return value
    if field == "Formation":
        parts = []
        for item in value.split(";"):
            if "—" not in item:
                continue
            qualification, institution = item.split("—", 1)
            translated = _localized_profile_term(qualification.strip(), language)
            if translated:
                parts.append(f"{translated} — {institution.strip()}")
        return "; ".join(parts) or "See education details in the attached CV."
    if field == "Expérience professionnelle":
        return "; ".join(
            f"{_localized_profile_term(item.split(',', 1)[0].strip(), language)}, {item.split(',', 1)[1].strip()}"
            for item in value.split(";") if "," in item and _localized_profile_term(item.split(',', 1)[0].strip(), language)
        ) or "See professional experience in the attached CV."
    if field == "Compétences":
        return ", ".join(dict.fromkeys(
            translated for term in value.split(",")
            if (translated := _localized_profile_term(term.strip(), language))
        ))
    if field == "Langues":
        rows = []
        for part in value.split(","):
            name, separator, level = part.partition(":")
            translated = _localized_profile_term(name.strip(), language)
            if translated:
                rows.append(f"{translated}{separator + level if separator else ''}")
        return ", ".join(rows)
    if field == "Disponibilité" and _normalize_field_name(value) in {"immediatement", "immediately"}:
        return "Immediately"
    if field == "Mobilité":
        return {"Bordeaux et alentours": "Bordeaux area", "Gironde ou Île-de-France": "Gironde or Île-de-France"}.get(value, value)
    return value


def _field_value(label: str, answers: dict[str, str]) -> str | None:
    normalized = _normalize_field_name(label)
    candidates = sorted(
        ((alias, field) for field, aliases in _FIELD_EQUIVALENTS.items()
         for alias in (*aliases, _normalize_field_name(field))),
        key=lambda item: len(item[0]), reverse=True,
    )
    for alias, field in candidates:
        if alias and re.search(rf"(?<!\w){re.escape(alias)}(?!\w)", normalized):
            if answers.get(field):
                return answers[field]
            for key, value in answers.items():
                if _ALIAS_TO_FIELD.get(_normalize_field_name(key)) == field and value:
                    return value
    for key in sorted(answers, key=len, reverse=True):
        key_normalized = _normalize_field_name(key)
        if key_normalized and key_normalized in normalized and answers[key]:
            return answers[key]
    return None


def _requires_human(page) -> str | None:
    body = page.locator("body").inner_text(timeout=2500).casefold()
    if re.search(r"captcha|are you a robot|robot de sécurité|vérification de sécurité", body):
        return "CAPTCHA ou protection anti-robot détecté"
    if page.locator('input[type="password"]').count():
        return "Authentification requise"
    if re.search(r"two[- ]factor|multi[- ]factor|authentification à deux facteurs|code de vérification", body):
        return "Authentification multifacteur requise"
    if re.search(r"session (?:has )?expired|session expirée|connexion expirée|session timed out", body):
        return "Session expirée"
    return None


def _label_for(field) -> str:
    try:
        node = field.locator("xpath=ancestor::label[1]")
        if node.count():
            visible_label = " ".join(node.inner_text().split())
            if visible_label:
                return visible_label
        return " ".join((field.get_attribute("aria-label") or field.get_attribute("placeholder")
                         or field.get_attribute("name") or field.get_attribute("id") or "").split())
    except Exception:
        return ""


def _visible_form_questions(page) -> list[str]:
    fields = page.locator("input:not([type=hidden]):not([type=submit]):not([type=button]), textarea, select")
    questions = []
    seen = set()
    for index in range(fields.count()):
        field = fields.nth(index)
        try:
            if not field.is_visible():
                continue
            label = _label_for(field)
        except Exception:
            continue
        key = _normalize_field_name(label)
        if label and key and key not in seen:
            seen.add(key)
            questions.append(label[:240])
    return questions


def _record_form_questions(db: sqlite3.Connection, offer_id: str, questions: list[str]) -> None:
    for label in questions:
        normalized = _normalize_field_name(label)
        key = _ALIAS_TO_FIELD.get(normalized, normalized)
        db.execute("INSERT INTO application_form_questions(offer_id,question_key,question_text,created_at) "
                   "VALUES(?,?,?,?) ON CONFLICT(offer_id,question_key) DO UPDATE SET "
                   "question_text=excluded.question_text,created_at=excluded.created_at",
                   (offer_id, key, label, _now()))
    if questions:
        db.commit()


def _fill_current_page(page, answers: dict[str, str], cv_path: Path, letter_path: Path) -> tuple[list[str], bool]:
    missing: list[str] = []
    fields = page.locator("input:not([type=hidden]):not([type=submit]):not([type=button]), textarea, select")
    for index in range(fields.count()):
        field = fields.nth(index)
        if not field.is_visible():
            continue
        label = _label_for(field)
        required = field.get_attribute("required") is not None or field.get_attribute("aria-required") == "true"
        kind = (field.get_attribute("type") or "").casefold()
        try:
            if kind == "file":
                if re.search(r"letter|motivation|lettre", label, re.I):
                    document = letter_path
                elif re.search(r"cv|resume|curriculum|curriculum vitae", label, re.I):
                    document = cv_path
                else:
                    document = None
                if document and document.is_file():
                    field.set_input_files(str(document))
                elif required:
                    missing.append(label or f"document requis #{index + 1}")
                continue
            if kind in {"checkbox", "radio"}:
                if required:
                    missing.append(label or f"choix requis #{index + 1}")
                continue
            value = _field_value(label, answers)
            current = field.input_value() if kind != "select-one" else ""
            if value and not current:
                if field.evaluate("el => el.tagName.toLowerCase()") == "select":
                    selected = False
                    for j in range(field.locator("option").count()):
                        option = field.locator("option").nth(j)
                        if value.casefold() in (option.inner_text() or "").casefold():
                            field.select_option(value=option.get_attribute("value")); selected = True; break
                    if not selected and required:
                        missing.append(label or f"champ obligatoire #{index + 1}")
                else:
                    field.fill(value)
            elif required and not current:
                missing.append(label or f"champ obligatoire #{index + 1}")
        except Exception as exc:
            LOG.info("form_field_not_filled error_type=%s", type(exc).__name__)
            if required:
                missing.append(label or f"champ obligatoire #{index + 1}")
    next_button = page.get_by_role("button", name=re.compile(r"^(next|continue|suivant|continuer|étape suivante)$", re.I))
    if next_button.count() and next_button.first.is_visible():
        next_button.first.click(timeout=3000)
        return missing, True
    return missing, False


def _fill_workflow(page, answers: dict[str, str], cv_path: Path, letter_path: Path,
                   db: sqlite3.Connection, offer_id: str, *, checkpoint_phase: str,
                   site_config: str | Path = SITE_CONFIG, local_test: bool = False,
                   require_submission: bool = False) -> tuple[list[str], str | None]:
    missing: list[str] = []
    for step in range(12):
        _checkpoint(db, offer_id, checkpoint_phase, step=step, host=urlsplit(page.url).hostname)
        try:
            _host_allowed(page.url, site_config, local_test=local_test,
                          require_submission=require_submission)
        except ApplicationError:
            return sorted(set(missing)), "Redirection vers un domaine non autorisé; intervention requise"
        reason = _requires_human(page)
        if reason:
            return sorted(set(missing)), reason
        questions = _visible_form_questions(page)
        _record_form_questions(db, offer_id, questions)
        page_missing, moved = _fill_current_page(page, answers, cv_path, letter_path)
        missing.extend(page_missing)
        _checkpoint(db, offer_id, checkpoint_phase, step=step, host=urlsplit(page.url).hostname,
                    missing_fields=sorted(set(missing)))
        reason = _requires_human(page)
        if reason:
            return sorted(set(missing)), reason
        if not moved:
            return sorted(set(missing)), None
        page.wait_for_load_state("domcontentloaded", timeout=8000)
    return sorted(set(missing)), "Limite de 12 étapes atteinte; progression suspendue"


def _offer_from_queue(offer_id: str, queue_file: str | Path = QUEUE_FILE) -> dict[str, Any]:
    try:
        payload = json.loads(Path(queue_file).read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError) as exc:
        raise ApplicationError(f"File matching_cv_queue indisponible ({type(exc).__name__}).") from exc
    for offer in payload.get("offers", []):
        if str(offer.get("offer_id")) == offer_id:
            category = offer.get("queue_category")
            if category not in {"READY", "PREPARE_WITH_RESERVATIONS"}:
                raise ApplicationError("Offre non accessible à la préparation.")
            if offer.get("application_status") == "fermée":
                raise ApplicationError("Offre fermée; préparation de candidature bloquée.")
            if offer.get("application_status") != "ouverte" and category != "PREPARE_WITH_RESERVATIONS":
                raise ApplicationError("Une offre sans statut d'ouverture confirmé exige une file avec réserves.")
            if offer.get("eligibility_status") == "incompatible":
                raise ApplicationError("Offre explicitement incompatible; préparation bloquée.")
            try:
                from src.agents.orchestrator import _explicit_incompatibility
                blockers = _explicit_incompatibility(offer)
            except ApplicationError:
                raise
            except Exception as exc:
                raise ApplicationError("Les critères obligatoires de l'offre n'ont pas pu être vérifiés.") from exc
            if blockers:
                raise ApplicationError("Offre exclue par les critères obligatoires : " + "; ".join(blockers))
            return offer
    raise ApplicationError("Offre absente de matching_cv_queue.json.")


def _eligibility_confirmation_needed(offer: dict[str, Any]) -> list[str]:
    """Return unresolved eligibility notes that must be reviewed before approval."""
    if offer.get("queue_category") != "PREPARE_WITH_RESERVATIONS":
        return []
    values = offer.get("eligibility_reasons") or offer.get("reservations") or []
    values = list(values) if isinstance(values, (list, tuple)) else [values]
    if offer.get("application_status") != "ouverte":
        values.append("Disponibilité non vérifiable; vérifier l'annonce avant toute candidature.")
    return list(dict.fromkeys(
        " ".join(str(value).split()) for value in values
        if isinstance(value, str) and value.strip()
    ))


def _email_application_route(offer: dict[str, Any]) -> dict[str, str] | None:
    """Return a mail route only with explicit application-by-email evidence."""
    structured_email = str(offer.get("application_email") or offer.get("recruiter_email") or "").strip()
    structured_evidence = str(offer.get("email_application_evidence") or "").strip()
    evidence_url = str(offer.get("email_application_evidence_url") or "").strip()
    if offer.get("email_application_allowed") is True and structured_evidence and evidence_url:
        _, address = parseaddr(structured_email)
        if address and EMAIL_RE.fullmatch(address):
            return {"email": address, "evidence": structured_evidence, "evidence_url": evidence_url}

    description = str(offer.get("description") or "")
    for match in EMAIL_RE.finditer(description):
        prefix = description[max(0, match.start() - 220):match.start()]
        sentence = re.split(r"[.!?\n]", prefix)[-1]
        if (EMAIL_APPLICATION_VERB_RE.search(sentence)
                and EMAIL_APPLICATION_OBJECT_RE.search(sentence)
                and not EMAIL_APPLICATION_NEGATION_RE.search(sentence)):
            start = max(description.rfind("\n", 0, match.start()), description.rfind(".", 0, match.start())) + 1
            end_candidates = [position for marker in ("\n", ".", "!", "?")
                              if (position := description.find(marker, match.end())) >= 0]
            end = min(end_candidates) if end_candidates else min(len(description), match.end() + 180)
            excerpt = " ".join(description[start:end].split())
            source_url = str(offer.get("source_url") or offer.get("application_url") or "")
            if excerpt:
                return {"email": match.group(0), "evidence": excerpt, "evidence_url": source_url}
    return None


def _email_draft(offer: dict[str, Any], route: dict[str, str], contacts, letter: str) -> dict[str, str]:
    title = " ".join(str(offer.get("title") or "Candidature").split())
    company = " ".join(str(offer.get("company") or "").split())
    subject = re.sub(r"[\r\n]+", " ", f"Candidature — {title}" + (f" — {company}" if company else ""))
    greeting = "Bonjour," if offer.get("language", "fr") == "fr" else "Hello,"
    intro = (f"Je vous adresse ma candidature au poste de {title}"
             + (f" chez {company}" if company else "") + ".")
    signature = "\n".join(value for value in (contacts.name, contacts.email or "", contacts.phone or "") if value)
    body = f"{greeting}\n\n{intro}\n\n{letter.strip()}\n\nCordialement,\n{signature}"
    return {"email_to": route["email"], "email_subject": subject, "email_body": body,
            "email_from": contacts.email or "", "email_evidence": route["evidence"],
            "email_evidence_url": route["evidence_url"]}


def _write_email_draft(documents: dict[str, str], offer_id: str, *, draft_dir: str | Path) -> Path:
    cv_path = Path(documents["cv_pdf"])
    if not cv_path.is_file():
        raise ApplicationError("CV personnalisé absent; aucun brouillon e-mail créé.")
    if not documents.get("email_from"):
        raise ApplicationError("Adresse e-mail candidate absente du profil; aucun brouillon envoyé.")
    message = EmailMessage()
    message["From"] = documents["email_from"]
    message["To"] = documents["email_to"]
    message["Subject"] = documents["email_subject"]
    message["Date"] = formatdate(localtime=False)
    message["Message-ID"] = make_msgid()
    message.set_content(documents["email_body"])
    message.add_attachment(cv_path.read_bytes(), maintype="application", subtype="pdf",
                           filename=cv_path.name)
    target = Path(draft_dir) / f"candidature_{re.sub(r'[^A-Za-z0-9_-]+', '_', offer_id)}.eml"
    _private_dir(target.parent)
    target.write_bytes(message.as_bytes())
    target.chmod(0o600)
    return target


def _smtp_settings() -> dict[str, Any]:
    load_dotenv()
    host = os.getenv("APPLICATION_SMTP_HOST", "").strip()
    username = os.getenv("APPLICATION_SMTP_USERNAME", "").strip()
    password = os.getenv("APPLICATION_SMTP_PASSWORD", "")
    sender = os.getenv("APPLICATION_EMAIL_FROM", "").strip()
    try:
        port = int(os.getenv("APPLICATION_SMTP_PORT", "587"))
    except ValueError as exc:
        raise ApplicationError("APPLICATION_SMTP_PORT invalide; aucun e-mail envoyé.") from exc
    _, sender_address = parseaddr(sender)
    if not host or not username or not password or not sender_address or not EMAIL_RE.fullmatch(sender_address):
        raise ApplicationError("Configuration SMTP incomplète; l'approbation est conservée et aucun e-mail envoyé.")
    if not 1 <= port <= 65535:
        raise ApplicationError("APPLICATION_SMTP_PORT hors limites; aucun e-mail envoyé.")
    return {"host": host, "port": port, "username": username, "password": password,
            "sender": sender_address}


def _prepared_files(offer_id: str, *, orchestrator_root: str | Path = ORCHESTRATOR_ROOT) -> dict[str, str]:
    try:
        state = json.loads((Path(orchestrator_root) / "orchestrator_state.json").read_text(encoding="utf-8"))["offers"][offer_id]
        if state.get("status") != "READY_FOR_HUMAN_VALIDATION":
            raise ApplicationError("Le dossier CV n'est pas prêt dans l'orchestrateur.")
        pdf, docx = Path(state["pdf_path"]), Path(state["docx_path"])
        report = CVControlReport.model_validate_json(Path(state["cv_control_report"]).read_text(encoding="utf-8"))
    except ApplicationError:
        raise
    except Exception as exc:
        raise ApplicationError(f"Dossier de candidature invalide ({type(exc).__name__}).") from exc
    if not pdf.is_file() or not docx.is_file() or not report.document_readability:
        raise ApplicationError("CV personnalisé absent ou contrôle de lisibilité en échec.")
    return {"cv_pdf": str(pdf), "cv_docx": str(docx), "cv_control": str(Path(state["cv_control_report"]))}


def _make_letter(offer: dict[str, Any], *, profile_file: str | Path, projects_file: str | Path,
                 cache_file: str | Path = "data/cache/matching.sqlite3",
                 letter_dir: str | Path = "documents/lettres") -> Path:
    load_dotenv()
    profile, projects = load_profile_knowledge(profile_file, projects_file)
    facts = [profile.candidate.professional_summary]
    facts.extend(f"{exp.role}: " + "; ".join(exp.responsibilities) for exp in profile.experience)
    facts.extend(project.evidence_text() for project in projects)
    language = str(offer.get("language") or _detect_offer_language(offer))
    evidence = {
        "profile_summary": profile.candidate.professional_summary,
        "education": [f"{item.qualification} — {item.institution}" for item in profile.education],
        "experience": [
            {"role": item.role, "employer": item.employer, "period": item.period,
             "evidence": item.responsibilities[:3]} for item in profile.experience
        ],
        "projects": [
            {"name": project.name, "summary": project.summary,
             "evidence": project.contributions[:2], "technologies": project.technologies[:8]}
            for project in projects
        ],
        "offer": {key: (str(offer.get(key) or "")[:3500] if key == "description" else offer.get(key))
                  for key in ("title", "company", "description", "location", "contract_type", "skills")},
    }
    prompt = ("Write a 130–180 word cover letter in the requested language, using only the supplied evidence. "
              "Return one JSON object with language, body and source_facts. Use 3–6 short source_facts copied "
              "exactly from the evidence. No markdown or extra keys. Language: " + language + "\n" +
              json.dumps(evidence, ensure_ascii=False, separators=(",", ":")))
    model = os.getenv("GROQ_MODEL", "openai/gpt-oss-20b").strip()
    cache_key = hashlib.sha256(json.dumps(["letter-v2", model, prompt], sort_keys=True, ensure_ascii=False).encode()).hexdigest()
    cache = MatchingCache(cache_file, result_model=LetterDraft, namespace="cv_generation")
    try:
        draft = cache.get(cache_key)
        if draft is None:
            api_key = os.getenv("GROQ_API_KEY", "").strip()
            if not api_key:
                raise ApplicationError("GROQ_API_KEY non configurée pour la lettre.")
            time.sleep(max(0, float(os.getenv("GROQ_MIN_REQUEST_INTERVAL_SECONDS", "3"))))
            input_budget = (len(prompt) + 900) // 3
            completion_budget = min(1600, 8000 - input_budget - 450)
            if completion_budget < 700:
                raise ApplicationError("Prompt trop volumineux pour générer la lettre structurée.")
            body = {"model": model, "messages": [
                {"role": "system", "content": "Return exactly the requested JSON object. Use only supplied evidence."},
                {"role": "user", "content": prompt}],
                "reasoning_effort": "low",
                "max_completion_tokens": completion_budget,
                "response_format": {
                    "type": "json_schema",
                    "json_schema": {
                        "name": "application_letter",
                        "strict": True,
                        "schema": {
                            "type": "object",
                            "properties": {
                                "language": {"type": "string", "enum": ["fr", "en"]},
                                "body": {"type": "string"},
                                "source_facts": {"type": "array", "items": {"type": "string"}},
                            },
                            "required": ["language", "body", "source_facts"],
                            "additionalProperties": False,
                        },
                    },
                }}
            try:
                response = requests.post("https://api.groq.com/openai/v1/chat/completions",
                    headers={"Authorization": f"Bearer {api_key}"}, json=body,
                    timeout=int(os.getenv("MATCHING_TIMEOUT_SECONDS", "180")))
            except requests.RequestException as exc:
                raise ApplicationError(f"Groq inaccessible ({type(exc).__name__}).") from exc
            if response.status_code == 429:
                raise QuotaExceededError("Quota Groq dépassé; reprise ultérieure possible.")
            if not response.ok:
                raise ApplicationError("Erreur API Groq: " + _safe_groq_error_detail(response, profile))
            try:
                draft = LetterDraft.model_validate_json(response.json()["choices"][0]["message"]["content"])
            except (KeyError, ValueError, TypeError, ValidationError, IndexError) as exc:
                raise ApplicationError("Réponse lettre invalide; non mise en cache.") from exc
            if any(fact.casefold() not in "\n".join(facts).casefold() for fact in draft.source_facts):
                raise ApplicationError("Lettre rejetée: fait source non vérifié.")
            cache.put(cache_key, draft)
            if _groq_remaining_quota(response):
                LOG.warning("Groq quota faible après génération; aucune relance automatique")
        elif any(fact.casefold() not in "\n".join(facts).casefold() for fact in draft.source_facts):
            raise ApplicationError("Lettre en cache rejetée: preuve source absente.")
    except (ApplicationError, QuotaExceededError) as exc:
        # A local, source-bound letter keeps the assisted workflow usable when
        # the configured model is unavailable or rejects its structured output.
        LOG.info("letter_local_fallback error_type=%s", type(exc).__name__)
        draft = _local_letter_draft(offer, profile, projects, language=language)
        cache.put(cache_key, draft)
    finally:
        cache.close()
    if draft.language != language:
        draft = _local_letter_draft(offer, profile, projects, language=language)
    target = Path(letter_dir) / f"LM_{re.sub(r'[^A-Za-z0-9_-]+', '_', str(offer.get('company') or 'Entreprise'))}_{offer['offer_id']}.txt"
    _private_dir(target.parent)
    target.write_text(draft.body, encoding="utf-8")
    target.chmod(0o600)
    return target


def _local_letter_draft(offer: dict[str, Any], profile: LocalProfile, projects: list[Any], *,
                        language: str) -> LetterDraft:
    """Build a coherent fallback letter from verified profile and project facts."""
    candidate = profile.candidate
    education = next((item for item in profile.education if "en cours" in str(item.status or "").casefold()),
                     profile.education[0] if profile.education else None)
    role = " ".join(str(offer.get("title") or "ce poste").split())
    company = " ".join(str(offer.get("company") or "").split())
    destination = f" chez {company}" if company else ""
    degree = f"{education.qualification} à {education.institution}" if education else candidate.target_role
    experience = profile.experience[0] if profile.experience else None
    experience_line = ("Mon expérience en " + experience.role + " chez " + experience.employer
                       + " m'a amenée à coordonner des activités opérationnelles, structurer des données et suivre des processus métiers."
                       if experience else "Mon parcours m'a permis de développer des compétences en analyse et structuration de données.")
    stats = next((item for item in profile.experience if "statistique" in item.role.casefold()), None)
    stats_line = ("Lors de mon stage en statistique avec R, j'ai analysé et traité des jeux de données, développé des modèles statistiques et interprété les résultats."
                  if stats else "Mes expériences m'ont amenée à analyser des données et à restituer des résultats utiles à la décision.")
    project = next((item for item in projects if "data" in item.domain.casefold()), None)
    project_line = (f"Dans le cadre du projet {project.name}, j'ai travaillé sur "
                    + "; ".join(project.contributions[:2]).rstrip(".") + "."
                    if project else "Mes projets de données s'appuient sur les outils et réalisations décrits dans mon CV.")
    if language == "en":
        experience_name = (f"{experience.role} at {experience.employer}" if experience else "operational coordination")
        technologies = ", ".join(project.technologies[:5]) if project and project.technologies else "Python and data analysis tools"
        statistics_text = ("During my statistics internship using R, I analyzed datasets, developed statistical and predictive models, "
                           "and interpreted results to support decisions."
                           if stats else "My experience has included analyzing data, organizing information and communicating findings.")
        body = (f"Dear Hiring Team,\n\nI am applying for the {role} position{destination}. "
                "I am currently pursuing a Master's-level program in big data engineering and artificial intelligence, "
                "following a bachelor's degree in applied mathematics. My background combines data analysis, "
                "operational coordination and structured documentation.\n\n"
                f"In my role as {experience_name}, I have coordinated operational activities, collected and structured "
                "business data, and monitored work processes and deadlines. " + statistics_text + "\n\n"
                f"My project work has included data processing and analysis using {technologies}. "
                "These experiences have strengthened my ability to organize information, examine data and communicate "
                "findings. I am interested in applying this experience to the responsibilities described for this role.\n\n"
                "I would welcome the opportunity to discuss my application and the needs of your team.\n\nKind regards,")
    else:
        body = (f"Madame, Monsieur,\n\nJe vous adresse ma candidature au poste de {role}{destination}. "
                f"Actuellement en formation en {degree}, mon parcours associe mathématiques appliquées, analyse de données et coordination opérationnelle.\n\n"
                + experience_line + "\n\n" + stats_line + "\n\n" + project_line
                + "\n\nJe souhaite mettre à profit ces expériences pour contribuer aux missions du poste. "
                "Je serais heureuse de pouvoir échanger avec vous sur ma candidature et sur les besoins de votre équipe.\n\nCordialement,")
    facts = [candidate.professional_summary]
    facts.extend(f"{item.role}: " + "; ".join(item.responsibilities) for item in profile.experience[:2])
    if project:
        facts.append(project.evidence_text())
    return LetterDraft(language=language, body=body, source_facts=facts[:12])


@_single_application
def prepare_application(offer_id: str, *, db_file: str | Path = DB_FILE,
                         site_config: str | Path = SITE_CONFIG, queue_file: str | Path = QUEUE_FILE,
                         local_test: bool = False, profile_file: str | Path = PROFILE_FILE,
                         projects_file: str | Path = PROJECTS_FILE, cv_dir: str | Path = CV_DIR,
                         orchestrator_root: str | Path = ORCHESTRATOR_ROOT,
                         letter_dir: str | Path = "documents/lettres",
                         email_draft_dir: str | Path = "documents/candidatures") -> dict[str, Any]:
    offer = _offer_from_queue(offer_id, queue_file)
    existing_db = _connect(db_file)
    try:
        existing = existing_db.execute("SELECT status FROM applications WHERE offer_id=?", (offer_id,)).fetchone()
        if existing and existing["status"] not in {"PENDING", "PREPARING", "FAILED", "MANUAL_REQUIRED"}:
            raise ApplicationError(
                f"Préparation refusée: candidature déjà en état {existing['status']}; "
                "aucune approbation ni soumission réinitialisée."
            )
    finally:
        existing_db.close()
    email_route = _email_application_route(offer)
    try:
        authorization = _host_allowed(str(offer.get("application_url") or ""), site_config, local_test=local_test)
    except (ApplicationError, ValueError, TypeError):
        authorization = None
    channel = ("web" if authorization is not None and authorization.submission_allowed
               else "email" if email_route is not None else "manual")
    documents = _prepared_files(offer_id, orchestrator_root=orchestrator_root)
    letter = _make_letter(offer, profile_file=profile_file, projects_file=projects_file, letter_dir=letter_dir)
    documents["cover_letter"] = str(letter)
    ledger_offer = offer
    if not ledger_offer.get("application_url"):
        source_url = ledger_offer.get("source_url") or next(iter(ledger_offer.get("source_urls") or []), None)
        if not source_url:
            raise ApplicationError("Aucune URL de référence pour dédupliquer cette offre par e-mail.")
        ledger_offer = {**ledger_offer, "application_url": source_url}
    initialize_application(ledger_offer, documents, db_file=db_file,
                           local_test=local_test and channel == "web")
    db = _connect(db_file)
    try:
        db.execute("UPDATE applications SET status='PREPARING',verification_status=?,verification_evidence=?,updated_at=? WHERE offer_id=?",
                   (offer.get("application_status"), json.dumps(offer.get("verification_evidence") or [], ensure_ascii=False), _now(), offer_id))
        db.commit()
        profile, _ = load_profile_knowledge(profile_file, projects_file)
        pdfs = sorted(Path(cv_dir).glob("*.pdf"))
        if len(pdfs) != 1:
            raise ApplicationError("CV source local absent ou ambigu; aucun formulaire rempli.")
        contacts = _extract_local_contacts(pdfs[0], profile.candidate)
        offer_language = str(offer.get("language") or _detect_offer_language(offer))
        answers = _profile_answers(profile, contacts, language=offer_language)
        answers["Lettre de motivation"] = letter.read_text(encoding="utf-8")
        db.execute("INSERT INTO application_answers(offer_id,answers_json,updated_at) VALUES(?,?,?) "
                   "ON CONFLICT(offer_id) DO UPDATE SET answers_json=excluded.answers_json,updated_at=excluded.updated_at",
                   (offer_id, json.dumps(answers, ensure_ascii=False), _now()))
        db.commit()
        eligibility_notes = _eligibility_confirmation_needed(offer)
        if eligibility_notes:
            # A generated CV is not proof that the candidate meets the offer's
            # requirements. Keep the tailored documents, but do not expose an
            # approval action until the recorded eligibility reservations are
            # reviewed. This branch never opens Chromium or contacts the site.
            documents["channel"] = "manual"
            _update(db, offer_id, status="MANUAL_REQUIRED",
                    documents_json=json.dumps(documents, ensure_ascii=False),
                    form_state_json=json.dumps({"phase": "ELIGIBILITY_REVIEW_REQUIRED",
                                                "channel": "manual"}, ensure_ascii=False),
                    missing_info_json=json.dumps(eligibility_notes, ensure_ascii=False))
            _checkpoint(db, offer_id, "ELIGIBILITY_REVIEW_REQUIRED",
                        unresolved_conditions=eligibility_notes, channel="manual")
            return {"offer_id": offer_id, "status": "MANUAL_REQUIRED", "channel": "manual",
                    "reason": "Conditions d'éligibilité à confirmer avant toute approbation.",
                    "missing_conditions": eligibility_notes, "documents": documents,
                    "submitted": False}
        if channel == "manual":
            documents["channel"] = "manual"
            db.execute("UPDATE applications SET documents_json=?,status='MANUAL_REQUIRED',"
                       "form_state_json=?,updated_at=? WHERE offer_id=?",
                       (json.dumps(documents, ensure_ascii=False),
                        json.dumps({"phase": "MANUAL_REQUIRED", "channel": "manual"}),
                        _now(), offer_id))
            db.commit()
            _checkpoint(db, offer_id, "MANUAL_REQUIRED", channel="manual")
            return {"offer_id": offer_id, "status": "MANUAL_REQUIRED", "channel": "manual",
                    "reason": "Autorisation d'automatisation absente ou non vérifiable; candidature à traiter manuellement.",
                    "documents": documents, "submitted": False}
        if channel == "email":
            email_documents = _email_draft(offer, email_route, contacts, answers["Lettre de motivation"])
            documents.update(email_documents)
            documents["channel"] = "email"
            documents["email_draft_path"] = str(_write_email_draft(documents, offer_id, draft_dir=email_draft_dir))
            db.execute("UPDATE applications SET documents_json=?,form_state_json=?,updated_at=? WHERE offer_id=?",
                       (json.dumps(documents, ensure_ascii=False),
                        json.dumps({"phase": "EMAIL_DRAFT_READY", "channel": "email",
                                    "email_evidence_url": email_route["evidence_url"]}, ensure_ascii=False),
                        _now(), offer_id))
            db.commit()
            _checkpoint(db, offer_id, "EMAIL_DRAFT_READY", channel="email")
            _update(db, offer_id, status="WAITING_APPROVAL", prepared_at=_now(), missing_info_json="[]")
            return {"offer_id": offer_id, "status": "WAITING_APPROVAL", "channel": "email",
                    "email_draft_path": documents["email_draft_path"], "submitted": False}

        _checkpoint(db, offer_id, "PREPARATION_STARTED", host=authorization.domain)
        with _browser_session(ignore_https_errors=local_test,
                              remote_intervention=authorization.remote_intervention_allowed,
                              offer_id=offer_id) as (page, display):
            if display:
                state = {"phase": "REMOTE_INTERVENTION_READY", "channel": "web",
                         "remote_browser_pid": os.getpid()}
                db.execute("UPDATE applications SET form_state_json=?,updated_at=? WHERE offer_id=?",
                           (json.dumps(state), _now(), offer_id)); db.commit()
                # During preparation a remote helper may authenticate or solve a
                # challenge, but cannot submit the application before approval.
                page.add_init_script("""(() => {
                  const finalAction = /apply|application|postuler|candidature|submit|soumettre|envoyer/i;
                  const humanStep = /captcha|robot|verify|authentication|login|sign in|connexion|connectez/i;
                  document.addEventListener('submit', (event) => {
                    const form = event.target;
                    const button = event.submitter || form.querySelector('button[type=submit],input[type=submit]');
                    const label = `${form.action || ''} ${button?.innerText || ''} ${button?.value || ''}`;
                    const context = `${label} ${form.innerText || ''}`;
                    if (finalAction.test(label) && !humanStep.test(context)) {
                      event.preventDefault(); event.stopImmediatePropagation();
                    }
                  }, true);
                })();""")
            page.goto(offer["application_url"], wait_until="domcontentloaded", timeout=20000)
            missing, reason = _fill_workflow(page, answers, Path(documents["cv_pdf"]), letter,
                                             db, offer_id, checkpoint_phase="PREPARING",
                                             site_config=site_config, local_test=local_test)
            if reason:
                key = _human_intervention(db, offer_id, reason, missing,
                                          ttl_minutes=15 if display else 1440)
                if display:
                    def retry_fill():
                        retry_missing, retry_reason = _fill_workflow(
                            page, answers, Path(documents["cv_pdf"]), letter, db, offer_id,
                            checkpoint_phase="PREPARING", site_config=site_config,
                            local_test=local_test)
                        result_holder.update(missing=retry_missing, reason=retry_reason)
                        return not retry_reason and not retry_missing
                    result_holder: dict[str, Any] = {}
                    if _wait_for_remote_resolution(db, key, page, display, retry_fill):
                        _checkpoint(db, offer_id, "REMOTE_INTERVENTION_RESOLVED", host=urlsplit(page.url).hostname)
                        submit = page.get_by_role("button", name=re.compile(r"submit|send|apply|postuler|envoyer|soumettre", re.I))
                        _update(db, offer_id, status="WAITING_APPROVAL", prepared_at=_now(),
                                form_state_json=json.dumps({"submit_control_present": bool(submit.count()),
                                                            "site_domain": authorization.domain}),
                                missing_info_json="[]")
                        return {"offer_id": offer_id, "status": "WAITING_APPROVAL", "documents": documents,
                                "channel": "web", "submission_control_present": bool(submit.count()),
                                "submitted": False}
                current = db.execute("SELECT status FROM applications WHERE offer_id=?", (offer_id,)).fetchone()
                return {"offer_id": offer_id, "status": current["status"] if current else "WAITING_HUMAN",
                        "intervention_id": key, "reason": reason}
            if missing:
                reason = "Informations obligatoires absentes ou ambiguës"
                key = _human_intervention(db, offer_id, reason, missing,
                                          ttl_minutes=15 if display else 1440)
                if display:
                    result_holder: dict[str, Any] = {}
                    def retry_missing():
                        retry_missing_fields, retry_reason = _fill_workflow(
                            page, answers, Path(documents["cv_pdf"]), letter, db, offer_id,
                            checkpoint_phase="PREPARING", site_config=site_config,
                            local_test=local_test)
                        result_holder.update(missing=retry_missing_fields, reason=retry_reason)
                        return not retry_reason and not retry_missing_fields
                    if _wait_for_remote_resolution(db, key, page, display, retry_missing):
                        submit = page.get_by_role("button", name=re.compile(r"submit|send|apply|postuler|envoyer|soumettre", re.I))
                        _update(db, offer_id, status="WAITING_APPROVAL", prepared_at=_now(),
                                form_state_json=json.dumps({"submit_control_present": bool(submit.count()),
                                                            "site_domain": authorization.domain}),
                                missing_info_json="[]")
                        return {"offer_id": offer_id, "status": "WAITING_APPROVAL", "documents": documents,
                                "channel": "web", "submission_control_present": bool(submit.count()),
                                "submitted": False}
                current = db.execute("SELECT status FROM applications WHERE offer_id=?", (offer_id,)).fetchone()
                return {"offer_id": offer_id, "status": current["status"] if current else "WAITING_HUMAN",
                        "intervention_id": key,
                        "missing_fields": missing}
            submit = page.get_by_role("button", name=re.compile(r"submit|send|apply|postuler|envoyer|soumettre", re.I))
            _checkpoint(db, offer_id, "READY_FOR_APPROVAL", host=authorization.domain,
                        submit_control_present=bool(submit.count()))
            _update(db, offer_id, status="WAITING_APPROVAL", prepared_at=_now(),
                    form_state_json=json.dumps({"submit_control_present": bool(submit.count()), "site_domain": authorization.domain}),
                    missing_info_json="[]")
            return {"offer_id": offer_id, "status": "WAITING_APPROVAL", "documents": documents,
                    "channel": "web", "submission_control_present": bool(submit.count()), "submitted": False}
    except QuotaExceededError:
        raise
    except ApplicationError:
        if authorization is not None and authorization.remote_intervention_allowed:
            key = _human_intervention(db, offer_id,
                                      "Session graphique distante indisponible; reprendre après configuration locale",
                                      [], ttl_minutes=15)
            return {"offer_id": offer_id, "status": "WAITING_HUMAN", "intervention_id": key,
                    "reason": "Session graphique distante indisponible"}
        raise
    except Exception as exc:
        if type(exc).__module__.startswith("playwright"):
            key = _human_intervention(db, offer_id, "Erreur navigateur ou session expirée", [])
            return {"offer_id": offer_id, "status": "WAITING_HUMAN", "intervention_id": key}
        error_type, message = _safe_error(exc)
        db.execute("UPDATE applications SET status='FAILED',error_type=?,error_message=?,updated_at=? WHERE offer_id=?",
                   (error_type, message, _now(), offer_id)); db.commit()
        raise ApplicationError(f"Préparation interrompue ({error_type}); les autres offres restent indépendantes.") from exc
    finally:
        db.close()


def prepare_assisted_application(offer_id: str, *, db_file: str | Path = DB_FILE,
                                site_config: str | Path = SITE_CONFIG, queue_file: str | Path = QUEUE_FILE,
                                profile_file: str | Path = PROFILE_FILE,
                                projects_file: str | Path = PROJECTS_FILE, cv_dir: str | Path = CV_DIR,
                                orchestrator_root: str | Path = ORCHESTRATOR_ROOT,
                                letter_dir: str | Path = "documents/lettres",
                                email_draft_dir: str | Path = "documents/candidatures") -> dict[str, Any]:
    """Prepare phone-friendly materials without opening an unauthorized site."""
    offer = _offer_from_queue(offer_id, queue_file)
    try:
        _host_allowed(str(offer.get("application_url") or ""), site_config)
    except ApplicationError:
        pass
    else:
        raise ApplicationError("Ce site est autorisé à l'automatisation; utilisez le parcours automatique.")
    if _email_application_route(offer):
        raise ApplicationError("L'offre accepte explicitement les candidatures par e-mail; utilisez ce canal approuvé.")
    return prepare_application(
        offer_id, db_file=db_file, site_config=site_config, queue_file=queue_file,
        profile_file=profile_file, projects_file=projects_file, cv_dir=cv_dir,
        orchestrator_root=orchestrator_root, letter_dir=letter_dir,
        email_draft_dir=email_draft_dir,
    )


def record_manual_submission(offer_id: str, *, db_file: str | Path = DB_FILE) -> str:
    """Record a candidate-declared manual send; never contacts a recruiter."""
    db = _connect(db_file)
    try:
        db.execute("BEGIN IMMEDIATE")
        row = db.execute("SELECT status,documents_json,submitted_at FROM applications WHERE offer_id=?",
                         (offer_id,)).fetchone()
        if not row or row["status"] != "MANUAL_REQUIRED":
            raise ApplicationError("Le suivi d'envoi manuel exige un dossier en mode assisté.")
        documents = json.loads(row["documents_json"] or "{}")
        if documents.get("channel") != "manual" or not Path(str(documents.get("cv_pdf") or "")).is_file():
            raise ApplicationError("Le dossier assisté ou son CV personnalisé est absent.")
        if row["submitted_at"]:
            raise ApplicationError("La date d'envoi est déjà enregistrée.")
        sent_at = _now()
        db.execute("UPDATE applications SET status='SENT_MANUALLY',submitted_at=?,"
                    "verification_status='MANUAL_CANDIDATE_DECLARED',updated_at=? WHERE offer_id=?",
                    (sent_at, sent_at, offer_id))
        db.execute("INSERT INTO application_events(event_id,offer_id,event_type,note,created_at) VALUES(?,?,?,?,?)",
                   (secrets.token_hex(12), offer_id, "SENT_MANUALLY", "Envoi déclaré par la candidate.", sent_at))
        db.commit()
        _checkpoint(db, offer_id, "MANUAL_SEND_RECORDED", submitted_at=sent_at)
        return sent_at
    except Exception:
        db.rollback()
        raise
    finally:
        db.close()


APPLICATION_OUTCOMES = {
    "waiting": ("SENT_MANUALLY", "En attente de réponse"),
    "response": ("RECRUITER_RESPONSE", "Réponse reçue"),
    "interview": ("INTERVIEW", "Entretien"),
    "rejection": ("REJECTED_BY_EMPLOYER", "Refus du recruteur"),
}


def record_application_outcome(offer_id: str, outcome: str, note: str = "", *,
                               db_file: str | Path = DB_FILE) -> str:
    """Append a manually reported recruiter outcome to the private SQLite ledger."""
    if outcome not in APPLICATION_OUTCOMES:
        raise ApplicationError("Type de suivi inconnu.")
    note = note.strip()
    if len(note) > 2000:
        raise ApplicationError("La note de suivi dépasse 2 000 caractères.")
    status, label = APPLICATION_OUTCOMES[outcome]
    event_type = "WAITING_FOR_RESPONSE" if outcome == "waiting" else status
    verification_status = "MANUAL_CANDIDATE_DECLARED" if outcome == "waiting" else outcome.upper()
    db = _connect(db_file)
    try:
        db.execute("BEGIN IMMEDIATE")
        row = db.execute("SELECT status,submitted_at FROM applications WHERE offer_id=?", (offer_id,)).fetchone()
        trackable = {"SUBMITTED", "SENT_MANUALLY", "SENT_UNVERIFIED", "RECRUITER_RESPONSE", "INTERVIEW"}
        if not row or row["status"] not in trackable or not row["submitted_at"]:
            raise ApplicationError("Le suivi recruteur est disponible après un envoi enregistré.")
        occurred_at = _now()
        db.execute("UPDATE applications SET status=?,verification_status=?,updated_at=? WHERE offer_id=?",
                   (status, verification_status, occurred_at, offer_id))
        db.execute("INSERT INTO application_events(event_id,offer_id,event_type,note,created_at) VALUES(?,?,?,?,?)",
                   (secrets.token_hex(12), offer_id, event_type, note or label, occurred_at))
        db.commit()
        _checkpoint(db, offer_id, "FOLLOW_UP_RECORDED", outcome=status, occurred_at=occurred_at)
        return occurred_at
    except Exception:
        db.rollback()
        raise
    finally:
        db.close()


def list_application_events(offer_id: str, *, db_file: str | Path = DB_FILE) -> list[dict[str, str]]:
    db = _connect(db_file)
    try:
        return [dict(row) for row in db.execute(
            "SELECT event_type,note,created_at FROM application_events WHERE offer_id=? ORDER BY created_at",
            (offer_id,)).fetchall()]
    finally:
        db.close()


def list_application_form_questions(offer_id: str, *, db_file: str | Path = DB_FILE) -> list[str]:
    db = _connect(db_file)
    try:
        return [row[0] for row in db.execute(
            "SELECT question_text FROM application_form_questions WHERE offer_id=? ORDER BY question_id",
            (offer_id,)).fetchall()]
    finally:
        db.close()


def approve_applications(offer_ids: list[str], *, db_file: str | Path = DB_FILE, approver: str = "candidate") -> int:
    if not offer_ids:
        raise ApplicationError("Indiquer explicitement les --offer-id à approuver.")
    db = _connect(db_file)
    try:
        count = 0
        for offer_id in dict.fromkeys(offer_ids):
            cursor = db.execute("UPDATE applications SET status='APPROVED',approved_at=?,approved_by=?,updated_at=? WHERE offer_id=? AND status='WAITING_APPROVAL'",
                                (_now(), approver, _now(), offer_id))
            count += cursor.rowcount
        db.commit()
        return count
    finally:
        db.close()


@_single_application
def resume_approved(offer_id: str, *, db_file: str | Path = DB_FILE, site_config: str | Path = SITE_CONFIG,
                    local_test: bool = False, profile_file: str | Path = PROFILE_FILE,
                    projects_file: str | Path = PROJECTS_FILE, cv_dir: str | Path = CV_DIR,
                    queue_file: str | Path = QUEUE_FILE) -> dict[str, Any]:
    db = _connect(db_file)
    submit_attempted = False
    try:
        row = db.execute("SELECT * FROM applications WHERE offer_id=?", (offer_id,)).fetchone()
        auto_approved = bool(row and row["approved_by"] == "auto-apply"
                             and auto_apply_settings(db_file=db_file)["enabled"])
        if not row or row["status"] != "APPROVED" or not row["approved_at"] or (
                row["approved_by"] != "auto-apply" and not row["approved_by"]):
            raise ApplicationError("Reprise refusée: approbation humaine explicite absente.")
        if row["approved_by"] == "auto-apply" and not auto_approved:
            raise ApplicationError("Reprise refusée: le mode AUTO_APPLY est désactivé.")
        offer = _offer_from_queue(offer_id, queue_file)
        docs = json.loads(row["documents_json"])
        if not Path(docs.get("cv_pdf", "")).is_file() or not Path(docs.get("cover_letter", "")).is_file():
            raise ApplicationError("Documents personnalisés absents; aucune soumission.")
        if docs.get("channel") == "email":
            route = _email_application_route(offer)
            if (route is None or route["email"].casefold() != str(docs.get("email_to", "")).casefold()
                    or route["evidence"] != docs.get("email_evidence")):
                raise ApplicationError("L'acceptation de la candidature par e-mail n'est plus vérifiable.")
            draft_path = Path(docs.get("email_draft_path", ""))
            if not draft_path.is_file():
                raise ApplicationError("Brouillon e-mail approuvé absent; aucun message envoyé.")
            message = BytesParser(policy=email_policy).parsebytes(draft_path.read_bytes())
            smtp = _smtp_settings()
            if smtp["sender"].casefold() != str(docs.get("email_from", "")).casefold():
                raise ApplicationError("L'expéditeur SMTP diffère de l'adresse du brouillon approuvé; aucun message envoyé.")
            if (message.get("To") != docs["email_to"] or message.get("Cc") or message.get("Bcc")
                    or parseaddr(message.get("From", ""))[1].casefold() != docs["email_from"].casefold()
                    or message.get("Subject") != docs["email_subject"]):
                raise ApplicationError("Le brouillon e-mail ne correspond plus au contenu approuvé.")
            plain_body = message.get_body(preferencelist=("plain",))
            attachments = list(message.iter_attachments())
            attachment = attachments[0] if len(attachments) == 1 else None
            if plain_body is None or plain_body.get_content().strip() != docs["email_body"].strip():
                raise ApplicationError("Le texte du brouillon e-mail diffère du message approuvé.")
            if (attachment is None or attachment.get_filename() != Path(docs["cv_pdf"]).name
                    or attachment.get_payload(decode=True) != Path(docs["cv_pdf"]).read_bytes()):
                raise ApplicationError("La pièce jointe du brouillon diffère du CV approuvé.")
            db.execute("UPDATE applications SET status='SUBMITTING',updated_at=? WHERE offer_id=?",
                       (_now(), offer_id)); db.commit()
            _checkpoint(db, offer_id, "EMAIL_CONNECTING", channel="email")
            if smtp["port"] == 465:
                connection = smtplib.SMTP_SSL(smtp["host"], smtp["port"], timeout=20,
                                               context=ssl.create_default_context())
            else:
                connection = smtplib.SMTP(smtp["host"], smtp["port"], timeout=20)
            with connection:
                if smtp["port"] != 465:
                    connection.starttls(context=ssl.create_default_context())
                connection.login(smtp["username"], smtp["password"])
                _checkpoint(db, offer_id, "EMAIL_AUTHENTICATED", channel="email")
                _checkpoint(db, offer_id, "EMAIL_SEND_STARTED", channel="email")
                submit_attempted = True
                refused = connection.send_message(message)
            if refused:
                key = _human_intervention(db, offer_id,
                                          "Serveur e-mail n'ayant pas confirmé tous les destinataires", [],
                                          application_status="SUBMISSION_UNCERTAIN")
                return {"offer_id": offer_id, "status": "SUBMISSION_UNCERTAIN", "channel": "email",
                        "intervention_id": key}
            sent_at = _now()
            evidence = (f"Serveur SMTP {smtp['host']} a accepté le message le {sent_at}; "
                        "réception par le destinataire non vérifiée.")
            db.execute("UPDATE applications SET status='SENT_UNVERIFIED',submitted_at=?,receipt_evidence=?,"
                       "verification_status='SMTP_ACCEPTED_NOT_RECEIPT',verification_evidence=?,updated_at=? "
                       "WHERE offer_id=?", (sent_at, evidence, evidence, sent_at, offer_id))
            db.commit()
            return {"offer_id": offer_id, "status": "SENT_UNVERIFIED", "channel": "email",
                    "receipt_evidence": evidence}

        authorization = _host_allowed(row["application_url"], site_config, local_test=local_test,
                                     require_submission=True)
        db.execute("UPDATE applications SET status='SUBMITTING',updated_at=? WHERE offer_id=?", (_now(), offer_id)); db.commit()
        _checkpoint(db, offer_id, "SUBMISSION_STARTED", host=urlsplit(row["application_url"]).hostname)
        with _browser_session(ignore_https_errors=local_test,
                              remote_intervention=authorization.remote_intervention_allowed,
                              offer_id=offer_id) as (page, display):
            if display:
                db.execute("UPDATE applications SET form_state_json=?,updated_at=? WHERE offer_id=?",
                           (json.dumps({"phase": "REMOTE_SUBMISSION", "remote_browser_pid": os.getpid()}),
                            _now(), offer_id)); db.commit()
            page.goto(row["application_url"], wait_until="domcontentloaded", timeout=20000)
            reason = _requires_human(page)
            if reason:
                key = _human_intervention(db, offer_id, reason, [], ttl_minutes=15 if display else 1440)
                if not display or not _wait_for_remote_resolution(
                        db, key, page, display, lambda: _requires_human(page) is None):
                    return {"offer_id": offer_id, "status": "WAITING_HUMAN", "intervention_id": key}
                db.execute("UPDATE applications SET status='SUBMITTING',updated_at=? WHERE offer_id=?",
                           (_now(), offer_id)); db.commit()
            profile, _ = load_profile_knowledge(profile_file, projects_file)
            cv_sources = sorted(Path(cv_dir).glob("*.pdf"))
            if len(cv_sources) != 1:
                key = _human_intervention(db, offer_id, "CV source local absent ou ambigu", [])
                return {"offer_id": offer_id, "status": "WAITING_HUMAN", "intervention_id": key}
            offer_language = str(offer.get("language") or _detect_offer_language(offer))
            answers = _profile_answers(profile, _extract_local_contacts(cv_sources[0], profile.candidate),
                                       language=offer_language)
            letter = Path(docs["cover_letter"]); answers["Lettre de motivation"] = letter.read_text(encoding="utf-8")
            answers.update(get_application_answers(offer_id, db_file=db_file))
            missing, reason = _fill_workflow(page, answers, Path(docs["cv_pdf"]), letter,
                                             db, offer_id, checkpoint_phase="SUBMITTING",
                                             site_config=site_config, local_test=local_test,
                                             require_submission=True)
            if reason:
                key = _human_intervention(db, offer_id, reason, missing,
                                          ttl_minutes=15 if display else 1440)
                if display:
                    retry_result: dict[str, Any] = {}
                    def retry_submission():
                        retry_missing, retry_reason = _fill_workflow(
                            page, answers, Path(docs["cv_pdf"]), letter, db, offer_id,
                            checkpoint_phase="SUBMITTING", site_config=site_config,
                            local_test=local_test, require_submission=True)
                        retry_result.update(missing=retry_missing, reason=retry_reason)
                        return not retry_reason and not retry_missing
                    if _wait_for_remote_resolution(db, key, page, display, retry_submission):
                        missing, reason = retry_result.get("missing", []), retry_result.get("reason")
                        db.execute("UPDATE applications SET status='SUBMITTING',updated_at=? WHERE offer_id=?",
                                   (_now(), offer_id)); db.commit()
                    else:
                        return {"offer_id": offer_id, "status": "WAITING_HUMAN", "intervention_id": key}
                else:
                    return {"offer_id": offer_id, "status": "WAITING_HUMAN", "intervention_id": key}
            if missing:
                key = _human_intervention(db, offer_id, "Informations obligatoires absentes", missing,
                                          ttl_minutes=15 if display else 1440)
                if display:
                    retry_result = {}
                    def retry_missing_submission():
                        retry_missing, retry_reason = _fill_workflow(
                            page, answers, Path(docs["cv_pdf"]), letter, db, offer_id,
                            checkpoint_phase="SUBMITTING", site_config=site_config,
                            local_test=local_test, require_submission=True)
                        retry_result.update(missing=retry_missing, reason=retry_reason)
                        return not retry_reason and not retry_missing
                    if _wait_for_remote_resolution(db, key, page, display, retry_missing_submission):
                        db.execute("UPDATE applications SET status='SUBMITTING',updated_at=? WHERE offer_id=?",
                                   (_now(), offer_id)); db.commit()
                    else:
                        return {"offer_id": offer_id, "status": "WAITING_HUMAN", "intervention_id": key}
                else:
                    return {"offer_id": offer_id, "status": "WAITING_HUMAN", "intervention_id": key}
            button = page.get_by_role("button", name=re.compile(r"submit|send|apply|postuler|envoyer|soumettre", re.I))
            if not button.count():
                key = _human_intervention(db, offer_id, "Bouton de soumission non identifié", [])
                return {"offer_id": offer_id, "status": "WAITING_HUMAN", "intervention_id": key}
            submit_attempted = True
            _checkpoint(db, offer_id, "SUBMISSION_CLICKING", host=urlsplit(page.url).hostname)
            button.first.click(timeout=5000)
            page.wait_for_load_state("domcontentloaded", timeout=15000)
            body = page.locator("body").inner_text(timeout=5000)
            if re.search(r"application (?:has been )?submitted|thank you for applying|candidature (?:a été )?envoyée|merci pour votre candidature|application received", body, re.I):
                evidence = f"Confirmation explicite observée le {_now()} sur {urlsplit(page.url).hostname}; contenu non conservé."
                db.execute("UPDATE applications SET status='SUBMITTED',submitted_at=?,receipt_evidence=?,verification_status='confirmation explicite',verification_evidence=?,updated_at=? WHERE offer_id=?",
                           (_now(), evidence, evidence, _now(), offer_id)); db.commit()
                return {"offer_id": offer_id, "status": "SUBMITTED", "receipt_evidence": evidence}
            key = _human_intervention(db, offer_id, "Confirmation de réception non détectée", [],
                                      application_status="SUBMISSION_UNCERTAIN")
            return {"offer_id": offer_id, "status": "SUBMISSION_UNCERTAIN", "intervention_id": key,
                    "reason": "Aucune confirmation explicite; SUBMITTED non attribué"}
    except (ApplicationError, QuotaExceededError):
        if not submit_attempted:
            db.execute("UPDATE applications SET status='APPROVED',updated_at=? WHERE offer_id=? AND status='SUBMITTING'",
                       (_now(), offer_id)); db.commit()
        raise
    except Exception as exc:
        error_type, message = _safe_error(exc)
        if 'submit_attempted' in locals() and submit_attempted:
            _human_intervention(db, offer_id, "Soumission possiblement envoyée; vérification manuelle requise", [],
                                application_status="SUBMISSION_UNCERTAIN")
        else:
            db.execute("UPDATE applications SET status='APPROVED',error_type=?,error_message=?,updated_at=? WHERE offer_id=? AND status='SUBMITTING'",
                       (error_type, message, _now(), offer_id)); db.commit()
        raise ApplicationError(f"Reprise interrompue ({error_type}); confirmation non supposée.") from exc
    finally:
        db.close()


def list_applications(*, db_file: str | Path = DB_FILE) -> list[dict[str, Any]]:
    db = _connect(db_file)
    try:
        rows = db.execute("SELECT offer_id,company,title,status,application_url,documents_json,prepared_at,approved_at,submitted_at,missing_info_json,error_type FROM applications ORDER BY updated_at DESC").fetchall()
        result = []
        for row in rows:
            documents = json.loads(row["documents_json"] or "{}")
            result.append({key: row[key] for key in row.keys()
                           if key not in {"missing_info_json", "documents_json"}} |
                          {"missing_info": json.loads(row["missing_info_json"]),
                           "channel": documents.get("channel", "web"),
                           "email_draft_path": documents.get("email_draft_path")})
        return result
    finally:
        db.close()


def main() -> int:
    parser = argparse.ArgumentParser(description="Préparer, valider et reprendre des candidatures.")
    commands = parser.add_subparsers(dest="command", required=True)
    prep = commands.add_parser("prepare", help="Remplir un formulaire autorisé sans soumettre.")
    prep.add_argument("--offer-id", required=True); prep.add_argument("--local-test", action="store_true", help=argparse.SUPPRESS)
    pending = commands.add_parser("pending", help="Lister la file SQLite locale."); pending.add_argument("--db", default=str(DB_FILE))
    approve = commands.add_parser("approve", help="Approbation humaine explicite, IDs répétés possibles.")
    approve.add_argument("--offer-id", action="append", required=True); approve.add_argument("--by", default="candidate"); approve.add_argument("--db", default=str(DB_FILE))
    resume = commands.add_parser("resume", help="Soumettre une candidature déjà approuvée."); resume.add_argument("--offer-id", required=True)
    resume.add_argument("--local-test", action="store_true", help=argparse.SUPPRESS)
    auto = commands.add_parser("auto-apply", help="Consulter ou contrôler l'autorisation globale d'envoi.")
    auto.add_argument("--enable", action="store_true"); auto.add_argument("--disable", action="store_true")
    auto.add_argument("--daily-limit", type=int); auto.add_argument("--confirm")
    auto.add_argument("--db", default=str(DB_FILE))
    history = commands.add_parser("import-gmail-history", help="Importer les confirmations historiques via Gmail en lecture seule.")
    history.add_argument("--max-messages", type=int, default=500); history.add_argument("--db", default=str(DB_FILE))
    args = parser.parse_args(); logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(name)s %(message)s")
    try:
        if args.command == "auto-apply":
            if args.enable and args.disable:
                raise ApplicationError("Choisir --enable ou --disable, pas les deux.")
            if args.enable:
                confirmation = args.confirm
                if confirmation is None:
                    confirmation = input("Pour autoriser globalement les envois admissibles, tapez ACTIVER AUTO_APPLY : ").strip()
                result = configure_auto_apply(enabled=True, daily_limit=args.daily_limit or 3,
                                              confirmation=confirmation, db_file=args.db)
            elif args.disable:
                current_limit = auto_apply_settings(db_file=args.db)["daily_limit"]
                result = configure_auto_apply(enabled=False, daily_limit=args.daily_limit or current_limit, db_file=args.db)
            else:
                result = auto_apply_settings(db_file=args.db)
        elif args.command == "import-gmail-history":
            from src.agents.application_history import import_gmail_history
            result = import_gmail_history(db_file=args.db, max_messages=args.max_messages)
        else:
            result = (prepare_application(args.offer_id, local_test=args.local_test) if args.command == "prepare" else
                  list_applications(db_file=args.db) if args.command == "pending" else
                  {"approved": approve_applications(args.offer_id, db_file=args.db, approver=args.by)} if args.command == "approve" else
                  resume_approved(args.offer_id, local_test=args.local_test))
    except (ApplicationError, MatchingSetupError, QuotaExceededError, ValueError, RuntimeError) as exc:
        print(f"Candidature interrompue en sécurité : {exc}", file=sys.stderr); return 2
    print(json.dumps(result, ensure_ascii=False, indent=2)); return 0


if __name__ == "__main__":
    raise SystemExit(main())
