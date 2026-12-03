from __future__ import annotations

import json
import logging
from datetime import datetime, timezone
from pathlib import Path

from src.collectors.models import CollectionResult


def store_bronze(result: CollectionResult, root: str | Path = "data/bronze") -> Path:
    collected_at = datetime.now(timezone.utc)
    target_dir = Path(root) / result.source / collected_at.strftime("%Y-%m-%d")
    target_dir.mkdir(parents=True, exist_ok=True)
    target = target_dir / f"{collected_at.strftime('%H%M%S_%f')}.json"
    payload = {
        "source": result.source,
        "collected_at": collected_at.isoformat(),
        "raw_records": result.raw_records,
        "warnings": result.warnings,
    }
    target.write_text(json.dumps(payload, ensure_ascii=False, indent=2, default=str), encoding="utf-8")
    logging.getLogger(__name__).info("bronze_saved source=%s path=%s raw_records=%d", result.source, target, len(result.raw_records))
    return target
