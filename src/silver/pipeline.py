from __future__ import annotations

import hashlib
import json
import logging
import re
import unicodedata
from collections import Counter
from datetime import date, datetime, timedelta, timezone
from enum import StrEnum
from html import unescape
from pathlib import Path
from typing import Any, Iterable
from urllib.parse import parse_qsl, urlencode, urlsplit, urlunsplit

import pyarrow as pa
import pyarrow.parquet as pq
from bs4 import BeautifulSoup
from pydantic import BaseModel, ConfigDict, Field, HttpUrl

LOG = logging.getLogger(__name__)
from src.search_scope import location_scope, is_gironde, department_code
from src.offer_relevance import education_requirement, is_data_relevant_role


class ApplicationStatus(StrEnum):
    OPEN = "ouverte"
    CLOSED = "fermée"
    UNVERIFIABLE = "non vérifiable"


class Compatibility(StrEnum):
    COMPATIBLE = "compatible"
    POTENTIAL = "potentiellement compatible"
    INCOMPATIBLE = "incompatible"


class SilverOffer(BaseModel):
    model_config = ConfigDict(extra="forbid")

    offer_id: str
    source_listing_id: str | None = None
    title: str
    title_normalized: str
    company: str | None = None
    company_normalized: str | None = None
    description: str | None = None
    location: str | None = None
    location_normalized: str | None = None
    department: str | None = None
    region: str | None = None
    contract_type: str | None = None
    contract_family: str | None = None
    duration_months: int | None = None
    education_level: str | None = None
    start_date: date | None = None
    skills: list[str] = Field(default_factory=list)
    published_at: datetime | None = None
    republished_at: datetime | None = None
    collected_at: datetime | None = None
    first_seen_at: datetime | None = None
    last_seen_at: datetime | None = None
    last_verified_at: datetime | None = None
    closes_at: datetime | None = None
    compensation: str | None = None
    application_url: HttpUrl | None = None
    source: str
    application_status: ApplicationStatus
    verification_status: ApplicationStatus = ApplicationStatus.UNVERIFIABLE
    verification_evidence: list[str] = Field(default_factory=list)
    verification_source: str | None = None
    status_evidence: list[str] = Field(default_factory=list)
    compatibility: Compatibility
    eligibility_status: Compatibility
    decision_reasons: list[str] = Field(default_factory=list)
    eligibility_reasons: list[str] = Field(default_factory=list)
    verification_board: str | None = None
    verification_listing_id: str | None = None
    bronze_provenance: list[str]
    duplicate_count: int = 0


TITLE_TERMS = {
    "data analyst": "Data Analyst", "analyste data": "Data Analyst", "analyste de données": "Data Analyst",
    "data engineer": "Data Engineer", "ingénieur data": "Data Engineer", "ingenieur data": "Data Engineer",
    "data scientist": "Data Scientist", "scientist data": "Data Scientist",
    "machine learning engineer": "Machine Learning Engineer", "ingénieur machine learning": "Machine Learning Engineer",
    "ai engineer": "AI Engineer", "artificial intelligence engineer": "AI Engineer", "ingénieur ia": "AI Engineer",
    "business intelligence": "Business Intelligence", "business analyst": "Business Analyst",
    "chef de projet data": "Chef de projet Data", "data project manager": "Chef de projet Data",
    "product owner data": "Product Owner Data", "data quality": "Data Quality", "data governance": "Data Governance",
}
SKILL_TERMS = (
    "Python", "SQL", "R", "Java", "Scala", "Power BI", "Tableau", "Looker", "Excel", "dbt",
    "Airflow", "Spark", "Databricks", "Snowflake", "BigQuery", "Redshift", "PostgreSQL", "DuckDB",
    "AWS", "Azure", "GCP", "TensorFlow", "PyTorch", "scikit-learn", "Kubernetes", "Docker",
    "machine learning", "deep learning", "NLP", "LLM", "generative AI", "intelligence artificielle",
    "ETL", "ELT", "data visualisation", "data visualization", "statistiques", "statistical analysis",
    "bases de données", "base de données", "databases", "database", "data modeling",
    "modélisation des données", "data quality", "qualité des données", "data governance",
    "gouvernance des données", "data analysis", "analyse de données",
)
GIRONDE_CITIES = {
    "bordeaux", "mérignac", "merignac", "pessac", "talence", "gradignan", "bègles", "begles", "cenon",
    "lormont", "le haillan", "saint-médard-en-jalles", "saint-medard-en-jalles", "libourne", "mérignac",
}
IDF_CITIES = {"paris", "nanterre", "courbevoie", "puteaux", "saint-denis", "montreuil", "boulogne-billancourt", "vélizy", "velizy", "massy", "cergy", "évry", "evry", "créteil", "creteil", "versailles"}
SCHOOL_TERMS = ("formation proposée par notre école", "formation proposee par notre ecole", "inscrivez-vous à notre formation", "inscrivez-vous a notre formation")
SCHOOL_EMPLOYER = re.compile(r"\b(?:universit(?:y|é)|école|ecole|school|lycée|lycee|college|collège|centre de formation|organisme de formation|institut de formation)\b", re.I)
M2_ONLY_TERMS = ("master 2 uniquement", "master 2 exclusivement", "uniquement master 2", "uniquement m2", "m2 obligatoire uniquement", "master 2 requis exclusivement", "reserve au master 2", "only master 2", "master 2 only", "second-year master's only", "only second-year master's students")

