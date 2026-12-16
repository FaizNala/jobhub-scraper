from __future__ import annotations

from typing import Protocol

from ..models import NormalizedVacancy, ScrapeTarget


class JobAdapter(Protocol):
    name: str

    def supports(self, target: ScrapeTarget) -> bool: ...

    async def fetch(self, target: ScrapeTarget | None = None) -> list[NormalizedVacancy]: ...
