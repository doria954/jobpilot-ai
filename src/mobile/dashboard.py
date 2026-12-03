"""Authenticated, Tailscale-only mobile dashboard backed by the application SQLite ledger."""
from __future__ import annotations

import asyncio
import base64
import hashlib
import hmac
import html
import json
import os
import re
import secrets
import time
import unicodedata
from contextlib import asynccontextmanager
from datetime import datetime, timezone
from pathlib import Path
from typing import Any
from urllib.parse import parse_qs
from urllib.parse import urlsplit
from zoneinfo import ZoneInfo

from dotenv import load_dotenv
from fastapi import Depends, FastAPI, HTTPException, Request, Response
from fastapi.responses import FileResponse, HTMLResponse, RedirectResponse
from fastapi.security import HTTPBasic, HTTPBasicCredentials

from src.agents import application_agent as applications
from src.automation import automation_overview
from src.mobile.notifications import notification_tick

security = HTTPBasic(auto_error=False)


def _configuration() -> dict[str, str]:
    load_dotenv()
    return {
        "username": os.getenv("MOBILE_DASHBOARD_USERNAME", "").strip(),
        "password": os.getenv("MOBILE_DASHBOARD_PASSWORD", ""),
        "base_url": os.getenv("MOBILE_BASE_URL", "").strip().rstrip("/"),
        "notify_email": os.getenv("MOBILE_NOTIFICATION_EMAIL", "").strip(),
        "novnc_path": os.getenv("MOBILE_NOVNC_PATH", "/novnc").rstrip("/"),
    }


def _process_alive(pid: Any) -> bool:
    try:
        pid = int(pid)
        if pid <= 1:
            return False
        os.kill(pid, 0)
        return True
    except (TypeError, ValueError, OSError):
        return False


async def _authenticate(credentials: HTTPBasicCredentials | None = Depends(security)) -> str:
    config = _configuration()
    if len(config["password"]) < 16 or not config["username"]:
        raise HTTPException(status_code=503, detail="Interface mobile non configurée.")
    if (credentials is None
            or not secrets.compare_digest(credentials.username, config["username"])
            or not secrets.compare_digest(credentials.password, config["password"])):
        raise HTTPException(status_code=401, detail="Authentification requise.",
                            headers={"WWW-Authenticate": 'Basic realm="JobPilot AI"'})
    return credentials.username


def _csrf_token() -> str:
    password = _configuration()["password"].encode()
    issued = str(int(time.time()))
    nonce = secrets.token_urlsafe(18)
    payload = f"{issued}.{nonce}"
    signature = base64.urlsafe_b64encode(hmac.new(password, payload.encode(), hashlib.sha256).digest()).decode().rstrip("=")
    return f"{payload}.{signature}"


def _verify_csrf(token: str) -> bool:
    try:
        issued, nonce, signature = token.split(".", 2)
        age = int(time.time()) - int(issued)
    except (ValueError, TypeError):
        return False
    if not nonce or age < 0 or age > 1800:
        return False
    expected = hmac.new(_configuration()["password"].encode(), f"{issued}.{nonce}".encode(), hashlib.sha256).digest()
    try:
        supplied = base64.urlsafe_b64decode(signature + "=" * (-len(signature) % 4))
    except (ValueError, TypeError):
        return False
    return hmac.compare_digest(supplied, expected)


def _html(content: str, *, status_code: int = 200) -> HTMLResponse:
    return HTMLResponse(content, status_code=status_code, headers={
        "Cache-Control": "no-store, private", "X-Content-Type-Options": "nosniff",
        "X-Frame-Options": "DENY", "Referrer-Policy": "no-referrer",
        "Content-Security-Policy": "default-src 'none'; style-src 'unsafe-inline'; form-action 'self'; base-uri 'none'; frame-ancestors 'none'",
    })


class _PrivateHeadersMiddleware:
    """Add privacy headers without BaseHTTPMiddleware request-body buffering."""
    def __init__(self, app):
        self.app = app

    async def __call__(self, scope, receive, send):
        if scope.get("type") != "http":
            await self.app(scope, receive, send)
            return
        defaults = [
            (b"cache-control", b"no-store, private"),
            (b"x-content-type-options", b"nosniff"),
            (b"x-frame-options", b"DENY"),
            (b"referrer-policy", b"no-referrer"),
        ]
        async def send_with_headers(message):
            if message.get("type") == "http.response.start":
                headers = list(message.get("headers", []))
                present = {key.lower() for key, _value in headers}
                headers.extend((key, value) for key, value in defaults if key not in present)
                message = {**message, "headers": headers}
            await send(message)
        await self.app(scope, receive, send_with_headers)


CSS = """<meta name=viewport content='width=device-width,initial-scale=1'><style>
:root{font:16px system-ui,sans-serif;color:#17212b;background:#f4f6f8}body{max-width:920px;margin:auto;padding:1rem 1rem 6rem}
a{color:#0645ad;overflow-wrap:anywhere}header,section,article{background:white;border:1px solid #dce2e7;border-radius:12px;padding:1rem;margin:.8rem 0}
h1{font-size:1.45rem}h2{font-size:1.15rem}.grid{display:grid;grid-template-columns:repeat(auto-fit,minmax(220px,1fr));gap:.7rem}
.muted{color:#52606d}.status{font-weight:700}.warn{background:#fff6dc;padding:.7rem;border-radius:8px}button{font:inherit;padding:.65rem .9rem;margin:.3rem .2rem .2rem 0;border:0;border-radius:8px;background:#174ea6;color:white}
button.secondary{background:#4d5966}label{display:block;margin:.5rem 0}input[type=text],textarea{box-sizing:border-box;width:100%;padding:.6rem;border:1px solid #9ca8b3;border-radius:6px}textarea{min-height:5rem}
.item{border-bottom:1px solid #e3e7eb;padding:.8rem 0}.bad{color:#9a3412}.good{color:#166534}.notice{padding:.75rem;border-radius:8px;margin:.7rem 0}.notice.success{background:#e8f5e9;color:#166534}.notice.error{background:#fff0f0;color:#9a3412}pre{white-space:pre-wrap;overflow-wrap:anywhere}
.tabs{position:fixed;z-index:5;bottom:0;left:0;right:0;display:flex;gap:.2rem;overflow-x:auto;background:#fff;border-top:1px solid #cbd5df;padding:.45rem max(.5rem,calc((100vw - 920px)/2));box-shadow:0 -2px 8px #17212b22}.tabs a{white-space:nowrap;padding:.55rem .65rem;border-radius:8px;text-decoration:none;color:#17212b}.tabs a[aria-current=page]{background:#174ea6;color:#fff}.auto-state{position:sticky;top:0;z-index:3}
</style>"""


def _e(value: Any) -> str:
    return html.escape(str(value if value is not None else ""), quote=True)


def _dedupe_texts(values: Any) -> list[str]:
    values = [values] if isinstance(values, str) else values or []
    result, seen = [], set()
    for value in values or []:
        text = " ".join(str(value).split()).strip()
        if not text:
            continue
        key = _text_key(text)
        if key and key not in seen:
            seen.add(key)
            result.append(text)
    return result


def _text_key(value: str) -> str:
    value = re.sub(r"^\s*é?ligibilité à confirmer\s*:\s*", "", str(value), flags=re.I)
    key = unicodedata.normalize("NFKD", value).encode("ascii", "ignore").decode().casefold()
    return " ".join(re.sub(r"[^a-z0-9]+", " ", key).split())


def _official_url(value: Any) -> str:
    candidate = str(value or "").strip()
    parsed = urlsplit(candidate)
    if parsed.scheme == "https" and parsed.hostname and parsed.username is None and parsed.password is None:
        return candidate
    return ""


def _read_json(path: Path) -> dict[str, Any]:
    try:
        value = json.loads(path.read_text(encoding="utf-8"))
        return value if isinstance(value, dict) else {}
    except (OSError, json.JSONDecodeError):
        return {}


def _publication_dates(offer_ids: list[str]) -> dict[str, str]:
    """Read publication timestamps from the existing Silver parquet when needed."""
    if not offer_ids:
        return {}
    silver = applications.PROJECT_ROOT / "data/silver/offers.parquet"
    if not silver.is_file():
        return {}
    try:
        import duckdb
        placeholders = ",".join("?" for _ in offer_ids)
        with duckdb.connect() as db:
            rows = db.execute(
                f"SELECT offer_id, published_at FROM read_parquet(?) WHERE offer_id IN ({placeholders})",
                [str(silver), *offer_ids],
            ).fetchall()
        return {str(offer_id): published.isoformat() for offer_id, published in rows if published}
    except Exception:
        return {}


def _application_rows(db_file: str | Path) -> list[dict[str, Any]]:
    db = applications._connect(db_file)
    try:
        rows = db.execute("SELECT * FROM applications ORDER BY updated_at DESC").fetchall()
        return [dict(row) for row in rows]
    finally:
        db.close()


def _view_data(offer_id: str, *, db_file: str | Path, queue_file: str | Path,
               state_file: str | Path, site_config: str | Path = applications.SITE_CONFIG) -> dict[str, Any] | None:
    row = next((item for item in _application_rows(db_file) if item["offer_id"] == offer_id), None)
    if row is None:
        return None
    row["documents"] = _json_object(row.pop("documents_json", "{}"))
    row["form_state"] = _json_object(row.pop("form_state_json", "{}"))
    try:
        row["missing_info"] = _dedupe_texts(json.loads(row.pop("missing_info_json", "[]")))
    except (TypeError, json.JSONDecodeError):
        row["missing_info"] = []
    queue = _read_json(Path(queue_file))
    row["offer"] = next((item for item in queue.get("offers", []) if item.get("offer_id") == offer_id), {})
    state = _read_json(Path(state_file)).get("offers", {})
    row["orchestrator"] = state.get(offer_id, {}) if isinstance(state, dict) else {}
    db = applications._connect(db_file)
    try:
        language = str(row["offer"].get("language") or applications._detect_offer_language(row["offer"]))
        row["answers"] = applications.normalize_application_answers(
            applications.get_application_answers(offer_id, db_file=db_file), language=language)
        row["form_questions"] = applications.list_application_form_questions(offer_id, db_file=db_file)
        row["interventions"] = [dict(item) for item in db.execute(
            "SELECT intervention_id,reason,missing_fields_json,state,created_at,expires_at "
            "FROM human_interventions WHERE offer_id=? ORDER BY created_at DESC", (offer_id,)
        ).fetchall()]
    finally:
        db.close()
    row["approval_conditions"] = _dedupe_texts(_approval_conditions(row, site_config=site_config))
    row["events"] = applications.list_application_events(offer_id, db_file=db_file)
    return row