SILVER_SCHEMA = pa.schema([
    ("offer_id", pa.string()), ("source_listing_id", pa.string()), ("title", pa.string()), ("title_normalized", pa.string()),
    ("company", pa.string()), ("company_normalized", pa.string()), ("description", pa.string()), ("location", pa.string()),
    ("location_normalized", pa.string()), ("department", pa.string()), ("region", pa.string()), ("contract_type", pa.string()),
    ("contract_family", pa.string()), ("duration_months", pa.int64()), ("education_level", pa.string()), ("start_date", pa.date32()),
    ("skills", pa.list_(pa.string())), ("published_at", pa.timestamp("us", tz="UTC")),
    ("republished_at", pa.timestamp("us", tz="UTC")), ("collected_at", pa.timestamp("us", tz="UTC")),
    ("first_seen_at", pa.timestamp("us", tz="UTC")), ("last_seen_at", pa.timestamp("us", tz="UTC")),
    ("last_verified_at", pa.timestamp("us", tz="UTC")),
    ("closes_at", pa.timestamp("us", tz="UTC")), ("compensation", pa.string()), ("application_url", pa.string()),
    ("source", pa.string()), ("application_status", pa.string()), ("verification_status", pa.string()),
    ("verification_evidence", pa.list_(pa.string())), ("verification_source", pa.string()),
    ("status_evidence", pa.list_(pa.string())), ("compatibility", pa.string()), ("eligibility_status", pa.string()),
    ("decision_reasons", pa.list_(pa.string())), ("eligibility_reasons", pa.list_(pa.string())),
    ("verification_board", pa.string()), ("verification_listing_id", pa.string()), ("bronze_provenance", pa.list_(pa.string())),
    ("duplicate_count", pa.int64()),
])


