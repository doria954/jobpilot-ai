from __future__ import annotations

import logging
import re
import time
from datetime import datetime, timezone
from html import unescape
from typing import Any

import requests
import yaml
from requests.adapters import HTTPAdapter
from urllib3.util.retry import Retry

from src.collectors.base import Collector
from src.collectors.models import CollectionResult, JobOffer, OfferStatus
from src.search_scope import is_gironde, location_scope

LOG = logging.getLogger(__name__)
DATA_TERMS = (
    "data analyst", "data analysis", "analyse de données", "data engineer", "data engineering",
    "ingénieur data", "data scientist", "data science", "business intelligence", "business analyst data",
    "ai engineer", "artificial intelligence", "intelligence artificielle", "machine learning", "ml engineer",
    "mlops", "ml ops", "generative ai", "genai", "ia générative", "big data", "data quality",
    "qualité des données", "data governance", "gouvernance des données", "data/ia", "data & ia", "data et ia",
    "chef de projet data", "chef de projet ia", "data project manager", "product owner data", "product owner ia",
    "automatisation", "automation", "rpa", "analytics engineer",
)
SCHOOL_TERMS = ("formation proposée par notre école", "formation proposee par notre ecole", "inscrivez-vous à notre formation", "inscrivez-vous a notre formation")
M2_ONLY_TERMS = ("master 2 uniquement", "master 2 exclusivement", "uniquement master 2", "uniquement m2",
                 "m2 obligatoire uniquement", "master 2 requis exclusivement", "réservé au master 2",
                 "reserve au master 2", "master 2 only", "only master 2", "second-year master's only")