def _json_object(value: Any) -> dict[str, Any]:
    try:
        result = json.loads(value or "{}")
        return result if isinstance(result, dict) else {}
    except (TypeError, json.JSONDecodeError):
        return {}


def _approval_conditions(row: dict[str, Any], *, site_config: str | Path) -> list[str]:
    """Explain why a non-ready ledger row cannot yet be human-approved."""
    if row.get("status") == "WAITING_APPROVAL":
        return []
    conditions = list(row.get("missing_info") or [])
    offer = row.get("offer") or {}
    documents = row.get("documents") or _json_object(row.get("documents_json"))
    answers = row.get("answers") or {}
    state = row.get("orchestrator") or {}
    if row.get("status") == "PENDING":
        if not Path(str(documents.get("cv_pdf") or "")).is_file():
            conditions.append("CV personnalisé absent ou inaccessible.")
        if not Path(str(documents.get("cover_letter") or "")).is_file():
            conditions.append("Lettre personnalisée non préparée.")
        if not answers:
            conditions.append("Réponses du formulaire non préparées.")
        phase = row.get("form_state", {}).get("phase") if isinstance(row.get("form_state"), dict) else None
        if not phase:
            conditions.append("Préparation du formulaire non exécutée.")
    if offer:
        if offer.get("application_status") != "ouverte":
            conditions.append("Ouverture de la candidature non confirmée.")
        for item in applications._eligibility_confirmation_needed(offer):
            conditions.append(f"Éligibilité à confirmer : {item}")
        url = row.get("application_url") or offer.get("application_url") or ""
        try:
            applications._host_allowed(str(url), site_config)
        except (applications.ApplicationError, ValueError, TypeError):
            if not applications._email_application_route(offer):
                conditions.append("Aucune autorisation d'automatisation documentée; candidature manuelle requise.")
    if row.get("status") == "PENDING" and state.get("status") != "READY_FOR_HUMAN_VALIDATION":
        conditions.append("Le checkpoint CV de l'orchestrateur n'est pas prêt pour validation.")
    return _dedupe_texts(conditions)


STATUS_LABELS = {
    "PENDING": "Préparation à finaliser", "PREPARING": "Préparation en cours",
    "WAITING_APPROVAL": "À valider par vous", "APPROVED": "Approuvée — en attente de reprise",
    "WAITING_HUMAN": "Intervention nécessaire", "MANUAL_REQUIRED": "Candidature assistée prête",
    "SENT_MANUALLY": "Envoyée — En attente de réponse", "SENT_UNVERIFIED": "Envoi effectué — réception non vérifiée",
    "SUBMITTED": "Envoyée — confirmation reçue", "SUBMISSION_UNCERTAIN": "Envoi incertain — vérification requise",
    "WAITING_FOR_RESPONSE": "En attente de réponse",
    "RECRUITER_RESPONSE": "Réponse reçue", "INTERVIEW": "Entretien", "REJECTED_BY_EMPLOYER": "Refus du recruteur",
    "DECLINED": "Refusée par la candidate", "FAILED": "Échec de préparation",
    "SUBMITTING": "Envoi en cours", "PREPARING": "Préparation en cours",
}


def _status_label(status: str) -> str:
    return STATUS_LABELS.get(status, "État à vérifier")


def _mode_label(row: dict[str, Any]) -> str:
    docs = row.get("documents") or _json_object(row.get("documents_json"))
    status = row.get("status")
    sent_statuses = {"SENT_MANUALLY", "SENT_UNVERIFIED", "SUBMITTED", "RECRUITER_RESPONSE",
                     "INTERVIEW", "REJECTED_BY_EMPLOYER"}
    if docs.get("channel") == "manual" or status in {"MANUAL_REQUIRED", *sent_statuses}:
        sent = bool(row.get("submitted_at")) or status in sent_statuses
        return ("Assistée — envoyée manuellement" if sent
                else "Assistée — envoi à effectuer par la candidate")
    conditions = row.get("approval_conditions") or []
    if any("autorisation d'automatisation" in str(value) for value in conditions):
        return "Assistée — site sans autorisation d'automatisation"
    if docs.get("channel") in {"web", "email"} or row.get("status") in {"WAITING_APPROVAL", "APPROVED"}:
        return "Automatique — validation humaine obligatoire"
    if row.get("offer") and row.get("application_url"):
        return "Automatique — validation humaine obligatoire"
    return "À déterminer"


def _token_input(token: str) -> str:
    return f"<input type=hidden name=csrf value='{_e(token)}'>"


def _form(action: str, token: str, label: str, *, extra: str = "", css: str = "") -> str:
    return (f"<form method=post action='{_e(action)}'>{_token_input(token)}{extra}"
            f"<button class='{_e(css)}'>{_e(label)}</button></form>")


def _offer_geo_conflict(offer: dict[str, Any]) -> str | None:
    from src.search_scope import location_scope, is_gironde

    contract_text = " ".join(str(offer.get(key) or "") for key in ("contract_type", "title", "description")).casefold()
    is_stage = any(word in contract_text for word in ("stage", "stagiaire", "internship", "intern"))
    is_alternance = any(word in contract_text for word in ("alternance", "apprentissage", "apprentice", "apprenticeship", "work-study"))
    location = str(offer.get("location") or "")
    scope = location_scope(location)
    if is_stage and (scope == "outside" or (scope == "metropole" and not is_gironde(location))):
        return "stage limité à la Gironde"
    if is_alternance and scope == "outside":
        return "alternance hors France métropolitaine"
    return None


