"""Read-only import of application confirmations from the existing Gmail OAuth client."""
from __future__ import annotations

import base64
import email.utils
import re
import json
import time
from datetime import datetime, timezone
from email.header import decode_header, make_header
from email.parser import BytesParser
from email.policy import default
from html.parser import HTMLParser
from typing import Any
from urllib.parse import urlsplit

from dotenv import load_dotenv

from src.agents import application_agent as ledger
from src.collectors.gmail_alerts import GmailAlertCollector


HISTORY_QUERY = (
    '{"thank you for applying" "thanks for applying" "application received" '
    '"we have received your application" "your application to" "candidature reçue" '
    '"nous avons reçu votre candidature" "votre candidature a bien été reçue" '
    '"accusé de réception" "interview invitation" "invitation to interview" '
    '"entretien" "application update" "your application status"}'
)


class GmailHistoryError(RuntimeError):
    """Safe Gmail history import failure (message content and token are never included)."""
REFERENCE_RE = re.compile(r"\b(?:reference|ref|job|requisition|posting|offer|id|référence|offre)\s*[:#-]?\s*([A-Z0-9][A-Z0-9_-]{3,})\b", re.I)
COMPANY_TITLE_RE = (
    re.compile(r"(?:application|candidature)\s+(?:for|à|au|aux?)\s+(.+?)\s+(?:at|chez|pour)\s+(.+)$", re.I),
    re.compile(r"(?:your application to|application to)\s+(.+?)\s+(?:for|as)\s+(.+)$", re.I),
    re.compile(r"(?:candidature chez)\s+(.+?)\s+(?:pour|au poste de|au titre de)\s+(.+)$", re.I),
)


class _Links(HTMLParser):
    def __init__(self) -> None:
        super().__init__()
        self.urls: list[str] = []

    def handle_starttag(self, tag: str, attrs: list[tuple[str, str | None]]) -> None:
        if tag.casefold() == "a":
            href = dict(attrs).get("href")
            if href and urlsplit(href).scheme == "https":
                self.urls.append(href)


def _norm(value: str | None) -> str:
    return " ".join(re.sub(r"[^a-z0-9]+", " ", (value or "").casefold()).split())


def _tokens(value: str | None) -> set[str]:
    return {item for item in _norm(value).split() if len(item) > 2}


def _parse(record: dict[str, Any]) -> dict[str, Any] | None:
    try:
        raw = base64.urlsafe_b64decode(str(record["raw"]) + "==")
        message = BytesParser(policy=default).parsebytes(raw)
    except (KeyError, ValueError, TypeError):
        return None
    subject = str(make_header(decode_header(str(message.get("subject", ""))))).strip()
    plain: list[str] = []
    html: list[str] = []
    for part in message.walk() if message.is_multipart() else [message]:
        if part.get_content_disposition() == "attachment" or part.get_content_type() not in {"text/plain", "text/html"}:
            continue
        try:
            (html if part.get_content_type() == "text/html" else plain).append(part.get_content())
        except (LookupError, UnicodeDecodeError):
            continue
    html_text = " ".join(re.sub(r"<[^>]+>", " ", item) for item in html)
    text = " ".join([subject, *plain, html_text])
    company = title = None
    for index, pattern in enumerate(COMPANY_TITLE_RE):
        match = pattern.search(subject)
        if match:
            first, second = match.group(1).strip(" -:|"), match.group(2).strip(" -:|")
            company, title = (second, first) if index == 0 else (first, second)
            break
    if not title:
        title_match = re.search(r"(?:position|role|poste|intitulé)\s*[:：-]\s*([^|\n.;]{3,120})", text, re.I)
        title = title_match.group(1).strip() if title_match else None
    if not company:
        company_match = re.search(r"(?:at|from|chez|de la part de)\s+([A-Z][\w&.' -]{2,70})", subject)
        company = company_match.group(1).strip(" -:|") if company_match else None
    if not company and not title:
        return None
    kind = "RECRUITER_RESPONSE" if re.search(
        r"interview|entretien|screening call|invitation to interview|unfortunately|we regret|regrettons|"
        r"refus|rejection|rejected|not selected|pas retenu|pas retenue|ne donnons pas suite|"
        r"candidature n.{0,3}est pas retenue|application update|application status|mise à jour de votre candidature",
        text, re.I,
    ) else "APPLICATION_CONFIRMATION"
    date_value = None
    try:
        date_value = email.utils.parsedate_to_datetime(str(message.get("date"))).astimezone(timezone.utc).isoformat()
    except (TypeError, ValueError, OverflowError, AttributeError):
        pass
    try:
        if record.get("internalDate") is not None:
            date_value = datetime.fromtimestamp(int(record["internalDate"]) / 1000, tz=timezone.utc).isoformat()
    except (TypeError, ValueError, OverflowError):
        pass
    links = _Links()
    for fragment in html:
        links.feed(fragment)
    official_url = next((url for url in links.urls if not any(
        marker in url.casefold() for marker in ("unsubscribe", "preferences", "privacy", "mailto:")
    )), None)
    ref = REFERENCE_RE.search(text)
    return {"message_id": str(record.get("id") or ""), "company": company, "title": title,
            "received_at": date_value, "reference_id": ref.group(1) if ref else None,
            "official_url": official_url, "message_kind": kind}


