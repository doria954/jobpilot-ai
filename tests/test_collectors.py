import base64
from datetime import datetime, timedelta, timezone

from src.collectors.ats import CareerSitesCollector
from src.collectors.gmail_alerts import GmailAlertCollector, _dedupe_url, _job_links, _plain_text_job_links
from src.collectors.lba import LaBonneAlternanceCollector, QUERY_PLAN
from src.collectors.models import JobOffer, OfferStatus
from src.collectors.storage import store_bronze
from src.collectors.models import CollectionResult


def _lba_offer(**overrides):
    item = {
        "identifier": {"id": "lba-1", "partner_job_id": "external-1", "partner_label": "offres_emploi_lba"},
        "is_delegated": False,
        "workplace": {"name": "Entreprise Exemple", "location": {"address": "Bordeaux (33)"}},
        "offer": {
            "title": "Alternant Data Analyst",
            "description": "Analyse de données et tableaux de bord BI.",
            "desired_skills": ["SQL", "Power BI"],
            "target_diploma": {"label": "Master", "european": "7"},
            "publication": {"creation": "2026-01-01T00:00:00Z", "expiration": (datetime.now(timezone.utc) + timedelta(days=10)).isoformat()},
            "status": "Active",
        },
        "contract": {"duration": 24, "type": ["Apprentissage"]},
        "apply": {"url": "https://example.org/jobs/123"},
    }
    item.update(overrides)
    return item


def test_common_model_keeps_unknown_fields_null():
    offer = JobOffer(id="mail:1", collected_at=datetime.now(timezone.utc), source="test", status=OfferStatus.UNVERIFIABLE)
    assert offer.company is None
    assert offer.published_at is None
    assert offer.compensation is None


def test_lba_maps_active_source_state_to_open():
    offer = LaBonneAlternanceCollector._normalize(_lba_offer())
    assert offer is not None
    assert offer.status is OfferStatus.OPEN
    assert offer.contract_type == "Apprentissage"
    assert offer.duration_months == 24


def test_lba_never_marks_expired_active_record_open():
    item = _lba_offer()
    item["offer"]["publication"]["expiration"] = "2020-01-01T00:00:00Z"
    offer = LaBonneAlternanceCollector._normalize(item)
    assert offer is not None
    assert offer.status is OfferStatus.UNVERIFIABLE


def test_lba_excludes_school_only_and_out_of_range_duration():
    assert LaBonneAlternanceCollector._normalize(_lba_offer(is_delegated=True)) is None
    duration = _lba_offer()
    duration["contract"]["duration"] = 6
    assert LaBonneAlternanceCollector._normalize(duration) is None
    master_2 = _lba_offer()
    master_2["offer"]["access_conditions"] = ["Master 2 requis exclusivement"]
    assert LaBonneAlternanceCollector._normalize(master_2) is None


def test_lba_query_plan_covers_all_metropolitan_regions_and_corsica(monkeypatch):
    calls = []

    class Response:
        status_code = 200
        def raise_for_status(self): pass
        def json(self): return {"jobs": []}

    collector = LaBonneAlternanceCollector(api_key="test-key", budget_seconds=30)
    monkeypatch.setattr(collector.session, "get", lambda _url, **kwargs: (calls.append(kwargs["params"]) or Response()))
    monkeypatch.setattr("src.collectors.lba.time.sleep", lambda _seconds: None)
    collector.collect()
    all_departments = {value for params in calls for key, value in params if key == "departements"}
    assert len(calls) == len(QUERY_PLAN) == 13
    assert {"59", "2A", "2B"}.issubset(all_departments)
    assert not {"971", "972", "973", "974", "976"}.intersection(all_departments)


def test_gmail_link_extraction_ignores_unsubscribe():
    links = _job_links('<a href="https://jobs.example.org/data-analyst">Data Analyst</a><a href="https://jobs.example.org/unsubscribe">Unsubscribe</a>')
    assert len(links) == 1
    assert links[0][:2] == ("Data Analyst", "https://jobs.example.org/data-analyst")


def test_gmail_plain_text_alert_link_is_found():
    links = _plain_text_job_links("Stage de fin d'études - Consultant Data & IA\nAVISIA\nBordeaux (33)\nVoir l'emploi: https://jobs.example.org/offer/1")
    assert links[0][:2] == ("", "https://jobs.example.org/offer/1")
    assert "AVISIA" in links[0][2]


def test_gmail_message_creates_unverifiable_offer_and_leaves_missing_fields_null():
    raw_message = (
        b"From: Indeed <alerts@indeed.com>\r\n"
        b"Date: Sun, 29 Nov 2026 12:00:00 +0000\r\n"
        b"Subject: Stage Data Analyst\r\n"
        b"Content-Type: text/plain; charset=utf-8\r\n\r\n"
        b"Stage Data Analyst\nAVISIA\nBordeaux (33)\nVoir l'emploi: https://jobs.example.org/offer/1"
    )
    raw = base64.urlsafe_b64encode(raw_message).decode().rstrip("=")
    offer = GmailAlertCollector._offers_from_message({"id": "gmail-id", "raw": raw})[0]
    assert offer.title == "Stage Data Analyst"
    assert offer.status is OfferStatus.UNVERIFIABLE
    assert offer.company == "AVISIA"
    assert offer.location == "Bordeaux (33)"
    assert offer.description is None
    assert offer.published_at is None