def _render_index(*, db_file: str | Path, queue_file: str | Path, state_file: str | Path,
                  site_config: str | Path = applications.SITE_CONFIG, tab: str = "home") -> str:
    tab = tab if tab in {"home", "search", "todo", "sent", "tracking", "settings"} else "home"
    token = _csrf_token()
    to_process_cards, sent_cards, declined_cards, opportunity_cards, incomplete_cards, excluded_geo_cards = [], [], [], [], [], []
    sent_statuses = {"SENT_MANUALLY", "SENT_UNVERIFIED", "SUBMITTED", "SUBMISSION_UNCERTAIN",
                     "RECRUITER_RESPONSE", "INTERVIEW", "REJECTED_BY_EMPLOYER"}
    selectable = 0
    historical_rows = []
    queue_offers = _read_json(Path(queue_file)).get("offers", [])
    states = _read_json(Path(state_file)).get("offers", {})
    application_rows = _application_rows(db_file)
    application_by_id = {row["offer_id"]: row for row in application_rows}
    offers = queue_offers if isinstance(queue_offers, list) else []
    db = applications._connect(db_file)
    try:
        previously_sent_roles = {
            str(item.get("offer_id") or "") for item in offers if isinstance(item, dict)
            and (applications._same_previously_sent_role(
                db, str(item.get("company") or ""), str(item.get("title") or ""))
                or ((prior := applications._same_gmail_history_role(
                    db, str(item.get("company") or ""), str(item.get("title") or ""))) and prior["certain"]))
        }
        historical_rows = [dict(row) for row in db.execute(
            "SELECT message_id,company,title,received_at,reference_id,official_url,message_kind,import_state,match_reason "
            "FROM gmail_application_history WHERE import_state!='DUPLICATE_HISTORY' ORDER BY received_at DESC LIMIT 200")]
    finally:
        db.close()
    publication_dates = _publication_dates([
        str(item.get("offer_id")) for item in offers if isinstance(item, dict) and item.get("offer_id")
    ])
    for row in application_rows:
        offer = next((item for item in offers
                      if item.get("offer_id") == row["offer_id"]), {})
        row["offer"] = offer
        row["documents"] = _json_object(row.get("documents_json"))
        row["form_state"] = _json_object(row.get("form_state_json"))
        try:
            row["missing_info"] = json.loads(row.get("missing_info_json") or "[]")
        except (TypeError, json.JSONDecodeError):
            row["missing_info"] = []
        row["answers"] = applications.get_application_answers(row["offer_id"], db_file=db_file)
        row["orchestrator"] = states.get(row["offer_id"], {}) if isinstance(states, dict) else {}
        conditions = _dedupe_texts([*_approval_conditions(row, site_config=site_config),
                                     *(row["orchestrator"].get("reservations") or [])])
        if row["status"] == "WAITING_APPROVAL":
            selectable += 1
        extra = (f"<label><input type=checkbox form=bulk-approval name=offer_id value='{_e(row['offer_id'])}'> "
                 "Inclure dans l'approbation groupée</label>" if row["status"] == "WAITING_APPROVAL" else "")
        conditions_html = ("<p class=warn>Réserves à confirmer : "
                           + _e("; ".join(conditions)) + "</p>") if conditions else ""
        official = _official_url(offer.get("source_url"))
        if not official:
            official = next((_official_url(url) for url in (offer.get("source_urls") or []) if _official_url(url)), "")
        if not official:
            official = _official_url(row.get("application_url") or offer.get("application_url"))
        official_html = f" · <a href='{_e(official)}' rel='noopener noreferrer' target=_blank>Annonce officielle</a>" if official else ""
        score = row["orchestrator"].get("matching_score")
        compatibility = ("compatible" if offer.get("queue_category") == "READY"
                         and offer.get("application_status") == "ouverte"
                         and offer.get("eligibility_status") == "compatible"
                         else "potentiellement compatible — réserves à confirmer" if offer
                         else "compatibilité à examiner")
        score_text = f"{_e(score)} / 100" if isinstance(score, (int, float)) else "Score non disponible"
        published = (offer.get("published_at") or offer.get("first_published_at")
                     or offer.get("posted_at") or offer.get("date_posted")
                     or publication_dates.get(row["offer_id"]))
        published_text = _e(published) if published else "Date de publication non disponible"
        available_documents = ", ".join(label for _kind, label in _document_rows(row["documents"])) or "aucun document"
        geo_conflict = _offer_geo_conflict(offer)
        if geo_conflict:
            compatibility = "hors périmètre géographique"
        human_action = ("Envoi manuel à effectuer depuis le lien officiel." if row["status"] == "MANUAL_REQUIRED"
                        else "Approbation humaine requise avant tout envoi." if row["status"] == "WAITING_APPROVAL"
                        else "Action disponible sur la fiche détaillée.")
        card = (f"<article><div class=item><a href='/applications/{_e(row['offer_id'])}'>"
                f"<strong>{_e(row.get('company'))}</strong> — {_e(row.get('title'))}</a>"
                f"<p class=status>{_e(_status_label(row['status']))}</p><p>Mode : {_e(_mode_label(row))}</p>"
                f"<p>Compatibilité : {_e(compatibility)} · Score : {score_text}</p>"
                f"<p>{_e(offer.get('location') or 'Localisation non renseignée')} · Publiée : {published_text}{official_html}</p>"
                f"<p>Dossier et documents : {_e(available_documents)} · Action humaine : {_e(human_action)}</p>"
                + (f"<p class=warn>Critère géographique : {_e(geo_conflict)} Offre exclue du traitement actif.</p>" if geo_conflict else "")
                + f"{conditions_html}{extra}</div></article>")
        if row["status"] == "DECLINED":
            declined_cards.append(card)
        elif row.get("submitted_at") or row["status"] in sent_statuses:
            sent_cards.append(card)
        elif geo_conflict:
            excluded_geo_cards.append(card)
        else:
            to_process_cards.append(card)

    from src.agents.orchestrator import _explicit_incompatibility
    for offer in offers:
        if not isinstance(offer, dict):
            continue
        offer_id = str(offer.get("offer_id") or "")
        if (not offer_id or offer_id in application_by_id or offer_id in previously_sent_roles
                or offer.get("queue_category") not in {"READY", "PREPARE_WITH_RESERVATIONS", "BLOCKED"}
                or offer.get("application_status") == "fermée"
                or offer.get("eligibility_status") == "incompatible"):
            continue
        try:
            blockers = _explicit_incompatibility(offer)
        except Exception:
            blockers = ["Critères obligatoires à vérifier avant toute préparation."]
        if blockers:
            continue
        if _offer_geo_conflict(offer):
            continue
        history_db = applications._connect(db_file)
        try:
            gmail_prior = applications._same_gmail_history_role(
                history_db, str(offer.get("company") or ""), str(offer.get("title") or ""))
        finally:
            history_db.close()
        state = states.get(offer_id, {}) if isinstance(states, dict) else {}
        state = state if isinstance(state, dict) else {}
        score = state.get("matching_score")
        match_path = Path(state_file).parent / offer_id / "matching.json"
        if score is None:
            match = _read_json(match_path)
            result_rows = match.get("results", [])
            if result_rows and isinstance(result_rows[0], dict):
                score = (result_rows[0].get("fit") or {}).get("score")
        score_text = f"{_e(score)} / 100" if isinstance(score, (int, float)) else "En attente de matching"
        can_prepare = (offer.get("queue_category") in {"READY", "PREPARE_WITH_RESERVATIONS"}
                       and offer.get("accessible_to_matching_and_cv") is not False and not gmail_prior)
        category = ("Doublon Gmail possible — confirmation requise" if gmail_prior else
                    "Compatible" if offer.get("queue_category") == "READY"
                    else "Potentiellement compatible — réserves à confirmer" if can_prepare
                    else "À vérifier — informations insuffisantes")
        reservations = _dedupe_texts([*(offer.get("reservations") or []),
                                       *(offer.get("eligibility_reasons") or [])])
        if gmail_prior:
            reservations = _dedupe_texts([*reservations,
                "Une confirmation Gmail concerne un intitulé proche; confirmez si déjà envoyé ou s'il s'agit d'un poste distinct."])
        if offer.get("application_status") != "ouverte":
            reservations = _dedupe_texts([*reservations,
                                          "Disponibilité non confirmée; vérifier l'annonce avant toute candidature."])
        reservations_html = ("<p class=warn>Réserves : " + _e("; ".join(reservations)) + "</p>"
                             if reservations else "")
        official = _official_url(offer.get("source_url"))
        if not official:
            source_urls = offer.get("source_urls") or []
            official = next((_official_url(url) for url in source_urls if _official_url(url)), "")
        if not official:
            official = _official_url(offer.get("application_url"))
        official_html = (f"<a href='{_e(official)}' rel='noopener noreferrer' target=_blank>Annonce officielle</a>"
                         if official else "Lien officiel non renseigné")
        published = (offer.get("published_at") or offer.get("first_published_at")
                     or offer.get("posted_at") or offer.get("date_posted")
                     or publication_dates.get(offer_id))
        published_text = _e(published) if published else "Date de publication non disponible"
        history_review = (f"<form method=post action='/opportunities/{_e(offer_id)}/gmail-history'>{_token_input(token)}"
                          f"<input type=hidden name=message_id value='{_e(gmail_prior['message_id'])}'>"
                          "<button name=action value=sent>Confirmer : déjà envoyé pour ce poste</button> "
                          "<button class=secondary name=action value=distinct>Confirmer : poste distinct</button></form>"
                          if gmail_prior else "")
        card_html = (
            f"<article><div class=item><strong>{_e(offer.get('company') or 'Entreprise non renseignée')}</strong> — "
            f"{_e(offer.get('title') or 'Intitulé non renseigné')}"
            f"<p class=status>{_e(category)} · Score : {score_text}</p>"
            f"<p>{_e(offer.get('location') or 'Localisation non renseignée')} · Publiée : {published_text}</p>"
            f"<p>{official_html}</p>{reservations_html}"
            + (f"<form method=post action='/opportunities/{_e(offer_id)}/prepare'>{_token_input(token)}"
               "<button>Préparer le dossier — sans envoi</button></form>"
               f"<form method=post action='/opportunities/{_e(offer_id)}/decline'>{_token_input(token)}"
               "<button class=secondary>Refuser cette offre</button></form>" if can_prepare else
               "<p>Fiche incomplète : aucune préparation ne sera lancée avant clarification.</p>")
            + history_review
            + "</div></article>"
        )
        if not can_prepare:
            incomplete_cards.append(card_html)
        else:
            opportunity_cards.append(card_html)
    grouped = (f"<form id=bulk-approval method=post action='/actions/approve-bulk'>{_token_input(token)}"
               "<button>Approuver les candidatures sélectionnées</button></form>") if selectable else ""
    automation = _automation_status_html(db_file, token, queue_offers=offers, states=states,
                                         site_config=site_config)
    history_cards = []
    for item in historical_rows:
        link = _official_url(item.get("official_url"))
        link_html = f" · <a href='{_e(link)}' rel='noopener noreferrer' target=_blank>Référence officielle</a>" if link else ""
        title = item.get("title") or "Intitulé à confirmer"
        received = item.get("received_at") or "Date non disponible"
        badge = "Confirmation d'envoi Gmail" if item["message_kind"] == "APPLICATION_CONFIRMATION" else "Échange recruteur Gmail"
        history_cards.append(f"<article><strong>{_e(item.get('company') or 'Entreprise à confirmer')}</strong> — {_e(title)}"
                             f"<p>{_e(badge)} · {_e(received)} · {_e(item.get('match_reason'))}{link_html}</p>"
                             f"<p class=muted>Référence : {_e(item.get('reference_id') or 'non disponible')} · {_e(item.get('import_state'))}</p>"
                             + (f"<form method=post action='/history/{_e(item['message_id'])}/link'>{_token_input(token)}"
                                "<label>Confirmer le rapprochement avec une candidature existante<select name=offer_id required>"
                                + "".join(f"<option value='{_e(candidate['offer_id'])}'>{_e(candidate.get('company'))} — {_e(candidate.get('title'))}</option>"
                                         for candidate in application_rows)
                                + "</select></label><button>Confirmer le doublon</button></form>" if item.get("import_state") == "NEEDS_CONFIRMATION" and application_rows else "")
                             + "</article>")
    tabs = [("home", "Accueil"), ("search", "Recherche"), ("todo", "Candidatures à traiter"),
            ("sent", "Candidatures envoyées"), ("tracking", "Suivi"), ("settings", "Paramètres")]
    nav = "<nav class=tabs aria-label='Navigation principale'>" + "".join(
        f"<a href='/?tab={key}'" + (" aria-current=page" if tab == key else "") + f">{label}</a>"
        for key, label in tabs) + "</nav>"
    home_html = (f"<section><h2>Vue d’ensemble</h2><p>{len(opportunity_cards)} opportunité(s) préparables · "
                 f"{len(incomplete_cards)} fiche(s) incomplète(s) · {len(to_process_cards)} candidature(s) à traiter · "
                 f"{len(sent_cards)} envoyée(s).</p></section>{_automation_summary(db_file)}")
    content = {
        "home": home_html,
        "search": (f"<section><h2>Opportunités compatibles ou à confirmer</h2>"
                   f"{''.join(opportunity_cards) if opportunity_cards else '<p>Aucune nouvelle opportunité pertinente.</p>'}</section>"
                   f"<section><h2>Fiches incomplètes</h2><p>Regroupées ici en attendant les informations nécessaires à une préparation utile.</p>"
                   f"{''.join(incomplete_cards) if incomplete_cards else '<p>Aucune fiche incomplète.</p>'}</section>"
                   f"<section><h2>Exclues par la localisation</h2>"
                   f"{''.join(excluded_geo_cards) if excluded_geo_cards else '<p>Aucune offre active hors périmètre.</p>'}</section>"),
        "todo": (f"{grouped}<section><h2>Candidatures à traiter</h2>"
                 f"{''.join(to_process_cards) if to_process_cards else '<p>Aucune candidature à traiter.</p>'}</section>"),
        "sent": (f"<section><h2>Candidatures envoyées</h2>"
                 f"{''.join(sent_cards) if sent_cards else '<p>Aucune candidature envoyée enregistrée.</p>'}</section>"
                 f"<section><h2>Offres refusées</h2>{''.join(declined_cards) if declined_cards else '<p>Aucune offre refusée.</p>'}</section>"),
        "tracking": (f"<section><h2>Historique Gmail</h2><p>Confirmations et échanges importés, conservés séparément des préparations.</p>"
                     f"{''.join(history_cards) if history_cards else '<p>Aucun historique Gmail importé.</p>'}</section>"
                     f"{_tracking_events_html(db_file)}"),
        "settings": (f"{automation}<section><h2>Synchronisation Gmail</h2>"
                     f"<p>{_gmail_oauth_status(db_file)}</p>"
                     f"<form method=post action='/gmail/oauth/renew'>{_token_input(token)}<button>Renouveler le jeton Gmail et synchroniser l’historique</button></form>"
                     "<p class=muted>L’autorisation Gmail demandée reste en lecture seule. Le jeton est conservé localement avec accès restreint; il n’est jamais affiché.</p></section>"),
    }[tab]
    banner = _automation_status_html(db_file, token, compact=True, queue_offers=offers,
                                    states=states, site_config=site_config)
    title = dict(tabs)[tab]
    return (f"<!doctype html><html lang=fr><head>{CSS}<title>JobPilot — {_e(title)}</title></head><body>"
            f"<header><h1>JobPilot AI · {_e(title)}</h1><p>Accès privé authentifié. Toute candidature envoyée respecte les autorisations du site et les validations requises.</p></header>"
            f"{banner}<main>{content}</main>{nav}</body></html>")


