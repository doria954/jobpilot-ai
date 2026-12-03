from __future__ import annotations

import base64
import email.utils
import html
import json
import os
import re
import secrets
import threading
import time
import webbrowser
from datetime import datetime, timezone
from email.header import decode_header, make_header
from email.parser import BytesParser
from email.policy import default
from http.server import BaseHTTPRequestHandler, HTTPServer
from pathlib import Path
from typing import Any
from urllib.parse import parse_qs, parse_qsl, urlencode, urlsplit, urlunsplit

import requests
from bs4 import BeautifulSoup
from requests.adapters import HTTPAdapter
from urllib3.util.retry import Retry

from src.collectors.base import Collector
from src.collectors.models import CollectionResult, JobOffer, OfferStatus


class GmailAlertCollector(Collector):
    """Read-only Gmail alert importer through the official Gmail REST API."""

    source = "gmail_alerts"
    scope = "https://www.googleapis.com/auth/gmail.readonly"
    api_root = "https://gmail.googleapis.com/gmail/v1/users/me"
    token_uri = "https://oauth2.googleapis.com/token"

    def __init__(
        self,
        credentials_file: str | None = None,
        token_file: str | None = None,
        query: str | None = None,
        max_messages: int = 100,
        timeout_seconds: float = 20.0,
    ) -> None:
        self.credentials_file = Path(credentials_file or os.getenv("GMAIL_CLIENT_SECRET_FILE", "credentials.json"))
        self.token_file = Path(token_file or os.getenv("GMAIL_TOKEN_FILE", ".secrets/gmail-token.json"))
        self.query = query if query is not None else os.getenv(
            "GMAIL_QUERY",
            '{from:(linkedin.com) from:(indeed.com) from:(hellowork.com) from:(welcometothejungle.com) from:(jobteaser.com) from:(frenchtechbordeaux.com)} '
            '{"Data Analyst" "Data Analysis" "Data Engineer" "Data Engineering" "Data Scientist" "Data Science" "Business Intelligence" '
            '"Business Analyst Data" "AI Engineer" "Artificial Intelligence" "Machine Learning" "MLOps" "Generative AI" "GenAI" '
            '"Big Data" "Data Project" "Chef de projet Data" "Product Owner Data" "Intelligence Artificielle" "IA générative" '
            '"Data Quality" "Data Governance" "Automation" "Automatisation"}',
        )
        self.max_messages = min(max(1, max_messages), 1000)
        self.timeout_seconds = timeout_seconds
        self.session = requests.Session()
        self.session.mount(
            "https://",
            HTTPAdapter(max_retries=Retry(
                total=3,
                backoff_factor=1.0,
                status_forcelist=(429, 500, 502, 503, 504),
                allowed_methods=frozenset({"GET"}),
                respect_retry_after_header=True,
            )),
        )

    def collect(self) -> CollectionResult:
        access_token = self._access_token()
        headers = {"Authorization": f"Bearer {access_token}"}
        raw_records: list[dict[str, Any]] = []
        offers: list[JobOffer] = []
        next_page_token: str | None = None

        while len(raw_records) < self.max_messages:
            params: dict[str, Any] = {"q": self.query, "maxResults": min(100, self.max_messages - len(raw_records))}
            if next_page_token:
                params["pageToken"] = next_page_token
            listing = self._get(f"{self.api_root}/messages", headers, params=params)
            messages = listing.get("messages", [])
            for ref in messages:
                if len(raw_records) >= self.max_messages:
                    break
                raw = self._get(f"{self.api_root}/messages/{ref['id']}", headers, params={"format": "raw"})
                record = {"id": raw.get("id"), "threadId": raw.get("threadId"), "raw": raw.get("raw")}
                raw_records.append(record)
                offers.extend(self._offers_from_message(record))
                time.sleep(0.1)  # Gmail quota friendly: one message fetch per interval.
            next_page_token = listing.get("nextPageToken")
            if not next_page_token or not messages:
                break

        # Repeated alerts and overlapping sender digests can contain the same posting.
        unique: dict[tuple[str, str, str], JobOffer] = {}
        for offer in offers:
            key = (_dedupe_url(str(offer.application_url or "")), (offer.title or "").casefold(), (offer.company or "").casefold())
            unique.setdefault(key, offer)
        return CollectionResult(
            source=self.source,
            offers=list(unique.values()),
            raw_records=raw_records,
            warnings=[
                "L'import Gmail est volontairement limité aux e-mails correspondant à GMAIL_QUERY.",
                "Le parsing générique s'appuie sur les liens d'offres des alertes ; entreprise, niveau, dates et rémunération restent null si absents du message.",
                "Une alerte e-mail ne prouve pas que l'offre est encore ouverte : statut non vérifiable jusqu'à vérification indépendante.",
            ],
        )

    def _access_token(self) -> str:
        if not self.credentials_file.is_file():
            raise RuntimeError(
                f"Identifiants OAuth Gmail introuvables ({self.credentials_file}). "
                "Voir docs/SOURCES.md pour créer et télécharger le client OAuth Desktop."
            )
        credentials = json.loads(self.credentials_file.read_text(encoding="utf-8"))
        client = credentials.get("installed") or credentials.get("web")
        if not client:
            raise RuntimeError("Le fichier OAuth doit contenir une configuration 'installed' ou 'web'.")

        token: dict[str, Any] = {}
        if self.token_file.is_file():
            token = json.loads(self.token_file.read_text(encoding="utf-8"))
        if token.get("access_token") and token.get("expires_at", 0) > time.time() + 60:
            return token["access_token"]
        if token.get("refresh_token"):
            response = self.session.post(
                self.token_uri,
                data={
                    "client_id": client["client_id"],
                    "client_secret": client["client_secret"],
                    "refresh_token": token["refresh_token"],
                    "grant_type": "refresh_token",
                },
                timeout=self.timeout_seconds,
            )
            response.raise_for_status()
            refreshed = response.json()
            token.update(refreshed)
            token["expires_at"] = time.time() + refreshed.get("expires_in", 3600)
            self._save_token(token)
            return token["access_token"]

        token = self._authorize_desktop(client)
        return token["access_token"]

    def _authorize_desktop(self, client: dict[str, Any]) -> dict[str, Any]:
        state = secrets.token_urlsafe(24)
        callback: dict[str, str] = {}
        callback_received = threading.Event()

        class Handler(BaseHTTPRequestHandler):
            def do_GET(self):  # noqa: N802 - BaseHTTPRequestHandler interface
                parsed = urlsplit(self.path)
                query = parse_qs(parsed.query)
                if parsed.path != "/" or query.get("state", [""])[0] != state:
                    self.send_error(400)
                    return
                callback["code"] = query.get("code", [""])[0]
                callback["error"] = query.get("error", [""])[0]
                self.send_response(200)
                self.send_header("Content-Type", "text/plain; charset=utf-8")
                self.send_header("Cache-Control", "no-store")
                self.end_headers()
                self.wfile.write("Autorisation terminée. Vous pouvez fermer cet onglet.".encode())
                callback_received.set()

            def log_message(self, *_args):
                return

        # Keep the listener loopback-only. WSL2's localhost forwarding exposes
        # this service to the Windows host without binding it to the LAN.
        server = HTTPServer(("127.0.0.1", 0), Handler)
        thread = threading.Thread(target=server.serve_forever, kwargs={"poll_interval": 0.2}, daemon=True)
        thread.start()
        # Google supports localhost for Desktop loopback redirects. In WSL2,
        # Windows forwards localhost ports into the Linux guest by default.
        redirect_uri = f"http://localhost:{server.server_port}/"
        params = {
            "client_id": client["client_id"],
            "redirect_uri": redirect_uri,
            "response_type": "code",
            "scope": self.scope,
            "access_type": "offline",
            "prompt": "consent",
            "state": state,
        }
        auth_url = f"{client.get('auth_uri', 'https://accounts.google.com/o/oauth2/auth')}?{urlencode(params)}"
        print("Ouverture du consentement Google Gmail en lecture seule dans le navigateur…")
        if not webbrowser.open(auth_url):
            print(f"Si le navigateur ne s'ouvre pas automatiquement, copiez cette URL : {auth_url}")
        try:
            try:
                callback_arrived = callback_received.wait(
                    timeout=max(60, int(os.getenv("GMAIL_OAUTH_CALLBACK_TIMEOUT_SECONDS", "600")))
                )
            except ValueError as exc:
                raise RuntimeError("GMAIL_OAUTH_CALLBACK_TIMEOUT_SECONDS doit être un entier.") from exc
        finally:
            server.shutdown()
            thread.join(timeout=2)
            server.server_close()
        if not callback_arrived:
            raise RuntimeError(
                "Le navigateur n'a pas rejoint le callback WSL2. Vérifiez localhostForwarding=true dans "
                "%UserProfile%\\.wslconfig, puis redémarrez WSL avec `wsl --shutdown`."
            )
        if callback.get("error") or not callback.get("code"):
            raise RuntimeError("Autorisation Gmail annulée, expirée ou refusée.")
        response = self.session.post(
            client.get("token_uri", self.token_uri),
            data={
                "code": callback["code"],
                "client_id": client["client_id"],
                "client_secret": client["client_secret"],
                "redirect_uri": redirect_uri,
                "grant_type": "authorization_code",
            },
            timeout=self.timeout_seconds,
        )
        response.raise_for_status()
        token = response.json()
        token["expires_at"] = time.time() + token.get("expires_in", 3600)
        self._save_token(token)
        return token

    def _save_token(self, token: dict[str, Any]) -> None:
        self.token_file.parent.mkdir(parents=True, exist_ok=True)
        self.token_file.write_text(json.dumps(token, indent=2), encoding="utf-8")
        try:
            self.token_file.chmod(0o600)
        except OSError:
            pass

    def _get(self, url: str, headers: dict[str, str], params: dict[str, Any]) -> dict[str, Any]:
        response = self.session.get(url, headers=headers, params=params, timeout=self.timeout_seconds)
        if response.status_code == 401:
            raise RuntimeError("Jeton Gmail expiré ou révoqué ; relancez l'autorisation OAuth.")
        response.raise_for_status()
        return response.json()

    @classmethod
    def _offers_from_message(cls, record: dict[str, Any]) -> list[JobOffer]:
        try:
            message_bytes = base64.urlsafe_b64decode(record["raw"] + "==")
            message = BytesParser(policy=default).parsebytes(message_bytes)
        except (KeyError, ValueError):
            return []

        subject = str(make_header(decode_header(str(message.get("subject", "")))))
        body_text: list[str] = []
        html_parts: list[str] = []
        parts = message.walk() if message.is_multipart() else [message]
        for part in parts:
            if part.get_content_disposition() == "attachment":
                continue
            content_type = part.get_content_type()
            if content_type not in {"text/plain", "text/html"}:
                continue
            try:
                content = part.get_content()
            except (LookupError, UnicodeDecodeError):
                continue
            (html_parts if content_type == "text/html" else body_text).append(content)

        links = _job_links("\n".join(html_parts))
        if body_text:
            links.extend(_plain_text_job_links("\n".join(body_text)))
        links = list(dict.fromkeys(links))
        collected_at = datetime.now(timezone.utc)
        sender = str(message.get("from", ""))
        date_header = message.get("date")
        received_at = None
        if date_header:
            try:
                received_at = email.utils.parsedate_to_datetime(str(date_header))
            except (TypeError, ValueError, OverflowError):
                pass

        result: list[JobOffer] = []
        for i, (title, url, snippet) in enumerate(links):
            context = snippet or ""
            title, company, location = _alert_fields(title, context, subject if len(links) == 1 else "")
            result.append(
                JobOffer(
                    id=f"{record.get('id')}:{i}",
                    title=title or None,
                    description=None,
                    company=company,
                    location=location,
                    published_at=None,
                    republished_at=None,
                    collected_at=collected_at,
                    application_url=url,
                    source=cls.source,
                    status=OfferStatus.UNVERIFIABLE,
                    source_status=None,
                    source_metadata={
                        "gmail_message_id": record.get("id"),
                        "sender": sender or None,
                        "email_subject": subject or None,
                        "email_received_at": received_at.isoformat() if received_at else None,
                        "alert_is_open_status_evidence": False,
                    },
                )
            )
        return result


