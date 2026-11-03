"""The court clock: real time plus an offset that can be moved forward (ADR-001, statutory time limits).

Demonstrations and tests need a 30-day time limit to pass in seconds. The offset is stored next to the case
records, so every process working on the same records shares one court date. It only ever grows, so audit times
never go backwards.
"""

from __future__ import annotations

import json
from datetime import UTC, datetime, timedelta
from pathlib import Path


class CourtClock:
    def __init__(self, path: Path) -> None:
        self.path = Path(path)

    @property
    def offset(self) -> timedelta:
        try:
            return timedelta(seconds=float(json.loads(self.path.read_text(encoding="utf-8"))["offset_seconds"]))
        except (FileNotFoundError, KeyError, TypeError, ValueError):
            return timedelta(0)

    def now(self) -> datetime:
        return datetime.now(UTC) + self.offset

    def advance(self, delta: timedelta) -> datetime:
        if delta < timedelta(0):
            raise ValueError("The court clock only moves forward")
        self.path.parent.mkdir(parents=True, exist_ok=True)
        offset = (self.offset + delta).total_seconds()
        self.path.write_text(json.dumps({"offset_seconds": offset}), encoding="utf-8")
        return self.now()

    def advance_to(self, moment: datetime) -> datetime:
        """Move the clock forward to `moment`. A clock already past it stays where it is."""
        gap = moment - self.now()
        return self.advance(gap) if gap > timedelta(0) else self.now()