def _detail_notice(body: str, message: str, *, kind: str) -> str:
    notice = f"<p class='notice {_e(kind)}' role='{'status' if kind == 'success' else 'alert'}'>{_e(message)}</p>"
    return body.replace("<header>", notice + "<header>", 1)


def _automation_status_html(db_file: str | Path, token: str | None = None, *, compact: bool = False,
                            queue_offers: list[dict[str, Any]] | None = None,
                            states: dict[str, Any] | None = None,
                            site_config: str | Path = applications.SITE_CONFIG) -> str:
    try:
        status = automation_overview(db_file=db_file)
    except Exception:
        return "<section><h2>Recherche quotidienne</h2><p>Statut indisponible.</p></section>"
    last = status.get("last_run")
    if last:
        state_labels = {"RUNNING": "En cours", "COMPLETE": "Terminée", "PARTIAL": "Partiellement terminée",
                        "INTERRUPTED": "Interrompue", "FAILED": "En échec", "SKIPPED_BUSY": "Ignorée, autre exécution en cours"}
        label = state_labels.get(last.get("status"), "Résultat enregistré")
        timestamp = _e(last.get("finished_at") or last.get("started_at"))
        last_line = f"Dernière exécution : {label} · {timestamp}"
    else:
        last_line = "Dernière exécution : aucune exécution enregistrée."
    try:
        next_time = datetime.fromisoformat(status["next_run"]).astimezone(
            ZoneInfo(status.get("timezone") or "Europe/Paris")
        ).strftime("%d/%m/%Y à %H:%M")
    except (KeyError, ValueError):
        next_time = "non planifiée"
    times = ", ".join(status.get("times", []))
    auto = applications.auto_apply_settings(db_file=db_file)
    gmail_sync = applications.gmail_history_sync_status(db_file=db_file)
    auto_label = "ACTIVÉ" if auto["enabled"] else "Désactivé (par défaut)"
    gmail_label = (f"{_e(gmail_sync['last_sync'])} (moins de 24 h)" if gmail_sync["recent"]
                   else "absente ou à actualiser; AUTO_APPLY est bloqué")
    db = applications._connect(db_file)
    try:
        today = datetime.now(ZoneInfo("Europe/Paris")).date().isoformat()
        attempts_today = int(db.execute("SELECT COUNT(*) FROM auto_apply_attempts WHERE substr(attempted_at,1,10)=?",
                                        (today,)).fetchone()[0])
    finally:
        db.close()
    remaining = max(0, int(auto["daily_limit"]) - attempts_today)
    blockers: dict[str, int] = {}
    if not auto["enabled"]:
        blockers["Le mode autonome est désactivé; aucun envoi ne sera tenté."] = 1
    else:
        for offer in queue_offers or []:
            if not isinstance(offer, dict):
                continue
            state = (states or {}).get(str(offer.get("offer_id") or ""), {})
            recommendation = state.get("matching_recommendation") if isinstance(state, dict) else None
            if offer.get("queue_category") not in {"READY", "PREPARE_WITH_RESERVATIONS"}:
                continue
            for reason in applications.auto_apply_preflight(offer, str(recommendation or ""),
                                                            db_file=db_file, site_config=site_config):
                if reason != "AUTO_APPLY désactivé":
                    blockers[reason] = blockers.get(reason, 0) + 1
    blocker_html = ("<details><summary>Blocages précis" +
                    (f" ({sum(blockers.values())})" if blockers else "") + "</summary><ul>" +
                    "".join(f"<li>{_e(reason)}" + (f" — {count} offre(s)" if count > 1 else "") + "</li>"
                            for reason, count in sorted(blockers.items())) +
                    "</ul></details>" if blockers else "<p class=good>Aucun blocage détecté sur les offres évaluées.</p>")
    if compact:
        return (f"<section class='auto-state'><strong>AUTO_APPLY : {_e(auto_label)}</strong> · "
                f"Tentatives restantes aujourd’hui : {_e(remaining)} / {_e(auto['daily_limit'])} · "
                f"Prochaine recherche : {_e(next_time)} ({_e(status.get('timezone'))})</section>")
    csrf = _token_input(token or _csrf_token())
    controls = (f"<form method=post action='/actions/auto-apply'>{csrf}"
                f"<label>Limite quotidienne d'envois (1–20)<input type=number min=1 max=20 name=daily_limit value='{auto['daily_limit']}' required></label>"
                + ("<button class=secondary name=action value=disable>Désactiver le mode autonome</button>"
                   if auto["enabled"] else
                   "<label>Pour activer, saisir ACTIVER AUTO_APPLY<input type=text name=confirmation autocomplete=off></label>"
                   "<button name=action value=enable>Activer le mode autonome</button>") + "</form>")
    return ("<section><h2>Recherche quotidienne</h2>"
            f"<p>{last_line}</p><p>Prochaine exécution : {_e(next_time)} ({_e(status.get('timezone'))}).</p>"
            f"<p class=muted>Horaires : {_e(times)}.</p><h3>Mode de candidature autonome : {_e(auto_label)}</h3>"
            f"<p>Tentatives restantes aujourd’hui : {_e(remaining)} / {_e(auto['daily_limit'])}. Une tentative n’est jamais relancée si son résultat est incertain.</p>"
            f"<p>Synchronisation Gmail : {gmail_label}.</p>{blocker_html}{controls}</section>")


def _automation_summary(db_file: str | Path) -> str:
    return _automation_status_html(db_file, compact=False)


def _gmail_oauth_status(db_file: str | Path) -> str:
    db = applications._connect(db_file)
    try:
        row = db.execute("SELECT setting_value FROM application_runtime_settings WHERE setting_key='gmail_oauth_operation_status'").fetchone()
    finally:
        db.close()
    if not row:
        return "Aucune synchronisation Gmail en cours ou récemment terminée."
    try:
        value = json.loads(row[0])
    except (TypeError, json.JSONDecodeError):
        return "État de synchronisation indisponible."
    state = value.get("state")
    if state == "RUNNING":
        return "Autorisation ou synchronisation en cours. Terminer l’étape Google ouverte sur l’ordinateur."
    if state == "COMPLETE":
        counts = value.get("counts") or {}
        return (f"Synchronisation terminée le {_e(value.get('finished_at'))} : "
                f"{_e(counts.get('fetched', 0))} message(s) lus, {_e(counts.get('imported', 0))} importé(s), "
                f"{_e(counts.get('needs_confirmation', 0))} à rapprocher.")
    if state == "FAILED":
        return f"Synchronisation interrompue ({_e(value.get('error_type') or 'erreur technique')}). Aucun détail sensible n’est affiché."
    return "État de synchronisation indisponible."


def _tracking_events_html(db_file: str | Path) -> str:
    db = applications._connect(db_file)
    try:
        rows = db.execute("SELECT e.created_at,e.event_type,e.note,a.company,a.title FROM application_events e "
                          "JOIN applications a ON a.offer_id=e.offer_id "
                          "WHERE e.event_type IN ('RECRUITER_RESPONSE','INTERVIEW','REJECTED_BY_EMPLOYER') "
                          "ORDER BY e.created_at DESC LIMIT 100").fetchall()
    finally:
        db.close()
    cards = "".join(f"<article><strong>{_e(row['company'])} — {_e(row['title'])}</strong>"
                    f"<p>{_e(row['event_type'])} · {_e(row['created_at'])}</p><p>{_e(row['note'])}</p></article>"
                    for row in rows)
    return "<section><h2>Réponses et entretiens</h2>" + (cards or "<p>Aucun événement recruteur enregistré.</p>") + "</section>"


def _document_rows(documents: dict[str, Any]) -> list[tuple[str, str]]:
    kinds = (
        ("cv_pdf", "cv-pdf", "CV PDF"),
        ("cv_docx", "cv-docx", "CV DOCX"),
        ("cover_letter", "letter", "Lettre de motivation"),
        ("email_draft_path", "email-draft", "Message e-mail préparé"),
    )
    return [(route, label) for key, route, label in kinds if documents.get(key)]