class SilverPipeline:
    def __init__(self, input_root: str | Path = "data/bronze", output_root: str | Path = "data/silver"):
        self.input_root = Path(input_root)
        self.output_root = Path(output_root)

    def run(self) -> dict[str, Any]:
        files = sorted(self.input_root.rglob("*.json")) if self.input_root.exists() else []
        raw: list[dict[str, Any]] = []
        read_errors: list[str] = []
        for path in files:
            try:
                envelope = json.loads(path.read_text(encoding="utf-8"))
                raw.extend(_unpack(envelope, path))
            except (OSError, json.JSONDecodeError, TypeError, ValueError) as exc:
                read_errors.append(f"{path}: {type(exc).__name__}")
                LOG.exception("silver_bronze_read_error path=%s", path)
        prepared: list[SilverOffer] = []
        for row in raw:
            try:
                offer = _normalize_record(row)
                if offer is not None:
                    prepared.append(offer)
            except (TypeError, ValueError, KeyError) as exc:
                read_errors.append(f"normalisation {row.get('provenance')}: {type(exc).__name__}")
                LOG.exception("silver_record_normalization_error provenance=%s", row.get("provenance"))
        grouped: dict[str, list[SilverOffer]] = {}
        for offer in prepared:
            grouped.setdefault(_dedupe_key(offer), []).append(offer)
        url_groups = [_merge_duplicates(group) for _, group in sorted(grouped.items())]
        fingerprint_groups: dict[str, list[SilverOffer]] = {}
        for offer in url_groups:
            fingerprint = _fingerprint(offer)
            if fingerprint:
                fingerprint_groups.setdefault(fingerprint, []).append(offer)
        consumed: set[int] = set()
        merged = []
        for fingerprint, candidates in sorted(fingerprint_groups.items()):
            candidates = sorted(candidates, key=lambda x: (x.source, x.offer_id))
            while len({row.source for row in candidates}) > 1:
                left = candidates.pop(0)
                right_index = next((i for i, row in enumerate(candidates) if row.source != left.source), None)
                if right_index is None:
                    candidates.insert(0, left)
                    break
                right = candidates.pop(right_index)
                merged.append(_merge_duplicates([left, right]))
                consumed.update((id(left), id(right)))
        merged.extend(row for row in url_groups if id(row) not in consumed)
        merged.sort(key=lambda x: (x.company_normalized or "", x.title_normalized, x.location_normalized or "", x.offer_id))
        id_buckets: dict[str, list[SilverOffer]] = {}
        for offer in merged:
            id_buckets.setdefault(offer.offer_id, []).append(offer)
        for colliding in id_buckets.values():
            if len(colliding) > 1:
                for offer in colliding:
                    discriminator = _canonical_url(str(offer.application_url)) if offer.application_url else offer.source + "|" + (offer.source_listing_id or "")
                    offer.offer_id = hashlib.sha256(f"{_fingerprint(offer) or offer.offer_id}|{discriminator}".encode("utf-8")).hexdigest()[:24]
        merged.sort(key=lambda x: (x.company_normalized or "", x.title_normalized, x.location_normalized or "", x.offer_id))
        self.output_root.mkdir(parents=True, exist_ok=True)
        target = self.output_root / "offers.parquet"
        parquet_rows = []
        for offer in merged:
            record = offer.model_dump(mode="python")
            record["application_url"] = str(record["application_url"]) if record["application_url"] else None
            record["application_status"] = offer.application_status.value
            record["verification_status"] = offer.verification_status.value
            record["compatibility"] = offer.compatibility.value
            record["eligibility_status"] = offer.eligibility_status.value
            parquet_rows.append(record)
        table = pa.Table.from_pylist(parquet_rows, schema=SILVER_SCHEMA)
        id_counts = Counter(row.offer_id for row in merged)
        required_missing = sum(not row.offer_id or not row.title or not row.source for row in merged)
        invalid_durations = sum(row.duration_months is not None and row.duration_months <= 0 for row in merged)
        if any(count > 1 for count in id_counts.values()) or required_missing or invalid_durations:
            raise ValueError("Contrôle qualité Silver échoué: identifiants dupliqués, champ obligatoire nul ou durée invalide")
        pq.write_table(table, target, compression="zstd", use_dictionary=True)
        verified = pq.read_table(target)
        if verified.num_rows != len(merged) or verified.schema.names != SILVER_SCHEMA.names:
            raise IOError(f"Intégrité Parquet invalide: {verified.num_rows} != {len(merged)}")
        compression = sorted({pq.ParquetFile(target).metadata.row_group(i).column(j).compression for i in range(pq.ParquetFile(target).metadata.num_row_groups) for j in range(pq.ParquetFile(target).metadata.row_group(i).num_columns)})
        if compression and compression != ["ZSTD"]:
            raise IOError(f"Compression Parquet inattendue: {compression}")
        status_counts = Counter(row.application_status.value for row in merged)
        compatibility_counts = Counter(row.compatibility.value for row in merged)
        exclusion_counts = Counter(reason for row in merged if row.compatibility is Compatibility.INCOMPATIBLE for reason in row.decision_reasons)
        missingness = _missingness(merged)
        stats = {
            "bronze_files": len(files), "bronze_records": len(raw), "normalized_records": len(prepared),
            "silver_offers": len(merged), "duplicates_removed": len(prepared) - len(merged),
            "application_status": dict(sorted(status_counts.items())),
            "compatibility": dict(sorted(compatibility_counts.items())),
            "exclusion_reasons": dict(sorted(exclusion_counts.items())),
            "missingness_rate": missingness, "parquet_path": str(target), "parquet_bytes": target.stat().st_size,
            "parquet_compression": "ZSTD", "parquet_rows_verified": verified.num_rows,
            "quality_checks": {"unique_offer_ids": len(id_counts) == len(merged), "required_fields_missing": required_missing,
                               "invalid_durations": invalid_durations, "schema_matches": verified.schema.names == SILVER_SCHEMA.names,
                               "compression_verified": compression in ([], ["ZSTD"])},
            "read_errors": read_errors,
        }
        LOG.info("silver_summary %s", json.dumps(stats, ensure_ascii=False, sort_keys=True))
        return stats


def run_silver(input_root: str | Path = "data/bronze", output_root: str | Path = "data/silver") -> dict[str, Any]:
    return SilverPipeline(input_root, output_root).run()


def _unpack(envelope: dict[str, Any], path: Path) -> Iterable[dict[str, Any]]:
    source = str(envelope.get("source") or path.parent.parent.name)
    collected_at = _datetime(envelope.get("collected_at"))
    for gi, group in enumerate(envelope.get("raw_records") or []):
        if not isinstance(group, dict):
            continue
        if source == "gmail_alerts" and group.get("raw"):
            # Gmail Bronze stores the original message, not normalized offers.
            # Re-parse it locally so new email alerts reach Silver without another Gmail/API call.
            from src.collectors.gmail_alerts import GmailAlertCollector
            for ri, job_offer in enumerate(GmailAlertCollector._offers_from_message(group)):
                item = job_offer.model_dump(mode="json")
                item["company_name"] = item.pop("company", None)
                item["url"] = item.get("application_url")
                item["employment_type"] = item.get("contract_type")
                item["duration_months"] = item.get("duration_months")
                item["offer"] = {"target_diploma": {"label": item.get("education_level")}}
                item["contract"] = {"duration": item.get("duration_months"), "type": [item["contract_type"]] if item.get("contract_type") else []}
                item["desired_skills"] = item.get("skills") or []
                yield {"source": source, "provider": "normalized_offer", "company_hint": item.get("company_name"),
                       "item": item, "collected_at": collected_at, "provenance": f"{path}#group={gi},message={ri}"}
            continue
        if isinstance(group.get("records"), list):
            for ri, item in enumerate(group["records"]):
                if isinstance(item, dict):
                    yield {"source": source, "provider": group.get("provider"), "company_hint": group.get("company"), "collection_complete": group.get("collection_complete", False), "item": item, "collected_at": collected_at, "provenance": f"{path}#group={gi},record={ri}"}
        elif isinstance(group.get("response"), dict):
            for ri, item in enumerate(group["response"].get("jobs") or []):
                if isinstance(item, dict):
                    workplace = item.get("workplace") or {}
                    yield {"source": source, "provider": "la_bonne_alternance", "company_hint": workplace.get("name") or workplace.get("brand") or workplace.get("legal_name"), "item": item, "collected_at": collected_at, "provenance": f"{path}#group={gi},record={ri}"}
        elif group.get("offer_excerpt"):
            yield {"source": source, "provider": "gmail_alerts", "company_hint": None, "item": group, "collected_at": collected_at, "provenance": f"{path}#group={gi},record=0"}


