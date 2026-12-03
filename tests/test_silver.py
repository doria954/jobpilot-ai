import json
import base64
from datetime import datetime, timezone

import pyarrow.parquet as pq

from src.silver.pipeline import (ApplicationStatus, Compatibility, SilverPipeline, _education,
                                 _eligibility, _normalize_location, _status)


def _write_bronze(root, source, groups):
    folder = root / source / "2026-11-29"
    folder.mkdir(parents=True)
    (folder / "snapshot.json").write_text(json.dumps({
        "source": source,
        "collected_at": datetime.now(timezone.utc).isoformat(),
        "raw_records": groups,
        "warnings": [],
    }), encoding="utf-8")


def test_bac_plus_five_is_not_mislabeled_as_master_two():
    assert _education("Formation Bac+4 ou Bac+5 en MIAGE / informatique") == "Master 1 / Bac+4 ou Master 2 / Bac+5"
    assert _education("Niveau Bac+5 requis") == "Bac+5 / Master; année non précisée"


def test_silver_normalizes_deduplicates_and_writes_zstd(tmp_path):
    bronze = tmp_path / "bronze"
    greenhouse = {
        "id": 7, "title": "Data Analyst Intern", "content": "<p>Stage de 6 mois à Bordeaux. Master 1, SQL et Power BI.</p>",
        "location": {"name": "Bordeaux (33), France"}, "metadata": [{"name": "Employment Type", "value": "Internship"}],
        "absolute_url": "https://jobs.example/role/7?utm_source=mail", "first_published": "2026-01-01T00:00:00Z",
    }
    smart = {
        "id": "other-id", "name": "Stage Data Analyst", "location": {"fullLocation": "Bordeaux, France"},
        "typeOfEmployment": {"label": "Stage"}, "applyUrl": "https://mirror.example/jobs/7?utm_campaign=alert",
        "jobAd": {"sections": {"description": {"text": "<p>Stage de 6 mois, SQL and Power BI</p>"}}},
    }
    _write_bronze(bronze, "career_greenhouse", [{"company": "Example SAS", "provider": "greenhouse", "records": [greenhouse]}])
    _write_bronze(bronze, "career_smartrecruiters", [{"company": "Example", "provider": "smartrecruiters", "records": [smart]}])
    stats = SilverPipeline(bronze, tmp_path / "silver").run()
    rows = pq.read_table(stats["parquet_path"]).to_pylist()
    assert stats["bronze_records"] == 2
    assert stats["duplicates_removed"] == 1
    assert stats["silver_offers"] == 1
    assert stats["parquet_compression"] == "ZSTD"
    assert rows[0]["application_status"] == ApplicationStatus.OPEN.value
    assert rows[0]["verification_status"] == ApplicationStatus.OPEN.value
    assert rows[0]["last_verified_at"] is not None
    assert rows[0]["compatibility"] == Compatibility.COMPATIBLE.value
    assert rows[0]["company_normalized"] == "example"
    assert "SQL" in rows[0]["skills"]
    assert "<p>" not in rows[0]["description"]
    assert len(rows[0]["bronze_provenance"]) == 2
    rerun_stats = SilverPipeline(bronze, tmp_path / "silver").run()
    rerun_rows = pq.read_table(rerun_stats["parquet_path"]).to_pylist()
    assert rerun_rows == rows  # Same Bronze input produces the same Silver records.


def test_silver_keeps_explicit_m2_exclusion_and_unverifiable_alert(tmp_path):
    bronze = tmp_path / "bronze"
    item = {
        "title": "Data Scientist Intern", "descriptionPlain": "Master 2 uniquement. Stage de 6 mois.",
        "employmentType": "Intern", "location": "Paris", "jobUrl": "https://jobs.example/m2",
    }
    _write_bronze(bronze, "career_ashby", [{"company": "Example", "provider": "ashby", "records": [item]}])
    _write_bronze(bronze, "gmail_alerts", [{"subject": "Stage Data Analyst", "offer_excerpt": "Data Analyst Bordeaux", "from": "alerts@example.com"}])
    stats = SilverPipeline(bronze, tmp_path / "silver").run()
    rows = pq.read_table(stats["parquet_path"]).to_pylist()
    m2 = next(row for row in rows if "master_2_exclusivement" in row["decision_reasons"])
    alert = next(row for row in rows if row["source"] == "gmail_alerts")
    assert m2["compatibility"] == Compatibility.INCOMPATIBLE.value
    assert alert["application_status"] == ApplicationStatus.UNVERIFIABLE.value
    assert alert["compatibility"] == Compatibility.POTENTIAL.value


