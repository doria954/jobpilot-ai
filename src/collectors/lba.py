from __future__ import annotations

import html
import logging
import os
import re
import time
import unicodedata
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Callable

import requests
from requests.adapters import HTTPAdapter
from urllib3.util.retry import Retry

from src.collectors.base import Collector
from src.collectors.models import CollectionResult, JobOffer, OfferStatus

LOG = logging.getLogger(__name__)
REGIONAL_DEPARTMENTS = {
    "Auvergne-Rhône-Alpes": ("01", "03", "07", "15", "26", "38", "42", "43", "63", "69", "73", "74"),
    "Bourgogne-Franche-Comté": ("21", "25", "39", "58", "70", "71", "89", "90"),
    "Bretagne": ("22", "29", "35", "56"),
    "Centre-Val de Loire": ("18", "28", "36", "37", "41", "45"),
    "Corse": ("2A", "2B"),
    "Grand Est": ("08", "10", "51", "52", "54", "55", "57", "67", "68", "88"),
    "Hauts-de-France": ("02", "59", "60", "62", "80"),
    "Normandie": ("14", "27", "50", "61", "76"),
    "Nouvelle-Aquitaine": ("16", "17", "19", "23", "24", "33", "40", "47", "64", "79", "86", "87"),
    "Occitanie": ("09", "11", "12", "30", "31", "32", "34", "46", "48", "65", "66", "81", "82"),
    "Pays de la Loire": ("44", "49", "53", "72", "85"),
    "Provence-Alpes-Côte d'Azur": ("04", "05", "06", "13", "83", "84"),
    "Île-de-France": ("75", "77", "78", "91", "92", "93", "94", "95"),
}
TARGET_DEPARTMENTS = tuple(department for group in REGIONAL_DEPARTMENTS.values() for department in group)
# France Compétences documents these ROME mappings for data/IT, BI, analysis
# and project roles. M1811 is the France Travail ROME label for Data Engineer;
# M1824/M1828 cover BI development and project management.
TARGET_ROME_CODES = ("M1805", "M1806", "M1802", "M1810", "M1811", "M1824", "M1828", "M1403")
# The official API accepts repeated department values and comma-separated ROME
# codes. One query per metropolitan region avoids the old first-25-departments
# cutoff while keeping each regional response below the documented source cap.
QUERY_PLAN = tuple((region, departments, TARGET_ROME_CODES)
                   for region, departments in REGIONAL_DEPARTMENTS.items())
DEFAULT_REQUEST_INTERVAL = 1.1  # <= 55 calls/minute, with headroom under the 60/minute API limit.