def _normalize_record(row: dict[str, Any]) -> SilverOffer | None:
    item, provider = row["item"], row.get("provider") or row["source"].removeprefix("career_")
    offer = item.get("offer") or {}
    title = _clean(item.get("title") or item.get("name") or item.get("text") or item.get("subject") or offer.get("title"))
    if not title:
        return None
    description = _clean(_description(provider, item) or offer.get("description") or item.get("offer_excerpt"))
    company = _clean(row.get("company_hint") or item.get("company_name") or (item.get("company") or {}).get("name") if isinstance(item.get("company"), dict) else row.get("company_hint") or item.get("company_name") or item.get("company"))
    location = _clean(_location(provider, item) or item.get("location"))
    contract_type, family = _contract(provider, item, title, description)
    text = f"{title} {description or ''} {contract_type or ''} {json.dumps(offer.get('target_diploma') or {}, ensure_ascii=False)}".casefold()
    duration = _duration(item, text)
    education = item.get("education_level") or _education(text)
    start_date = _start_date(text)
    pub = _datetime(item.get("first_published") or item.get("published_at") or item.get("publishedAt") or item.get("releasedDate") or item.get("createdOn") or (item.get("offer") or {}).get("publication", {}).get("creation"))
    repub = _datetime(item.get("updated_at") or item.get("updatedAt"))
    closes = _datetime(item.get("application_deadline") or item.get("closes_at") or item.get("closeDate") or item.get("closingDate") or (item.get("offer") or {}).get("publication", {}).get("expiration"))
    collected = row.get("collected_at")
    application_url = _url(item, provider)
    status, status_evidence = _status(provider, item, application_url, closes, collected_at=collected, collection_complete=row.get("collection_complete", False))
    compatibility, reasons, department, region, normalized_location = _eligibility(title, description, location, contract_type, family, duration, education, start_date, company=company)
    stated_skills = item.get("desired_skills") or offer.get("desired_skills") or []
    if isinstance(stated_skills, str): stated_skills = [stated_skills]
    skill_text = f"{title} {description or ''} {' '.join(str(value) for value in stated_skills)}"
    skills = [skill for skill in SKILL_TERMS if re.search(rf"(?<![\w]){re.escape(skill)}(?![\w])", skill_text, flags=re.I)]
    title_normalized = _normalize_title(title)
    company_norm = _normalize_company(company) if company else None
    url = _canonical_url(application_url) if application_url else None
    listing_id = str(item.get("id") or item.get("jobId") or item.get("postingId") or item.get("uuid") or "") or None
    dedupe_material = url or _fingerprint_values(company_norm, title_normalized, normalized_location, family, duration) or f"{row['source']}|{listing_id or title_normalized}"
    stable_id = hashlib.sha256(dedupe_material.encode("utf-8")).hexdigest()[:24]
    return SilverOffer(
        offer_id=stable_id, source_listing_id=listing_id, title=title, title_normalized=title_normalized,
        company=company, company_normalized=company_norm, description=description, location=location,
        location_normalized=normalized_location, department=department, region=region, contract_type=contract_type,
        contract_family=family, duration_months=duration, education_level=education, start_date=start_date,
        skills=skills, published_at=pub, republished_at=repub, collected_at=collected,
        first_seen_at=collected, last_seen_at=collected, last_verified_at=collected if status in {ApplicationStatus.OPEN, ApplicationStatus.CLOSED} else None, closes_at=closes,
        compensation=_clean(item.get("salaryDescriptionPlain") or item.get("salaryDescription") or item.get("compensation") or item.get("salary")),
        application_url=application_url, source=row["source"], application_status=status, verification_status=status,
        verification_evidence=status_evidence, verification_source=None, status_evidence=status_evidence,
        compatibility=compatibility, eligibility_status=compatibility, decision_reasons=reasons, eligibility_reasons=reasons,
        verification_board=row.get("company_hint"), verification_listing_id=listing_id, bronze_provenance=[row["provenance"]],
    )