def _job_links(markup: str) -> list[tuple[str, str, str]]:
    soup = BeautifulSoup(markup, "html.parser")
    result: list[tuple[str, str, str]] = []
    seen: set[str] = set()
    for anchor in soup.find_all("a", href=True):
        title, link = anchor.get_text(" ", strip=True), str(anchor["href"])
        lower_link = link.casefold()
        if not lower_link.startswith(("https://", "http://")) or link in seen:
            continue
        parts = urlsplit(link)
        if parts.hostname and parts.hostname.casefold().endswith("linkedin.com"):
            # LinkedIn alert emails contain search pages, profile cards and tracked
            # links alongside actual job postings. Only a stable job ID is an offer.
            if not re.fullmatch(r"/(?:comm/)?jobs/view/\d+/?", parts.path, re.I):
                continue
        if any(word in lower_link for word in ("unsubscribe", "preferences", "view-in-browser", "facebook.com", "linkedin.com/company")):
            continue
        link_label = title.casefold()
        if not any(word in lower_link or word in link_label for word in ("job", "offer", "emploi", "position", "career", "apply", "offre", "postuler", "voir l'emploi", "voir l’emploi", "stage", "alternance", "data", "intern")):
            continue
        seen.add(link)
        context = ""
        for parent in anchor.parents:
            if getattr(parent, "name", None) in {"li", "tr", "td", "article", "section", "div"}:
                context = parent.get_text("\n", strip=True)
                if len(context) <= 700:
                    break
        result.append((html.unescape(title), link, context))
    return result