def _render_detail(row: dict[str, Any]) -> str:
    token = _csrf_token()
    offer, state, docs = row["offer"], row["orchestrator"], row["documents"]
    title = f"{row.get('company') or ''} — {row.get('title') or ''}".strip(" —")
    location = offer.get("location") or "Localisation non renseignée"
    application_url = _official_url(row.get("application_url"))
    url_html = f"<a href='{_e(application_url)}' rel='noopener noreferrer' target=_blank>Voir l'annonce officielle</a>" if application_url else "Lien officiel non renseigné"
    score = state.get("matching_score")
    compatibility = f"{_e(score)} / 100 — {_e(state.get('matching_recommendation') or 'recommandation non renseignée')}" if score is not None else "Compatibilité non disponible dans le checkpoint"
    reservations = _dedupe_texts([*(state.get("reservations") or []), *(offer.get("reservations") or [])])
    missing = _dedupe_texts(row.get("missing_info") or [])
    latest = row["interventions"][0] if row["interventions"] else None
    intervention = (f"<article class=warn><strong>Intervention : {_e(latest['reason'])}</strong>"
                    f"<p>Expiration : {_e(latest['expires_at'])}. Lien d'intervention privé et authentifié.</p>"
                    f"<a href='/interventions/{_e(latest['intervention_id'])}'>Ouvrir l'intervention</a></article>") if latest and latest["state"] == "OPEN" else ""
    docs_html = "".join(f"<li><a href='/documents/{_e(row['offer_id'])}/{kind}'>{_e(label)}</a></li>"
                        for kind, label in _document_rows(docs)) or "<li>Aucun document associé</li>"
    answers = row["answers"]
    questions = _dedupe_texts(row.get("form_questions") or [])
    official_fields = []
    consumed_fields = set()
    for index, question in enumerate(questions, 1):
        canonical = applications.canonical_application_field(question)
        answer_key = canonical if canonical in answers else question if question in answers else None
        value = answers.get(answer_key, "") if answer_key else ""
        if canonical:
            french_label = canonical
            consumed_fields.add(canonical)
        else:
            french_label = f"Question du formulaire {index}"
            if answer_key:
                consumed_fields.add(answer_key)
        official_fields.append(
            f"<label>{_e(french_label)}<small>Intitulé repéré sur le formulaire : {_e(question)}</small>"
            f"<textarea name='answer:{_e(answer_key or canonical or question)}' maxlength=5000>{_e(value)}</textarea></label>"
        )
    generic_answers = [(key, value) for key, value in sorted(answers.items())
                       if key not in consumed_fields and key != "Lettre de motivation"]
    generic_fields = "".join(
        f"<label>{_e(key)}<textarea name='answer:{_e(key)}' maxlength=5000>{_e(value)}</textarea></label>"
        for key, value in generic_answers
    )
    answer_groups = []
    if questions:
        answer_groups.append(
            f"<details><summary>Champs identifiés sur le formulaire officiel ({len(questions)})</summary>"
            + "".join(official_fields) + "</details>"
        )
    else:
        answer_groups.append(
            "<details><summary>Champs identifiés sur le formulaire officiel (0)</summary>"
            "<p>Aucun formulaire officiel n'a été consulté. Les réponses affichées sont génériques.</p></details>"
        )
    answer_groups.append(
        f"<details><summary>Réponses générales préparées ({len(generic_answers)})</summary>"
        + (generic_fields or "<p>Aucune réponse générale.</p>") + "</details>"
    )
    edit_form = (f"<form method=post action='/applications/{_e(row['offer_id'])}/answers'>{_token_input(token)}"
                 f"{''.join(answer_groups)}<details><summary>Ajouter une réponse</summary>"
                 "<label>Question (facultatif)<input type=text name=new_question maxlength=240></label>"
                 "<label>Réponse<textarea name=new_answer maxlength=5000></textarea></label></details>"
                 "<button>Enregistrer les réponses</button></form>")
    answer_section = ("<p>Cette candidature utilise un e-mail préparé; ses réponses dérivées ne modifient pas le brouillon.</p>"
                      + "".join(answer_groups)
                      if docs.get("channel") == "email" else edit_form)
    actions = []
    if row["status"] == "WAITING_APPROVAL":
        actions.append(_form(f"/applications/{row['offer_id']}/approve", token, "Approuver cette candidature"))
    if row["status"] == "APPROVED":
        actions.append(_form(f"/applications/{row['offer_id']}/resume", token, "Reprendre après approbation"))
    if row["status"] in {"PENDING", "FAILED"} and _mode_label(row).startswith("Assistée"):
        actions.append(_form(f"/applications/{row['offer_id']}/prepare-assisted", token,
                             "Préparer le dossier assisté"))
    if row["status"] == "MANUAL_REQUIRED":
        actions.append(_form(f"/applications/{row['offer_id']}/manual-sent", token,
                             "J'ai envoyé ma candidature"))
    if row["status"] in {"SUBMITTED", "SENT_MANUALLY", "SENT_UNVERIFIED", "RECRUITER_RESPONSE", "INTERVIEW"}:
        actions.append(
            f"<form method=post action='/applications/{_e(row['offer_id'])}/outcome'>{_token_input(token)}"
            "<label>Évolution de la candidature<select name=outcome required>"
            "<option value='' selected disabled>Choisir un suivi…</option>"
            "<option value=waiting>En attente de réponse</option>"
            "<option value=response>Réponse reçue</option><option value=interview>Entretien</option>"
            "<option value=rejection>Refus du recruteur</option></select></label>"
            "<label>Note facultative<textarea name=note maxlength=2000></textarea></label>"
            "<button>Enregistrer le suivi</button></form>"
        )
    if row["status"] not in {"SUBMITTED", "SENT_UNVERIFIED", "SUBMISSION_UNCERTAIN", "DECLINED"}:
        actions.append(_form(f"/applications/{row['offer_id']}/decline", token, "Refuser cette candidature", css="secondary"))
    conditions = row.get("approval_conditions") or []
    reserved_keys = {_text_key(item) for item in reservations}
    all_missing = [item for item in _dedupe_texts([*missing, *conditions])
                   if _text_key(item) not in reserved_keys]
    missing_html = "<ul>" + "".join(f"<li>{_e(item)}</li>" for item in all_missing) + "</ul>" if all_missing else "Aucune information manquante enregistrée."
    reserve_html = "<ul>" + "".join(f"<li>{_e(item)}</li>" for item in reservations) + "</ul>" if reservations else "Aucune réserve enregistrée."
    notice = "<p class=warn>Toute modification enregistrée invalide une approbation précédente.</p>"
    events_html = "".join(
        f"<li>{_e(_status_label(event['event_type']))} — {_e(event['created_at'])}: {_e(event['note'])}</li>"
        for event in row.get("events", [])
    ) or "<li>Aucun événement enregistré.</li>"
    submitted_html = f"<p>Date d’envoi : {_e(row.get('submitted_at'))}</p>" if row.get("submitted_at") else ""
    return (f"<!doctype html><html lang=fr><head>{CSS}<title>{_e(title)}</title></head><body>"
            f"<p><a href='/'>← Toutes les candidatures</a></p><header><h1>{_e(title)}</h1>"
            f"<p class=status>{_e(_status_label(row['status']))}</p><p>Mode : {_e(_mode_label(row))}</p>"
            f"<p>{_e(location)}</p><p>{url_html}</p><p>Compatibilité : {compatibility}</p></header>"
            f"<section><h2>Documents personnalisés</h2><ul>{docs_html}</ul></section>"
            f"<section><details><summary>Réponses préparées ({len(answers)})</summary>"
            f"<p>Sur téléphone, appuyez longuement sur une réponse pour la sélectionner et la copier.</p>{notice}{answer_section}</details></section>"
            f"<section><details><summary>Réserves ({len(reservations)})</summary>{reserve_html}</details>"
            f"<details><summary>Informations manquantes ({len(all_missing)})</summary>{missing_html}</details></section>"
            f"<section><details><summary>Informations complémentaires</summary>"
            f"<p>Compatibilité : {compatibility}</p><p>Intervention : {_e(latest['reason'] if latest else 'Aucune intervention en cours')}</p>"
            f"{intervention}<h3>Suivi des échanges</h3><ul>{events_html}</ul>{submitted_html}</details></section>"
            f"<section><h2>Actions</h2>{''.join(actions)}</section></body></html>")


def _parse_form(body: bytes) -> dict[str, list[str]]:
    try:
        return parse_qs(body.decode("utf-8"), keep_blank_values=True, max_num_fields=200)
    except (UnicodeDecodeError, ValueError):
        raise HTTPException(status_code=400, detail="Formulaire invalide.")


async def _checked_form(request: Request) -> dict[str, list[str]]:
    if int(request.headers.get("content-length", "0") or "0") > 1024 * 1024:
        raise HTTPException(status_code=413, detail="Formulaire trop volumineux.")
    form = _parse_form(await request.body())
    token = (form.get("csrf") or [""])[0]
    if not _verify_csrf(token):
        raise HTTPException(status_code=403, detail="Validation de sécurité expirée; rechargez la page.")
    return form


def _get_row(db_file: str | Path, offer_id: str) -> dict[str, Any] | None:
    db = applications._connect(db_file)
    try:
        result = db.execute("SELECT status,documents_json FROM applications WHERE offer_id=?", (offer_id,)).fetchone()
        return dict(result) if result else None
    finally:
        db.close()


def _approve_candidates(offer_ids: list[str], *, db_file: str | Path) -> int:
    if not offer_ids:
        return 0
    db = applications._connect(db_file)
    try:
        db.execute("BEGIN IMMEDIATE")
        placeholders = ",".join("?" for _ in offer_ids)
        eligible = db.execute(f"SELECT COUNT(*) FROM applications WHERE status='WAITING_APPROVAL' "
                              f"AND offer_id IN ({placeholders})", offer_ids).fetchone()[0]
        if eligible != len(offer_ids):
            db.rollback()
            return 0
        now = datetime.now(timezone.utc).isoformat()
        db.execute(f"UPDATE applications SET status='APPROVED',approved_at=?,approved_by='candidate-mobile',updated_at=? "
                   f"WHERE status='WAITING_APPROVAL' AND offer_id IN ({placeholders})",
                   [now, now, *offer_ids])
        db.executemany("INSERT INTO application_checkpoints(offer_id,phase,state_json,created_at) VALUES(?,?,?,?)",
                       [(offer_id, "MOBILE_APPROVED", json.dumps({"actor": "candidate-mobile"}), now)
                        for offer_id in offer_ids])
        db.commit()
        return len(offer_ids)
    finally:
        db.close()


