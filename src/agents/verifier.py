from __future__ import annotations

import argparse
import csv
import hashlib
import json
import logging
import re
import time
import unicodedata
from collections import Counter
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any, Literal
from urllib.parse import urlsplit

import pyarrow as pa
import pyarrow.parquet as pq
import requests
import yaml
from pydantic import BaseModel, ConfigDict, Field, HttpUrl
from requests.adapters import HTTPAdapter
from urllib3.util.retry import Retry

from src.collectors.ats import _apply_url, _date
from src.silver.pipeline import (ApplicationStatus, Compatibility, SILVER_SCHEMA, SKILL_TERMS,
                                 _canonical_url, _education)
from src.offer_relevance import education_requirement, is_data_relevant_role

LOG = logging.getLogger(__name__)
ATS_HOSTS = {
    "greenhouse": {"boards.greenhouse.io", "job-boards.greenhouse.io"},
    "lever": {"jobs.lever.co"},
    "ashby": {"jobs.ashbyhq.com"},
    "smartrecruiters": {"jobs.smartrecruiters.com"},
}
CSV_FIELDS = [
    "Entreprise", "Intitulé", "Type de contrat", "Localisation", "Durée",
    "Niveau d'études", "Date de publication", "Date de collecte", "Date de début", "Statut",
    "Date de dernière vérification", "Motifs de compatibilité", "Lien direct de candidature",
]
ENRICHMENT_FILE = Path("data/gold/enriched_offers.json")
VERIFICATION_CACHE_TTL = timedelta(hours=24)
ELIGIBILITY_REVISION = 6


class OfferEnrichment(BaseModel):
    """Auditable facts enriched from an authorized source or manually supplied text."""

    model_config = ConfigDict(extra="forbid")
    offer_id: str
    title: str
    company: str | None = None
    description: str | None = None
    missions: list[str] = Field(default_factory=list)
    skills: list[str] = Field(default_factory=list)
    education_level: str | None = None
    contract_type: str | None = None
    duration_months: int | None = None
    location: str | None = None
    start_date: str | None = None
    application_url: str | None = None
    application_status: Literal["ouverte", "fermée", "non vérifiable"] = "non vérifiable"
    verification_evidence: list[str] = Field(default_factory=list)
    verification_source: str | None = None
    source_urls: list[str] = Field(default_factory=list)
    source_platforms: list[str] = Field(default_factory=list)
    source_lists: list[str] = Field(default_factory=list)
    review_state: Literal["pending", "in_progress", "complete"] = "complete"
    reviewed_at: str | None = None
    source: str | None = None
    application_submitted: bool | None = None
    application_submitted_evidence: str | None = None
    eligibility_status: Literal["compatible", "potentiellement compatible", "incompatible"] = "potentiellement compatible"
    eligibility_reasons: list[str] = Field(default_factory=list)
    last_verified_at: str | None = None
    manual_text: str | None = None
    eligibility_revision: int = 0


def _norm(value: Any) -> str:
    raw = unicodedata.normalize("NFKD", str(value or "").casefold())
    return " ".join("".join(ch for ch in raw if not unicodedata.combining(ch)).split())


def _offer_identity(row: dict[str, Any]) -> str:
    url = str(row.get("application_url") or row.get("Lien direct de candidature") or "").strip()
    if url:
        return _canonical_url(url) or url.casefold()
    parts = (_norm(row.get("company") or row.get("Entreprise")), _norm(row.get("title") or row.get("Intitulé")), _norm(row.get("location") or row.get("Localisation")))
    return "fingerprint:" + "|".join(parts)


def merge_shortlists(
    gmail_file: str | Path = "data/exports/gmail_shortlist.csv",
    silver_file: str | Path = "data/exports/shortlist.csv",
) -> list[dict[str, Any]]:
    """Merge the two local exports, deduplicating by canonical URL and job fingerprint."""
    merged: dict[str, dict[str, Any]] = {}
    aliases: dict[str, str] = {}
    for source_name, path in (("gmail", Path(gmail_file)), ("silver", Path(silver_file))):
        if not path.is_file():
            continue
        with path.open(encoding="utf-8-sig", newline="") as stream:
            for row in csv.DictReader(stream):
                # Normalize the distinct CSV column names into the shared offer shape.
                item = dict(row)
                item.setdefault("company", row.get("Entreprise"))
                item.setdefault("title", row.get("Intitulé"))
                item.setdefault("application_url", row.get("Lien direct de candidature"))
                item.setdefault("location", row.get("Localisation"))
                item.setdefault("contract_type", row.get("Type de contrat"))
                item.setdefault("collected_at", row.get("Date de collecte"))
                identity = _offer_identity(item)
                fingerprint = "fingerprint:" + "|".join((_norm(item.get("company")), _norm(item.get("title")), _norm(item.get("location"))))
                if fingerprint.endswith("||") or fingerprint.startswith("fingerprint:||"):
                    fingerprint = identity
                identity = aliases.get(identity) or aliases.get(fingerprint) or identity
                aliases[_offer_identity(item)] = identity
                aliases[fingerprint] = identity
                current = merged.get(identity)
                if current is None:
                    item["source_lists"] = [source_name]
                    merged[identity] = item
                else:
                    current["source_lists"] = sorted(set(current.get("source_lists", []) + [source_name]))
                    for key, value in item.items():
                        if value not in (None, "", []) and current.get(key) in (None, "", []):
                            current[key] = value
    return list(merged.values())


def select_priority_offers(rows: list[dict[str, Any]], limit: int = 5) -> list[dict[str, Any]]:
    # Recent/republished offers should not be blocked by a fixed company list.
    # Keep one listing per company in a batch, then use older records only after
    # every newer employer has had a chance to enter verification.
    ordered = sorted(rows, key=_priority)
    selected: list[dict[str, Any]] = []
    seen: set[str] = set()
    for row in ordered:
        company = _norm(row.get("company")) or f"unknown:{_norm(row.get('title'))}"
        if company in seen:
            continue
        seen.add(company)
        selected.append(row)
        if len(selected) >= max(0, limit):
            break
    return selected


def save_enrichments(records: list[OfferEnrichment], path: str | Path = ENRICHMENT_FILE) -> Path:
    """Upsert records atomically so each completed offer survives a later failure."""
    target = Path(path)
    target.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
    existing: dict[str, OfferEnrichment] = {}
    if target.is_file():
        payload = json.loads(target.read_text(encoding="utf-8"))
        for item in payload.get("offers", []):
            parsed = OfferEnrichment.model_validate(item)
            existing[parsed.offer_id] = parsed
    existing.update({row.offer_id: row for row in records})
    temp = target.with_suffix(target.suffix + ".tmp")
    temp.write_text(json.dumps({"schema_version": 1, "offers": [x.model_dump(mode="json") for x in existing.values()]}, ensure_ascii=False, indent=2), encoding="utf-8")
    try:
        temp.chmod(0o600)
    except OSError:
        pass
    temp.replace(target)
    try:
        target.chmod(0o600)
    except OSError:
        pass
    return target