def _plain_text_job_links(plain_text: str) -> list[tuple[str, str, str]]:
    lines = [line.strip() for line in plain_text.splitlines()]
    result: list[tuple[str, str, str]] = []
    seen: set[str] = set()
    for index, line in enumerate(lines):
        if not line.casefold().startswith(("voir l'emploi:", "postuler maintenant:")):
            continue
        url = line.partition(":")[2].strip()
        if not url.startswith(("https://", "http://")) or url in seen:
            continue
        seen.add(url)
        context_lines = [line for line in lines[max(0, index - 4):index] if line]
        result.append(("", url, "\n".join(context_lines)))
    return result


def _alert_fields(title: str, context: str, subject: str) -> tuple[str | None, str | None, str | None]:
    lines = [" ".join(line.split()) for line in context.splitlines() if line.strip()]
    generic = {"voir l'emploi", "voir l’offre", "voir l'offre", "postuler maintenant", "apply now", "postuler", "apply"}
    title_value = title.strip() if title and title.casefold() not in generic else None
    if not title_value:
        title_value = next((line for line in lines if _contains_domain_terms(line) and line.casefold() not in generic), None)
    if not title_value and subject and _contains_domain_terms(subject):
        title_value = subject
    company = _labeled_value(lines, ("entreprise", "company", "employer"))
    location = _labeled_value(lines, ("localisation", "location", "lieu"))
    if not company and title_value:
        normalized_title = " ".join(title_value.casefold().split())
        title_index = next((index for index, line in enumerate(lines)
                            if normalized_title in " ".join(line.casefold().split())), None)
        if title_index is not None:
            following = lines[title_index + 1:title_index + 6]
            company = next((line for line in following if _is_company_candidate(line, title_value)), None)
    if not location:
        location = next((line for line in lines if _looks_location(line)), None)
    if not company and subject:
        match = re.search(r"\b(?:chez|at|with)\s+([A-Z][\w& .'-]{1,60})", subject)
        if match:
            candidate = match.group(1).strip(" .,-")
            company = candidate if _is_company_candidate(candidate, title_value or "") else None
    return title_value, company, location