def test_silver_marks_expired_deadline_closed_independent_of_http_success(tmp_path):
    bronze = tmp_path / "bronze"
    item = {
        "id": "expired", "title": "Stage Data Analyst", "content": "Stage de 6 mois à Bordeaux.",
        "location": {"name": "Bordeaux, France"}, "absolute_url": "https://jobs.example/expired",
        "application_deadline": "2020-01-01T00:00:00Z",
    }
    _write_bronze(bronze, "career_greenhouse", [{"company": "Example", "provider": "greenhouse", "records": [item]}])
    stats = SilverPipeline(bronze, tmp_path / "silver").run()
    row = pq.read_table(stats["parquet_path"]).to_pylist()[0]
    assert row["application_status"] == ApplicationStatus.UNVERIFIABLE.value
    assert "date_cloture_source_a_confirmer_sur_flux_actuel" in row["status_evidence"]


def test_silver_explicit_cdi_title_wins_over_generic_stage_mentions(tmp_path):
    bronze = tmp_path / "bronze"
    item = {
        "id": "cdi", "title": "Data Engineer - CDI", "descriptionPlain": "Nous proposons aussi des stages au sein de l'équipe.",
        "employmentType": "Full-time", "location": "Paris", "jobUrl": "https://jobs.example/cdi",
    }
    _write_bronze(bronze, "career_ashby", [{"company": "Example", "provider": "ashby", "records": [item]}])
    stats = SilverPipeline(bronze, tmp_path / "silver").run()
    row = pq.read_table(stats["parquet_path"]).to_pylist()[0]
    assert row["contract_family"] == "cdi"
    assert row["compatibility"] == Compatibility.INCOMPATIBLE.value
    assert "contrat_cdi_explicit" in row["decision_reasons"]


def test_silver_metropolitan_apprenticeship_and_gironde_only_internship_scope():
    lille = _eligibility("Data Engineer en alternance", "Python SQL 3 semaines entreprise, 1 semaine école", "Lille, Nord", "Alternance",
                         "alternance", 12, "Bac+4", None)
    unknown_terms = _eligibility("Data Engineer en alternance", "Python SQL", "Lille, Nord", "Alternance",
                                 "alternance", None, None, None)
    paris_stage = _eligibility("Stage Data Analyst", "SQL Power BI", "Paris, France", "Stage", "stage", None, None, None)
    unknown_stage = _eligibility("Stage Data Analyst", "SQL Power BI", None, "Stage", "stage", None, None, None)
    assert _normalize_location("Lille, Nord") == "France métropolitaine"
    assert lille[0] is Compatibility.COMPATIBLE
    assert unknown_terms[0] is Compatibility.POTENTIAL
    assert "duree_non_renseignee" in unknown_terms[1] and "rythme_non_renseigne" in unknown_terms[1]
    assert paris_stage[0] is Compatibility.INCOMPATIBLE
    assert "stage_hors_gironde" in paris_stage[1]
    assert unknown_stage[0] is Compatibility.POTENTIAL


def test_silver_includes_corsica_and_does_not_apply_alternance_duration_to_internships():
    corsica = _eligibility("Data Engineer en alternance", "Python SQL", "Ajaccio, Corse", "Alternance",
                           "alternance", 12, "Bac+4", None)
    stage = _eligibility("Stage Data Analyst", "SQL Power BI", "Bordeaux, Gironde", "Stage",
                          "stage", 12, "Master 1", None)
    assert corsica[0] is Compatibility.POTENTIAL  # Missing rhythm remains reviewable.
    assert stage[0] is Compatibility.COMPATIBLE