def _description(provider: str, item: dict[str, Any]) -> str | None:
    if provider == "smartrecruiters":
        sections = ((item.get("jobAd") or {}).get("sections") or {})
        return " ".join(str(section.get("text") or "") for section in sections.values() if isinstance(section, dict)) or None
    return item.get("content") or item.get("descriptionPlain") or item.get("descriptionHtml") or item.get("descriptionBodyPlain") or item.get("description") or item.get("openingPlain")


def _location(provider: str, item: dict[str, Any]) -> str | None:
    if provider == "greenhouse":
        return (item.get("location") or {}).get("name")
    if provider == "lever":
        cats = item.get("categories") or {}
        locs = cats.get("allLocations")
        return ", ".join(locs) if locs else cats.get("location")
    if provider == "ashby":
        vals = [item.get("location"), *(x.get("location") for x in item.get("secondaryLocations", []) if isinstance(x, dict))]
        return ", ".join(dict.fromkeys(v for v in vals if v)) or None
    if provider == "smartrecruiters":
        loc = item.get("location") or {}
        return loc.get("fullLocation") or ", ".join(str(v) for v in (loc.get("city"), loc.get("region"), loc.get("country")) if v)
    if provider == "la_bonne_alternance":
        return (((item.get("workplace") or {}).get("location") or {}).get("address"))
    return item.get("location")


def _contract(provider: str, item: dict[str, Any], title: str, desc: str | None) -> tuple[str | None, str | None]:
    if provider == "normalized_offer":
        raw = item.get("employment_type") or item.get("contract_type") or ""
    elif provider == "la_bonne_alternance":
        values = (item.get("contract") or {}).get("type") or []
        raw = ", ".join(map(str, values))
    elif provider == "greenhouse":
        metadata = {str(f.get("name", "")).casefold(): f.get("value") for f in (item.get("metadata") or []) if isinstance(f, dict)}
        raw = metadata.get("employment type") or metadata.get("contract type") or ""
    elif provider == "lever":
        raw = (item.get("categories") or {}).get("commitment") or ""
    elif provider == "ashby":
        raw = item.get("employmentType") or ""
    elif provider == "smartrecruiters":
        raw = ((item.get("typeOfEmployment") or {}).get("label") or "")
    else:
        raw = ""
    raw_text = _fold(str(raw))
    title_text = _fold(title)
    desc_text = _fold(desc or "")
    if any(term in f"{raw_text} {title_text}" for term in ("cdi", "permanent", "contrat a duree indeterminee")) or re.search(r"\b(cdi|contrat permanent|permanent contract|type\s*:\s*permanent)\b", desc_text):
        return raw or "CDI", "cdi"
    # The title and structured employment type are stronger than unrelated
    # description mentions (e.g. "we also hire apprentices").
    title_family = _contract_family_from_text(title_text)
    if title_family:
        return raw or _contract_label(title_family), title_family
    raw_family = _contract_family_from_text(raw_text)
    if raw_family:
        return raw or _contract_label(raw_family), raw_family
    if raw:
        return _clean(raw), "autre"
    # Only accept explicit contract phrases from the description. Never infer a
    # contract from a generic mention of another hiring category.
    if re.search(r"\b(contrat de professionnalisation|professionalization contract)\b", desc_text):
        return raw or "Contrat de professionnalisation", "professionnalisation"
    if re.search(r"\b(contrat d'apprentissage|apprenticeship contract|work-study contract|alternance)\b", desc_text):
        return raw or "Apprentissage", "apprentissage"
    if re.search(r"\b(internship|intern|stage de fin d'etudes|stage)\b", desc_text):
        return raw or "Stage", "stage"
    return (_clean(raw), "autre" if raw else None)


def _contract_family_from_text(value: str) -> str | None:
    has_apprenticeship = bool(re.search(r"\b(apprenticeship|apprentice|apprentissage|work.study|work study|alternance|alternant|alternante)\b", value))
    has_internship = bool(re.search(r"\b(internship|intern|stagiaire|stage)\b", value))
    if has_apprenticeship and has_internship:
        return None
    if re.search(r"\b(professionnalisation|professionalization)\b", value):
        return "professionnalisation"
    if has_apprenticeship:
        return "apprentissage" if re.search(r"\b(apprenticeship|apprentice|apprentissage)\b", value) else "alternance"
    if has_internship:
        return "stage"
    return None


def _contract_label(family: str) -> str:
    return {"stage": "Stage", "alternance": "Alternance", "apprentissage": "Apprentissage", "professionnalisation": "Contrat de professionnalisation"}.get(family, family)