def load_enrichments(path: str | Path = ENRICHMENT_FILE) -> list[OfferEnrichment]:
    target = Path(path)
    if not target.is_file():
        return []
    payload = json.loads(target.read_text(encoding="utf-8"))
    return [OfferEnrichment.model_validate(item) for item in payload.get("offers", [])]


def _verification_cache_fresh(record: OfferEnrichment, *, now: datetime | None = None) -> bool:
    """Only reuse a recent verified status; unknowns use the review-attempt time."""
    current = now or datetime.now(timezone.utc)
    if current.tzinfo is None:
        current = current.replace(tzinfo=timezone.utc)
    raw_timestamp = record.last_verified_at
    if record.application_status == ApplicationStatus.UNVERIFIABLE.value:
        raw_timestamp = raw_timestamp or record.reviewed_at
    if not raw_timestamp:
        return False
    timestamp = _as_datetime(raw_timestamp)
    if timestamp is None:
        return False
    age = current.astimezone(timezone.utc) - timestamp.astimezone(timezone.utc)
    return timedelta(0) <= age <= VERIFICATION_CACHE_TTL


def _clean_offer_skills(values: list[str], description: str | None = None) -> list[str]:
    """Keep atomic skills; some alert parsers mistakenly store the whole profile paragraph as one skill."""
    atomic: list[str] = []
    oversized: list[str] = []
    for raw in values:
        value = " ".join(str(raw or "").split()).strip(" ,;:")
        if not value:
            continue
        if len(value) > 80 or "\n" in str(raw):
            oversized.append(value)
        elif value.casefold() not in {item.casefold() for item in atomic}:
            atomic.append(value)
    evidence = " ".join((description or "", *oversized))
    for skill in SKILL_TERMS:
        if re.search(rf"(?<![\w]){re.escape(skill)}(?![\w])", evidence, re.I):
            if skill.casefold() not in {item.casefold() for item in atomic}:
                atomic.append(skill)
    return atomic


def _resolved_contract_type(title: str, contract_type: str | None) -> str | None:
    text = _norm(f"{title} {contract_type or ''}")
    apprenticeship = bool(re.search(r"\b(?:alternance|apprentissage|apprentice|apprenticeship)\b", text))
    internship = bool(re.search(r"\b(?:stage|intern|internship)\b", text))
    if apprenticeship and not internship:
        return "Alternance"
    if internship and not apprenticeship:
        return "Stage"
    return contract_type


def manual_import(text: str, *, offer_id: str | None = None, application_url: str | None = None, title: str = "Annonce importée", company: str | None = None, source_url: str | None = None, path: str | Path = ENRICHMENT_FILE) -> OfferEnrichment:
    """Attach manually copied ad text without claiming current availability."""
    identity = offer_id or hashlib.sha256((application_url or title).encode("utf-8")).hexdigest()[:24]
    row = OfferEnrichment(offer_id=identity, title=title, company=company, description=text, manual_text=text,
                          application_url=application_url, source_urls=[source_url] if source_url else [],
                          source_platforms=["import manuel"], application_status="non vérifiable",
                          verification_source="manual_import", verification_evidence=["Texte fourni manuellement; disponibilité non vérifiée."],
                          last_verified_at=datetime.now(timezone.utc).isoformat())
    save_enrichments([row], path)
    return row


def enrichment_as_matching_row(record: OfferEnrichment) -> dict[str, Any]:
    """Expose a saved enrichment as a Silver-shaped record for local agents."""
    from src.silver.pipeline import Compatibility
    family = "internship" if _norm(record.contract_type) in {"stage", "internship"} else "apprenticeship" if _norm(record.contract_type) in {"alternance", "apprentissage", "contrat d'apprentissage"} else None
    queue_category, reservations = _queue_admission(record)
    return {
        "offer_id": record.offer_id, "title": record.title, "title_normalized": _norm(record.title),
        "company": record.company, "description": record.description or "\n".join(record.missions),
        "location": record.location, "contract_type": record.contract_type, "contract_family": family,
        "duration_months": record.duration_months, "education_level": record.education_level,
        "skills": record.skills, "application_url": record.application_url, "source": record.source or "enrichment",
        "application_status": record.application_status, "verification_status": record.application_status,
        "verification_evidence": record.verification_evidence, "verification_source": record.verification_source,
        "last_verified_at": record.last_verified_at, "eligibility_status": record.eligibility_status,
        "compatibility": record.eligibility_status, "eligibility_reasons": record.eligibility_reasons,
        "queue_category": queue_category, "reservations": reservations,
    }


def overlay_enrichment(row: dict[str, Any], path: str | Path = ENRICHMENT_FILE) -> dict[str, Any]:
    records = load_enrichments(path)
    return _overlay_from_records(row, records)


def overlay_enrichments(rows: list[dict[str, Any]], path: str | Path = ENRICHMENT_FILE) -> list[dict[str, Any]]:
    records = load_enrichments(path)
    return [_overlay_from_records(row, records) for row in rows]


def _overlay_from_records(row: dict[str, Any], records: list[OfferEnrichment]) -> dict[str, Any]:
    url_key = _canonical_url(str(row.get("application_url") or ""))
    match = next((x for x in records if x.offer_id == row.get("offer_id") or (url_key and _canonical_url(x.application_url or "") == url_key)), None)
    if not match:
        return row
    enriched = enrichment_as_matching_row(match)
    return {**row, **{k: v for k, v in enriched.items() if v not in (None, "", [])}}


def standalone_enrichment_rows(path: str | Path = ENRICHMENT_FILE) -> list[dict[str, Any]]:
    return [enrichment_as_matching_row(x) for x in load_enrichments(path)]