class LaBonneAlternanceCollector(Collector):
    """Read-only collector for the official La bonne alternance search API."""

    source = "la_bonne_alternance"
    endpoint = "https://api.apprentissage.beta.gouv.fr/api/job/v1/search"

    def __init__(
        self,
        api_key: str | None = None,
        departments: list[str] | None = None,
        rome_codes: list[str] | None = None,
        delay_seconds: float = DEFAULT_REQUEST_INTERVAL,
        max_queries: int | None = None,
        timeout_seconds: float = 8.0,
        budget_seconds: float = 300.0,
    ) -> None:
        self.api_key = api_key or os.getenv("LBA_API_KEY")
        self.departments = list(departments or TARGET_DEPARTMENTS)
        self.rome_codes = list(rome_codes or TARGET_ROME_CODES)
        self.delay_seconds = max(DEFAULT_REQUEST_INTERVAL, delay_seconds)
        self.max_queries = max_queries
        self.timeout_seconds = max(1.0, timeout_seconds)
        if not 1 <= budget_seconds <= 300:
            raise ValueError("Le budget LBA doit être compris entre 1 et 300 secondes.")
        self.budget_seconds = budget_seconds
        self.session = requests.Session()
        # Do not retry quota responses; earlier responses have already been checkpointed.
        self.session.mount("https://", HTTPAdapter(max_retries=Retry(total=0, connect=0, read=0, redirect=2)))

    def collect(
        self, on_batch: Callable[[CollectionResult], None] | None = None,
    ) -> CollectionResult:
        if not self.api_key:
            raise RuntimeError(
                "LBA_API_KEY manquante. Créez une clé depuis le compte de l'Espace développeurs La bonne alternance, "
                "puis définissez LBA_API_KEY dans .env."
            )
        invalid_departments = sorted(set(self.departments) - set(TARGET_DEPARTMENTS))
        if invalid_departments:
            raise ValueError("Départements hors périmètre JobPilot : " + ", ".join(invalid_departments))
        invalid_romes = sorted(set(self.rome_codes) - set(TARGET_ROME_CODES))
        if invalid_romes:
            raise ValueError("Codes ROME hors registre vérifié : " + ", ".join(invalid_romes))

        plan = [
            (region, tuple(department for department in departments if department in self.departments), romes)
            for region, departments, romes in QUERY_PLAN
            if any(department in self.departments for department in departments)
        ]
        if self.max_queries is not None:
            if self.max_queries < 1:
                raise ValueError("max_queries doit être positif.")
            plan = plan[:self.max_queries]
        deadline = time.monotonic() + self.budget_seconds
        raw_records: list[dict[str, Any]] = []
        offers: list[JobOffer] = []
        warnings: list[str] = [
            "L'API limite les résultats à 150 par source et requête; recherches ventilées par région métropolitaine.",
            f"Plan: {len(plan)} requêtes maximum, cadence minimale {self.delay_seconds:.2f}s, budget {self.budget_seconds:.0f}s.",
        ]
        last_request: float | None = None

        for index, (region, departments, romes) in enumerate(plan):
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                warnings.append(f"Budget total atteint après {index} requêtes; réponses reçues conservées.")
                break
            if last_request is not None:
                wait = max(0.0, self.delay_seconds - (time.monotonic() - last_request))
                if wait >= remaining:
                    warnings.append(f"Budget total atteint avant la requête {index + 1}; réponses reçues conservées.")
                    break
                if wait:
                    time.sleep(wait)
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                warnings.append(f"Budget total atteint avant la requête {index + 1}; réponses reçues conservées.")
                break
            try:
                last_request = time.monotonic()
                response = self.session.get(
                    self.endpoint,
                    params=[*(('departements', department) for department in departments),
                            ("romes", ",".join(romes))],
                    headers={"Authorization": f"Bearer {self.api_key}", "Accept": "application/json"},
                    timeout=min(self.timeout_seconds, max(0.5, remaining)),
                )
                if response.status_code in (401, 403):
                    raise RuntimeError(f"Accès LBA refusé (HTTP {response.status_code}); vérifiez l'accès de la clé.")
                if response.status_code == 429:
                    warnings.append("Limite de requêtes LBA atteinte (HTTP 429); arrêt propre sans nouvelle tentative.")
                    break
                response.raise_for_status()
                payload = response.json()
                if not isinstance(payload, dict) or not isinstance(payload.get("jobs", []), list):
                    warnings.append(f"Réponse LBA non conforme pour {region}; requête ignorée.")
                    continue
            except RuntimeError:
                raise
            except (requests.RequestException, ValueError) as exc:
                code = getattr(getattr(exc, "response", None), "status_code", None)
                warnings.append(
                    f"Requête {region} non aboutie "
                    f"({'HTTP ' + str(code) if code else type(exc).__name__}); elle n'est pas comptée comme réussie."
                )
                if time.monotonic() >= deadline:
                    break
                continue

            collected_at = datetime.now(timezone.utc)
            group = {"region": region, "departments": list(departments), "rome_codes": list(romes),
                     "collected_at": collected_at.isoformat(), "response": payload}
            raw_records.append(group)
            batch_offers = [
                offer for item in payload.get("jobs", [])
                if isinstance(item, dict) and (offer := self._normalize(item, collected_at=collected_at)) is not None
            ]
            offers.extend(batch_offers)
            api_warnings = payload.get("warnings") or []
            warnings.extend(
                str(w.get("message", "Avertissement API sans détail")) if isinstance(w, dict) else str(w)
                for w in api_warnings
            )
            if on_batch is not None:
                on_batch(CollectionResult(
                    source=self.source, offers=batch_offers, raw_records=[group],
                    warnings=[f"query={region}"],
                ))
            LOG.info(
                "lba_query_success region=%s departments=%d romes=%d raw_jobs=%d employer_jobs=%d recruiter_suggestions=%d delegated=%d",
                region, len(departments), len(romes), len(payload.get("jobs", [])),
                len(batch_offers), _recruiter_suggestion_count(payload), _delegated_count(payload),
            )

        unique: dict[str, JobOffer] = {}
        for offer in offers:
            key = offer.id or str(offer.application_url or f"{offer.company}|{offer.title}|{offer.location}")
            unique.setdefault(key, offer)
        return CollectionResult(
            source=self.source, offers=list(unique.values()), raw_records=raw_records,
            warnings=list(dict.fromkeys(warnings)),
        )

    @staticmethod
    def _normalize(item: dict[str, Any], *, collected_at: datetime | None = None) -> JobOffer | None:
        """Normalize published job ads only; filtering happens after raw Bronze storage."""
        identifier = item.get("identifier") or {}
        label = str(identifier.get("partner_label") or "")
        if label.casefold() == "recruteurs_lba":
            return None  # Hiring-potential employer lead, not a published job.
        if item.get("is_delegated") is True:
            return None  # Training-centre announcement; original remains in raw Bronze.

        offer = item.get("offer") or {}
        workplace = item.get("workplace") or {}
        contract = item.get("contract") or {}
        publication = offer.get("publication") or {}
        target = offer.get("target_diploma") or {}
        apply = item.get("apply") or {}
        access_conditions = offer.get("access_conditions") or []
        condition_values = [access_conditions] if isinstance(access_conditions, str) else access_conditions
        condition_text = " ".join(str(value) for value in condition_values).casefold()
        master2_only = any(term in condition_text for term in (
            "master 2 uniquement", "master 2 exclusivement", "uniquement master 2",
            "uniquement m2", "m2 obligatoire uniquement", "master 2 requis exclusivement",
            "reserve au master 2", "only master 2", "master 2 only",
            "second-year master's only", "only second-year master's students",
        ))
        if master2_only:
            return None
        duration = _duration_months(contract.get("duration"))
        # Keep the raw API payload in Bronze, but do not feed a known contract
        # outside the candidate's 12–24 month alternance window downstream.
        if duration is not None and not 12 <= duration <= 24:
            return None
        expiration = _datetime(publication.get("expiration"))
        now = collected_at or datetime.now(timezone.utc)
        verification_time = datetime.now(timezone.utc)
        status_value = offer.get("status")
        snapshot_age = (verification_time - now).total_seconds()
        fresh_active = 0 <= snapshot_age <= 7 * 86400
        if status_value == "Active" and fresh_active and (expiration is None or expiration >= verification_time):
            status = OfferStatus.OPEN
        elif status_value in {"Filled", "Cancelled", "Expired", "Inactive"}:
            status = OfferStatus.CLOSED
        else:
            status = OfferStatus.UNVERIFIABLE

        location = (workplace.get("location") or {}).get("address") or ""
        desired_skills = [str(value) for value in offer.get("desired_skills") or [] if value]
        metadata = {
            "opportunity_type": "job_offer",
            "partner_label": label or None,
            "partner_job_id": identifier.get("partner_job_id"),
            "is_delegated": item.get("is_delegated"),
            "target_diploma_level": target.get("european"),
            "rome_codes": offer.get("rome_codes") or [],
            "to_be_acquired_skills": offer.get("to_be_acquired_skills") or [],
            "access_conditions": access_conditions,
            "opening_count": offer.get("opening_count"),
            "contract_start": contract.get("start"),
            "contract_start_type": contract.get("start_type"),
            "contract_start_is_flexible": contract.get("start_is_flexible"),
            "contract_remote": contract.get("remote"),
        }
        return JobOffer(
            id=identifier.get("id") or identifier.get("partner_job_id"),
            title=_clean_html(offer.get("title")),
            company=workplace.get("name") or workplace.get("brand") or workplace.get("legal_name"),
            description=_clean_html(offer.get("description")),
            location=location or None,
            contract_type=", ".join(contract.get("type") or []) or None,
            duration_months=duration,
            education_level=target.get("label"),
            skills=desired_skills or None,
            published_at=_datetime(publication.get("creation")),
            republished_at=None,
            collected_at=now,
            closes_at=expiration,
            compensation=_compensation(offer),
            application_url=apply.get("url"),
            source=LaBonneAlternanceCollector.source,
            status=status,
            source_status=str(status_value) if status_value is not None else None,
            source_metadata=metadata,
        )


