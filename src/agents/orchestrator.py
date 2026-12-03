"""Resumeable local orchestration for match analysis and tailored CV preparation.

This module prepares application material only. It never submits a form or
contacts an employer. Every completed dossier remains subject to human review.
"""
from __future__ import annotations

import argparse
import hashlib
import json
import logging
import os
import re
import sys
import time
from contextlib import contextmanager
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

from dotenv import load_dotenv

from src.agents.cv_generator import CVControlReport, CVGenerationError, generate_cv
from src.agents.matching import (
    MatchingReport,
    MatchingSetupError,
    QuotaExceededError,
    run_matching,
)
from src.agents.verifier import OfferEnrichment, _classify_offer

LOG = logging.getLogger(__name__)
QUEUE_FILE = Path("data/exports/matching_cv_queue.json")
OUTPUT_ROOT = Path("data/exports/orchestrator")
STATE_FILE = OUTPUT_ROOT / "orchestrator_state.json"
APPLICATION_SITE_CONFIG = Path("config/application_sites.yaml")


@contextmanager
def _local_model_environment(enabled: bool):
    """Disable paid Groq calls for explicitly local preparation runs."""
    if not enabled:
        yield
        return
    keys = ("GROQ_API_KEY", "GROQ_MODEL")
    previous = {key: os.environ.get(key) for key in keys}
    os.environ["GROQ_API_KEY"] = ""
    os.environ["GROQ_MODEL"] = "jobpilot-local-only"
    try:
        yield
    finally:
        for key, value in previous.items():
            if value is None:
                os.environ.pop(key, None)
            else:
                os.environ[key] = value


class OrchestrationError(RuntimeError):
    """Invalid queue or an unsafe/incomplete orchestration input."""


def _write_private_json(path: Path, payload: dict[str, Any]) -> None:
    path.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
    temporary = path.with_suffix(path.suffix + ".tmp")
    temporary.write_text(json.dumps(payload, ensure_ascii=False, indent=2), encoding="utf-8")
    try:
        temporary.chmod(0o600)
    except OSError:
        pass
    temporary.replace(path)
    try:
        path.chmod(0o600)
    except OSError:
        pass


def _load_queue(path: str | Path) -> list[dict[str, Any]]:
    source = Path(path)
    try:
        payload = json.loads(source.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError) as exc:
        raise OrchestrationError(f"File de préparation illisible : {source} ({type(exc).__name__}).") from exc
    offers = payload.get("offers") if isinstance(payload, dict) else None
    if not isinstance(offers, list):
        raise OrchestrationError("Format matching_cv_queue.json invalide : liste offers absente.")
    prepared = []
    for item in offers:
        if not isinstance(item, dict) or item.get("queue_category") not in {"READY", "PREPARE_WITH_RESERVATIONS"}:
            continue
        if item.get("accessible_to_matching_and_cv") is False:
            continue
        if item.get("queue_category") == "READY" and not (
            item.get("application_status") == "ouverte"
            and item.get("eligibility_status") == "compatible"
            and item.get("review_state") == "complete"
        ):
            continue
        prepared.append(item)
    return sorted(prepared, key=_offer_priority)


def _offer_priority(item: dict[str, Any]) -> tuple[Any, ...]:
    url = str(item.get("application_url") or "").casefold()
    description_length = len(str(item.get("description") or "").strip())
    location = str(item.get("location") or "").casefold()
    contract = str(item.get("contract_type") or "").casefold()
    is_alternance = any(word in contract for word in ("alternance", "apprentissage", "apprentice"))
    in_area = any(word in location for word in ("gironde", "bordeaux", "paris", "île-de-france", "ile-de-france"))
    official_ats_link = any(host in url for host in (
        "greenhouse.io", "jobs.lever.co", "jobs.ashbyhq.com", "smartrecruiters.com",
    ))
    return (
        item.get("application_status") != "ouverte",
        not (is_alternance and in_area),
        not official_ats_link,
        -description_length,
        str(item.get("company") or "").casefold(),
        str(item.get("offer_id") or ""),
    )


def _explicit_incompatibility(item: dict[str, Any]) -> list[str]:
    """Apply existing deterministic exclusions before any LLM or CV request."""
    offer = OfferEnrichment.model_validate({key: item[key] for key in OfferEnrichment.model_fields if key in item})
    reasons = list(offer.eligibility_reasons)
    if offer.application_status == "fermée":
        return [*reasons, "Offre fermée : préparation de candidature bloquée."]
    if offer.eligibility_status == "incompatible":
        return reasons or ["Offre explicitement marquée incompatible dans la file."]
    decision = _classify_offer(offer)
    if decision == "incompatible":
        return list(dict.fromkeys(offer.eligibility_reasons))
    return []