class OfferVerifier:
    """Verifies candidates against the latest complete public ATS snapshot.

    Absence closes an offer only when its own board was fetched completely.
    Historical snapshots and incomplete/failed collections are never proof of
    current status. The HTTP check is read-only and never interacts with forms.
    """

    def __init__(
        self,
        silver_file: str | Path = "data/silver/offers.parquet",
        bronze_root: str | Path = "data/bronze",
        registry_file: str | Path = "config/career_sites.yaml",
        output_root: str | Path = "data/exports",
        timeout_seconds: float = 8,
    ):
        self.silver_file = Path(silver_file)
        self.bronze_root = Path(bronze_root)
        self.registry_file = Path(registry_file)
        self.output_root = Path(output_root)
        self.timeout_seconds = timeout_seconds
        self.session = requests.Session()
        self.session.headers.update({"User-Agent": "JobPilotAI/0.1 (public posting verifier)", "Accept": "text/html,application/xhtml+xml"})
        self.session.mount("https://", HTTPAdapter(max_retries=Retry(total=1, backoff_factor=0, status_forcelist=(429, 500, 502, 503, 504), allowed_methods=frozenset({"GET"}))))
        self.session.max_redirects = 5

    def run(self) -> dict[str, Any]:
        table = pq.read_table(self.silver_file)
        rows = table.to_pylist()
        snapshots = self._latest_snapshots()
        now = datetime.now(timezone.utc)
        counts: Counter[str] = Counter()
        checked = 0
        for row in rows:
            eligibility = row.get("eligibility_status") or row.get("compatibility")
            if eligibility not in {Compatibility.COMPATIBLE.value, Compatibility.POTENTIAL.value}:
                continue
            checked += 1
            status, evidence, source = self._verify_row(row, snapshots)
            row["verification_status"] = status.value
            row["application_status"] = status.value
            row["verification_evidence"] = evidence
            row["status_evidence"] = evidence
            row["verification_source"] = source
            row["last_verified_at"] = now
            counts[status.value] += 1

        self.silver_file.parent.mkdir(parents=True, exist_ok=True)
        updated = pa.Table.from_pylist(rows, schema=SILVER_SCHEMA)
        pq.write_table(updated, self.silver_file, compression="zstd", use_dictionary=True)
        self.output_root.mkdir(parents=True, exist_ok=True)
        compatible_file = self.output_root / "offres_ouvertes_compatibles.csv"
        potential_file = self.output_root / "offres_potentielles_a_verifier.csv"
        compatible, potential = _candidate_exports(rows)
        compatible.sort(key=_priority)
        potential.sort(key=_priority)
        _write_csv(compatible_file, compatible)
        _write_csv(potential_file, potential)
        result = {
            "silver_file": str(self.silver_file), "offers_checked": checked,
            "verification_status": dict(sorted(counts.items())),
            "complete_boards": sum(1 for snap in snapshots.values() if snap["complete"]),
            "compatible_open": len(compatible), "potential_for_human_review": len(potential),
            "compatible_csv": str(compatible_file), "potential_csv": str(potential_file),
        }
        LOG.info("verification_summary %s", json.dumps(result, ensure_ascii=False, sort_keys=True))
        return result

    def run_incremental(self, limit: int = 10, budget_seconds: float = 300.0) -> dict[str, Any]:
        """Resume the merged shortlist, checkpointing each item and staying within a time budget."""
        started = time.monotonic()
        deadline = started + max(1.0, budget_seconds)
        merged = merge_shortlists()
        source_breakdown: Counter[str] = Counter()
        for row in merged:
            sources = set(row.get("source_lists") or [])
            if sources >= {"gmail", "silver"}:
                source_breakdown["shared"] += 1
            elif "gmail" in sources:
                source_breakdown["gmail_only"] += 1
            elif "silver" in sources:
                source_breakdown["silver_only"] += 1
        records = load_enrichments()
        cache_now = datetime.now(timezone.utc)
        reclassified = 0
        outcomes: Counter[str] = Counter()
        reclassified_records = []
        for saved in records:
            if (saved.review_state != "complete"
                    or saved.eligibility_revision == ELIGIBILITY_REVISION
                    or not _verification_cache_fresh(saved, now=cache_now)):
                continue
            decision = _classify_offer(saved)
            saved.skills = _clean_offer_skills(saved.skills, saved.description)
            saved.education_level = _education(saved.description or "") or saved.education_level
            saved.contract_type = _resolved_contract_type(saved.title, saved.contract_type)
            saved.eligibility_status = (
                "incompatible" if decision == "incompatible" else
                "compatible" if decision == "compatible" else "potentiellement compatible"
            )
            if saved.application_status in {"ouverte", "fermée"} and not saved.last_verified_at:
                saved.application_status = "non vérifiable"
            saved.eligibility_revision = ELIGIBILITY_REVISION
            reclassified_records.append(saved)
            reclassified += 1
            outcomes[_export_bucket(saved)] += 1
        if reclassified_records:
            save_enrichments(reclassified_records)
        by_id = {item.offer_id: item for item in records}
        by_url = {_canonical_url(item.application_url or ""): item for item in records if item.application_url}
        url_keys = {_canonical_url(item.application_url or "") for item in records}
        # Keep a durable pending queue so interruption never loses the unprocessed tail.
        pending: list[OfferEnrichment] = []
        for row in merged:
            url = str(row.get("application_url") or "")
            if not url:
                continue
            offer_id = hashlib.sha256(url.encode("utf-8")).hexdigest()[:24]
            if offer_id in by_id or _canonical_url(url) in url_keys:
                continue
            pending.append(OfferEnrichment(
                offer_id=offer_id, title=str(row.get("title") or "Offre inconnue"),
                company=row.get("company") or None, contract_type=row.get("contract_type") or row.get("shortlist_contract") or None,
                location=row.get("location") or row.get("shortlist_location") or None,
                application_url=url, source_platforms=[str(row.get("source_platform") or "inconnue")],
                source_lists=row.get("source_lists") or [], review_state="pending",
                application_status="non vérifiable", eligibility_status="potentiellement compatible",
                eligibility_reasons=["À examiner; aucun statut actuel n'est déduit de la shortlist."],
            ))
        if pending:
            save_enrichments(pending)
            records.extend(pending)
            by_id.update({item.offer_id: item for item in pending})
        by_url.update({_canonical_url(item.application_url or ""): item for item in pending if item.application_url})

        silver_rows = pq.read_table(self.silver_file).to_pylist()
        silver_index = _silver_candidate_index(silver_rows)
        snapshots = self._latest_snapshots()
        merge_rows_with_url = [row for row in merged if str(row.get("application_url") or "").strip()]
        remaining: list[dict[str, Any]] = []
        fresh_before = 0
        processed = 0
        deferred = 0
        for row in merged:
            url = str(row.get("application_url") or "")
            if not url:
                continue
            offer_id = hashlib.sha256(url.encode("utf-8")).hexdigest()[:24]
            saved = by_id.get(offer_id) or by_url.get(_canonical_url(url))
            if saved:
                offer_id = saved.offer_id
            silver_row = _matching_silver_row(row, silver_index)
            if saved and saved.review_state == "complete" and _verification_cache_fresh(saved, now=cache_now):
                fresh_before += 1
                if saved.eligibility_revision == ELIGIBILITY_REVISION:
                    continue
                decision = _classify_offer(saved)
                saved.skills = _clean_offer_skills(saved.skills, saved.description)
                saved.education_level = _education(saved.description or "") or saved.education_level
                saved.contract_type = _resolved_contract_type(saved.title, saved.contract_type)
                saved.eligibility_status = (
                    "incompatible" if decision == "incompatible" else
                    "compatible" if decision == "compatible" else "potentiellement compatible"
                )
                if saved.application_status in {"ouverte", "fermée"} and not saved.last_verified_at:
                    saved.application_status = "non vérifiable"
                saved.eligibility_revision = ELIGIBILITY_REVISION
                save_enrichments([saved])
                reclassified += 1
                outcomes[_export_bucket(saved)] += 1
                continue
            remaining.append({"row": row, "offer_id": offer_id, "saved": saved, "silver": silver_row})
        remaining.sort(key=lambda item: _batch_priority(item["row"], item["silver"]))
        batch = remaining[:max(0, limit)]
        for item in batch:
            if time.monotonic() >= deadline:
                deferred += len(batch) - processed
                break
            row = item["row"]
            silver_row = item["silver"] or {}
            saved = item["saved"]
            offer = _build_incremental_record(row, silver_row, item["offer_id"], saved)
            decision = _classify_offer(offer)
            offer.eligibility_revision = ELIGIBILITY_REVISION
            if decision == "incompatible":
                offer.eligibility_status = "incompatible"
                offer.review_state = "complete"
            else:
                provider = str(silver_row.get("source") or "").removeprefix("career_")
                company = silver_row.get("verification_board") or silver_row.get("company")
                snapshot = snapshots.get((provider, str(company))) if provider in ATS_HOSTS and company else None
                if provider in ATS_HOSTS and silver_row and snapshot:
                    age = datetime.now(timezone.utc) - snapshot["collected_at"]
                    if age.total_seconds() <= 7 * 86400:
                        # The existing verifier makes at most two bounded GET attempts;
                        # don't start if that worst case would exceed the total run budget.
                        worst_case = self.timeout_seconds * 2 + 1.0
                        if deadline - time.monotonic() >= worst_case:
                            self.timeout_seconds = min(self.timeout_seconds, max(1.0, (deadline - time.monotonic() - 1.0) / 2))
                            status, evidence, source = self._verify_row(silver_row, snapshots)
                            offer.application_status = status.value
                            offer.verification_evidence = evidence
                            offer.verification_source = source
                            offer.last_verified_at = datetime.now(timezone.utc).isoformat()
                        else:
                            deferred += 1
                            break
                    else:
                        offer.verification_evidence.append("Snapshot ATS trop ancien pour confirmer l'état actuel.")
                else:
                    offer.verification_evidence.append("Pas de fiche complète dans un flux ATS autorisé; statut non vérifiable.")
                offer.review_state = "complete"
                offer.eligibility_status = "potentiellement compatible" if decision != "compatible" else "compatible"
                if offer.application_status != "ouverte":
                    offer.eligibility_reasons.append("Statut de candidature non vérifiable; revue humaine requise.")
            offer.reviewed_at = datetime.now(timezone.utc).isoformat()
            save_enrichments([offer])
            processed += 1
            outcomes[_export_bucket(offer)] += 1
            _write_incremental_exports(load_enrichments(), self.output_root)

        all_records = load_enrichments()
        after_by_id = {item.offer_id: item for item in all_records}
        after_by_url = {_canonical_url(item.application_url or ""): item for item in all_records if item.application_url}
        fresh_after = 0
        for row in merge_rows_with_url:
            url = str(row.get("application_url") or "")
            offer_id = hashlib.sha256(url.encode("utf-8")).hexdigest()[:24]
            saved = after_by_id.get(offer_id) or after_by_url.get(_canonical_url(url))
            fresh_after += int(bool(saved and saved.review_state == "complete"
                                    and _verification_cache_fresh(saved, now=datetime.now(timezone.utc))))
        _write_incremental_exports(all_records, self.output_root)
        result = {
            "shortlist_total": len(merged), "verification_candidates": len(merged),
            "source_breakdown": dict(sorted(source_breakdown.items())),
            "already_complete_before_batch": fresh_before,
            "fresh_cache_before_batch": fresh_before,
            "stale_cache_before_batch": len(merge_rows_with_url) - fresh_before,
            "pending_before_batch": len(remaining), "selected_batch": len(batch), "processed_this_run": processed,
            "reclassified_this_run": reclassified,
            "deferred_this_run": deferred, "outcomes_this_run": dict(sorted(outcomes.items())),
            "fresh_cache_after_run": fresh_after,
            "remaining_after_run": len(merge_rows_with_url) - fresh_after,
            "cache_ttl_hours": VERIFICATION_CACHE_TTL.total_seconds() / 3600,
            "elapsed_seconds": round(time.monotonic() - started, 2), "budget_seconds": budget_seconds,
            "enrichment_file": str(ENRICHMENT_FILE),
            "ready_csv": str(self.output_root / "offres_pretes_candidature.csv"),
            "clarification_csv": str(self.output_root / "offres_a_clarifier.csv"),
            "closed_csv": str(self.output_root / "offres_fermees.csv"),
            "incompatible_csv": str(self.output_root / "offres_incompatibles.csv"),
            "matching_queue": str(self.output_root / "matching_cv_queue.json"),
        }
        LOG.info("incremental_verification_summary %s", json.dumps(result, ensure_ascii=False, sort_keys=True))
        return result

    def _latest_snapshots(self) -> dict[tuple[str, str], dict[str, Any]]:
        files = sorted(self.bronze_root.rglob("*.json")) if self.bronze_root.exists() else []
        latest_by_provider: dict[str, tuple[datetime, dict[str, Any]]] = {}
        for path in files:
            try:
                envelope = json.loads(path.read_text(encoding="utf-8"))
                source = str(envelope.get("source", ""))
                if not source.startswith("career_") or source == "career_sites":
                    continue
                provider = source.removeprefix("career_")
                if provider not in ATS_HOSTS:
                    continue
                collected = _as_datetime(envelope.get("collected_at"))
                if collected is None:
                    continue
                if provider not in latest_by_provider or collected > latest_by_provider[provider][0]:
                    latest_by_provider[provider] = (collected, envelope)
            except (OSError, json.JSONDecodeError, TypeError, ValueError):
                LOG.exception("verifier_bronze_snapshot_read_error path=%s", path)

        registry = yaml.safe_load(self.registry_file.read_text(encoding="utf-8")) or {}
        expected = {(item["provider"], item["company"]): item for item in registry.get("companies", []) if item.get("enabled", True)}
        snapshots: dict[tuple[str, str], dict[str, Any]] = {}
        for provider, (collected, envelope) in latest_by_provider.items():
            for group in envelope.get("raw_records", []):
                if not isinstance(group, dict):
                    continue
                company = group.get("company")
                if not company:
                    continue
                key = (provider, str(company))
                is_complete = bool(group.get("collection_complete")) and key in expected
                snapshots[key] = {
                    "provider": provider, "company": str(company), "identifier": group.get("identifier"),
                    "records": group.get("records") if isinstance(group.get("records"), list) else [],
                    "complete": is_complete, "collected_at": collected,
                }
        return snapshots

    def _verify_row(self, row: dict[str, Any], snapshots: dict[tuple[str, str], dict[str, Any]]):
        source = str(row.get("source") or "")
        provider = source.removeprefix("career_")
        company = row.get("verification_board") or row.get("company")
        snapshot = snapshots.get((provider, str(company))) if company else None
        verification_source = f"public_ats_api:{provider}" if provider in ATS_HOSTS else "no_current_authorized_feed"
        if not snapshot:
            return ApplicationStatus.UNVERIFIABLE, ["tableau_absent_de_la_derniere_collecte"], verification_source
        if not snapshot["complete"]:
            return ApplicationStatus.UNVERIFIABLE, ["collecte_partielle_ou_tableau_en_erreur_absence_non_concluante"], verification_source

        match = self._match(row, snapshot)
        if match is None:
            listing_id = row.get("verification_listing_id") or row.get("source_listing_id")
            if listing_id:
                return ApplicationStatus.CLOSED, ["offre_absente_du_flux_public_actif_apres_collecte_complete", f"tableau:{snapshot['identifier']}", f"collecte:{snapshot['collected_at'].isoformat()}"], verification_source
            return ApplicationStatus.UNVERIFIABLE, ["identifiant_insuffisant_pour_confirmer_absence_du_flux"], verification_source

        item = match
        listing_id = _record_id(item)
        application_url = _apply_url(provider, item)
        if _is_expired(item):
            return ApplicationStatus.CLOSED, ["date_cloture_explicitement_depassee_dans_le_flux_actuel"], verification_source
        if item.get("active") is False or str(item.get("status", "")).casefold() in {"closed", "expired", "filled", "inactive", "cancelled"}:
            return ApplicationStatus.CLOSED, ["statut_inactif_explicitement_fourni_par_le_flux"], verification_source
        if not _direct_role_url(provider, application_url, listing_id):
            return ApplicationStatus.UNVERIFIABLE, ["annonce_presente_mais_lien_direct_officiel_non_confirme"], verification_source
        page_status, page_evidence = self._check_application_page(application_url, listing_id)
        if page_status is not ApplicationStatus.OPEN:
            return page_status, ["annonce_presente_dans_flux_public_actuel", *page_evidence], verification_source
        return ApplicationStatus.OPEN, ["annonce_presente_dans_flux_public_actuel", "identifiant_et_lien_officiel_direct_confirmes", *page_evidence, f"collecte:{snapshot['collected_at'].isoformat()}"], verification_source

    @staticmethod
    def _match(row: dict[str, Any], snapshot: dict[str, Any]) -> dict[str, Any] | None:
        target_id = row.get("verification_listing_id") or row.get("source_listing_id")
        target_url = str(row.get("application_url") or "")
        id_matches = []
        url_matches = []
        for item in snapshot["records"]:
            if not isinstance(item, dict):
                continue
            item_id = _record_id(item)
            if target_id and item_id and str(target_id) == item_id:
                id_matches.append(item)
            url = _apply_url(snapshot["provider"], item)
            if target_url and url and _canonical_url(target_url) == _canonical_url(url):
                url_matches.append(item)
        candidates = id_matches or url_matches
        return candidates[0] if len(candidates) == 1 else None

    def _check_application_page(self, url: str, listing_id: str):
        try:
            time.sleep(0.35)
            response = self.session.get(url, timeout=self.timeout_seconds, allow_redirects=True, stream=True)
            try:
                if response.status_code in {404, 410}:
                    return ApplicationStatus.CLOSED, [f"lien_direct_http_{response.status_code}"]
                if response.status_code in {401, 403, 429}:
                    return ApplicationStatus.UNVERIFIABLE, [f"acces_refuse_ou_limite_http_{response.status_code}"]
                if response.status_code >= 500:
                    return ApplicationStatus.UNVERIFIABLE, [f"erreur_serveur_http_{response.status_code}"]
                final_url = response.url
                if response.history and not _path_has_id(final_url, listing_id):
                    return ApplicationStatus.CLOSED, ["lien_redirige_page_generique_ou_sans_identifiant_offre"]
                if not _path_has_id(final_url, listing_id):
                    return ApplicationStatus.UNVERIFIABLE, ["url_finale_sans_identifiant_offre"]
                prefix = b""
                try:
                    for chunk in response.iter_content(chunk_size=2048):
                        prefix += chunk
                        if len(prefix) >= 8192:
                            break
                except requests.RequestException:
                    return ApplicationStatus.UNVERIFIABLE, ["lecture_page_offre_en_erreur"]
                sample = prefix.decode(response.encoding or "utf-8", errors="ignore").casefold()
                if any(token in sample for token in ("captcha", "verify you are human", "unusual traffic", "robot check")):
                    return ApplicationStatus.UNVERIFIABLE, ["protection_ou_captcha_detecte_aucun_contournement"]
                if response.status_code >= 400:
                    return ApplicationStatus.UNVERIFIABLE, [f"reponse_page_http_{response.status_code}"]
                return ApplicationStatus.OPEN, [f"page_offre_directe_http_{response.status_code}_sans_interaction"]
            finally:
                response.close()
        except requests.RequestException as exc:
            return ApplicationStatus.UNVERIFIABLE, [f"erreur_reseau_{type(exc).__name__}"]