def create_app(*, db_file: str | Path = applications.DB_FILE,
               queue_file: str | Path = applications.QUEUE_FILE,
               state_file: str | Path = applications.ORCHESTRATOR_ROOT / "orchestrator_state.json",
               documents_root: str | Path = "documents", start_notification_worker: bool = True,
               application_site_config: str | Path = applications.SITE_CONFIG,
               profile_file: str | Path = applications.PROFILE_FILE,
               projects_file: str | Path = applications.PROJECTS_FILE,
               cv_dir: str | Path = applications.CV_DIR) -> FastAPI:
    db_file = applications.resolve_db_path(db_file)
    @asynccontextmanager
    async def lifespan(_app: FastAPI):
        task = asyncio.create_task(_notification_worker(db_file, state_file)) if start_notification_worker else None
        try:
            yield
        finally:
            if task:
                task.cancel()
                try:
                    await task
                except asyncio.CancelledError:
                    pass

    app = FastAPI(title="JobPilot AI — interface mobile", docs_url=None, redoc_url=None,
                  openapi_url=None, lifespan=lifespan)
    app.add_middleware(_PrivateHeadersMiddleware)
    app.state.db_file = Path(db_file)

    @app.get("/", response_class=HTMLResponse)
    async def home(action: str | None = None, tab: str = "home", _user: str = Depends(_authenticate)):
        body = _render_index(db_file=db_file, queue_file=queue_file, state_file=state_file,
                             site_config=application_site_config, tab=tab)
        if action == "declined":
            body = _detail_notice(body, "Offre refusée et conservée dans l'historique SQLite.", kind="success")
        elif action == "history-sent":
            body = _detail_notice(body, "Historique Gmail confirmé : cette offre a déjà reçu une candidature.", kind="success")
        elif action == "history-distinct":
            body = _detail_notice(body, "Poste distinct confirmé; il peut être traité séparément.", kind="success")
        if action in {"auto-apply-activé", "auto-apply-désactivé"}:
            body = _detail_notice(body, f"Mode AUTO_APPLY {action.removeprefix('auto-apply-')}.", kind="success")
        elif action == "gmail-sync-started":
            body = _detail_notice(body, "Autorisation ou synchronisation Gmail lancée sur l’ordinateur; actualisez Paramètres pour voir le résultat.", kind="success")
        elif action == "gmail-sync-running":
            body = _detail_notice(body, "Une opération Gmail est déjà en cours.", kind="success")
        return _html(body)

    @app.get("/applications/{offer_id}", response_class=HTMLResponse)
    async def detail(offer_id: str, saved: str | None = None, _user: str = Depends(_authenticate)):
        row = _view_data(offer_id, db_file=db_file, queue_file=queue_file, state_file=state_file,
                         site_config=application_site_config)
        if row is None:
            raise HTTPException(status_code=404, detail="Candidature introuvable.")
        body = _render_detail(row)
        if saved == "sent":
            body = _detail_notice(body, "Envoi manuel enregistré dans SQLite. Le suivi commence : en attente de réponse.", kind="success")
        elif saved == "followup":
            body = _detail_notice(body, "Suivi enregistré dans l’historique SQLite.", kind="success")
        elif saved == "prepared":
            body = _detail_notice(body, "Dossier préparé localement. Aucune candidature n'a été envoyée.", kind="success")
        return _html(body)

    def action_error(offer_id: str, message: str, status_code: int):
        body = (f"<!doctype html><html lang=fr><head>{CSS}<title>Enregistrement impossible</title></head><body>"
                f"<h1>Enregistrement impossible</h1><p class='notice error' role=alert>{_e(message)}</p>"
                f"<p><a href='/applications/{_e(offer_id)}'>Retour à la candidature</a></p></body></html>")
        return _html(body, status_code=status_code)

    @app.post("/actions/approve-bulk")
    async def approve_bulk(request: Request, _user: str = Depends(_authenticate)):
        form = await _checked_form(request)
        offer_ids = list(dict.fromkeys(form.get("offer_id", [])))
        if not offer_ids or len(offer_ids) > 100:
            raise HTTPException(status_code=400, detail="Sélection de candidatures invalide.")
        if _approve_candidates(offer_ids, db_file=db_file) != len(offer_ids):
            raise HTTPException(status_code=409, detail="Sélection invalide: aucune candidature du groupe n'a été approuvée.")
        return RedirectResponse("/", status_code=303)

    @app.post("/actions/auto-apply")
    async def auto_apply_control(request: Request, _user: str = Depends(_authenticate)):
        form = await _checked_form(request)
        action = (form.get("action") or [""])[0]
        try:
            limit = int((form.get("daily_limit") or ["3"])[0])
            if action == "enable":
                result = applications.configure_auto_apply(
                    enabled=True, daily_limit=limit, confirmation=(form.get("confirmation") or [""])[0],
                    db_file=db_file)
            elif action == "disable":
                result = applications.configure_auto_apply(enabled=False, daily_limit=limit, db_file=db_file)
            else:
                raise applications.ApplicationError("Action du mode autonome inconnue.")
        except (ValueError, applications.ApplicationError) as exc:
            body = _render_index(db_file=db_file, queue_file=queue_file, state_file=state_file,
                                 site_config=application_site_config)
            return _html(_detail_notice(body, str(exc), kind="error"), status_code=400)
        label = "activé" if result["enabled"] else "désactivé"
        return RedirectResponse(f"/?tab=settings&action=auto-apply-{label}", status_code=303)

    def persist_gmail_operation(value: dict[str, Any]) -> None:
        now = datetime.now(timezone.utc).isoformat()
        db = applications._connect(db_file)
        try:
            db.execute("INSERT INTO application_runtime_settings(setting_key,setting_value,updated_at) VALUES(?,?,?) "
                       "ON CONFLICT(setting_key) DO UPDATE SET setting_value=excluded.setting_value,updated_at=excluded.updated_at",
                       ("gmail_oauth_operation_status", json.dumps(value, ensure_ascii=False), now))
            db.commit()
        finally:
            db.close()

    async def refresh_gmail_history() -> None:
        started = datetime.now(timezone.utc).isoformat()
        persist_gmail_operation({"state": "RUNNING", "started_at": started})
        try:
            def authorize_and_import():
                from src.collectors.gmail_alerts import GmailAlertCollector
                from src.agents.application_history import HISTORY_QUERY, import_gmail_history
                collector = GmailAlertCollector(query=HISTORY_QUERY, max_messages=500)
                # Reuse the repository's refresh or secure desktop loopback OAuth flow.
                collector._access_token()
                return import_gmail_history(db_file=str(db_file), max_messages=500,
                                            collector=collector, incremental=True)
            counts = await asyncio.to_thread(authorize_and_import)
            persist_gmail_operation({"state": "COMPLETE", "started_at": started,
                                     "finished_at": datetime.now(timezone.utc).isoformat(), "counts": counts})
        except Exception as exc:
            persist_gmail_operation({"state": "FAILED", "started_at": started,
                                     "finished_at": datetime.now(timezone.utc).isoformat(),
                                     "error_type": type(exc).__name__})

    @app.post("/gmail/oauth/renew")
    async def renew_gmail_oauth(request: Request, _user: str = Depends(_authenticate)):
        await _checked_form(request)
        task = getattr(app.state, "gmail_sync_task", None)
        if task is not None and not task.done():
            return RedirectResponse("/?tab=settings&action=gmail-sync-running", status_code=303)
        app.state.gmail_sync_task = asyncio.create_task(refresh_gmail_history())
        return RedirectResponse("/?tab=settings&action=gmail-sync-started", status_code=303)

    @app.post("/history/{message_id}/link")
    async def confirm_history_link(message_id: str, request: Request, _user: str = Depends(_authenticate)):
        form = await _checked_form(request)
        offer_id = (form.get("offer_id") or [""])[0]
        db = applications._connect(db_file)
        try:
            db.execute("BEGIN IMMEDIATE")
            historic = db.execute("SELECT * FROM gmail_application_history WHERE message_id=? AND import_state='NEEDS_CONFIRMATION'",
                                  (message_id,)).fetchone()
            app_row = db.execute("SELECT status,submitted_at FROM applications WHERE offer_id=?", (offer_id,)).fetchone()
            if not historic or not app_row:
                db.rollback()
                return _html(_detail_notice(_render_index(db_file=db_file, queue_file=queue_file,
                                  state_file=state_file, site_config=application_site_config),
                                  "Rapprochement impossible : confirmation ou candidature introuvable.", kind="error"), status_code=409)
            db.execute("UPDATE gmail_application_history SET import_state='MATCHED_EXISTING',matched_offer_id=?,"
                       "match_reason='Rapprochement confirmé explicitement dans le tableau' WHERE message_id=?",
                       (offer_id, message_id))
            if historic["message_kind"] == "APPLICATION_CONFIRMATION" and not app_row["submitted_at"]:
                sent_at = historic["received_at"] or datetime.now(timezone.utc).isoformat()
                db.execute("UPDATE applications SET status='SUBMITTED',submitted_at=?,"
                           "verification_status='GMAIL_CONFIRMATION',verification_evidence=?,receipt_evidence=?,updated_at=? "
                           "WHERE offer_id=? AND status NOT IN ('SUBMITTED','SENT_MANUALLY','SENT_UNVERIFIED',"
                           "'SUBMISSION_UNCERTAIN','RECRUITER_RESPONSE','INTERVIEW','REJECTED_BY_EMPLOYER')",
                           (sent_at, "Confirmation de candidature retrouvée dans Gmail et rapprochée par la candidate.",
                            "Confirmation Gmail, message " + message_id, sent_at, offer_id))
                db.execute("INSERT OR IGNORE INTO application_events(event_id,offer_id,event_type,note,created_at) VALUES(?,?,?,?,?)",
                           ("gmail:" + message_id, offer_id, "SUBMITTED", "Envoi confirmé par un message Gmail, rapprochement validé par la candidate.", sent_at))
            elif historic["message_kind"] == "RECRUITER_RESPONSE" and app_row["submitted_at"]:
                db.execute("UPDATE applications SET status='RECRUITER_RESPONSE',verification_status='GMAIL_RESPONSE',updated_at=? WHERE offer_id=?",
                           (datetime.now(timezone.utc).isoformat(), offer_id))
                db.execute("INSERT OR IGNORE INTO application_events(event_id,offer_id,event_type,note,created_at) VALUES(?,?,?,?,?)",
                           ("gmail:" + message_id, offer_id, "RECRUITER_RESPONSE", "Réponse recruteur retrouvée dans Gmail; contenu à consulter dans la boîte.",
                            historic["received_at"] or datetime.now(timezone.utc).isoformat()))
            db.commit()
        finally:
            db.close()
        return RedirectResponse("/", status_code=303)

    def _opportunity(offer_id: str) -> dict[str, Any] | None:
        payload = _read_json(Path(queue_file))
        offers = payload.get("offers", [])
        if not isinstance(offers, list):
            return None
        return next((item for item in offers if isinstance(item, dict)
                     and str(item.get("offer_id") or "") == offer_id
                     and item.get("queue_category") in {"READY", "PREPARE_WITH_RESERVATIONS"}
                     and item.get("accessible_to_matching_and_cv") is not False), None)

    def _opportunity_error(offer_id: str, message: str, status_code: int):
        return _html(
            "<!doctype html><html lang=fr><head>" + CSS + "<title>Action impossible</title></head><body>"
            + f"<h1>Action impossible</h1><p class='notice error' role=alert>{_e(message)}</p>"
            + "<p><a href='/'>Retour aux opportunités</a></p></body></html>", status_code=status_code,
        )

    @app.post("/opportunities/{offer_id}/prepare")
    async def prepare_opportunity(offer_id: str, request: Request, _user: str = Depends(_authenticate)):
        await _checked_form(request)
        offer = _opportunity(offer_id)
        if offer is None:
            return _opportunity_error(offer_id, "Cette offre n'est plus dans la file de préparation.", 404)
        from src.agents.orchestrator import _explicit_incompatibility, run_orchestrator
        try:
            blockers = _explicit_incompatibility(offer)
        except Exception:
            blockers = ["Les critères obligatoires n'ont pas pu être vérifiés."]
        if blockers:
            return _opportunity_error(offer_id, "Préparation refusée : " + "; ".join(blockers), 409)
        existing = _get_row(db_file, offer_id)
        if existing:
            return _opportunity_error(
                offer_id,
                f"Préparation refusée : une candidature existe déjà avec le statut {existing['status']}; "
                "aucun dossier ne sera régénéré.", 409,
            )
        try:
            result = run_orchestrator(
                offer_id=offer_id, queue_file=queue_file,
                silver_file=applications.PROJECT_ROOT / "data/silver/offers.parquet",
                matching_cache=applications.PROJECT_ROOT / "data/cache/matching.sqlite3",
                cv_dir=cv_dir, profile_file=profile_file, projects_file=projects_file,
                output_root=Path(state_file).parent, prepare_forms=True, local_only=True,
                application_site_config=application_site_config,
            )
            row = _get_row(db_file, offer_id)
            if not row:
                details = next((item for item in result.get("results", [])
                                if item.get("offer_id") == offer_id), {})
                reason = details.get("blocking_reasons") or details.get("error") or details.get("status")
                return _opportunity_error(
                    offer_id, "Dossier non préparé : " + str(reason or "aucun document n'a été enregistré."), 409,
                )
        except Exception as exc:
            return _opportunity_error(
                offer_id, f"Préparation interrompue ({type(exc).__name__}); aucun envoi n'a été effectué.", 500,
            )
        return RedirectResponse(f"/applications/{offer_id}?saved=prepared", status_code=303)

    @app.post("/opportunities/{offer_id}/decline")
    async def decline_opportunity(offer_id: str, request: Request, _user: str = Depends(_authenticate)):
        await _checked_form(request)
        offer = _opportunity(offer_id)
        if offer is None:
            return _opportunity_error(offer_id, "Cette offre n'est plus dans la file des opportunités.", 404)
        if _get_row(db_file, offer_id):
            return _opportunity_error(offer_id, "Une candidature existe déjà pour cette offre; son historique est préservé.", 409)
        try:
            source_url = (offer.get("application_url") or offer.get("source_url")
                          or next(iter(offer.get("source_urls") or []), None))
            applications.initialize_application(
                {**offer, "application_url": source_url}, {}, db_file=db_file,
            )
            db = applications._connect(db_file)
            try:
                db.execute("BEGIN IMMEDIATE")
                now = datetime.now(timezone.utc).isoformat()
                changed = db.execute(
                    "UPDATE applications SET status='DECLINED',approved_at=NULL,approved_by=NULL,updated_at=? "
                    "WHERE offer_id=? AND status='PENDING'", (now, offer_id),
                ).rowcount
                if changed != 1:
                    db.rollback()
                    return _opportunity_error(offer_id, "L'état de cette offre a changé; aucun refus n'a été enregistré.", 409)
                db.execute("INSERT INTO application_events(event_id,offer_id,event_type,note,created_at) VALUES(?,?,?,?,?)",
                           (secrets.token_hex(12), offer_id, "DECLINED", "Offre refusée depuis le tableau mobile.", now))
                db.commit()
            finally:
                db.close()
        except Exception:
            return _opportunity_error(offer_id, "Erreur SQLite : le refus n'a pas été confirmé comme enregistré.", 500)
        return RedirectResponse("/?action=declined", status_code=303)

    @app.post("/opportunities/{offer_id}/gmail-history")
    async def resolve_gmail_history(offer_id: str, request: Request, _user: str = Depends(_authenticate)):
        form = await _checked_form(request)
        action = (form.get("action") or [""])[0]
        message_id = (form.get("message_id") or [""])[0]
        offer = _opportunity(offer_id)
        if action not in {"sent", "distinct"} or not offer:
            return _opportunity_error(offer_id, "Rapprochement Gmail invalide ou offre expirée.", 400)
        db = applications._connect(db_file)
        try:
            db.execute("BEGIN IMMEDIATE")
            prior = applications._same_gmail_history_role(
                db, str(offer.get("company") or ""), str(offer.get("title") or ""))
            if not prior or prior.get("message_id") != message_id:
                db.rollback()
                return _opportunity_error(offer_id, "Le rapprochement Gmail a changé; rechargez le tableau.", 409)
            state = "CONFIRMED_PREVIOUSLY_SENT" if action == "sent" else "DISTINCT_ROLE_CONFIRMED"
            reason = "Candidate confirmed previous application" if action == "sent" else "Candidate confirmed distinct job role"
            db.execute("UPDATE gmail_application_history SET import_state=?,match_reason=? WHERE message_id=?",
                       (state, reason, message_id))
            db.commit()
        finally:
            db.close()
        return RedirectResponse("/?action=" + ("history-sent" if action == "sent" else "history-distinct"), status_code=303)

    @app.post("/applications/{offer_id}/approve")
    async def approve_one(offer_id: str, request: Request, _user: str = Depends(_authenticate)):
        await _checked_form(request)
        if _approve_candidates([offer_id], db_file=db_file) != 1:
            raise HTTPException(status_code=409, detail="Cette candidature n'attend plus d'approbation.")
        return RedirectResponse(f"/applications/{offer_id}", status_code=303)

    @app.post("/applications/{offer_id}/prepare-assisted")
    async def prepare_assisted(offer_id: str, request: Request, _user: str = Depends(_authenticate)):
        await _checked_form(request)
        try:
            applications.prepare_assisted_application(
                offer_id, db_file=db_file, queue_file=queue_file,
                site_config=application_site_config, profile_file=profile_file,
                projects_file=projects_file, cv_dir=cv_dir,
                orchestrator_root=Path(state_file).parent,
                letter_dir=Path(documents_root) / "lettres",
                email_draft_dir=Path(documents_root) / "candidatures",
            )
        except applications.ApplicationError as exc:
            raise HTTPException(status_code=409, detail=str(exc)) from exc
        return RedirectResponse(f"/applications/{offer_id}", status_code=303)

    @app.post("/applications/{offer_id}/manual-sent")
    async def manual_sent(offer_id: str, request: Request, _user: str = Depends(_authenticate)):
        await _checked_form(request)
        try:
            applications.record_manual_submission(offer_id, db_file=db_file)
        except applications.ApplicationError as exc:
            return action_error(offer_id, f"Envoi non enregistré : {exc}", 409)
        except Exception:
            return action_error(offer_id, "Erreur SQLite : l’envoi n’a pas été confirmé comme enregistré. Réessayez.", 500)
        return RedirectResponse(f"/applications/{offer_id}?saved=sent", status_code=303)

    @app.post("/applications/{offer_id}/outcome")
    async def outcome(offer_id: str, request: Request, _user: str = Depends(_authenticate)):
        form = await _checked_form(request)
        outcome_type = (form.get("outcome") or [""])[-1]
        note = (form.get("note") or [""])[-1]
        try:
            applications.record_application_outcome(offer_id, outcome_type, note, db_file=db_file)
        except applications.ApplicationError as exc:
            return action_error(offer_id, f"Suivi non enregistré : {exc}", 409)
        except Exception:
            return action_error(offer_id, "Erreur SQLite : le suivi n’a pas été confirmé comme enregistré. Réessayez.", 500)
        return RedirectResponse(f"/applications/{offer_id}?saved=followup", status_code=303)

    @app.post("/applications/{offer_id}/decline")
    async def decline(offer_id: str, request: Request, _user: str = Depends(_authenticate)):
        await _checked_form(request)
        db = applications._connect(db_file)
        try:
            cursor = db.execute("UPDATE applications SET status='DECLINED',approved_at=NULL,approved_by=NULL,updated_at=? "
                                "WHERE offer_id=? AND status IN ('PENDING','PREPARING','FAILED','MANUAL_REQUIRED','WAITING_HUMAN','WAITING_APPROVAL','APPROVED')",
                                (datetime.now(timezone.utc).isoformat(), offer_id))
            db.commit()
        finally:
            db.close()
        if cursor.rowcount != 1:
            raise HTTPException(status_code=409, detail="Cette candidature ne peut plus être refusée dans son état actuel.")
        return RedirectResponse("/", status_code=303)

    @app.post("/applications/{offer_id}/answers")
    async def edit_answers(offer_id: str, request: Request, _user: str = Depends(_authenticate)):
        form = await _checked_form(request)
        answers = {key.removeprefix("answer:"): values[-1]
                   for key, values in form.items() if key.startswith("answer:")}
        question = (form.get("new_question") or [""])[-1].strip()
        answer = (form.get("new_answer") or [""])[-1]
        if question and answer:
            answers[question] = answer
        if not answers:
            raise HTTPException(status_code=400, detail="Aucune réponse à enregistrer.")
        try:
            applications.replace_application_answers(offer_id, answers, db_file=db_file)
        except applications.ApplicationError as exc:
            raise HTTPException(status_code=409, detail=str(exc)) from exc
        return RedirectResponse(f"/applications/{offer_id}", status_code=303)

    @app.post("/applications/{offer_id}/resume")
    async def resume(offer_id: str, request: Request, _user: str = Depends(_authenticate)):
        await _checked_form(request)
        try:
            result = applications.resume_approved(
                offer_id, db_file=db_file, site_config=application_site_config,
                profile_file=profile_file, projects_file=projects_file, cv_dir=cv_dir,
                queue_file=queue_file,
            )
        except applications.ApplicationError as exc:
            raise HTTPException(status_code=409, detail=str(exc)) from exc
        return RedirectResponse(f"/applications/{offer_id}?result={_e(result.get('status'))}", status_code=303)

    @app.post("/interventions/{intervention_id}/resolve")
    async def resolve_intervention(intervention_id: str, request: Request, _user: str = Depends(_authenticate)):
        await _checked_form(request)
        db = applications._connect(db_file)
        try:
            item = db.execute("SELECT offer_id,expires_at,state FROM human_interventions WHERE intervention_id=?",
                              (intervention_id,)).fetchone()
            if not item or item["state"] != "OPEN" or item["expires_at"] <= datetime.now(timezone.utc).isoformat():
                raise HTTPException(status_code=410, detail="Intervention expirée ou révoquée.")
            app_row = db.execute("SELECT status FROM applications WHERE offer_id=?", (item["offer_id"],)).fetchone()
            if not app_row or app_row["status"] != "WAITING_HUMAN":
                raise HTTPException(status_code=409, detail="Candidature non suspendue pour intervention.")
            app_row = db.execute("SELECT form_state_json FROM applications WHERE offer_id=?",
                                 (item["offer_id"],)).fetchone()
            form_state = _json_object(app_row["form_state_json"] if app_row else "{}")
            remote_live = _process_alive(form_state.get("remote_browser_pid"))
            if remote_live:
                db.execute("UPDATE human_interventions SET state='RESOLUTION_REQUESTED' WHERE intervention_id=?",
                           (intervention_id,))
                db.execute("INSERT INTO application_checkpoints(offer_id,phase,state_json,created_at) VALUES(?,?,?,?)",
                           (item["offer_id"], "REMOTE_RESOLUTION_REQUESTED",
                            json.dumps({"intervention_id": intervention_id}),
                            datetime.now(timezone.utc).isoformat()))
            else:
                db.execute("UPDATE human_interventions SET state='RESOLVED' WHERE intervention_id=?", (intervention_id,))
                db.execute("UPDATE applications SET status='WAITING_APPROVAL',approved_at=NULL,approved_by=NULL,updated_at=? WHERE offer_id=?",
                           (datetime.now(timezone.utc).isoformat(), item["offer_id"]))
                db.execute("INSERT INTO application_checkpoints(offer_id,phase,state_json,created_at) VALUES(?,?,?,?)",
                           (item["offer_id"], "INTERVENTION_RESOLVED",
                            json.dumps({"intervention_id": intervention_id, "next_status": "WAITING_APPROVAL"}),
                            datetime.now(timezone.utc).isoformat()))
            db.commit()
            offer_id = item["offer_id"]
        finally:
            db.close()
        return RedirectResponse(f"/applications/{offer_id}", status_code=303)

    @app.post("/interventions/{intervention_id}/revoke")
    async def revoke_intervention(intervention_id: str, request: Request, _user: str = Depends(_authenticate)):
        await _checked_form(request)
        db = applications._connect(db_file)
        try:
            cursor = db.execute("UPDATE human_interventions SET state='REVOKED' WHERE intervention_id=? AND state IN ('OPEN','RESOLUTION_REQUESTED')",
                                (intervention_id,))
            db.commit()
        finally:
            db.close()
        if cursor.rowcount != 1:
            raise HTTPException(status_code=410, detail="Intervention déjà expirée ou révoquée.")
        return RedirectResponse("/", status_code=303)

    @app.get("/interventions/{intervention_id}", response_class=HTMLResponse)
    def intervention(intervention_id: str, _user: str = Depends(_authenticate)):
        db = applications._connect(db_file)
        try:
            item = db.execute("SELECT * FROM human_interventions WHERE intervention_id=?", (intervention_id,)).fetchone()
        finally:
            db.close()
        if not item or item["state"] != "OPEN" or item["expires_at"] <= datetime.now(timezone.utc).isoformat():
            raise HTTPException(status_code=410, detail="Intervention expirée ou révoquée.")
        token = _csrf_token()
        db = applications._connect(db_file)
        try:
            application = db.execute("SELECT form_state_json FROM applications WHERE offer_id=?",
                                     (item["offer_id"],)).fetchone()
        finally:
            db.close()
        form_state = _json_object(application["form_state_json"] if application else "{}")
        remote_live = _process_alive(form_state.get("remote_browser_pid"))
        config = _configuration()
        viewer_url = (f"{config['base_url']}{config['novnc_path']}/vnc.html?autoconnect=true&path="
                      f"{config['novnc_path'].lstrip('/')}/websockify") if remote_live and config["base_url"].startswith("https://") else ""
        viewer = (f"<p><a href='{_e(viewer_url)}' rel=noopener>Ouvrir le navigateur distant</a></p>"
                  "<p>noVNC demande le mot de passe VNC local; il n'est jamais placé dans le lien.</p>"
                  if viewer_url else "")
        return _html(f"<!doctype html><html lang=fr><head>{CSS}<title>Intervention</title></head><body>"
                     f"<h1>Intervention candidature</h1><p>{_e(item['reason'])}</p>"
                     "<p class=warn>Ne contournez pas les protections du site. Après votre intervention, JobPilot vérifie que le blocage a disparu; "
                     "une approbation humaine reste requise avant tout envoi.</p>"
                     f"{viewer}"
                     f"{_form(f'/interventions/{intervention_id}/resolve', token, 'J’ai terminé; vérifier et reprendre')}"
                     f"{_form(f'/interventions/{intervention_id}/revoke', token, 'Révoquer le lien', css='secondary')}"
                     "<p><a href='/'>Retour au tableau</a></p></body></html>")

    @app.get("/documents/{offer_id}/{kind}")
    def document(offer_id: str, kind: str, _user: str = Depends(_authenticate)):
        row = _get_row(db_file, offer_id)
        if row is None:
            raise HTTPException(status_code=404, detail="Document introuvable.")
        docs = _json_object(row["documents_json"])
        key_by_kind = {"cv-pdf": "cv_pdf", "cv-docx": "cv_docx",
                       "letter": "cover_letter", "email-draft": "email_draft_path"}
        key = key_by_kind.get(kind)
        if not key or not docs.get(key):
            raise HTTPException(status_code=404, detail="Document introuvable.")
        path = Path(docs[key]).resolve()
        root = Path(documents_root).resolve()
        try:
            path.relative_to(root)
        except ValueError:
            raise HTTPException(status_code=404, detail="Document non accessible depuis le tableau.")
        if not path.is_file() or path.stat().st_size > 20 * 1024 * 1024:
            raise HTTPException(status_code=404, detail="Document indisponible.")
        if key == "cover_letter":
            return Response(path.read_text(encoding="utf-8"), media_type="text/plain; charset=utf-8",
                            headers={"Content-Disposition": "inline", "Cache-Control": "no-store, private"})
        media_type = "application/pdf" if key == "cv_pdf" else (
            "application/vnd.openxmlformats-officedocument.wordprocessingml.document" if key == "cv_docx"
            else "message/rfc822")
        return FileResponse(path, media_type=media_type, filename=path.name,
                            content_disposition_type="inline" if key == "cv_pdf" else "attachment",
                            headers={"Cache-Control": "no-store, private"})

    return app


async def _notification_worker(db_file: str | Path, orchestrator_file: str | Path) -> None:
    while True:
        try:
            await asyncio.to_thread(notification_tick, db_file=db_file, orchestrator_file=orchestrator_file)
        except Exception as exc:
            # Do not log exception text: SMTP errors can contain addresses or host details.
            import logging
            logging.getLogger(__name__).warning("mobile_notification_tick_failed type=%s", type(exc).__name__)
        await asyncio.sleep(30)


app = create_app()


def main() -> int:
    import uvicorn
    uvicorn.run("src.mobile.dashboard:app", host="127.0.0.1", port=int(os.getenv("MOBILE_PORT", "8000")),
                access_log=False, proxy_headers=False, workers=1)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
