from datetime import datetime, timedelta, timezone
import hashlib
import json
from pathlib import Path

import pyarrow as pa
import pyarrow.parquet as pq
import requests

from src.agents import verifier as verification
from src.agents.verifier import (OfferEnrichment, OfferVerifier, _candidate_exports,
                                 _clean_offer_skills, _direct_role_url, _resolved_contract_type,
                                 _verification_cache_fresh,
                                 _classify_offer, select_priority_offers)
from src.silver.pipeline import ApplicationStatus, Compatibility, SILVER_SCHEMA, _normalize_record


def _record(title, location, employment_type, description="SQL, Python. Master 1 / Bac+4.", **extra):
    item = {
        "id": "12345", "title": title, "employmentType": employment_type,
        "location": location, "descriptionPlain": description,
        "jobUrl": "https://jobs.ashbyhq.com/example/12345",
        "applyUrl": "https://jobs.ashbyhq.com/example/12345/application",
    }
    item.update(extra)
    return _normalize_record({
        "source": "career_ashby", "provider": "ashby", "company_hint": "Example",
        "collected_at": datetime(2026, 11, 29, tzinfo=timezone.utc), "provenance": "test.json#0,0", "item": item,
    })


def test_cached_profile_paragraph_in_skills_is_reduced_to_evidence_backed_terms():
    paragraph = "Vous préparez un Master en Data. Vous disposez de compétences en SQL et bases de données."
    assert _clean_offer_skills([paragraph], "Missions : gouvernance et qualité des données.") == [
        "SQL", "bases de données", "qualité des données"
    ]


def test_generic_contract_label_uses_explicit_alternance_or_stage_title():
    assert _resolved_contract_type("Alternance: assistant BI", "Contract") == "Alternance"
    assert _resolved_contract_type("Data Analyst Intern", "Full-time") == "Stage"


def test_verification_cache_requires_fresh_evidence_and_expires_unknown_reviews():
    now = datetime(2026, 11, 30, 21, 0, tzinfo=timezone.utc)
    active_without_verification = OfferEnrichment(
        offer_id="open-no-proof", title="Data Analyst", application_status="ouverte",
        review_state="complete", reviewed_at=(now - timedelta(minutes=5)).isoformat(),
    )
    unknown_recent = OfferEnrichment(
        offer_id="unknown-recent", title="Data Analyst", application_status="non vérifiable",
        review_state="complete", reviewed_at=(now - timedelta(hours=12)).isoformat(),
    )
    unknown_old = OfferEnrichment(
        offer_id="unknown-old", title="Data Analyst", application_status="non vérifiable",
        review_state="complete", reviewed_at=(now - timedelta(hours=25)).isoformat(),
    )
    open_verified = OfferEnrichment(
        offer_id="open-verified", title="Data Analyst", application_status="ouverte",
        review_state="complete", last_verified_at=(now - timedelta(hours=2)).isoformat(),
    )
    assert not _verification_cache_fresh(active_without_verification, now=now)
    assert _verification_cache_fresh(unknown_recent, now=now)
    assert not _verification_cache_fresh(unknown_old, now=now)
    assert _verification_cache_fresh(open_verified, now=now)


def test_incremental_verifier_reprocesses_stale_cache_without_refetching_sources(tmp_path, monkeypatch):
    monkeypatch.chdir(tmp_path)
    now = datetime.now(timezone.utc)
    stale_url = "https://jobs.example.invalid/stale"
    fresh_url = "https://jobs.example.invalid/fresh"
    records = [
        OfferEnrichment(offer_id=hashlib.sha256(stale_url.encode()).hexdigest()[:24],
                        title="Data Analyst", company="Example", application_url=stale_url,
                        application_status="ouverte", review_state="complete",
                        reviewed_at=(now - timedelta(days=2)).isoformat()),
        OfferEnrichment(offer_id=hashlib.sha256(fresh_url.encode()).hexdigest()[:24],
                        title="Data Analyst", company="Example", application_url=fresh_url,
                        application_status="non vérifiable", review_state="complete",
                        reviewed_at=(now - timedelta(hours=2)).isoformat()),
    ]
    verification.save_enrichments(records)
    silver_path = Path("data/silver/offers.parquet")
    silver_path.parent.mkdir(parents=True)
    pq.write_table(pa.Table.from_pylist([], schema=SILVER_SCHEMA), silver_path)
    monkeypatch.setattr(verification, "merge_shortlists", lambda: [
        {"application_url": stale_url, "company": "Example", "title": "Data Analyst", "location": "Bordeaux",
         "source_lists": ["gmail", "silver"]},
        {"application_url": fresh_url, "company": "Example", "title": "Data Analyst", "location": "Bordeaux",
         "source_lists": ["gmail"]},
    ])
    verifier = OfferVerifier(silver_path, Path("data/bronze"),
                             Path(__file__).resolve().parents[1] / "config/career_sites.yaml",
                             Path("data/exports"), timeout_seconds=1)
    result = verifier.run_incremental(limit=1, budget_seconds=30)
    assert result["fresh_cache_before_batch"] == 1
    assert result["stale_cache_before_batch"] == 1
    assert result["processed_this_run"] == 1
    assert result["remaining_after_run"] == 0
    assert result["verification_candidates"] == 2
    assert result["source_breakdown"] == {"gmail_only": 1, "shared": 1}