def _silver_candidate_index(rows: list[dict[str, Any]]) -> dict[str, Any]:
    by_url: dict[str, dict[str, Any]] = {}
    by_name: dict[tuple[str, str], list[dict[str, Any]]] = {}
    for row in rows:
        url = str(row.get("application_url") or "")
        key = _canonical_url(url)
        if key:
            by_url[key] = row
        name_key = (_norm(row.get("company_normalized") or row.get("company")), _norm(row.get("title_normalized") or row.get("title")))
        if all(name_key):
            by_name.setdefault(name_key, []).append(row)
    return {"by_url": by_url, "by_name": by_name}


def _matching_silver_row(row: dict[str, Any], index: dict[str, Any]) -> dict[str, Any] | None:
    url = str(row.get("application_url") or "")
    exact = index["by_url"].get(_canonical_url(url)) if url else None
    if exact:
        return exact
    company = _norm(row.get("company"))
    title = _norm(row.get("title"))
    candidates = index["by_name"].get((company, title), []) if company and title else []
    return candidates[0] if len(candidates) == 1 else None


def _batch_priority(row: dict[str, Any], silver_row: dict[str, Any] | None):
    publication = _as_datetime(row.get("republished_at") or row.get("published_at") or row.get("collected_at") or (silver_row or {}).get("republished_at") or (silver_row or {}).get("published_at") or (silver_row or {}).get("collected_at"))
    timestamp = publication.timestamp() if publication else 0
    authorized_reuse = bool(silver_row and str(silver_row.get("source") or "").startswith("career_"))
    return (-timestamp, not authorized_reuse, _norm(row.get("company")), _norm(row.get("title")), str(row.get("application_url") or ""))


