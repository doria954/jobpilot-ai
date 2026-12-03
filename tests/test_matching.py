import pytest
from datetime import datetime, timezone

from src.agents import matching
from src.search_scope import location_scope


def test_shared_geography_scope_covers_metropole_and_rejects_foreign_remote():
    assert location_scope("Ajaccio, Corse") == "metropole"
    assert location_scope("Lille, Nord") == "metropole"
    assert location_scope("Puteaux") == "metropole"
    assert location_scope("Issy-les-Moulineaux") == "metropole"
    assert location_scope("US - Remote") == "outside"


def test_master_2_is_excluded_only_when_the_offer_explicitly_reserves_it():
    assert matching._MASTER2_ONLY.search("Bac+4/5, préparer un diplôme Bac+5") is None
    assert matching._MASTER2_ONLY.search("Master 2 requis") is None
    assert matching._MASTER2_ONLY.search("Offre réservée exclusivement aux étudiants de Master 2")


def test_stage_location_embedded_in_title_respects_gironde_only_scope():
    criteria = matching._load_search_criteria("config/search_criteria.yaml")
    row = {"title": "Stage Data Analyst · Puteaux", "contract_type": "Stage",
           "company": "Example", "location": "À confirmer",
           "application_url": "https://jobs.example/stage"}
    assert matching._classify_shortlist_row(row, criteria) is None


def test_shortlist_requires_business_analysis_to_be_data_related():
    assert matching._job_families({"title": "Business Analyst"}) == []
    assert "Business Analyst Data" in matching._job_families({"title": "Business Analyst Data"})
    assert matching._job_families({"title": "Business Developer B2B - IA et automatisation"}) == []


def test_analytical_job_titles_are_selected_from_missions_and_study_requirements():
    marketing = {
        "title": "Marketing Analyst en alternance",
        "description": "Analyze campaign results and KPI data, create dashboards and report performance.",
    }
    assert "Analyse métier / données" in matching._job_families(marketing)
    assert matching._classify_shortlist_row({
        **marketing, "company": "Entreprise", "contract_type": "alternance",
        "location": "Paris, France", "application_url": "https://jobs.example/marketing-analyst",
    }, matching._load_search_criteria("config/search_criteria.yaml"))
    assert matching.education_requirement("Profil recherché: diplôme en marketing.") == "incompatible"
    assert matching.education_requirement("Profil recherché: data, statistiques, mathématiques appliquées.") == "compatible"
    assert matching.education_requirement("Missions: analyse des campagnes marketing.") == "unknown"


def test_administrative_unknowns_do_not_change_technical_score():
    profile = matching.LocalProfile(
        candidate=matching.CandidateIdentity(
            full_name="Candidate Test", location="Bordeaux", mobility={},
            target_role="Data Analyst", target_schedule={"company_weeks": 3, "school_weeks": 1},
            professional_summary="Python", source_document="profile.yaml",
        ), education=[], experience=[], skills={"technical": ["Python"]}, languages=[],
    )
    base = {"title": "Marketing Analyst en alternance", "company": "Example",
            "description": "Analyze Python datasets and create KPI dashboards.",
            "skills": ["Python"], "contract_type": "alternance",
            "location": "Paris, France"}
    known = matching._deterministic_score_breakdown(
        {**base, "duration_months": 12, "description": base["description"] + " Rythme 3 semaines entreprise et 1 semaine école."},
        profile, [],
    )
    unknown = matching._deterministic_score_breakdown(base, profile, [])
    assert known.score_min == unknown.score_min == 100
    assert known.administrative_compatibility["duration"] == "compatible"
    assert unknown.administrative_compatibility["duration"] == "unknown"


def test_groq_matching_uses_low_reasoning_budget_by_default(monkeypatch):
    captured = {}

    class RateLimited:
        status_code = 429
        headers = {"retry-after": "60"}

    def fake_post(_url, *, json, **_kwargs):
        captured.update(json)
        return RateLimited()

    monkeypatch.setattr(matching, "_user_prompt", lambda *_args, **_kwargs: "safe test prompt")
    monkeypatch.setattr(matching, "_offer_payload", lambda *_args, **_kwargs: {})
    monkeypatch.setattr(matching.requests, "post", fake_post)
    with pytest.raises(matching.QuotaExceededError):
        matching.call_groq(None, [], {}, "openai/gpt-oss-20b", "test-key", 10)
    assert captured["reasoning_effort"] == "low"
    assert captured["response_format"]["json_schema"]["strict"] is True