def _recruiter_suggestion_count(payload: dict[str, Any]) -> int:
    tagged = sum(
        1 for item in payload.get("jobs") or []
        if (item.get("identifier") or {}).get("partner_label") == "recruteurs_lba"
    )
    return tagged + len(payload.get("recruiters") or [])


def _delegated_count(payload: dict[str, Any]) -> int:
    return sum(1 for item in payload.get("jobs") or [] if item.get("is_delegated") is True)


def _duration_months(value: Any) -> int | None:
    if isinstance(value, int) and not isinstance(value, bool):
        return value
    if isinstance(value, str):
        match = re.search(r"\d+", value)
        return int(match.group()) if match else None
    return None


def _datetime(value: Any) -> datetime | None:
    if not value:
        return None
    try:
        parsed = datetime.fromisoformat(str(value).replace("Z", "+00:00"))
        return parsed if parsed.tzinfo else parsed.replace(tzinfo=timezone.utc)
    except ValueError:
        return None


def _clean_html(value: Any) -> str | None:
    if not isinstance(value, str) or not value.strip():
        return None
    text = re.sub(r"(?i)</(?:p|li|ul|br|div)>", "\n", value)
    text = re.sub(r"<[^>]*>", " ", text)
    text = html.unescape(text)
    text = re.sub(r"[ \t]+", " ", text)
    text = re.sub(r"\n\s*\n+", "\n", text)
    return text.strip() or None