def test_eligibility_strictly_applies_location_contract_and_m2_rules():
    paris_intern = _record("Final year internship - Data Scientist", "Paris, France", "Intern")
    bordeaux_intern = _record("Stage Data Scientist", "Bordeaux (33), France", "Intern")
    m2_only = _record("Data Scientist Internship", "Bordeaux (33), France", "Intern", "For Master 2 only. SQL and Python.")
    apprentissage = _record("Data Analyst Apprenticeship", "Paris, Île-de-France", "Apprenticeship", "12 months. Master 1 accepted; 3 weeks company, 1 week school.")
    assert paris_intern.eligibility_status is Compatibility.INCOMPATIBLE
    assert "stage_hors_gironde" in paris_intern.eligibility_reasons
    assert bordeaux_intern.eligibility_status is Compatibility.COMPATIBLE
    assert m2_only.eligibility_status is Compatibility.INCOMPATIBLE
    assert apprentissage.contract_family == "apprentissage"
    assert apprentissage.duration_months == 12
    assert apprentissage.eligibility_status is Compatibility.COMPATIBLE


def test_verifier_accepts_metropolitan_apprenticeship_but_keeps_unknown_fields_for_review():
    lille = OfferEnrichment(offer_id="lille", title="Data Engineer en alternance", company="SII Nord",
        location="Lille, Nord", contract_type="Alternance", duration_months=12, education_level="Bac+4",
        description="Rythme de 3 semaines en entreprise et 1 semaine à l'école.", application_status="ouverte")
    unknown = OfferEnrichment(offer_id="unknown", title="Data Analyst en alternance", company="Example",
        location="Corse", contract_type="Alternance", application_status="non vérifiable")
    assert _classify_offer(lille) == "compatible"
    assert _classify_offer(unknown) == "clarification"
    assert any("durée" in reason for reason in unknown.eligibility_reasons)


def test_stage_location_from_title_is_checked_and_bac_plus_five_is_not_m2_only():
    outside_stage = OfferEnrichment(
        offer_id="stage-title-location", title="Stage Data Analyst · Puteaux",
        contract_type="Stage", location="À confirmer", application_status="non vérifiable",
    )
    m2_level = OfferEnrichment(
        offer_id="m2-level", title="Data Analyst en alternance", company="Example",
        location="Paris, France", contract_type="Alternance", duration_months=12,
        education_level="Préparation d'un diplôme Bac+5", application_status="ouverte",
    )
    assert _classify_offer(outside_stage) == "incompatible"
    assert _classify_offer(m2_level) == "clarification"


def test_recent_offers_are_not_starved_by_a_hard_coded_company_priority():
    rows = [
        {"company": "Example Employer", "title": "Data Analyst", "published_at": "2018-01-01T00:00:00Z"},
        {"company": "New employer", "title": "Data Engineer", "published_at": "2026-12-02T00:00:00Z"},
    ]
    assert select_priority_offers(rows, 1)[0]["company"] == "New employer"


def test_description_mentions_do_not_override_structured_full_time_employment_type():
    offer = _record("Data Analyst", "Paris, France", "FullTime", "Our company also hires apprentices; this role is full-time.")
    assert offer.contract_family == "autre"
    assert offer.eligibility_status is Compatibility.INCOMPATIBLE
    assert "type_emploi_hors_stage_alternance" in offer.eligibility_reasons