def offer_content_fingerprint(item: dict[str, Any]) -> str:
    """Stable identity for the offer facts and eligibility used by matching."""
    keys = (
        "offer_id", "source_listing_id", "company", "title", "description", "skills",
        "location", "department", "region", "contract_type", "contract_family",
        "duration_months", "education_level", "start_date", "application_url",
        "application_status", "eligibility_status", "eligibility_reasons", "queue_category",
        "reservations", "review_state", "verification_evidence", "last_verified_at",
    )
    payload = {key: item.get(key) for key in keys}
    encoded = json.dumps(payload, ensure_ascii=False, sort_keys=True, separators=(",", ":"), default=str)
    return hashlib.sha256(encoded.encode("utf-8")).hexdigest()


def _load_state(path: Path) -> dict[str, Any]:
    if not path.is_file():
        return {"schema_version": 1, "offers": {}}
    try:
        payload = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError) as exc:
        raise OrchestrationError(f"Checkpoint illisible : {path} ({type(exc).__name__}).") from exc
    if not isinstance(payload.get("offers"), dict):
        raise OrchestrationError(f"Checkpoint invalide : {path}.")
    return payload


def _load_matching(path: Path, offer_id: str) -> MatchingReport | None:
    if not path.is_file():
        return None
    try:
        report = MatchingReport.model_validate_json(path.read_text(encoding="utf-8"))
    except Exception:
        return None
    return report if len(report.results) == 1 and report.results[0].offer_id == offer_id else None


def _load_cv_control(path: Path) -> CVControlReport | None:
    if not path.is_file():
        return None
    try:
        return CVControlReport.model_validate_json(path.read_text(encoding="utf-8"))
    except Exception:
        return None


def _exact_offer_keywords(item: dict[str, Any], matching: MatchingReport) -> list[str]:
    result = matching.results[0]
    description = " ".join(str(item.get(key) or "") for key in ("title", "description", "skills"))
    terms = list(item.get("skills") or [])
    terms.extend(evidence.skill for evidence in result.fit.matched_skills)
    terms.extend(gap.skill for gap in result.fit.missing_skills)
    terms.extend(assessment.criterion for assessment in result.fit.mandatory_criteria)
    terms.extend(result.fit.relevant_projects[index].ats_keywords[0]
                 for index in range(len(result.fit.relevant_projects))
                 if result.fit.relevant_projects[index].ats_keywords)
    exact = []
    normalized_seen = set()
    for term in terms:
        if not isinstance(term, str):
            continue
        cleaned = " ".join(term.split()).strip(" ,;.:\t\n")
        key = cleaned.casefold()
        if cleaned and key not in normalized_seen and re.search(rf"(?<!\w){re.escape(cleaned)}(?!\w)", description, re.I):
            exact.append(cleaned)
            normalized_seen.add(key)
    return exact