def _compensation(offer: dict[str, Any]) -> str | None:
    value = offer.get("compensation") or offer.get("salary")
    if isinstance(value, str) and value.strip():
        return value.strip()
    if isinstance(value, dict):
        parts = [str(value.get(key)) for key in ("min", "max", "unit", "currency") if value.get(key) is not None]
        return " ".join(parts) or None
    return None


def _fold(value: Any) -> str:
    normalized = unicodedata.normalize("NFKD", str(value or "").casefold())
    return " ".join("".join(ch for ch in normalized if not unicodedata.combining(ch)).split())


def _matches_data_domains(text: str) -> bool:
    terms = (
        "data analyst", "analyste data", "analyste de donnees", "data scientist", "data science",
        "data engineer", "data engineering", "ingenieur data", "business intelligence", "bi analyst", "developpeur bi",
        "business analyst data", "data business analyst", "business analyste", "business analyst",
        "data analysis", "analyse de donnees", "big data", "donnees produits", "product data", "data product",
        "analyste d'affaires", "ai engineer", "ingenieur ia",
        "intelligence artificielle", "artificial intelligence", "machine learning", "ml engineer", "deep learning",
        "mlops", "ml ops", "machine learning operations",
        "data quality", "qualite des donnees", "data governance", "gouvernance des donnees",
        "automatisation", "automation", "data project manager", "chef de projet data",
        "chef de projet ia", "chef de projet intelligence artificielle", "product owner data",
        "product owner ia", "genai", "ia generative", "generative ai", "data analytics",
    )
    normalized = _fold(text)
    return any(term in normalized for term in terms) or bool(re.search(r"\bia\b", normalized))