def _match(db, item: dict[str, Any]) -> tuple[str, str | None, str | None]:
    if item.get("ambiguous_role"):
        return "NEEDS_CONFIRMATION", None, "Le message semble concerner plusieurs postes; confirmation nécessaire"
    if item["official_url"]:
        try:
            canonical = ledger._canonical_url(item["official_url"])
            row = db.execute("SELECT offer_id,company,title FROM applications WHERE canonical_url=?", (canonical,)).fetchone()
            if row:
                return "MATCHED_EXISTING", row["offer_id"], "Lien officiel identique"
        except ledger.ApplicationError:
            pass
    refs = [row for row in db.execute("SELECT offer_id,company,title FROM applications")
            if item["reference_id"] and item["reference_id"].casefold() in
            f"{row['company']} {row['title']} {row['offer_id']}".casefold()]
    if len(refs) == 1:
        return "MATCHED_EXISTING", refs[0]["offer_id"], "Référence d'offre identique"
    historical_exact = []
    historical_possible = []
    for row in db.execute("SELECT message_id,company,title,reference_id FROM gmail_application_history"):
        if item["reference_id"] and row["reference_id"] and item["reference_id"].casefold() == row["reference_id"].casefold():
            historical_exact.append(row)
            continue
        if _norm(item["company"]) and _norm(item["company"]) == _norm(row["company"]):
            a, b = _tokens(item["title"]), _tokens(row["title"])
            overlap = len(a & b) / max(1, min(len(a), len(b)))
            if a and b and overlap >= 0.9:
                historical_exact.append(row)
            elif a and b and overlap >= 0.55:
                historical_possible.append(row)
    if historical_exact:
        return "DUPLICATE_HISTORY", None, "Confirmation déjà importée pour la même entreprise et le même intitulé/référence"
    if historical_possible:
        return "NEEDS_CONFIRMATION", None, "Doublon Gmail possible; intitulés proches à confirmer"
    candidates = []
    for row in db.execute("SELECT offer_id,company,title FROM applications"):
        if _norm(item["company"]) and _norm(item["company"]) == _norm(row["company"]):
            a, b = _tokens(item["title"]), _tokens(row["title"])
            overlap = len(a & b) / max(1, min(len(a), len(b)))
            if a and b and overlap >= 0.75:
                candidates.append(row)
    if len(candidates) == 1:
        return "MATCHED_EXISTING", candidates[0]["offer_id"], "Entreprise et intitulé proches"
    if len(candidates) > 1 or (item["company"] and not item["title"]) or not item["company"] or not item["title"]:
        return "NEEDS_CONFIRMATION", None, "Doublon possible; poste distinct ou même candidature à confirmer"
    return "IMPORTED", None, "Aucun doublon certain détecté"