def _labeled_value(lines: list[str], labels: tuple[str, ...]) -> str | None:
    for line in lines:
        match = re.match(r"^\s*(entreprise|company|employer|localisation|location|lieu)\s*[:：–—-]\s*(.+)$", line, re.I)
        key, value = (match.group(1).casefold(), match.group(2).strip()) if match else ("", "")
        sep = bool(match)
        if sep and key.strip().casefold() in labels and value.strip():
            return value.strip()
    return None


def _is_company_candidate(line: str, title: str) -> bool:
    value = " ".join(line.split())
    normalized = value.casefold()
    if (not value or normalized == title.casefold() or _looks_location(value)
            or len(value) > 90 or len(value.split()) > 10
            or normalized.startswith(("voir", "postuler", "apply", "linkedin", "indeed", "hello work"))
            or re.search(r"\b(?:alternance|apprentissage|internship|stage|remote|hybrid|hybride|€|salary|salaire|mois|weeks?|semaines?)\b", normalized)):
        return False
    if re.search(r"[.!?].{20,}", value):
        return False
    return True


def _looks_location(line: str) -> bool:
    value = line.casefold()
    return bool(re.search(r"\b(33|75|77|78|91|92|93|94|95)\b", value)) or any(city in value for city in ("bordeaux", "paris", "mérignac", "pessac", "talence", "île-de-france", "ile-de-france", "nouvelle-aquitaine"))


def _dedupe_url(url: str) -> str:
    if not url:
        return ""
    parts = urlsplit(url)
    if parts.hostname and parts.hostname.casefold().endswith("linkedin.com"):
        match = re.fullmatch(r"/(?:comm/)?jobs/view/(\d+)/?", parts.path, re.I)
        if match:
            return f"https://www.linkedin.com/jobs/view/{match.group(1)}"
    tracking = {"trk", "trackingid", "ref", "source", "campaign", "lever-source", "oga", "gh_src"}
    query = [(key, value) for key, value in parse_qsl(parts.query, keep_blank_values=True) if not key.casefold().startswith("utm_") and key.casefold() not in tracking]
    return urlunsplit((parts.scheme.casefold(), parts.netloc.casefold(), parts.path.rstrip("/"), urlencode(query), ""))


def _contains_domain_terms(text: str) -> bool:
    normalized = text.casefold()
    terms = ("data analyst", "data analysis", "data scientist", "data science", "data engineer", "data engineering", "business intelligence", "business analyst data", "ai engineer", "artificial intelligence", "machine learning", "mlops", "generative ai", "genai", "big data", "intelligence artificielle", "ia générative", "data & ia", "data/ia", "data quality", "data governance", "product owner data", "chef de projet data", "chef de projet ia", "automatisation", "automation")
    return any(term in normalized for term in terms)