@pytest.mark.parametrize("error_type", [matching.MatchingSetupError, matching.QuotaExceededError])
def test_groq_failure_falls_back_to_local_evidence_without_recommending_unknowns(monkeypatch, tmp_path, error_type):
    now = datetime.now(timezone.utc).isoformat()
    profile = matching.LocalProfile(
        candidate=matching.CandidateIdentity(
            full_name="Candidate Test", location="Bordeaux, Gironde", mobility={},
            target_role="Data Analyst", target_schedule={"company_weeks": 3, "school_weeks": 1},
            professional_summary="Python", source_document="profile.yaml",
        ),
        education=[], experience=[], skills={"technical": ["Python"]}, languages=[],
    )
    row = {
        "offer_id": "local-fallback-test", "title": "Data Analyst en alternance",
        "company": "Entreprise Test", "description": "Python required. Kubernetes required. Master 1 accepté.",
        "description_complete": "Python required. Kubernetes required. Master 1 accepté.",
        "skills": ["Python", "Kubernetes"], "contract_type": "alternance",
        "duration_months": 12, "education_level": "Master 1 accepté",
        "location": "Bordeaux, Gironde", "application_url": "https://jobs.example.invalid/role",
        "verification_status": "ouverte", "last_verified_at": now,
        "verification_evidence": ["Fiche publique: candidatures ouvertes"],
        "eligibility_status": "compatible", "review_state": "complete",
    }
    monkeypatch.setattr(matching, "load_profile_knowledge", lambda *_: (profile, []))
    monkeypatch.setattr(matching, "_read_silver_rows", lambda _path: [row])
    monkeypatch.setattr(matching, "call_groq", lambda *_args, **_kwargs: (_ for _ in ()).throw(
        error_type("Groq failure test")))
    monkeypatch.setenv("GROQ_API_KEY", "test-key")
    monkeypatch.setenv("GROQ_MODEL", "test-model")
    monkeypatch.setenv("GROQ_RESPONSE_MODE", "strict")

    report = matching.run_matching(
        provider="groq", allow_cloud=True, offer_ids=[row["offer_id"]],
        profile_file="unused-profile.yaml", projects_file="unused-projects.yaml",
        silver_file="unused.parquet", output_file=tmp_path / "matching.json",
        cache_file=tmp_path / "matching.sqlite3",
    )
    result = report.results[0]
    assert result.matching_method == "local_evidence"
    assert report.api_calls == 0
    assert [skill.skill for skill in result.fit.matched_skills] == ["Python"]
    assert result.fit.recommendation == "à examiner"
    assert any("Kubernetes" in point for point in result.fit.points_to_confirm)


def test_groq_semantic_validation_failure_falls_back_to_local_evidence(monkeypatch, tmp_path):
    now = datetime.now(timezone.utc).isoformat()
    profile = matching.LocalProfile(
        candidate=matching.CandidateIdentity(
            full_name="Candidate Test", location="Bordeaux, Gironde", mobility={},
            target_role="Data Analyst", target_schedule={"company_weeks": 3, "school_weeks": 1},
            professional_summary="Python", source_document="profile.yaml",
        ),
        education=[], experience=[], skills={"technical": ["Python"]}, languages=[],
    )
    row = {
        "offer_id": "local-validation-fallback-test", "title": "Data Analyst en alternance",
        "company": "Entreprise Test", "description": "Python required. Kubernetes required. Master 1 accepté.",
        "description_complete": "Python required. Kubernetes required. Master 1 accepté.",
        "skills": ["Python", "Kubernetes"], "contract_type": "alternance",
        "duration_months": 12, "education_level": "Master 1 accepté",
        "location": "Bordeaux, Gironde", "application_url": "https://jobs.example.invalid/role",
        "verification_status": "ouverte", "last_verified_at": now,
        "verification_evidence": ["Fiche publique: candidatures ouvertes"],
        "eligibility_status": "compatible", "review_state": "complete",
    }
    groq_fit = matching.OfferMatch(
        score=90, matched_skills=[], missing_skills=[], relevant_projects=[], mandatory_criteria=[],
        points_to_confirm=[],
        filter_assessment=matching.FilterAssessment(
            classification="incertain", explanation="Test", offer_quote="",
        ), recommendation="recommander", justification="Test",
    )
    validations = {"count": 0}

    def validate(*_args, **_kwargs):
        validations["count"] += 1
        if validations["count"] == 1:
            raise matching.MatchingSetupError("Invalid semantic evidence")

    monkeypatch.setattr(matching, "load_profile_knowledge", lambda *_: (profile, []))
    monkeypatch.setattr(matching, "_read_silver_rows", lambda _path: [row])
    monkeypatch.setattr(matching, "call_groq", lambda *_args, **_kwargs: (groq_fit, None))
    monkeypatch.setattr(matching, "_validate_quotes", validate)
    monkeypatch.setenv("GROQ_API_KEY", "test-key")
    monkeypatch.setenv("GROQ_MODEL", "test-model")

    report = matching.run_matching(
        provider="groq", allow_cloud=True, offer_ids=[row["offer_id"]],
        profile_file="unused-profile.yaml", projects_file="unused-projects.yaml",
        silver_file="unused.parquet", output_file=tmp_path / "matching.json",
        cache_file=tmp_path / "matching.sqlite3",
    )
    result = report.results[0]
    assert result.matching_method == "local_evidence"
    assert report.api_calls == 1
    assert result.fit.recommendation == "à examiner"
    assert validations["count"] == 2


def test_local_shortlist_uses_metropolitan_scope_for_alternance_and_newest_first():
    criteria = matching._load_search_criteria("config/search_criteria.yaml")
    now = datetime.now(timezone.utc).isoformat()
    base = {"title": "Data Engineer en alternance", "contract_type": "alternance", "duration_months": 12,
            "education_level": "Bac+4", "company": "Example", "description": "Python SQL " + "description " * 40,
            "application_url": "https://jobs.example.invalid/role", "verification_status": "ouverte",
            "last_verified_at": now}
    lille = matching._classify_shortlist_row({**base, "location": "Lille, Nord", "department": "59"}, criteria)
    corsica = matching._classify_shortlist_row({**base, "location": "Ajaccio, Corse", "department": "2A"}, criteria)
    paris_stage = matching._classify_shortlist_row({**base, "title": "Stage Data Analyst", "contract_type": "Stage",
        "location": "Paris, France", "department": "75"}, criteria)
    london_stage = matching._classify_shortlist_row({**base, "title": "Data Science Internship - London", "contract_type": "Stage",
        "location": None, "department": None}, criteria)
    assert lille and lille["shortlist_location"] == "France métropolitaine"
    assert corsica and corsica["shortlist_location"] == "France métropolitaine"
    assert paris_stage is None
    assert london_stage is None