def import_gmail_history_metadata(items: list[dict[str, Any]], *,
                                 db_file: str = "data/applications/applications.sqlite3") -> dict[str, int]:
    """Persist metadata extracted from Gmail readonly; never accepts message bodies."""
    normalized = []
    for raw in items:
        message_id = str(raw.get("message_id") or "")
        if not message_id:
            continue
        kind = str(raw.get("message_kind") or "APPLICATION_CONFIRMATION")
        if kind not in {"APPLICATION_CONFIRMATION", "RECRUITER_RESPONSE"}:
            kind = "APPLICATION_CONFIRMATION"
        normalized.append({
            "message_id": message_id, "company": str(raw["company"]).strip() if raw.get("company") else None,
            "title": str(raw["title"]).strip() if raw.get("title") else None,
            "received_at": str(raw["received_at"]) if raw.get("received_at") else None,
            "reference_id": str(raw["reference_id"]) if raw.get("reference_id") else None,
            "official_url": str(raw["official_url"]) if raw.get("official_url") else None,
            "message_kind": kind, "ambiguous_role": bool(raw.get("ambiguous_role")),
        })
    return _persist_items(normalized, db_file=db_file, fetched=len(items), mark_synced=False)


def _persist_items(items: list[dict[str, Any]], *, db_file: str, fetched: int,
                   mark_synced: bool = False) -> dict[str, int]:
    db = ledger._connect(db_file)
    counts = {"fetched": fetched, "imported": 0, "matched": 0, "duplicate_history": 0,
              "needs_confirmation": 0, "ignored": max(0, fetched - len(items))}
    try:
        for item in items:
            if db.execute("SELECT 1 FROM gmail_application_history WHERE message_id=?", (item["message_id"],)).fetchone():
                continue
            state, offer_id, reason = _match(db, item)
            db.execute("INSERT INTO gmail_application_history(message_id,company,title,received_at,reference_id,official_url,message_kind,import_state,matched_offer_id,match_reason,created_at) VALUES(?,?,?,?,?,?,?,?,?,?,?)",
                       (item["message_id"], item["company"], item["title"], item["received_at"],
                        item["reference_id"], item["official_url"], item["message_kind"], state, offer_id,
                        reason, datetime.now(timezone.utc).isoformat()))
            if state == "MATCHED_EXISTING" and item["message_kind"] == "RECRUITER_RESPONSE":
                db.execute("UPDATE applications SET status='RECRUITER_RESPONSE',verification_status='GMAIL_RESPONSE',updated_at=? "
                           "WHERE offer_id=? AND submitted_at IS NOT NULL AND status IN "
                           "('SUBMITTED','SENT_MANUALLY','SENT_UNVERIFIED','RECRUITER_RESPONSE')",
                           (item["received_at"] or datetime.now(timezone.utc).isoformat(), offer_id))
                db.execute("INSERT OR IGNORE INTO application_events(event_id,offer_id,event_type,note,created_at) VALUES(?,?,?,?,?)",
                           ("gmail:" + item["message_id"], offer_id, "RECRUITER_RESPONSE",
                            "Réponse recruteur détectée dans Gmail; contenu à consulter dans la boîte mail.",
                            item["received_at"] or datetime.now(timezone.utc).isoformat()))
            if state == "MATCHED_EXISTING" and item["message_kind"] == "APPLICATION_CONFIRMATION":
                app_row = db.execute("SELECT status,submitted_at FROM applications WHERE offer_id=?", (offer_id,)).fetchone()
                sent_states = {"SUBMITTED", "SENT_MANUALLY", "SENT_UNVERIFIED", "SUBMISSION_UNCERTAIN",
                               "RECRUITER_RESPONSE", "INTERVIEW", "REJECTED_BY_EMPLOYER"}
                if app_row and not app_row["submitted_at"] and app_row["status"] not in sent_states | {"DECLINED"}:
                    sent_at = item["received_at"] or datetime.now(timezone.utc).isoformat()
                    evidence = "Confirmation Gmail rapprochée par lien, référence ou intitulé certain."
                    db.execute("UPDATE applications SET status='SUBMITTED',submitted_at=?,verification_status='GMAIL_CONFIRMATION',"
                               "verification_evidence=?,receipt_evidence=?,updated_at=? WHERE offer_id=?",
                               (sent_at, evidence, evidence, sent_at, offer_id))
                    db.execute("INSERT OR IGNORE INTO application_events(event_id,offer_id,event_type,note,created_at) VALUES(?,?,?,?,?)",
                               ("gmail:" + item["message_id"], offer_id, "SUBMITTED", evidence, sent_at))
            if state == "MATCHED_EXISTING":
                counts["matched"] += 1
            elif state == "NEEDS_CONFIRMATION":
                counts["needs_confirmation"] += 1
            elif state == "DUPLICATE_HISTORY":
                counts["duplicate_history"] += 1
            else:
                counts["imported"] += 1
        if mark_synced:
            synced_at = datetime.now(timezone.utc).isoformat()
            db.execute("INSERT INTO application_runtime_settings(setting_key,setting_value,updated_at) "
                       "VALUES('gmail_history_last_sync',?,?) ON CONFLICT(setting_key) DO UPDATE SET "
                       "setting_value=excluded.setting_value,updated_at=excluded.updated_at",
                       (synced_at, synced_at))
        db.commit()
        return counts
    finally:
        db.close()