def run_orchestrator(
    *, limit: int = 5,
    offer_id: str | None = None,
    matching_only: bool = False,
    queue_file: str | Path = QUEUE_FILE,
    silver_file: str | Path = "data/silver/offers.parquet",
    matching_cache: str | Path = "data/cache/matching.sqlite3",
    cv_dir: str | Path = "documents/cv",
    profile_file: str | Path = "documents/profile/profile.yaml",
    projects_file: str | Path = "documents/profile/projects.yaml",
    output_root: str | Path = OUTPUT_ROOT,
    prepare_forms: bool = False,
    local_only: bool = False,
    application_site_config: str | Path = APPLICATION_SITE_CONFIG,
) -> dict[str, Any]:
    if limit < 1:
        raise OrchestrationError("--limit doit être supérieur ou égal à 1.")
    load_dotenv()
    # The orchestration command is intended to use the configured Groq account
    # when present; matching's standalone CLI keeps its Ollama-first default.
    if os.getenv("GROQ_API_KEY") and (
        not os.getenv("MATCHING_PROVIDER")
        or (os.getenv("MATCHING_PROVIDER", "").casefold() == "ollama" and not os.getenv("OLLAMA_MODEL"))
    ):
        os.environ["MATCHING_PROVIDER"] = "groq"
    offers = _load_queue(queue_file)
    if not offers:
        raise OrchestrationError("Aucune offre admissible accessible au matching/CV.")
    root = Path(output_root)
    state_path = root / "orchestrator_state.json"
    state = _load_state(state_path)
    progress: dict[str, Any] = state["offers"]
    if offer_id:
        selected = [item for item in offers if str(item.get("offer_id")) == offer_id]
        if not selected:
            raise OrchestrationError(f"Aucune offre PREPARE_WITH_RESERVATIONS ne correspond à {offer_id}.")
    else:
        selected = offers[:limit]
    summaries = []

    for item in selected:
        offer_id = str(item.get("offer_id") or "")
        if not offer_id:
            continue
        fingerprint = offer_content_fingerprint(item)
        reservations = list(dict.fromkeys(item.get("reservations") or item.get("eligibility_reasons") or []))
        entry = progress.setdefault(offer_id, {
            "offer_id": offer_id, "company": item.get("company"), "title": item.get("title"),
            "queue_category": item.get("queue_category"), "reservations": reservations,
            "submission_performed": False, "human_validation_required": True,
        })
        entry.update({"reservations": reservations, "offer_fingerprint": fingerprint,
                      "updated_at": datetime.now(timezone.utc).isoformat()})
        blockers = _explicit_incompatibility(item)
        if blockers:
            for key in ("failure_stage", "failure_type", "error"):
                entry.pop(key, None)
            entry.update({"status": "BLOCKED", "blocking_reasons": blockers, "cv_generated": False})
            _write_private_json(state_path, {"schema_version": 1, "offers": progress})
            summaries.append({"offer_id": offer_id, "company": item.get("company"), "title": item.get("title"), "status": "BLOCKED", "reservations": reservations})
            continue

        offer_dir = root / offer_id
        matching_path = offer_dir / f"matching_{fingerprint[:20]}.json"
        matching = _load_matching(matching_path, offer_id)
        if matching is None:
            try:
                matching_kwargs = {
                    "profile_file": profile_file, "projects_file": projects_file,
                    "silver_file": silver_file, "output_file": matching_path,
                    "cache_file": matching_cache, "limit": 1, "allow_cloud": True,
                    "offer_ids": [offer_id],
                }
                if local_only:
                    matching_kwargs.update({"provider": "groq", "allow_cloud": False})
                try:
                    matching = run_matching(**matching_kwargs)
                except MatchingSetupError as exc:
                    # Groq's json_object mode still validates the complete
                    # response with the existing Pydantic model and can
                    # recover from a strict-schema HTTP 400 without weakening
                    # local validation.
                    if (os.getenv("MATCHING_PROVIDER", "").casefold() == "groq"
                            and os.getenv("GROQ_RESPONSE_MODE", "strict").casefold() == "strict"
                            and "http 400" in str(exc).casefold()):
                        os.environ["GROQ_RESPONSE_MODE"] = "json_object"
                        matching = run_matching(**matching_kwargs)
                    else:
                        raise
            except QuotaExceededError:
                entry.update({"status": "PAUSED_QUOTA", "matching_file": str(matching_path)})
                _write_private_json(state_path, {"schema_version": 1, "offers": progress})
                raise
            except MatchingSetupError as exc:
                failure = f"{item.get('company')} — {item.get('title')} [matching]: {exc}"
                entry.update({"status": "MATCHING_FAILED", "matching_file": str(matching_path),
                              "failure_stage": "matching", "failure_type": type(exc).__name__,
                              "error": str(exc)})
                _write_private_json(state_path, {"schema_version": 1, "offers": progress})
                LOG.error("application_offer_failed company=%s title=%s stage=matching error_type=%s",
                          item.get("company"), item.get("title"), type(exc).__name__)
                summaries.append({"offer_id": offer_id, "company": item.get("company"),
                                  "title": item.get("title"), "status": "MATCHING_FAILED",
                                  "failure_stage": "matching", "error": failure,
                                  "reservations": reservations})
                continue
            except Exception as exc:
                failure = f"{item.get('company')} — {item.get('title')} [matching]: erreur locale {type(exc).__name__}; détail masqué."
                entry.update({"status": "MATCHING_FAILED", "matching_file": str(matching_path),
                              "failure_stage": "matching", "failure_type": type(exc).__name__,
                              "error": "Erreur locale; détail masqué pour protéger les données du profil."})
                _write_private_json(state_path, {"schema_version": 1, "offers": progress})
                LOG.error("application_offer_failed company=%s title=%s stage=matching error_type=%s",
                          item.get("company"), item.get("title"), type(exc).__name__)
                summaries.append({"offer_id": offer_id, "company": item.get("company"),
                                  "title": item.get("title"), "status": "MATCHING_FAILED",
                                  "failure_stage": "matching", "error": failure,
                                  "reservations": reservations})
                continue
            entry.pop("failure_stage", None)
            entry.pop("failure_type", None)
            entry.pop("error", None)
            entry.update({"status": "MATCHED", "matching_file": str(matching_path),
                          "matching_recommendation": matching.results[0].fit.recommendation,
                          "matching_score": matching.results[0].fit.score,
                          "matching_cache_hits": matching.cache_hits, "matching_api_calls": matching.api_calls,
                          "exact_offer_keywords": _exact_offer_keywords(item, matching),
                          "skill_assessments": [assessment.model_dump(mode="json") for assessment in matching.results[0].skill_assessments],
                          "skill_corrections": matching.results[0].skill_corrections})
            _write_private_json(state_path, {"schema_version": 1, "offers": progress})
        else:
            entry.update({"status": "MATCHED", "matching_file": str(matching_path),
                          "matching_recommendation": matching.results[0].fit.recommendation,
                          "matching_score": matching.results[0].fit.score,
                          "matching_cache_hits": matching.cache_hits,
                          "exact_offer_keywords": _exact_offer_keywords(item, matching),
                          "skill_assessments": [assessment.model_dump(mode="json") for assessment in matching.results[0].skill_assessments],
                          "skill_corrections": matching.results[0].skill_corrections})

        failed_mandatory = [criterion.criterion for criterion in matching.results[0].fit.mandatory_criteria
                            if criterion.assessment == "non satisfait"]
        if failed_mandatory:
            blockers = ["Critère obligatoire déclaré non satisfait par le matching : " + value for value in failed_mandatory]
            entry.update({"status": "BLOCKED_AFTER_MATCHING", "blocking_reasons": blockers, "cv_generated": False})
            _write_private_json(state_path, {"schema_version": 1, "offers": progress})
            summaries.append({"offer_id": offer_id, "company": item.get("company"), "title": item.get("title"), "status": entry["status"], "reservations": reservations})
            continue

        if matching_only:
            entry["status"] = "MATCHED"
            entry["matching_only_check_at"] = datetime.now(timezone.utc).isoformat()
            _write_private_json(state_path, {"schema_version": 1, "offers": progress})
            summaries.append({"offer_id": offer_id, "company": item.get("company"), "title": item.get("title"),
                              "status": "MATCHED", "matching_score": entry.get("matching_score"),
                              "skill_assessments": entry.get("skill_assessments", []),
                              "skill_corrections": entry.get("skill_corrections", []),
                              "reservations": reservations})
            continue

        recommendation = matching.results[0].fit.recommendation
        if recommendation == "ne pas recommander" or (
            recommendation == "à examiner" and item.get("queue_category") != "PREPARE_WITH_RESERVATIONS"
        ):
            for key in ("failure_stage", "failure_type", "error"):
                entry.pop(key, None)
            state = "REVIEW_REQUIRED" if recommendation == "à examiner" else "NOT_RECOMMENDED"
            entry.update({"status": state, "cv_generated": False,
                          "matching_recommendation": recommendation,
                          "human_validation_required": True, "submission_performed": False})
            _write_private_json(state_path, {"schema_version": 1, "offers": progress})
            summaries.append({"offer_id": offer_id, "company": item.get("company"),
                              "title": item.get("title"), "status": state,
                              "matching_recommendation": recommendation,
                              "reservations": reservations})
            continue

        report_path = None
        if entry.get("cv_control_report"):
            report_path = Path(entry["cv_control_report"])
        if report_path is None or not (report := _load_cv_control(report_path)):
            try:
                cv_kwargs = {
                    "offer_id": offer_id, "matching_file": matching_path,
                    "silver_file": silver_file, "cv_dir": cv_dir,
                    "profile_file": profile_file, "projects_file": projects_file,
                    "cache_file": matching_cache,
                }
                try:
                    with _local_model_environment(local_only):
                        report = generate_cv(**cv_kwargs)
                except CVGenerationError as exc:
                    if (os.getenv("CV_GENERATOR_RESPONSE_MODE", "json_object").casefold() == "json_object"
                            and "http 400" in str(exc).casefold()):
                        with _local_model_environment(local_only):
                            report = generate_cv(**cv_kwargs, response_mode="strict")
                    else:
                        raise
            except QuotaExceededError:
                entry.update({"status": "PAUSED_QUOTA", "matching_file": str(matching_path)})
                _write_private_json(state_path, {"schema_version": 1, "offers": progress})
                raise
            except CVGenerationError as exc:
                failure = f"{item.get('company')} — {item.get('title')} [génération CV]: {exc}"
                entry.update({"status": "CV_FAILED", "failure_stage": "cv_generation",
                              "failure_type": type(exc).__name__, "error": str(exc)})
                _write_private_json(state_path, {"schema_version": 1, "offers": progress})
                LOG.error("application_offer_failed company=%s title=%s stage=cv_generation error_type=%s",
                          item.get("company"), item.get("title"), type(exc).__name__)
                summaries.append({"offer_id": offer_id, "company": item.get("company"),
                                  "title": item.get("title"), "status": "CV_FAILED",
                                  "failure_stage": "cv_generation", "error": failure,
                                  "reservations": reservations})
                continue
            except Exception as exc:
                failure = f"{item.get('company')} — {item.get('title')} [génération CV]: erreur locale {type(exc).__name__}; détail masqué."
                entry.update({"status": "CV_FAILED", "failure_stage": "cv_generation",
                              "failure_type": type(exc).__name__,
                              "error": "Erreur locale; détail masqué pour protéger les données du profil."})
                _write_private_json(state_path, {"schema_version": 1, "offers": progress})
                LOG.error("application_offer_failed company=%s title=%s stage=cv_generation error_type=%s",
                          item.get("company"), item.get("title"), type(exc).__name__)
                summaries.append({"offer_id": offer_id, "company": item.get("company"),
                                  "title": item.get("title"), "status": "CV_FAILED",
                                  "failure_stage": "cv_generation", "error": failure,
                                  "reservations": reservations})
                continue
            report_path = Path(report.docx_path).with_name(Path(report.docx_path).stem + "_controle.json")
        entry.update({
            "status": "READY_FOR_HUMAN_VALIDATION", "cv_generated": True,
            "docx_path": report.docx_path, "pdf_path": report.pdf_path,
            "cv_control_report": str(report_path), "keyword_coverage_percent": report.estimated_keyword_coverage_percent,
            "covered_keywords": report.covered_keywords, "missing_keywords": report.missing_keywords,
            "quality_checks": {
                "ad_quality_status": report.ad_quality_status,
                "keyword_coverage_sufficient": report.keyword_coverage_sufficient,
                "personal_data_fidelity": report.personal_data_fidelity,
                "skill_valuation_ok": report.skill_valuation_ok,
                "experience_relevance_ok": report.experience_relevance_ok,
                "project_relevance_ok": report.project_relevance_ok,
                "document_readability": report.document_readability,
            },
            "reservations": list(dict.fromkeys(reservations + report.notes)),
            "human_validation_required": True, "submission_performed": False,
            "updated_at": datetime.now(timezone.utc).isoformat(),
        })
        # Add the completed, human-reviewed document package to the application
        # ledger. This does not open a website or approve/submit anything.
        try:
            from src.agents.application_agent import initialize_application
            ledger_id = initialize_application(
                {**item, "offer_id": offer_id},
                {"cv_pdf": report.pdf_path, "cv_docx": report.docx_path,
                 "cv_control": str(report_path)},
            )
            entry["application_ledger_id"] = ledger_id
            entry.pop("application_ledger_error_type", None)
            entry["application_ledger_status"] = "PENDING"
            if not prepare_forms:
                entry["application_form_status"] = "PENDING_PREPARATION"
                entry["application_form_reason"] = "Préparation du formulaire non demandée; aucune approbation possible à ce stade."
        except Exception as exc:
            # A missing official URL or ledger issue is reported without losing
            # the successfully generated CV or stopping the next offer.
            entry["application_ledger_error_type"] = type(exc).__name__
        result_path = offer_dir / "application_preparation.json"
        entry["result_file"] = str(result_path)
        _write_private_json(result_path, entry)
        _write_private_json(state_path, {"schema_version": 1, "offers": progress})
        if prepare_forms:
            try:
                from src.agents.application_agent import prepare_application
                with _local_model_environment(local_only):
                    form_result = prepare_application(
                        offer_id, queue_file=queue_file, site_config=application_site_config,
                        profile_file=profile_file, projects_file=projects_file, cv_dir=cv_dir,
                        orchestrator_root=root,
                    )
                entry["application_form_status"] = form_result["status"]
                entry.pop("application_form_error_type", None)
                entry["application_form_channel"] = form_result.get("channel", "web")
                entry["application_email_draft_path"] = form_result.get("email_draft_path")
                entry["application_intervention_id"] = form_result.get("intervention_id")
                entry["application_form_submission_performed"] = form_result.get("submitted", False)
                entry["application_form_updated_at"] = datetime.now(timezone.utc).isoformat()
            except Exception as exc:
                # Authorization and form problems are isolated to this offer.
                entry["application_form_status"] = "BLOCKED_OR_FAILED"
                entry["application_form_error_type"] = type(exc).__name__
                entry["application_form_updated_at"] = datetime.now(timezone.utc).isoformat()
            _write_private_json(result_path, entry)
            _write_private_json(state_path, {"schema_version": 1, "offers": progress})
        summaries.append({
            "offer_id": offer_id, "company": item.get("company"), "title": item.get("title"),
            "status": entry["status"], "matching_score": entry.get("matching_score"),
            "matching_recommendation": entry.get("matching_recommendation"),
            "application_form_status": entry.get("application_form_status"),
            "application_form_channel": entry.get("application_form_channel"),
            "application_email_draft_path": entry.get("application_email_draft_path"),
            "application_intervention_id": entry.get("application_intervention_id"),
            "pdf_path": report.pdf_path, "docx_path": report.docx_path,
            "control_report": str(report_path), "reservations": entry["reservations"],
        })

    return {
        "queue_file": str(queue_file), "available_queue_offers": len(offers),
        "selected_count": len(selected),
        "failed_count": sum(item.get("status") in {"MATCHING_FAILED", "CV_FAILED"}
                             or item.get("application_form_status") == "BLOCKED_OR_FAILED"
                             for item in summaries),
        "human_validation_required": True,
        "submission_performed": False, "state_file": str(state_path), "results": summaries,
    }