def test_silver_excludes_generic_business_analysis_and_sales_roles():
    generic_ba = _eligibility("Alternant Business Analyst", "Formalisation de besoins produit et tests QA.",
                              "Lille, Nord", "Alternance", "alternance", 12, "Master 1")
    sales = _eligibility("Business Developer B2B - IA et automatisation", "Vente de solutions no-code.",
                         "Lille, Nord", "Alternance", "alternance", 12, "Master 1")
    data_ba = _eligibility("Alternant Business Analyst Data", "Analyse de données SQL.",
                           "Lille, Nord", "Alternance", "alternance", 12, "Master 1")
    assert generic_ba[0] is Compatibility.INCOMPATIBLE
    assert sales[0] is Compatibility.INCOMPATIBLE and "poste_commercial_hors_cible" in sales[1]
    assert data_ba[0] is Compatibility.POTENTIAL


def test_silver_admits_marketing_analytics_when_missions_are_data_driven():
    marketing = _eligibility(
        "Marketing Analyst en alternance",
        "Analyze campaign results and KPI data, create dashboards and report performance.",
        "Paris, France", "Alternance", "alternance", 12, "Master 1",
    )
    marketing_only = _eligibility(
        "Marketing Analyst en alternance",
        "Profil recherché: diplôme exclusivement en marketing. "
        "Missions: analyse de données de campagnes et tableaux de bord.",
        "Paris, France", "Alternance", "alternance", 12, "Master 1",
    )
    assert marketing[0] is Compatibility.POTENTIAL
    assert marketing_only[0] is Compatibility.INCOMPATIBLE
    assert "formation_exigée_explicitement_incompatible" in marketing_only[1]


def test_silver_parses_new_gmail_bronze_messages_and_keeps_alerts_unverified(tmp_path):
    raw_message = (b"From: Indeed <alerts@indeed.com>\r\nDate: Tue, 02 Dec 2026 10:00:00 +0000\r\n"
        b"Subject: Alternance Data Analyst\r\nContent-Type: text/plain; charset=utf-8\r\n\r\n"
        b"Alternance Data Analyst\nExample\nBordeaux (33)\nVoir l'emploi: https://jobs.example.org/offre/1")
    encoded = base64.urlsafe_b64encode(raw_message).decode().rstrip("=")
    _write_bronze(tmp_path / "bronze", "gmail_alerts", [{"id": "gmail-1", "raw": encoded}])
    stats = SilverPipeline(tmp_path / "bronze", tmp_path / "silver").run()
    row = pq.read_table(stats["parquet_path"]).to_pylist()[0]
    assert row["title"] == "Alternance Data Analyst"
    assert row["company"] == "Example"
    assert row["application_status"] == ApplicationStatus.UNVERIFIABLE.value


def test_silver_lba_uses_workplace_employer_and_fresh_active_status():
    from src.silver.pipeline import _unpack
    now = datetime.now(timezone.utc)
    payload = {"source": "la_bonne_alternance", "collected_at": now.isoformat(), "raw_records": [{
        "region": "Hauts-de-France", "response": {"jobs": [{
            "identifier": {"id": "sii", "partner_label": "offres_emploi_lba"}, "is_delegated": False,
            "workplace": {"name": "SII Nord", "location": {"address": "Lille, Nord (59)"}},
            "offer": {"title": "Data Engineer en alternance", "description": "Python SQL, Master 1", "status": "Active",
                "publication": {"creation": now.isoformat()}}, "contract": {"type": ["Apprentissage"], "duration": 12},
            "apply": {"url": "https://sii-group.com/fr-FR/offers/energie/data-engineer-en-alternance-fh"},
        }]},
    }]}
    unpacked = list(_unpack(payload, __import__('pathlib').Path("lba.json")))[0]
    assert unpacked["company_hint"] == "SII Nord"
    assert _status("la_bonne_alternance", unpacked["item"], "https://example.org/jobs/1", None,
                   collected_at=now)[0] is ApplicationStatus.OPEN


def test_school_announcement_requires_employer_or_explicit_school_ad_text():
    viable = _eligibility("Alternance Chef de projet IA", "Master 1 accepté. 3 semaines entreprise, 1 semaine école", "Paris", "Alternance",
                          "alternance", 12, "Master 1", company="AXEM IA")
    school = _eligibility("Alternance Data Analyst", "SQL Power BI", "Paris", "Alternance",
                          "alternance", 12, "Master 1", company="École Data")
    assert viable[0] is Compatibility.COMPATIBLE
    assert school[0] is Compatibility.INCOMPATIBLE

