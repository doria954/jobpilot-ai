from __future__ import annotations

from datetime import datetime
from enum import StrEnum
from typing import Any

from pydantic import BaseModel, ConfigDict, Field, HttpUrl


class OfferStatus(StrEnum):
    OPEN = "ouverte"
    CLOSED = "fermée"
    UNVERIFIABLE = "non vérifiable"


class JobOffer(BaseModel):
    """Common normalized offer; unknown source values stay null."""

    model_config = ConfigDict(extra="forbid")

    id: str | None = None
    title: str | None = None
    company: str | None = None
    description: str | None = None
    location: str | None = None
    contract_type: str | None = None
    duration_months: int | None = None
    education_level: str | None = None
    skills: list[str] | None = None
    published_at: datetime | None = None
    republished_at: datetime | None = None
    collected_at: datetime
    closes_at: datetime | None = None
    compensation: str | None = None
    application_url: HttpUrl | None = None
    source: str
    status: OfferStatus
    source_status: str | None = None
    source_metadata: dict[str, Any] = Field(default_factory=dict)


class CollectionResult(BaseModel):
    source: str
    offers: list[JobOffer]
    raw_records: list[dict[str, Any]]
    warnings: list[str] = Field(default_factory=list)