def _status(provider: str, item: dict[str, Any], url: str | None, closes: datetime | None, *, collected_at: datetime | None = None, collection_complete: bool = False) -> tuple[ApplicationStatus, list[str]]:
    # Bronze is historical evidence only. Even an old row from an active feed
    # must be checked against a fresh complete board snapshot before use.
    evidence = ["collecte_historique_non_suffisante_pour_confirmer_ouverture"]
    now = datetime.now(timezone.utc)
    fresh = bool(collected_at and timedelta(0) <= now - collected_at.astimezone(timezone.utc) <= timedelta(hours=24))
    if provider == "la_bonne_alternance" and fresh:
        status_value = str(((item.get("offer") or {}).get("status") or "")).casefold()
        if status_value == "active" and (closes is None or closes > now):
            return ApplicationStatus.OPEN, ["api_lba_statut_active_collecte_moins_24h"]
        if status_value in {"filled", "cancelled", "expired", "inactive"}:
            return ApplicationStatus.CLOSED, ["api_lba_statut_ferme_collecte_moins_24h"]
    if provider in {"greenhouse", "lever", "ashby", "smartrecruiters"} and fresh and url and (closes is None or closes > now):
        return ApplicationStatus.OPEN, ["api_ats_public_offers_snapshot_collecte_moins_24h"]
    if closes:
        evidence.append("date_cloture_source_a_confirmer_sur_flux_actuel")
    return ApplicationStatus.UNVERIFIABLE, evidence


def _eligibility(title: str, desc: str | None, location: str | None, contract: str | None, family: str | None, duration: int | None, education: str | None, start_date: date | None = None, *, company: str | None = None):
    joined = _fold(f"{title} {desc or ''}")
    reasons: list[str] = []
    loc = _normalize_location(location)
    scope = location_scope(location or title or "")
    department = _department(location, loc)
    if loc == "Gironde": region = "Nouvelle-Aquitaine"
    elif scope == "metropole": region = "France métropolitaine"
    else: region = None
    if family == "cdi": reasons.append("contrat_cdi_explicit")
    elif family is None: reasons.append("type_contrat_inconnu")
    elif family == "autre": reasons.append("type_emploi_hors_stage_alternance")
    if (company and SCHOOL_EMPLOYER.search(company)) or any(term in joined for term in SCHOOL_TERMS): reasons.append("annonce_ecole_ou_organisme_de_formation")
    if any(term in joined for term in M2_ONLY_TERMS): reasons.append("master_2_exclusivement")
    role_text = _fold(title)
    if not is_data_relevant_role(title, desc):
        reasons.append("domaine_hors_cible")
        reasons.append("missions_data_analyse_traitement_visualisation_gestion_ou_automatisation_non_etablies")
    if re.search(r"\b(?:business developer|business development|sales|commercial|account executive)\b", role_text) and not is_data_relevant_role(title, desc):
        reasons.append("poste_commercial_hors_cible")
    if education_requirement(desc, education) == "incompatible":
        reasons.append("formation_exigée_explicitement_incompatible")
    if family == "stage":
        if scope != "unknown" and not is_gironde(location or ""):
            reasons.append("stage_hors_gironde")
    elif family in {"alternance", "apprentissage", "professionnalisation"}:
        if scope == "outside": reasons.append("alternance_hors_france_metropolitaine")
        if duration is not None and not 12 <= duration <= 24: reasons.append("duree_alternance_hors_12_24_mois")
    elif family in {None, "autre"}:
        if loc == "Hors périmètre": reasons.append("zone_geographique_hors_perimetre")
    elif loc is not None:
        reasons.append("zone_geographique_hors_perimetre")
    if not location: reasons.append("localisation_non_renseignee")
    elif scope == "unknown": reasons.append("localisation_a_confirmer")
    if education is None or education.startswith("Niveau supérieur mentionné"): reasons.append("niveau_etudes_non_renseigne")
    if education == "Master 2 / Bac+5" and not any(term in joined for term in M2_ONLY_TERMS):
        reasons.append("niveau_master_2_non_exclusif_a_verifier")
    if family in {"alternance", "apprentissage", "professionnalisation"} and duration is None: reasons.append("duree_non_renseignee")
    if family in {"alternance", "apprentissage", "professionnalisation"} and not any(x in joined for x in ("3 semaines", "3 weeks", "3w/1w", "3/1")):
        reasons.append("rythme_non_renseigne")
    if start_date and start_date > date.today(): reasons.append("date_debut_future_a_prioriser_plus_tard")
    hard = {"contrat_cdi_explicit", "type_emploi_hors_stage_alternance", "annonce_ecole_ou_organisme_de_formation", "master_2_exclusivement", "domaine_hors_cible", "missions_data_analyse_traitement_visualisation_gestion_ou_automatisation_non_etablies", "formation_exigée_explicitement_incompatible", "poste_commercial_hors_cible", "stage_hors_gironde", "alternance_hors_france_metropolitaine", "duree_alternance_hors_12_24_mois", "zone_geographique_hors_perimetre"}
    if hard.intersection(reasons): return Compatibility.INCOMPATIBLE, reasons, department, region, loc
    uncertain = {"type_contrat_inconnu", "localisation_non_renseignee", "localisation_a_confirmer", "niveau_etudes_non_renseigne", "niveau_master_2_non_exclusif_a_verifier", "duree_non_renseignee", "rythme_non_renseigne", "date_debut_future_a_prioriser_plus_tard"}
    if uncertain.intersection(reasons): return Compatibility.POTENTIAL, reasons, department, region, loc
    return Compatibility.COMPATIBLE, reasons or ["criteres_connus_compatibles"], department, region, loc


