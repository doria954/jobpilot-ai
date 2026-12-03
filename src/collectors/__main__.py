from __future__ import annotations

import argparse
import logging
import os
import time
from pathlib import Path

from dotenv import load_dotenv

from src.collectors.ats import CareerSitesCollector
from src.collectors.gmail_alerts import GmailAlertCollector
from src.collectors.lba import LaBonneAlternanceCollector, integrate_lba_bronze, integrate_lba_result
from src.collectors.models import OfferStatus
from src.collectors.storage import store_bronze


def main() -> int:
    load_dotenv()
    parser = argparse.ArgumentParser(description="Collecte locale et en lecture seule des offres JobPilot AI")
    parser.add_argument("--source", choices=("all", "la_bonne_alternance", "gmail_alerts", "career_sites", "career_greenhouse", "career_smartrecruiters", "career_lever", "career_ashby"), default="all")
    parser.add_argument("--limit", type=int, default=None, help="Offres maximum (ou messages Gmail / requêtes département-ROME LBA)")
    parser.add_argument("--budget-seconds", type=float, default=300, help="Budget réseau LBA, maximum 300 secondes")
    parser.add_argument("--integrate-lba-bronze", action="store_true", help="Rejoue les snapshots Bronze LBA locaux dans la file, sans réseau")
    parser.add_argument("--output", default="data/bronze", help="Dossier de stockage Bronze")
    parser.add_argument("--log-level", default=os.getenv("JOBPILOT_LOG_LEVEL", "INFO"))
    args = parser.parse_args()

    Path("logs").mkdir(exist_ok=True)
    logging.basicConfig(
        level=getattr(logging, args.log_level.upper(), logging.INFO),
        format="%(asctime)s %(levelname)s %(name)s %(message)s",
        handlers=[logging.StreamHandler(), logging.FileHandler("logs/collectors.log", encoding="utf-8")],
    )
    logger = logging.getLogger("jobpilot.collect")

    if args.integrate_lba_bronze:
        try:
            logger.info("lba_bronze_integration_started network=false")
            report = integrate_lba_bronze(args.output)
            logger.info("lba_bronze_integration_complete stats=%s", report)
            return 0
        except Exception as exc:
            logger.exception("lba_bronze_integration_error error_type=%s", type(exc).__name__)
            return 1

    selected: list[str]
    if args.source == "all":
        selected = []
        if os.getenv("LBA_API_KEY"):
            selected.append("la_bonne_alternance")
        gmail_credentials = Path(os.getenv("GMAIL_CLIENT_SECRET_FILE", "credentials.json"))
        if gmail_credentials.exists():
            selected.append("gmail_alerts")
        selected.extend(("career_greenhouse", "career_smartrecruiters", "career_lever", "career_ashby"))
        if not selected:
            logger.error("Aucune source activée : configurez les identifiants des sources activées dans .env")
            return 2
    else:
        selected = ["career_greenhouse", "career_smartrecruiters", "career_lever", "career_ashby"] if args.source == "career_sites" else [args.source]

    errors = 0
    total = 0
    collection_started = time.monotonic()
    for index, source in enumerate(selected, 1):
        source_started = time.monotonic()
        logger.info("automation_progress source_started name=%s index=%d total=%d", source, index, len(selected))
        try:
            lba_checkpoint_paths: list[str] = []
            if source == "la_bonne_alternance":
                if args.budget_seconds > 300:
                    raise ValueError("Le budget LBA ne peut pas dépasser 300 secondes.")
                result = LaBonneAlternanceCollector(
                    max_queries=args.limit, budget_seconds=args.budget_seconds,
                ).collect(on_batch=lambda batch: lba_checkpoint_paths.append(str(store_bronze(batch, args.output))))
            elif source == "gmail_alerts":
                result = GmailAlertCollector(max_messages=args.limit or 100).collect()
            else:
                provider = source.removeprefix("career_") if source != "career_sites" else None
                result = CareerSitesCollector(limit=args.limit, provider=provider).collect()
            path = None if source == "la_bonne_alternance" else store_bronze(result, args.output)
            total += len(result.offers)
            bronze_info = f"checkpoint_batches={len(lba_checkpoint_paths)}" if source == "la_bonne_alternance" else str(path)
            logger.info("collection_success source=%s raw_items=%d offers=%d warnings=%d bronze=%s", source, _raw_item_count(result), len(result.offers), len(result.warnings), bronze_info)
            if source == "la_bonne_alternance":
                integration = integrate_lba_result(result)
                logger.info("lba_agent_integration stats=%s", integration)
            counts = {status.value: sum(offer.status == status for offer in result.offers) for status in OfferStatus}
            logger.info("collection_status_counts source=%s counts=%s", source, counts)
            for warning in result.warnings:
                logger.warning("source_warning source=%s message=%s", source, warning)
            duration = time.monotonic() - source_started
            logger.info("automation_progress source_finished name=%s raw_items=%d offers=%d open=%d closed=%d unverifiable=%d warnings=%d duration_seconds=%.2f status=ok",
                        source, _raw_item_count(result), len(result.offers), counts[OfferStatus.OPEN.value],
                        counts[OfferStatus.CLOSED.value], counts[OfferStatus.UNVERIFIABLE.value],
                        len(result.warnings), duration)
        except Exception as exc:  # Per-source isolation: one failed integration doesn't stop others.
            errors += 1
            logger.info("automation_progress source_failed name=%s error_type=%s duration_seconds=%.2f",
                        source, type(exc).__name__, time.monotonic() - source_started)
            logger.exception("collection_error source=%s error=%s", source, exc)

    logger.info("automation_progress collection_finished sources=%d offers=%d errors=%d duration_seconds=%.2f",
                len(selected), total, errors, time.monotonic() - collection_started)
    logger.info("collection_summary sources=%d offers=%d errors=%d", len(selected), total, errors)
    return 1 if errors else 0


def _raw_item_count(result) -> int:
    if result.source.startswith("career_") or result.source == "career_sites":
        return sum(len(group.get("records", [])) for group in result.raw_records)
    if result.source == "la_bonne_alternance":
        return sum(len((group.get("response") or {}).get("jobs", [])) for group in result.raw_records)
    return len(result.raw_records)


if __name__ == "__main__":
    raise SystemExit(main())