def main() -> int:
    parser = argparse.ArgumentParser(description="Prépare des dossiers candidature avec matching IA et CV, sans soumission.")
    parser.add_argument("--limit", type=int, default=5, help="Nombre maximum d'offres admissibles à traiter.")
    parser.add_argument("--offer-id", help="Reprendre uniquement cette offre en échec.")
    parser.add_argument("--matching-only", action="store_true", help="Vérifier le matching de l'offre ciblée sans générer de CV.")
    parser.add_argument("--prepare-forms", action="store_true",
                        help="Préremplir ensuite les formulaires uniquement pour les sites explicitement autorisés.")
    parser.add_argument("--application-sites", default=str(APPLICATION_SITE_CONFIG),
                        help="Registre d'autorisation distinct pour les formulaires de candidature.")
    parser.add_argument("--queue", default=str(QUEUE_FILE))
    parser.add_argument("--silver", default="data/silver/offers.parquet")
    parser.add_argument("--cache", default="data/cache/matching.sqlite3")
    parser.add_argument("--cv-dir", default="documents/cv")
    parser.add_argument("--profile", default="documents/profile/profile.yaml")
    parser.add_argument("--projects", default="documents/profile/projects.yaml")
    parser.add_argument("--output-dir", default=str(OUTPUT_ROOT))
    args = parser.parse_args()
    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(name)s %(message)s")
    try:
        result = run_orchestrator(
            limit=args.limit, offer_id=args.offer_id, matching_only=args.matching_only,
            queue_file=args.queue, silver_file=args.silver,
            matching_cache=args.cache, cv_dir=args.cv_dir, profile_file=args.profile,
            projects_file=args.projects, output_root=args.output_dir,
            prepare_forms=args.prepare_forms, application_site_config=args.application_sites,
        )
    except QuotaExceededError as exc:
        print(f"Orchestration suspendue sur quota; progression sauvegardée : {exc}", file=sys.stderr)
        return 3
    except (OrchestrationError, MatchingSetupError, CVGenerationError, ValueError) as exc:
        print(f"Préparation indisponible : {exc}", file=sys.stderr)
        return 2
    print(json.dumps(result, ensure_ascii=False, indent=2))
    return 1 if result["failed_count"] else 0


if __name__ == "__main__":
    raise SystemExit(main())