class CareerSitesCollector(Collector):
    """Read-only collectors for documented public job-board APIs."""

    source = "career_sites"
    endpoints = {
        "greenhouse": "https://boards-api.greenhouse.io/v1/boards/{identifier}/jobs",
        "lever": "https://api.lever.co/v0/postings/{identifier}",
        "ashby": "https://api.ashbyhq.com/posting-api/job-board/{identifier}",
        "smartrecruiters": "https://api.smartrecruiters.com/v1/companies/{identifier}/postings",
    }

    def __init__(self, registry_file: str = "config/career_sites.yaml", limit: int | None = None, timeout_seconds: float = 20, delay_seconds: float = 0.35, provider: str | None = None):
        self.registry_file = registry_file
        self.limit = limit
        self.timeout_seconds = timeout_seconds
        self.delay_seconds = max(0, delay_seconds)
        self.provider = provider
        self.source = f"career_{provider}" if provider else "career_sites"
        self.session = requests.Session()
        self.session.headers.update({"User-Agent": "JobPilotAI/0.1 (public career-board API reader)", "Accept": "application/json"})
        self.session.mount("https://", HTTPAdapter(max_retries=Retry(total=3, backoff_factor=1, status_forcelist=(429, 500, 502, 503, 504), allowed_methods=frozenset({"GET"}), respect_retry_after_header=True)))

    def collect(self) -> CollectionResult:
        config = yaml.safe_load(open(self.registry_file, encoding="utf-8")) or {}
        companies = [c for c in config.get("companies", []) if c.get("enabled", True) and (self.provider is None or c.get("provider") == self.provider)]
        offers: list[JobOffer] = []
        raw_records: list[dict[str, Any]] = []
        warnings: list[str] = []
        for index, company in enumerate(companies):
            if index:
                time.sleep(self.delay_seconds)
            provider, identifier = company.get("provider"), company.get("identifier")
            try:
                records = self._fetch(provider, identifier)
                raw_records.append({"company": company["company"], "provider": provider, "identifier": identifier, "records": records, "collection_complete": self.limit is None})
                for item in records:
                    try:
                        normalized = self._normalize(company, item)
                        if normalized is not None:
                            offers.append(normalized)
                    except (TypeError, ValueError, KeyError) as exc:
                        warning = f"{company.get('company', identifier)} ({provider}) record {item.get('id')}: normalisation impossible ({type(exc).__name__})"
                        warnings.append(warning)
                        LOG.warning("career_record_normalization_error company=%s provider=%s record_id=%s error=%s", company.get("company"), provider, item.get("id"), type(exc).__name__)
            except Exception as exc:
                message = f"{company.get('company', identifier)} ({provider}): {type(exc).__name__}: {exc}"
                warnings.append(message)
                raw_records.append({"company": company["company"], "provider": provider, "identifier": identifier, "records": [], "collection_complete": False, "error_type": type(exc).__name__})
                LOG.exception("career_board_error company=%s provider=%s", company.get("company"), provider)
        offers = [offer for offer in offers if offer is not None]
        unique: dict[tuple[str, str], JobOffer] = {}
        for offer in offers:
            key = (offer.source, str(offer.id or offer.application_url or "").casefold())
            unique.setdefault(key, offer)
        offers = list(unique.values())
        return CollectionResult(source=self.source, offers=offers, raw_records=raw_records, warnings=warnings)

    def _fetch(self, provider: str, identifier: str) -> list[dict[str, Any]]:
        if provider not in self.endpoints or not identifier:
            raise ValueError(f"provider/identifier absent ou non pris en charge: {provider!r}")
        url = self.endpoints[provider].format(identifier=identifier)
        all_records: list[dict[str, Any]] = []
        if provider == "smartrecruiters":
            offset, limit = 0, min(self.limit or 100, 100)
            while True:
                response = self.session.get(url, params={"limit": limit, "offset": offset, "destination": "PUBLIC"}, timeout=self.timeout_seconds)
                response.raise_for_status()
                payload = response.json()
                page = payload.get("content", [])
                all_records.extend(page)
                total = payload.get("totalFound", len(all_records))
                if not page or len(all_records) >= total or (self.limit is not None and len(all_records) >= self.limit):
                    break
                offset += len(page)
                time.sleep(self.delay_seconds)
            records = []
            for item in all_records:
                # Public list responses can omit description and apply URL; documented detail endpoint supplies them.
                ref = item.get("ref") or f"{url}/{item.get('id')}"
                detail_response = self.session.get(ref, timeout=self.timeout_seconds)
                detail_response.raise_for_status()
                records.append(detail_response.json())
                time.sleep(self.delay_seconds)
            return records
        params: dict[str, Any] = {}
        if provider == "greenhouse":
            params["content"] = "true"
        elif provider == "lever":
            params["mode"] = "json"
            params["limit"] = 100
            params["skip"] = 0
        elif provider == "ashby":
            params["includeCompensation"] = "true"
        response = self.session.get(url, params=params, timeout=self.timeout_seconds)
        response.raise_for_status()
        payload = response.json()
        records = payload if isinstance(payload, list) else payload.get("jobs", [])
        if provider == "lever" and self.limit is None and len(records) == 100:
            # Lever's documented API supports skip/limit pagination.
            offset = len(records)
            while len(records) % 100 == 0:
                page_response = self.session.get(url, params={"mode": "json", "limit": 100, "skip": offset}, timeout=self.timeout_seconds)
                page_response.raise_for_status()
                page = page_response.json()
                if not page:
                    break
                records.extend(page)
                offset += len(page)
                time.sleep(self.delay_seconds)
        if self.limit is not None:
            records = records[:max(0, self.limit)]
        return records

    @staticmethod
    def _normalize(company: dict[str, Any], item: dict[str, Any]) -> JobOffer | None:
        provider = company["provider"]
        title = item.get("title") or item.get("text") or item.get("name")
        if not title:
            return None
        description = _description(provider, item)
        location = _location(provider, item)
        contract = _contract(provider, item, title)
        joined = " ".join((title, description or "", contract or "", str(item.get("department") or ""))).casefold()
        category_text = " ".join((title, str(item.get("department") or ""), str(item.get("team") or ""), str(item.get("function") or ""))).casefold()
        targeted_role = any(term in category_text for term in DATA_TERMS)
        # A few R&D titles omit AI/ML wording while their title itself signals a research role.
        targeted_research = any(term in title.casefold() for term in ("research", "r&d", "neural")) and any(term in joined for term in ("machine learning", "deep learning", "intelligence artificielle", "artificial intelligence"))
        if not (targeted_role or targeted_research):
            return None
        if any(term in joined for term in SCHOOL_TERMS) or any(term in joined for term in M2_ONLY_TERMS):
            return None
        if not contract or not any(t in contract.casefold() for t in ("intern", "stage", "altern", "apprent", "trainee")):
            return None
        duration = _duration_months(joined)
        if "altern" in contract.casefold() or "apprent" in contract.casefold():
            if duration is not None and not 12 <= duration <= 24:
                return None
        if not _location_in_scope(contract, location, title):
            return None
        apply_url = _apply_url(provider, item)
        # A record in the documented current/published public feed plus a direct application URL is positive source evidence.
        explicitly_published = provider in {"greenhouse", "lever", "ashby", "smartrecruiters"}
        status = OfferStatus.OPEN if explicitly_published and apply_url else OfferStatus.UNVERIFIABLE
        status_evidence = "published_public_board_record_and_application_url" if status is OfferStatus.OPEN else "public_listing_without_sufficient_application_evidence"
        now = datetime.now(timezone.utc)
        return JobOffer(
            id=str(item.get("id") or item.get("jobId") or item.get("postingId") or "") or None,
            title=title,
            company=company.get("company") or item.get("company_name"),
            description=description,
            location=location,
            contract_type=contract,
            duration_months=duration,
            education_level=_education_level(joined),
            skills=None,
            published_at=_date(item.get("first_published") or item.get("publishedAt") or item.get("releasedDate") or item.get("createdOn")),
            republished_at=_date(item.get("updated_at") or item.get("updatedAt")),
            collected_at=now,
            closes_at=_date(item.get("application_deadline") or item.get("closeDate") or item.get("closingDate")),
            compensation=_compensation(provider, item),
            application_url=apply_url,
            source=f"career_{provider}",
            status=status,
            source_status=status_evidence,
            source_metadata={"provider": provider, "company_registry_key": company.get("key"), "listing_id": item.get("id"), "careers_url": company.get("careers_url"), "public_board_url": company.get("public_board_url")},
        )