def test_nontarget_title_and_explicit_permanent_description_are_not_candidates():
    unrelated = _record("Consultant Senior - Paiements", "Paris, France", None, "Our firm also works with Data and AI transformation projects.")
    permanent = _record("Data Engineer", "Paris, France", None, "Type: Permanent. Build data systems.")
    assert unrelated.eligibility_status is Compatibility.INCOMPATIBLE
    assert "domaine_hors_cible" in unrelated.eligibility_reasons
    assert permanent.contract_family == "cdi"
    assert permanent.eligibility_status is Compatibility.INCOMPATIBLE


def test_ambiguous_stage_or_alternance_title_uses_structured_intern_type():
    offer = _record("Suggestion: stage de fin d'études / alternance Data Analyst", "Paris, Île-de-France", "Intern")
    assert offer.contract_family == "stage"
    assert offer.eligibility_status is Compatibility.INCOMPATIBLE
    assert "stage_hors_gironde" in offer.eligibility_reasons


def test_verifier_distinguishes_complete_absence_partial_feed_and_network_errors(monkeypatch, tmp_path):
    verifier = OfferVerifier(tmp_path / "offers.parquet", tmp_path / "bronze", output_root=tmp_path / "exports")
    row = {"source": "career_ashby", "verification_board": "Example", "verification_listing_id": "12345", "application_url": "https://jobs.ashbyhq.com/example/12345/application"}
    partial = {("ashby", "Example"): {"complete": False, "records": [], "identifier": "example", "collected_at": datetime.now(timezone.utc)}}
    complete = {("ashby", "Example"): {"complete": True, "records": [], "identifier": "example", "collected_at": datetime.now(timezone.utc)}}
    assert verifier._verify_row(row, partial)[0] is ApplicationStatus.UNVERIFIABLE
    assert verifier._verify_row(row, complete)[0] is ApplicationStatus.CLOSED

    monkeypatch.setattr(verifier.session, "get", lambda *a, **kw: (_ for _ in ()).throw(requests.Timeout()))
    assert verifier._check_application_page(row["application_url"], "12345")[0] is ApplicationStatus.UNVERIFIABLE
    assert _direct_role_url("ashby", row["application_url"], "12345")
    assert not _direct_role_url("ashby", "https://jobs.ashbyhq.com/example", "12345")


def test_old_posting_is_open_only_when_present_in_current_feed(monkeypatch, tmp_path):
    verifier = OfferVerifier(tmp_path / "offers.parquet", tmp_path / "bronze", output_root=tmp_path / "exports")
    old = _record("Stage Data Scientist", "Bordeaux (33), France", "Intern", publishedAt="2018-01-01T00:00:00Z")
    assert old.published_at.year == 2018
    assert old.verification_status is ApplicationStatus.UNVERIFIABLE
    row = old.model_dump(mode="python")
    snapshot = {("ashby", "Example"): {
        "provider": "ashby", "complete": True, "identifier": "example", "collected_at": datetime.now(timezone.utc),
        "records": [{"id": "12345", "title": "Stage Data Scientist", "applyUrl": "https://jobs.ashbyhq.com/example/12345/application"}],
    }}
    monkeypatch.setattr(verifier, "_check_application_page", lambda url, listing_id: (ApplicationStatus.OPEN, ["page_offre_directe_http_200_sans_interaction"]))
    assert verifier._verify_row(row, snapshot)[0] is ApplicationStatus.OPEN
    expired = {("ashby", "Example"): {
        **snapshot[("ashby", "Example")],
        "records": [{"id": "12345", "title": "Stage Data Scientist", "applyUrl": "https://jobs.ashbyhq.com/example/12345/application", "closeDate": "2018-12-01T00:00:00Z"}],
    }}
    assert verifier._verify_row(row, expired)[0] is ApplicationStatus.CLOSED


def test_closed_offers_are_never_exported_as_candidates():
    rows = [
        {"eligibility_status": Compatibility.COMPATIBLE.value, "verification_status": ApplicationStatus.CLOSED.value},
        {"eligibility_status": Compatibility.POTENTIAL.value, "verification_status": ApplicationStatus.CLOSED.value},
        {"eligibility_status": Compatibility.POTENTIAL.value, "verification_status": ApplicationStatus.OPEN.value},
    ]
    compatible, potential = _candidate_exports(rows)
    assert compatible == []
    assert potential == [rows[2]]