def _build_incremental_record(row: dict[str, Any], silver: dict[str, Any], offer_id: str, saved: OfferEnrichment | None) -> OfferEnrichment:
    def value(key: str, silver_key: str | None = None):
        found = row.get(key)
        return found if found not in (None, "", "À confirmer", "unknown") else silver.get(silver_key or key)
    title = str(value("title") or (saved.title if saved else "Offre inconnue"))
    company = value("company") or (saved.company if saved else None)
    description = silver.get("description") or (saved.description if saved else None)
    silver_url = str(silver.get("application_url") or "")
    silver_is_authorized_ats = str(silver.get("source") or "").startswith("career_")
    url = str((silver_url if silver_is_authorized_ats else "") or row.get("application_url") or (saved.application_url if saved else "") or silver_url) or None
    evidence = list(saved.verification_evidence) if saved else []
    if description and len(str(description).strip()) >= 300:
        evidence.append("Description complète réutilisée depuis le Parquet Silver local; aucun nouveau fetch du site source.")
    return OfferEnrichment(
        offer_id=offer_id, title=title, company=str(company) if company else None,
        description=str(description) if description else None,
        missions=(saved.missions if saved else []),
        skills=_clean_offer_skills(saved.skills if saved else list(silver.get("skills") or []), description),
        education_level=_education(description or "") or value("education_level") or (saved.education_level if saved else None),
        contract_type=_resolved_contract_type(
            title, value("contract_type", "contract_type") or (saved.contract_type if saved else None)),
        duration_months=value("duration_months") if value("duration_months") is not None else (saved.duration_months if saved else None),
        location=value("location") or (saved.location if saved else None), start_date=str(silver.get("start_date")) if silver.get("start_date") else (saved.start_date if saved else None),
        application_url=url, application_status="non vérifiable", verification_evidence=evidence,
        verification_source=(saved.verification_source if saved else None),
        source_urls=list(dict.fromkeys(([url] if url else []) + ([str(row.get("application_url"))] if row.get("application_url") and row.get("application_url") != url else []) + (saved.source_urls if saved else []))),
        source_platforms=list(dict.fromkeys(([str(row.get("source_platform"))] if row.get("source_platform") else []) + (saved.source_platforms if saved else []))),
        source_lists=row.get("source_lists") or (saved.source_lists if saved else []),
        review_state="in_progress", source=silver.get("source") or (saved.source if saved else None),
        application_submitted=saved.application_submitted if saved else None,
        application_submitted_evidence=saved.application_submitted_evidence if saved else None,
        eligibility_status="potentiellement compatible", eligibility_reasons=list(saved.eligibility_reasons) if saved else [],
    )


