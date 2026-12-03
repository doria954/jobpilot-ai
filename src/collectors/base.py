from abc import ABC, abstractmethod

from src.collectors.models import CollectionResult


class Collector(ABC):
    """Synchronous connector contract. Implementations must be read-only."""

    source: str

    @abstractmethod
    def collect(self) -> CollectionResult:
        """Fetch a bounded set of source records and normalize offers."""