def import_gmail_history(*, db_file: str = "data/applications/applications.sqlite3",
                         max_messages: int = 500, collector: GmailAlertCollector | None = None,
                         incremental: bool = False) -> dict[str, int]:
    """Fetch only matching messages through Gmail readonly; persist metadata, never message bodies."""
    load_dotenv(ledger.PROJECT_ROOT / ".env")
    if not 1 <= int(max_messages) <= 1000:
        raise ValueError("--max-messages doit être compris entre 1 et 1000.")
    client = collector or GmailAlertCollector(query=HISTORY_QUERY, max_messages=max_messages)
    query = HISTORY_QUERY
    if incremental:
        db = ledger._connect(db_file)
        try:
            latest = db.execute("SELECT MAX(received_at) FROM gmail_application_history").fetchone()[0]
        finally:
            db.close()
        try:
            from datetime import timedelta
            anchor = datetime.fromisoformat(latest) if latest else datetime.now(timezone.utc)
            query += " after:" + (anchor - timedelta(days=2)).strftime("%Y/%m/%d")
        except (TypeError, ValueError):
            query += " newer_than:2d"
    # Do not refresh OAuth credentials here: importing history must not rewrite
    # the user's local secrets/token file.
    if collector is not None:  # explicit transport/token test injection only
        token = client._access_token()
    else:
        try:
            token_data = json.loads(client.token_file.read_text(encoding="utf-8"))
            if not token_data.get("access_token") or float(token_data.get("expires_at", 0)) <= time.time() + 60:
                raise GmailHistoryError("Jeton Gmail absent ou expiré; aucune actualisation du secret n'a été tentée.")
            scopes = str(token_data.get("scope") or "")
            if scopes and "gmail.readonly" not in scopes:
                raise GmailHistoryError("Le jeton Gmail n'inclut pas le scope de lecture seule requis.")
            token = token_data["access_token"]
        except (OSError, ValueError, TypeError) as exc:
            raise GmailHistoryError("Jeton Gmail local indisponible; aucune modification des secrets n'a été tentée.") from exc
    headers = {"Authorization": f"Bearer {token}"}
    records: list[dict[str, Any]] = []
    page_token = None
    try:
        while len(records) < min(max_messages, 1000):
            params: dict[str, Any] = {"q": query, "maxResults": min(100, max_messages - len(records))}
            if page_token:
                params["pageToken"] = page_token
            listing = client._get(f"{client.api_root}/messages", headers, params)
            messages = listing.get("messages", [])
            for ref in messages:
                if len(records) >= min(max_messages, 1000):
                    break
                records.append(client._get(f"{client.api_root}/messages/{ref['id']}", headers, {"format": "raw"}))
            page_token = listing.get("nextPageToken")
            if not page_token or not messages:
                break
    except Exception as exc:
        raise GmailHistoryError(f"Lecture Gmail interrompue ({type(exc).__name__}); le jeton local n'a pas été modifié.") from exc
    db = ledger._connect(db_file)
    counts = {"fetched": len(records), "imported": 0, "matched": 0, "duplicate_history": 0,
              "needs_confirmation": 0, "ignored": 0}
    try:
        for raw in records:
            item = _parse(raw)
            if not item or not item["message_id"]:
                counts["ignored"] += 1
                continue
            if db.execute("SELECT 1 FROM gmail_application_history WHERE message_id=?", (item["message_id"],)).fetchone():
                continue
            state, offer_id, reason = _match(db, item)
            db.execute("INSERT INTO gmail_application_history(message_id,company,title,received_at,reference_id,official_url,message_kind,import_state,matched_offer_id,match_reason,created_at) VALUES(?,?,?,?,?,?,?,?,?,?,?)",
                       (item["message_id"], item["company"], item["title"], item["received_at"],
                        item["reference_id"], item["official_url"], item["message_kind"], state, offer_id,
                        reason, datetime.now(timezone.utc).isoformat()))
            if state == "MATCHED_EXISTING" and item["message_kind"] == "RECRUITER_RESPONSE":
                event = "RECRUITER_RESPONSE"
                db.execute("UPDATE applications SET status='RECRUITER_RESPONSE',verification_status='GMAIL_RESPONSE',updated_at=? "
                           "WHERE offer_id=? AND submitted_at IS NOT NULL AND status IN "
                           "('SUBMITTED','SENT_MANUALLY','SENT_UNVERIFIED','RECRUITER_RESPONSE')",
                           (item["received_at"] or datetime.now(timezone.utc).isoformat(), offer_id))
                db.execute("INSERT OR IGNORE INTO application_events(event_id,offer_id,event_type,note,created_at) VALUES(?,?,?,?,?)",
                           ("gmail:" + item["message_id"], offer_id, event,
                            "Réponse recruteur détectée dans Gmail; contenu à consulter dans la boîte mail.",
                            item["received_at"] or datetime.now(timezone.utc).isoformat()))
            if state == "MATCHED_EXISTING" and item["message_kind"] == "APPLICATION_CONFIRMATION":
                app_row = db.execute("SELECT status,submitted_at FROM applications WHERE offer_id=?", (offer_id,)).fetchone()
                sent_states = {"SUBMITTED", "SENT_MANUALLY", "SENT_UNVERIFIED", "SUBMISSION_UNCERTAIN",
                               "RECRUITER_RESPONSE", "INTERVIEW", "REJECTED_BY_EMPLOYER"}
                if app_row and not app_row["submitted_at"] and app_row["status"] not in sent_states | {"DECLINED"}:
                    sent_at = item["received_at"] or datetime.now(timezone.utc).isoformat()
                    evidence = "Confirmation Gmail rapprochée par lien, référence ou intitulé certain."
                    db.execute("UPDATE applications SET status='SUBMITTED',submitted_at=?,verification_status='GMAIL_CONFIRMATION',"
                               "verification_evidence=?,receipt_evidence=?,updated_at=? WHERE offer_id=?",
                               (sent_at, evidence, evidence, sent_at, offer_id))
                    db.execute("INSERT OR IGNORE INTO application_events(event_id,offer_id,event_type,note,created_at) VALUES(?,?,?,?,?)",
                               ("gmail:" + item["message_id"], offer_id, "SUBMITTED", evidence, sent_at))
            if state == "MATCHED_EXISTING":
                counts["matched"] += 1
            elif state == "NEEDS_CONFIRMATION":
                counts["needs_confirmation"] += 1
            elif state == "DUPLICATE_HISTORY":
                counts["duplicate_history"] += 1
            else:
                counts["imported"] += 1
        synced_at = datetime.now(timezone.utc).isoformat()
        db.execute("INSERT INTO application_runtime_settings(setting_key,setting_value,updated_at) "
                   "VALUES('gmail_history_last_sync',?,?) ON CONFLICT(setting_key) DO UPDATE SET "
                   "setting_value=excluded.setting_value,updated_at=excluded.updated_at",
                   (synced_at, synced_at))
        db.commit()
        return counts
    finally:
        db.close()