def _classify_offer(offer: OfferEnrichment) -> str:
    from src.agents.matching import _MASTER2_ONLY, _SCHOOL_EMPLOYER, _SENIOR_TITLE
    from src.search_scope import location_scope, is_gironde
    offer.eligibility_reasons = []
    text = " ".join((offer.title, offer.description or "", offer.education_level or "", offer.contract_type or ""))
    normalized = _norm(text)
    if offer.company and _SCHOOL_EMPLOYER.search(offer.company):
        offer.eligibility_reasons.append("Annonce publiée par une école ou un organisme de formation.")
        return "incompatible"
    if re.search(r"(?i)\b(?:bts\s*sio|bts only|bts obligatoire|bts requis|réservé au bts|reserve au bts)\b", text):
        offer.eligibility_reasons.append("Niveau BTS explicitement ciblé, incompatible avec le profil Master 1.")
        return "incompatible"
    if re.search(r"(?i)\b(?:cdi|permanent|indefinite[- ]term)\b", text):
        offer.eligibility_reasons.append("CDI explicitement indiqué; seul stage/alternance recherché.")
        return "incompatible"
    if _SENIOR_TITLE.search(offer.title) or _MASTER2_ONLY.search(text):
        offer.eligibility_reasons.append("Poste explicitement senior ou réservé au Master 2.")
        return "incompatible"
    if education_requirement(offer.description, offer.education_level) == "incompatible":
        offer.eligibility_reasons.append("Formation explicitement exigée incompatible avec le profil Data/IA et mathématiques.")
        return "incompatible"
    if offer.description and not is_data_relevant_role(offer.title, offer.description):
        offer.eligibility_reasons.append("Les missions disponibles ne montrent pas d'activité significative d'analyse, traitement, exploitation, visualisation, gestion ou automatisation des données.")
        return "incompatible"
    mission_missing = not offer.description and not offer.missions and not offer.skills
    if mission_missing:
        offer.eligibility_reasons.append("Missions absentes; rechercher la fiche officielle avant d'évaluer la pertinence.")
    contract = _norm(offer.contract_type)
    is_stage = any(x in contract or x in _norm(offer.title) for x in ("stage", "stagiaire", "internship", "intern"))
    is_alt = any(x in contract or x in _norm(offer.title) for x in ("alternance", "alternant", "apprentissage", "apprentice", "apprenticeship", "work-study"))
    if is_stage and is_alt:
        offer.eligibility_reasons.append("Type de contrat ambigu entre stage et alternance.")
        return "clarification"
    if not is_stage and not is_alt:
        offer.eligibility_reasons.append("Type de contrat absent ou ambigu.")
        return "clarification"
    location_evidence = " ".join((offer.location or "", offer.title or ""))
    scope = location_scope(location_evidence)
    if is_stage and scope != "unknown" and not is_gironde(location_evidence):
        offer.eligibility_reasons.append("Stage hors Gironde.")
        return "incompatible"
    if is_alt and scope == "outside":
        offer.eligibility_reasons.append("Alternance hors France métropolitaine.")
        return "incompatible"
    if scope == "unknown":
        offer.eligibility_reasons.append("Localisation à confirmer.")
        return "clarification"
    if is_alt and offer.duration_months is not None and not 12 <= offer.duration_months <= 24:
        offer.eligibility_reasons.append("Durée d'alternance hors plage 12–24 mois.")
        return "incompatible"
    unknown = []
    if is_alt and offer.duration_months is None:
        unknown.append("durée 12–24 mois")
    if not offer.education_level:
        unknown.append("niveau Master 1/Bac+4")
    if is_alt and not re.search(r"(?i)\b3\s*(?:semaines?|weeks?)\b.{0,60}\b1\s*(?:semaine|week)\b|\b3/1\b", text):
        unknown.append("rythme 3 semaines/1 semaine")
    if unknown:
        offer.eligibility_reasons.append("À confirmer : " + ", ".join(unknown) + ".")
        return "clarification"
    if mission_missing:
        return "clarification"
    return "compatible"