def test_bronze_storage_is_partitioned_by_source_and_date(tmp_path):
    result = CollectionResult(source="test_source", offers=[], raw_records=[{"id": "raw-1"}])
    path = store_bronze(result, tmp_path)
    assert path.parent.parent.name == "test_source"
    assert path.suffix == ".json"
    assert '"raw-1"' in path.read_text(encoding="utf-8")


def test_greenhouse_public_board_entry_is_open_only_with_application_url():
    company = {"company": "TestCo", "provider": "greenhouse", "key": "testco", "careers_url": "https://example.org/careers"}
    item = {
        "id": 42,
        "title": "Stage Data Analyst",
        "content": "Stage de 6 mois. SQL et Power BI.",
        "location": {"name": "Bordeaux, France"},
        "first_published": "2022-01-01T00:00:00Z",
        "absolute_url": "https://boards.greenhouse.io/testco/jobs/42",
    }
    offer = CareerSitesCollector._normalize(company, item)
    assert offer is not None
    assert offer.status is OfferStatus.OPEN
    assert offer.published_at.year == 2022  # Old postings are not excluded by age.
    assert str(offer.application_url) == "https://boards.greenhouse.io/testco/jobs/42"
    item["absolute_url"] = None
    assert CareerSitesCollector._normalize(company, item).status is OfferStatus.UNVERIFIABLE


def test_ats_geography_keeps_metropolitan_apprenticeships_and_rejects_foreign_internship_titles():
    assert __import__("src.collectors.ats", fromlist=["_location_in_scope"])._location_in_scope("alternance", "Lille, Nord")
    assert not __import__("src.collectors.ats", fromlist=["_location_in_scope"])._location_in_scope("stage", None, "Data Science Internship - London")
    assert __import__("src.collectors.ats", fromlist=["_location_in_scope"])._location_in_scope("stage", None, "Stage Data Analyst")


def test_smartrecruiters_mapping_uses_real_detail_shape_and_excludes_full_time():
    company = {"company": "Ubisoft", "provider": "smartrecruiters", "key": "ubisoft"}
    item = {
        "id": "42", "name": "Stage - Data Analyst", "uuid": "u-42",
        "location": {"fullLocation": "Bordeaux, France"},
        "typeOfEmployment": {"label": "Internship"},
        "releasedDate": "2026-09-01T00:00:00Z",
        "applyUrl": "https://jobs.smartrecruiters.com/Ubisoft2/42",
        "jobAd": {"sections": {"jobDescription": {"text": "<p>SQL, BI, Power BI</p>"}}},
    }
    offer = CareerSitesCollector._normalize(company, item)
    assert offer is not None and offer.status is OfferStatus.OPEN
    assert offer.company == "Ubisoft"
    assert offer.location == "Bordeaux, France"
    assert "Power BI" in offer.description
    item["typeOfEmployment"] = {"label": "Full-time"}
    assert CareerSitesCollector._normalize(company, item) is None


def test_greenhouse_contract_metadata_overrides_irrelevant_description_mentions():
    company = {"company": "TestCo", "provider": "greenhouse", "key": "testco"}
    item = {
        "id": 8, "title": "R&D - Fairness in Deep Learning",
        "content": "Research internship in Paris. This team also hires apprentices.",
        "metadata": [{"name": "Employment Type", "value": "Internship"}],
        "location": {"name": "Paris, France"},
        "absolute_url": "https://jobs.example.org/8",
    }
    assert CareerSitesCollector._normalize(company, item) is None  # Stage in Paris is out of scope.


def test_gmail_html_card_extracts_fields_but_keeps_status_unverifiable():
    raw_message = (
        b"From: JobTeaser <alerts@jobteaser.com>\r\n"
        b"Subject: Des offres pour vous\r\n"
        b"Content-Type: text/html; charset=utf-8\r\n\r\n"
        b"<div><a href='https://company.example/jobs/7'>Stage Data Engineer</a><p>Entreprise: Example SAS</p><p>Lieu: Bordeaux (33)</p></div>"
    )
    encoded = base64.urlsafe_b64encode(raw_message).decode().rstrip("=")
    offer = GmailAlertCollector._offers_from_message({"id": "mail-html", "raw": encoded})[0]
    assert offer.title == "Stage Data Engineer"
    assert offer.company == "Example SAS"
    assert offer.location == "Bordeaux (33)"
    assert offer.status is OfferStatus.UNVERIFIABLE


def test_gmail_duplicate_url_removes_tracking_but_preserves_job_identifiers():
    assert _dedupe_url("https://jobs.example.org/offer/1?utm_source=email&ref=digest") == "https://jobs.example.org/offer/1"
    assert _dedupe_url("https://www.linkedin.com/jobs/view/?jobId=123&utm_campaign=alert") != _dedupe_url("https://www.linkedin.com/jobs/view/?jobId=456&utm_campaign=alert")


def test_linkedin_alerts_keep_only_unique_job_postings():
    links = _job_links(
        '<a href="https://www.linkedin.com/jobs/view/4492990451/?trackingId=abc">Data Engineer</a>'
        '<a href="https://www.linkedin.com/comm/jobs/view/4492990451/?trk=mail">Data Engineer</a>'
        '<a href="https://www.linkedin.com/jobs/search-results/?keywords=data">Data Analyst jobs</a>'
        '<a href="https://www.linkedin.com/in/data-engineer/">Data Engineer</a>'
    )
    assert len(links) == 2
    assert _dedupe_url(links[0][1]) == _dedupe_url(links[1][1]) == "https://www.linkedin.com/jobs/view/4492990451"