def _plain(value: Any) -> str | None:
    if not value:
        return None
    text = re.sub(r"<[^>]+>", " ", unescape(str(value)))
    text = re.sub(r"\s+", " ", text).strip()
    return text or None


def _description(provider: str, item: dict[str, Any]) -> str | None:
    if provider == "smartrecruiters":
        sections = ((item.get("jobAd") or {}).get("sections") or {})
        return _plain(" ".join(str(section.get("text") or "") for section in sections.values() if isinstance(section, dict)))
    return _plain(item.get("content") or item.get("descriptionPlain") or item.get("descriptionHtml") or item.get("description"))


def _location(provider: str, item: dict[str, Any]) -> str | None:
    if provider == "greenhouse":
        return (item.get("location") or {}).get("name") or None
    if provider == "lever":
        categories = item.get("categories") or {}
        locs = categories.get("allLocations")
        return ", ".join(locs) if locs else categories.get("location") or None
    if provider == "ashby":
        locs = [item.get("location"), *(x.get("location") for x in (item.get("secondaryLocations") or []) if isinstance(x, dict))]
        return ", ".join(dict.fromkeys(x for x in locs if x)) or None
    location = item.get("location") or {}
    return location.get("fullLocation") or ", ".join(x for x in (location.get("city"), location.get("region"), location.get("country")) if x) or None


def _contract(provider: str, item: dict[str, Any], title: str) -> str | None:
    if provider == "greenhouse":
        metadata = {str(field.get("name", "")).casefold(): field.get("value") for field in (item.get("metadata") or []) if isinstance(field, dict)}
        employment_type = metadata.get("employment type") or metadata.get("contract type")
        if employment_type:
            return str(employment_type)
        return _contract_from_text(title)
    if provider == "lever":
        return (item.get("categories") or {}).get("commitment") or _contract_from_text(item.get("text") or title)
    if provider == "ashby":
        return item.get("employmentType") or _contract_from_text(title)
    if provider == "smartrecruiters":
        return (item.get("typeOfEmployment") or {}).get("label") or _contract_from_text(title)
    return _contract_from_text(title)


def _contract_from_text(text: str) -> str | None:
    value = text.casefold()
    if "altern" in value or "apprent" in value:
        return "alternance"
    if "intern" in value or "stage" in value:
        return "stage"
    return None


def _apply_url(provider: str, item: dict[str, Any]) -> str | None:
    if provider == "greenhouse":
        return item.get("absolute_url")
    if provider == "lever":
        return item.get("applyUrl") or item.get("hostedUrl")
    if provider == "ashby":
        return item.get("applyUrl") or item.get("jobUrl")
    return item.get("applyUrl") or item.get("applyUrlWithSource")


def _date(value: Any) -> datetime | None:
    if not value:
        return None
    try:
        parsed = datetime.fromisoformat(str(value).replace("Z", "+00:00"))
        return parsed if parsed.tzinfo else parsed.replace(tzinfo=timezone.utc)
    except ValueError:
        return None


def _duration_months(text: str) -> int | None:
    match = re.search(r"(?:stage|alternance|contrat|durée|duree)[^\d]{0,25}(\d{1,2})\s*(?:mois|month)", text, re.I)
    return int(match.group(1)) if match else None


def _education_level(text: str) -> str | None:
    for term in ("master 1", "m1", "bac+4", "master 2", "m2", "bac+5", "bachelor"):
        if term in text:
            return term.upper() if term in {"m1", "m2"} else term.title()
    return None


def _location_in_scope(contract: str, location: str | None, title: str = "") -> bool:
    scope = location_scope(location or title)
    if "stage" in contract.casefold() or "intern" in contract.casefold():
        return is_gironde(location or "") or scope == "unknown"
    return scope != "outside"


def _compensation(provider: str, item: dict[str, Any]) -> str | None:
    value = item.get("salaryDescriptionPlain") or item.get("salaryDescription")
    if provider == "ashby":
        value = item.get("compensation") or value
    if provider == "smartrecruiters":
        value = item.get("salary") or value
    return _plain(value) or (str(value) if value else None)