def _normalize_location(value: str | None) -> str | None:
    if not value: return None
    text = _fold(value)
    if "gironde" in text or re.search(r"\b33(?:\d{3})?\b", text) or any(_fold(city) in text for city in GIRONDE_CITIES): return "Gironde"
    if location_scope(value) == "metropole": return "France métropolitaine"
    if any(token in text for token in ("remote", "hybrid", "teletravail", "télétravail")):
        if "france" in text or "francais" in text:
            return None
        return "Hors périmètre"
    if location_scope(value) == "outside": return "Hors périmètre"
    return None


def _department(location: str | None, normalized: str | None) -> str | None:
    if not location: return None
    code = department_code(location)
    if code: return code
    postal = re.search(r"\b(33|75|77|78|91|92|93|94|95)\d{3}\b", location)
    if postal: return postal.group(1)
    if re.search(r"\b(75|77|78|91|92|93|94|95)\b", location):
        match = re.search(r"\b(75|77|78|91|92|93|94|95)\b", location)
        return match.group(1) if match else None
    if normalized == "Gironde": return "33"
    text = location.casefold()
    city_codes = {"paris": "75", "nanterre": "92", "courbevoie": "92", "puteaux": "92", "saint-denis": "93", "montreuil": "93", "boulogne-billancourt": "92", "vélizy": "78", "velizy": "78", "massy": "91", "cergy": "95", "évry": "91", "evry": "91", "créteil": "94", "creteil": "94", "versailles": "78"}
    return next((code for city, code in city_codes.items() if city in text), None)


def _normalize_title(title: str) -> str:
    value = _clean(title) or title
    low = value.casefold()
    for term, canonical in TITLE_TERMS.items():
        if term in low:
            return canonical
    return re.sub(r"\s+", " ", value).strip()


def _normalize_company(value: str) -> str:
    text = _fold(value)
    text = re.sub(r"\b(sas|sasu|sa|sarl|eurl|inc|ltd|limited|gmbh|plc|group|groupe)\b", "", text)
    return re.sub(r"\s+", " ", text).strip()


def _clean(value: Any) -> str | None:
    if value is None: return None
    if isinstance(value, dict): value = value.get("name") or value.get("label") or value.get("fullLocation")
    if not value: return None
    soup = BeautifulSoup(unescape(str(value)), "html.parser")
    result = re.sub(r"\s+", " ", soup.get_text(" ", strip=True)).strip()
    return result or None


def _duration(item: dict[str, Any], text: str) -> int | None:
    if isinstance(item.get("duration_months"), int) and 1 <= item["duration_months"] <= 36:
        return item["duration_months"]
    raw = (item.get("contract") or {}).get("duration")
    if isinstance(raw, (int, float)) and 1 <= raw <= 36: return int(raw)
    matches = re.findall(r"(?:dur(?:ée|ee)|duration|stage|internship|alternance|apprentissage)?[^\d]{0,24}(\d{1,2})\s*(?:mois|months?|mth)", text, re.I)
    return int(matches[0]) if matches else None


def _education(text: str) -> str | None:
    normalized = _fold(text)
    has_m1 = bool(re.search(r"\b(master(?:'s)?\s*1|m1|bac\s*\+\s*4)\b", normalized))
    has_m2 = bool(re.search(r"\b(master(?:'s)?\s*2|m2)\b", normalized))
    has_bac5 = bool(re.search(r"\bbac\s*\+\s*5\b", normalized))
    if has_m1 and (has_m2 or has_bac5): return "Master 1 / Bac+4 ou Master 2 / Bac+5"
    if has_m2: return "Master 2 / Bac+5"
    if has_m1: return "Master 1 / Bac+4"
    if has_bac5: return "Bac+5 / Master; année non précisée"
    if re.search(r"\b(master|bachelor|bac\s*\+)\b", normalized): return "Niveau supérieur mentionné (précision inconnue)"
    return None


def _start_date(text: str) -> date | None:
    patterns = (r"(?:début|commencement|starting|start date|à partir du|from)\s*(?:prévu\s*)?(\d{1,2})[ /-](\d{1,2})[ /-](20\d{2})", r"(?:début|starting|start date|à partir de)\s*(janvier|février|mars|avril|mai|juin|juillet|août|septembre|octobre|novembre|décembre)\s+(20\d{2})")
    months = {"janvier":1,"février":2,"mars":3,"avril":4,"mai":5,"juin":6,"juillet":7,"août":8,"septembre":9,"octobre":10,"novembre":11,"décembre":12}
    for p in patterns:
        m = re.search(p, text, re.I)
        if m:
            try:
                return date(int(m.group(3)), int(m.group(2)), int(m.group(1))) if len(m.groups()) == 3 else date(int(m.group(2)), months[m.group(1).casefold()], 1)
            except (ValueError, KeyError): return None
    return None


