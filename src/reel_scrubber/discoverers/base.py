from __future__ import annotations

from abc import ABC, abstractmethod
from typing import Iterator

from reel_scrubber.models import DiscoveredReel


class Discoverer(ABC):
    @abstractmethod
    def discover(self, target: str, limit: int) -> Iterator[DiscoveredReel]:
        """Yield discovered reels newest-first."""