def _queue_admission(offer: OfferEnrichment) -> tuple[str, list[str]]:
    """Classify CV preparation separately from unknown eligibility criteria."""
    description = (offer.description or "").strip()
    mission_content = bool(offer.missions or offer.skills or
                           (len(description) >= 80 and is_data_relevant_role(offer.title, description)))
    description_is_useful = mission_content
    reservations = list(dict.fromkeys(offer.eligibility_reasons))
    if offer.application_status == "non vérifiable":
        reservations.append("Statut de candidature à vérifier avant toute candidature.")
    if offer.duration_months is None and any(token in _norm(offer.contract_type or offer.title) for token in ("alternance", "apprentissage", "apprentice", "apprenticeship", "work-study")):
        reservations.append("Durée de l'alternance à confirmer (critère recherché : 12 à 24 mois).")
    if not offer.education_level:
        reservations.append("Niveau d'études à confirmer; son absence seule ne bloque pas la préparation du CV.")
    if any(token in _norm(offer.contract_type or offer.title) for token in ("alternance", "apprentissage", "apprentice", "apprenticeship", "work-study")) and not re.search(r"(?i)\b3\s*(?:semaines?|weeks?)\b.{0,60}\b1\s*(?:semaine|week)\b|\b3/1\b", " ".join((offer.description or "", offer.contract_type or "", offer.title))):
        reservations.append("Rythme 3 semaines en entreprise / 1 semaine à l'école à confirmer.")
    reservations = list(dict.fromkeys(reservations))

    if offer.application_status == "fermée" or offer.eligibility_status == "incompatible":
        return "BLOCKED", reservations
    if not offer.title.strip() or not offer.company or not offer.application_url or not description_is_useful:
        if not description_is_useful:
            reservations.append("Missions trop peu documentées pour personnaliser un CV; fiche officielle à enrichir.")
        if not offer.company:
            reservations.append("Entreprise non renseignée.")
        if not offer.application_url:
            reservations.append("Lien de candidature non renseigné.")
        return "BLOCKED", list(dict.fromkeys(reservations))
    if (offer.application_status == "ouverte" and offer.eligibility_status == "compatible"
            and offer.review_state == "complete"):
        return "READY", reservations
    return "PREPARE_WITH_RESERVATIONS", reservations


def _export_bucket(offer: OfferEnrichment) -> str:
    """Backward-compatible name for the queue category used in run metrics."""
    return _queue_admission(offer)[0]


def _write_incremental_exports(records: list[OfferEnrichment], output_root: str | Path) -> dict[str, int]:
    root = Path(output_root)
    root.mkdir(parents=True, exist_ok=True)
    files = {
        "prêtes": "offres_pretes_candidature.csv", "à clarifier": "offres_a_clarifier.csv",
        "fermées": "offres_fermees.csv", "incompatibles": "offres_incompatibles.csv",
    }
    buckets: dict[str, list[OfferEnrichment]] = {name: [] for name in ("READY", "PREPARE_WITH_RESERVATIONS", "BLOCKED")}
    exports: dict[str, list[OfferEnrichment]] = {name: [] for name in files}
    for offer in records:
        category, _ = _queue_admission(offer)
        buckets[category].append(offer)
        if offer.eligibility_status == "incompatible":
            exports["incompatibles"].append(offer)
        elif offer.application_status == "fermée":
            exports["fermées"].append(offer)
        elif category == "READY":
            exports["prêtes"].append(offer)
        else:
            exports["à clarifier"].append(offer)
    fields = ["Catégorie", "Entreprise", "Intitulé", "Contrat", "Durée (mois)", "Localisation", "Niveau", "Début", "Statut", "Dernière vérification", "Réserves", "Preuves", "Lien de candidature", "Description"]
    for bucket, filename in files.items():
        path = root / filename
        with path.open("w", encoding="utf-8-sig", newline="") as stream:
            writer = csv.DictWriter(stream, fieldnames=fields)
            writer.writeheader()
            for offer in exports[bucket]:
                writer.writerow({
                    "Catégorie": _queue_admission(offer)[0], "Entreprise": offer.company or "", "Intitulé": offer.title,
                    "Contrat": offer.contract_type or "", "Durée (mois)": offer.duration_months if offer.duration_months is not None else "",
                    "Localisation": offer.location or "", "Niveau": offer.education_level or "", "Début": offer.start_date or "",
                    "Statut": offer.application_status, "Dernière vérification": offer.last_verified_at or "",
                    "Réserves": "; ".join(_queue_admission(offer)[1]), "Preuves": "; ".join(offer.verification_evidence),
                    "Lien de candidature": offer.application_url or "", "Description": offer.description or "",
                })
        try:
            path.chmod(0o600)
        except OSError:
            pass
    queue_path = root / "matching_cv_queue.json"
    queue_offers = []
    for category in ("READY", "PREPARE_WITH_RESERVATIONS", "BLOCKED"):
        for item in buckets[category]:
            _, reservations = _queue_admission(item)
            queue_offers.append({**item.model_dump(mode="json"), "queue_category": category, "reservations": reservations,
                                 "accessible_to_matching_and_cv": category != "BLOCKED",
                                 "human_validation_required": True, "automatic_submission_allowed": False})
    counts = {category: len(items) for category, items in buckets.items()}
    queue_path.write_text(json.dumps({"schema_version": 2, "human_validation_required": True,
                                     "automatic_submission_allowed": False, "counts": counts,
                                     "offers": queue_offers}, ensure_ascii=False, indent=2), encoding="utf-8")
    try:
        queue_path.chmod(0o600)
    except OSError:
        pass
    return counts