def _url(item: dict[str, Any], provider: str) -> str | None:
    value = item.get("absolute_url") if provider == "greenhouse" else item.get("applyUrl") or item.get("hostedUrl") or item.get("jobUrl") or item.get("postingUrl") or item.get("application_url") or item.get("url") or ((item.get("apply") or {}).get("url"))
    return str(value) if isinstance(value, str) and value.startswith(("http://", "https://")) else None


def _canonical_url(value: str) -> str:
    parts = urlsplit(value)
    if parts.hostname and parts.hostname.casefold().endswith("linkedin.com"):
        match = re.fullmatch(r"/(?:comm/)?jobs/view/(\d+)/?", parts.path, re.I)
        if match:
            return f"https://www.linkedin.com/jobs/view/{match.group(1)}"
    query = [(k, v) for k, v in parse_qsl(parts.query, keep_blank_values=True) if not k.casefold().startswith("utm_") and k.casefold() not in {"ref", "source", "gh_src", "lever-source", "trk"}]
    return urlunsplit((parts.scheme.casefold(), parts.netloc.casefold(), parts.path.rstrip("/"), urlencode(query), ""))


def _dedupe_key(offer: SilverOffer) -> str:
    if offer.application_url:
        return "url:" + _canonical_url(str(offer.application_url))
    return "fingerprint:" + (_fingerprint(offer) or offer.offer_id)


def _fingerprint_values(company: str | None, title: str, location: str | None, family: str | None, duration: int | None) -> str | None:
    if not company or not title or not location or not family:
        return None
    return "|".join((company.casefold(), title.casefold(), location.casefold(), family, str(duration or "")))


def _fingerprint(offer: SilverOffer) -> str | None:
    return _fingerprint_values(offer.company_normalized, offer.title_normalized, offer.location_normalized, offer.contract_family, offer.duration_months)


def _merge_duplicates(group: list[SilverOffer]) -> SilverOffer:
    group.sort(key=lambda x: (x.collected_at or datetime.min.replace(tzinfo=timezone.utc), x.source, x.offer_id), reverse=True)
    chosen = group[0].model_copy(deep=True)
    fingerprint = _fingerprint(chosen)
    if fingerprint and len({row.source for row in group}) > 1:
        chosen.offer_id = hashlib.sha256(fingerprint.encode("utf-8")).hexdigest()[:24]
    chosen.bronze_provenance = sorted({p for row in group for p in row.bronze_provenance})
    chosen.duplicate_count = sum(row.duplicate_count + 1 for row in group) - 1
    first_seen = [row.first_seen_at for row in group if row.first_seen_at]
    last_seen = [row.last_seen_at for row in group if row.last_seen_at]
    chosen.first_seen_at = min(first_seen) if first_seen else None
    chosen.last_seen_at = max(last_seen) if last_seen else None
    # Keep the most complete explicit value for fields without replacing known data with guesses.
    for field in ("description", "company", "location", "contract_type", "duration_months", "education_level", "start_date", "published_at", "republished_at", "closes_at", "compensation", "application_url"):
        if getattr(chosen, field) is None:
            value = next((getattr(row, field) for row in group if getattr(row, field) is not None), None)
            if value is not None: setattr(chosen, field, value)
    eligibility, reasons, department, region, normalized_location = _eligibility(
        chosen.title, chosen.description, chosen.location, chosen.contract_type, chosen.contract_family,
        chosen.duration_months, chosen.education_level, chosen.start_date, company=chosen.company,
    )
    chosen.compatibility = chosen.eligibility_status = eligibility
    chosen.decision_reasons = chosen.eligibility_reasons = reasons
    chosen.department, chosen.region, chosen.location_normalized = department, region, normalized_location
    chosen.skills = sorted({skill for row in group for skill in row.skills})
    chosen.status_evidence = sorted({e for row in group for e in row.status_evidence})
    chosen.verification_evidence = sorted({e for row in group for e in row.verification_evidence})
    return chosen


def _missingness(rows: list[SilverOffer]) -> dict[str, float]:
    if not rows: return {}
    fields = ("company", "description", "location", "contract_type", "duration_months", "education_level", "start_date", "published_at", "closes_at", "compensation", "application_url")
    return {name: round(sum(getattr(row, name) is None for row in rows) / len(rows), 4) for name in fields}


def _datetime(value: Any) -> datetime | None:
    if not value: return None
    try:
        result = datetime.fromisoformat(str(value).replace("Z", "+00:00"))
        return result if result.tzinfo else result.replace(tzinfo=timezone.utc)
    except (ValueError, TypeError): return None


def _fold(value: str) -> str:
    return "".join(c for c in unicodedata.normalize("NFKD", value.casefold()) if not unicodedata.combining(c))