def _is_target_role(title: str | None, skills: list[str], description: str | None) -> bool:
    concise_skills = " ".join(skill for skill in skills if len(skill) <= 120)
    if _matches_data_domains(" ".join((title or "", concise_skills))):
        return True
    # A generic role title is retained only when its full description contains
    # multiple explicit target-domain signals; a lone incidental mention is not enough.
    role_title = _fold(title)
    if not re.search(r"\b(?:analyst|analyste|analyse|etudes|études|project|projet|engineer|ingenieur|ingénieur|consultant|scientist|scientifique|developpeur|développeur)\b", role_title):
        return False
    normalized_description = _fold(description)
    markers = (
        "data", "donnees", "intelligence artificielle", "machine learning", "business intelligence",
        "power bi", "automatisation", "automation", "data analytics", "statistiques",
        "data quality", "data governance", "big data", "mlops", "modeles predictifs", "modelisation predictive",
    )
    return sum(marker in normalized_description for marker in markers) >= 2


def integrate_lba_result(
    result: CollectionResult,
    *,
    enrichment_file: str | Path = "data/gold/enriched_offers.json",
    silver_file: str | Path = "data/silver/offers.parquet",
    gmail_file: str | Path = "data/exports/gmail_shortlist.csv",
    silver_shortlist: str | Path = "data/exports/shortlist.csv",
    output_root: str | Path = "data/exports",
) -> dict[str, Any]:
    """Deduplicate LBA ads against local sources and refresh the existing CV queue."""
    import csv
    from src.agents.verifier import (
        OfferEnrichment, _classify_offer, _write_incremental_exports,
        load_enrichments, save_enrichments,
    )
    from src.silver.pipeline import _canonical_url

    existing_enrichments = load_enrichments(enrichment_file)
    existing_keys: set[tuple[str, ...]] = set()
    external_source_keys: set[tuple[str, ...]] = set()
    for item in existing_enrichments:
        if item.application_url:
            canonical = _canonical_url(item.application_url) or item.application_url
            existing_keys.add(("url", canonical))
        key = (_fold(item.company), _fold(item.title), _fold(item.location))
        if all(key):
            existing_keys.add(key)
    existing_lba_ids = {item.offer_id for item in existing_enrichments if item.source == "la_bonne_alternance"}
    for csv_path in (gmail_file, silver_shortlist):
        path = Path(csv_path)
        if not path.is_file():
            continue
        with path.open(encoding="utf-8-sig", newline="") as stream:
            for row in csv.DictReader(stream):
                url = row.get("application_url") or row.get("Lien direct de candidature") or ""
                if url:
                    external_source_keys.add(("url", _canonical_url(url) or url))
                key = (
                    _fold(row.get("company") or row.get("Entreprise")),
                    _fold(row.get("title") or row.get("Intitulé")),
                    _fold(row.get("location") or row.get("Localisation")),
                )
                if all(key):
                    external_source_keys.add(key)

    # Read identity columns only; do not rebuild Silver.
    silver_path = Path(silver_file)
    if silver_path.is_file():
        try:
            import duckdb
            with duckdb.connect() as connection:
                rows = connection.execute(
                    "SELECT application_url, company, title, location FROM read_parquet(?)",
                    [str(silver_path)],
                ).fetchall()
            for url, company, title, location in rows:
                if url:
                    external_source_keys.add(("url", _canonical_url(str(url)) or str(url)))
                key = (_fold(company), _fold(title), _fold(location))
                if all(key):
                    external_source_keys.add(key)
        except Exception as exc:
            LOG.warning("lba_silver_identity_read_failed type=%s", type(exc).__name__)

    new_by_id: dict[str, Any] = {}
    duplicate_count = 0
    matched_external_sources = 0
    seen_in_run: set[tuple[str, ...]] = set()
    obsolete_lba_ids: set[str] = set()
    raw_jobs = employer_jobs = suggestions = delegated = 0
    for record in result.raw_records:
        response = record.get("response") or {}
        jobs = response.get("jobs") or []
        raw_jobs += len(jobs)
        suggestions += _recruiter_suggestion_count(response)
        delegated += _delegated_count(response)
        employer_jobs += sum(
            1 for item in jobs
            if str((item.get("identifier") or {}).get("partner_label") or "").casefold() != "recruteurs_lba"
            and item.get("is_delegated") is not True
        )
        region = str(record.get("region") or "France métropolitaine")
        departments = ",".join(record.get("departments") or [])
        romes = ",".join(record.get("rome_codes") or [])
        for raw in jobs:
            if not isinstance(raw, dict):
                continue
            offer = LaBonneAlternanceCollector._normalize(raw, collected_at=_datetime(record.get("collected_at")))
            if offer is None:
                continue
            if not _is_target_role(offer.title, offer.skills or [], offer.description):
                if offer.id and str(offer.id) in existing_lba_ids:
                    obsolete_lba_ids.add(str(offer.id))
                continue
            canonical = _canonical_url(str(offer.application_url or "")) if offer.application_url else ""
            url_key = ("url", canonical) if canonical else None
            name_key = (_fold(offer.company), _fold(offer.title), _fold(offer.location))
            identity_keys = {url_key} if url_key else set()
            if all(name_key):
                identity_keys.add(name_key)
            if any(key in existing_keys or key in seen_in_run for key in identity_keys):
                duplicate_count += 1
                continue
            if any(key in external_source_keys for key in identity_keys):
                # Keep one enriched LBA representation in the existing agent
                # queue; Silver and Gmail remain the provenance/duplicate sources.
                matched_external_sources += 1

            metadata = offer.source_metadata
            proof = [
                f"API La bonne alternance: statut source {offer.source_status or 'non renseigné'} reçu le {offer.collected_at.isoformat()}.",
                f"Recherche officielle par région: {region}; départements {departments}; codes ROME {romes}.",
            ]
            if offer.closes_at:
                proof.append(f"Date d'expiration source: {offer.closes_at.isoformat()}.")
            elif offer.status == OfferStatus.OPEN:
                proof.append("Aucune date d'expiration fournie; statut source Active conservé comme preuve, pas le seul code HTTP.")
            record_id = str(offer.id or _stable_lba_id(offer))
            row = OfferEnrichment(
                offer_id=record_id, title=str(offer.title or "Offre sans intitulé"), company=offer.company,
                description=offer.description, skills=offer.skills or [], education_level=offer.education_level,
                contract_type=offer.contract_type or "alternance", duration_months=offer.duration_months,
                location=offer.location, start_date=str(metadata.get("contract_start")) if metadata.get("contract_start") else None,
                application_url=str(offer.application_url) if offer.application_url else None,
                application_status=offer.status.value, verification_evidence=proof,
                verification_source="api_la_bonne_alternance", source_urls=[str(offer.application_url)] if offer.application_url else [],
                source_platforms=[str(metadata.get("partner_label") or "La bonne alternance")],
                source_lists=["la_bonne_alternance"], review_state="complete", source="la_bonne_alternance",
                eligibility_status="potentiellement compatible", eligibility_reasons=[],
                last_verified_at=offer.collected_at.isoformat(),
            )
            decision = _classify_offer(row)
            if decision == "incompatible":
                row.eligibility_status = "incompatible"
            elif decision == "compatible" and row.application_status == "ouverte":
                row.eligibility_status = "compatible"
            else:
                row.eligibility_status = "potentiellement compatible"
            new_by_id[record_id] = row
            seen_in_run.update(identity_keys)

    new_records = list(new_by_id.values())
    if obsolete_lba_ids:
        # Remove only previously imported LBA offers that the current raw ad
        # now identifies as outside the target occupations. Bronze remains intact.
        retained = [item for item in load_enrichments(enrichment_file) if item.offer_id not in obsolete_lba_ids]
        target = Path(enrichment_file)
        target.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
        temporary = target.with_suffix(target.suffix + ".tmp")
        temporary.write_text(
            __import__("json").dumps({"schema_version": 1, "offers": [item.model_dump(mode="json") for item in retained]}, ensure_ascii=False, indent=2),
            encoding="utf-8",
        )
        temporary.chmod(0o600)
        temporary.replace(target)
        target.chmod(0o600)
    if new_records:
        save_enrichments(new_records, enrichment_file)
    all_enrichments = load_enrichments(enrichment_file)
    normalized_existing = False
    for item in all_enrichments:
        if item.source == "la_bonne_alternance":
            clean_title = _clean_html(item.title)
            if clean_title and clean_title != item.title:
                item.title = clean_title
                normalized_existing = True
    if normalized_existing:
        save_enrichments(all_enrichments, enrichment_file)
        all_enrichments = load_enrichments(enrichment_file)
    queue_counts = _write_incremental_exports(all_enrichments, output_root)
    status_counts: dict[str, int] = {}
    for item in new_records:
        status_counts[item.application_status] = status_counts.get(item.application_status, 0) + 1
    return {
        "query_count": len(result.raw_records), "raw_job_records": raw_jobs,
        "true_employer_job_records": employer_jobs, "recruiter_suggestions": suggestions,
        "school_delegated_records": delegated, "lba_relevant_new": len(new_records),
        "duplicates_skipped": duplicate_count, "matches_in_existing_gmail_or_silver": matched_external_sources,
        "obsolete_lba_queue_entries_removed": len(obsolete_lba_ids),
        "new_application_status_counts": status_counts,
        "queue_counts": queue_counts, "matching_queue": str(Path(output_root) / "matching_cv_queue.json"),
        "enrichment_file": str(enrichment_file),
    }