def _record_id(item: dict[str, Any]) -> str | None:
    value = item.get("id") or item.get("jobId") or item.get("postingId") or item.get("uuid")
    if value is not None:
        return str(value)
    for key in ("absolute_url", "applyUrl", "applyUrlWithSource", "hostedUrl", "jobUrl", "postingUrl", "url"):
        url = item.get(key)
        if not isinstance(url, str):
            continue
        segments = [segment for segment in urlsplit(url).path.split("/") if segment]
        if segments and segments[-1].casefold() in {"apply", "application"}:
            segments.pop()
        if len(segments) >= 2:
            return segments[-1]
    return None


def _direct_role_url(provider: str, value: str | None, listing_id: str | None) -> bool:
    if not value or provider not in ATS_HOSTS:
        return False
    parts = urlsplit(value)
    host = (parts.hostname or "").casefold()
    segments = [segment for segment in parts.path.split("/") if segment]
    if parts.scheme != "https" or host not in ATS_HOSTS[provider] or len(segments) < 2:
        return False
    if provider == "greenhouse" and "jobs" not in segments:
        return False
    return bool(listing_id and listing_id.casefold() in parts.path.casefold())


def _path_has_id(value: str, listing_id: str) -> bool:
    return bool(listing_id) and listing_id.casefold() in urlsplit(value).path.casefold()


def _is_expired(item: dict[str, Any]) -> bool:
    for key in ("application_deadline", "closeDate", "closingDate", "expiresAt", "expirationDate"):
        value = _date(item.get(key))
        if value and value < datetime.now(timezone.utc):
            return True
    return False


def _as_datetime(value: Any) -> datetime | None:
    if not value:
        return None
    try:
        result = datetime.fromisoformat(str(value).replace("Z", "+00:00"))
        return result if result.tzinfo else result.replace(tzinfo=timezone.utc)
    except (TypeError, ValueError):
        return None


def _priority(row: dict[str, Any]):
    start = row.get("start_date")
    future = bool(start and start > datetime.now(timezone.utc).date())
    published = _as_datetime(row.get("republished_at") or row.get("published_at") or row.get("collected_at") or row.get("first_seen_at"))
    return (not future, -published.timestamp() if published else 0, str(row.get("company") or ""), str(row.get("title") or ""))


def _candidate_exports(rows: list[dict[str, Any]]) -> tuple[list[dict[str, Any]], list[dict[str, Any]]]:
    compatible = [r for r in rows if r.get("eligibility_status") == Compatibility.COMPATIBLE.value and r.get("verification_status") == ApplicationStatus.OPEN.value]
    potential = [r for r in rows if r.get("eligibility_status") == Compatibility.POTENTIAL.value and r.get("verification_status") != ApplicationStatus.CLOSED.value]
    return sorted(compatible, key=_priority), sorted(potential, key=_priority)


def _write_csv(path: Path, rows: list[dict[str, Any]]) -> None:
    with path.open("w", encoding="utf-8-sig", newline="") as file:
        writer = csv.DictWriter(file, fieldnames=CSV_FIELDS)
        writer.writeheader()
        for row in rows:
            writer.writerow({
                "Entreprise": row.get("company") or "",
                "Intitulé": row.get("title") or "",
                "Type de contrat": row.get("contract_type") or "",
                "Localisation": row.get("location") or "",
                "Durée": row.get("duration_months") if row.get("duration_months") is not None else "",
                "Niveau d'études": row.get("education_level") or "",
                "Date de publication": _csv_value(row.get("published_at")),
                "Date de collecte": _csv_value(row.get("collected_at") or row.get("first_seen_at")),
                "Date de début": _csv_value(row.get("start_date")),
                "Statut": row.get("verification_status") or ApplicationStatus.UNVERIFIABLE.value,
                "Date de dernière vérification": _csv_value(row.get("last_verified_at")),
                "Motifs de compatibilité": "; ".join(row.get("eligibility_reasons") or row.get("decision_reasons") or []),
                "Lien direct de candidature": row.get("application_url") or "",
            })


def _csv_value(value: Any) -> str:
    if value is None:
        return ""
    return value.isoformat() if hasattr(value, "isoformat") else str(value)


def main() -> int:
    parser = argparse.ArgumentParser(description="Vérifie les offres candidates à partir des snapshots ATS publics complets")
    parser.add_argument("--silver", default="data/silver/offers.parquet")
    parser.add_argument("--bronze", default="data/bronze")
    parser.add_argument("--registry", default="config/career_sites.yaml")
    parser.add_argument("--output", default="data/exports")
    parser.add_argument("--timeout", type=float, default=8)
    parser.add_argument("--merge-shortlists", action="store_true", help="Fusionne Gmail et Silver localement et affiche les offres prioritaires")
    parser.add_argument("--gmail-shortlist", default="data/exports/gmail_shortlist.csv")
    parser.add_argument("--silver-shortlist", default="data/exports/shortlist.csv")
    parser.add_argument("--limit", type=int, default=5)
    parser.add_argument("--enrichment-file", default=str(ENRICHMENT_FILE))
    parser.add_argument("--import-text-file", help="Importer localement le texte intégral copié depuis une annonce")
    parser.add_argument("--offer-id")
    parser.add_argument("--offer-url")
    parser.add_argument("--title", default="Annonce importée")
    parser.add_argument("--company")
    parser.add_argument("--source-url")
    parser.add_argument("--resume", action="store_true", help="Traite le prochain lot restant et reprend depuis les checkpoints locaux")
    parser.add_argument("--batch-size", type=int, default=10, help="Nombre maximum d'offres traitées dans ce lot")
    parser.add_argument("--budget-seconds", type=float, default=300.0, help="Budget mural total pour ce lot")
    args = parser.parse_args()
    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(name)s %(message)s")
    if args.import_text_file:
        text = Path(args.import_text_file).read_text(encoding="utf-8")
        item = manual_import(text, offer_id=args.offer_id, application_url=args.offer_url, title=args.title, company=args.company, source_url=args.source_url, path=args.enrichment_file)
        print(json.dumps({"offer_id": item.offer_id, "stored_at": args.enrichment_file, "application_status": item.application_status}, ensure_ascii=False))
        return 0
    if args.merge_shortlists:
        merged = merge_shortlists(args.gmail_shortlist, args.silver_shortlist)
        selected = select_priority_offers(merged, max(1, args.limit))
        print(json.dumps({"gmail_and_silver_merged": len(merged), "selected": len(selected), "offers": [{"company": r.get("company"), "title": r.get("title"), "application_url": r.get("application_url")} for r in selected]}, ensure_ascii=False, indent=2))
        return 0
    verifier = OfferVerifier(args.silver, args.bronze, args.registry, args.output, args.timeout)
    result = verifier.run_incremental(args.batch_size, args.budget_seconds) if args.resume else verifier.run()
    print(json.dumps(result, ensure_ascii=False, indent=2))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