def integrate_lba_bronze(
    bronze_root: str | Path = "data/bronze",
    **kwargs: Any,
) -> dict[str, Any]:
    """Recover integrations from local Bronze snapshots, without network access."""
    import json
    from src.collectors.models import JobOffer

    records: list[dict[str, Any]] = []
    for path in sorted((Path(bronze_root) / LaBonneAlternanceCollector.source).rglob("*.json")):
        try:
            envelope = json.loads(path.read_text(encoding="utf-8"))
            for group in envelope.get("raw_records", []):
                records.append({**group, "collected_at": group.get("collected_at") or envelope.get("collected_at")})
        except (OSError, ValueError, TypeError):
            LOG.warning("lba_bronze_read_failed filename=%s", path.name)
    offers: list[JobOffer] = []
    for group in records:
        for item in (group.get("response") or {}).get("jobs", []):
            if isinstance(item, dict) and (offer := LaBonneAlternanceCollector._normalize(item, collected_at=_datetime(group.get("collected_at")))) is not None:
                offers.append(offer)
    return integrate_lba_result(CollectionResult(
        source=LaBonneAlternanceCollector.source, offers=offers, raw_records=records,
        warnings=["Rejeu Bronze local; aucune requête réseau."],
    ), **kwargs)


def _stable_lba_id(offer: JobOffer) -> str:
    import hashlib
    material = "|".join((_fold(offer.company), _fold(offer.title), _fold(offer.location), str(offer.application_url or "")))
    return "lba-" + hashlib.sha256(material.encode("utf-8")).hexdigest()[:24]
