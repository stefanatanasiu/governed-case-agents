"""Append-only ledger: hash-chained entries in the state directory (ADR-004; ADR-010, tier 3).

Entries are chained by hash, and every write returns a receipt: the entry's sequence number, its digest and the
time it was written. The ledger keeps real time, not the court clock, because it proves the order of real events,
such as a commitment written before the randomness it targets was published. In Azure the file is an append blob
under an immutability policy, and each entry is also anchored in Azure Confidential Ledger (core/anchors.py), so a
ledger that was cut short or rewritten no longer matches its anchors.
"""

from __future__ import annotations

import json
import threading
from collections.abc import Callable
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

from . import statefs
from .audit import GENESIS, sha256_of

_WRITE = threading.Lock()


def receipt(entry: dict[str, Any]) -> dict[str, Any]:
    return {"seq": entry["seq"], "digest": entry["digest"], "time": entry["time"]}


class Ledger:
    def __init__(self, path: Path, *, clock: Callable[[], datetime] | None = None, anchoring: Any = None) -> None:
        self.path = Path(path)
        statefs.mkdir(self.path.parent)
        self._clock = clock or (lambda: datetime.now(UTC))
        self.anchoring = anchoring  # core/anchors.Anchoring: each entry anchored in Azure Confidential Ledger

    def entries(self, kind: str | None = None, **match: Any) -> list[dict[str, Any]]:
        """Entries in order, optionally of one kind and with body fields equal to `match`."""
        try:
            text = statefs.read_text(self.path)
        except FileNotFoundError:
            return []
        rows = [json.loads(line) for line in text.splitlines() if line.strip()]
        return [row for row in rows if (kind is None or row["kind"] == kind)
                and all(row["body"].get(key) == value for key, value in match.items())]

    def append(self, kind: str, body: dict[str, Any], *, unique: tuple[str, ...] = ()) -> dict[str, Any]:
        """Write an entry and return its receipt.

        With `unique`, an entry of the same kind whose body has the same values for those fields is the entry: its
        receipt is returned and nothing is written. A run delivered again after a crash records its decision once.
        """
        with _WRITE:
            rows = self.entries()
            if unique:
                for row in rows:
                    if row["kind"] == kind and all(row["body"].get(key) == body.get(key) for key in unique):
                        return receipt(row)
            entry = {"seq": len(rows) + 1, "kind": kind, "time": self._clock().isoformat(), "body": body,
                     "prev": rows[-1]["digest"] if rows else GENESIS}
            entry["digest"] = sha256_of(entry)
            statefs.append_text(self.path, json.dumps(entry, ensure_ascii=False) + "\n")
            if self.anchoring is not None:
                self.anchoring.ledger_entry(entry)
        return receipt(entry)

    def verify(self) -> str | None:
        """None if every entry matches its digest and links to the one before; otherwise the first problem."""
        previous = GENESIS
        for index, entry in enumerate(self.entries(), start=1):
            body = {key: value for key, value in entry.items() if key != "digest"}
            if entry.get("prev") != previous or entry.get("seq") != index:
                return f"entry {index} is out of order"
            if sha256_of(body) != entry.get("digest"):
                return f"entry {index} does not match its digest"
            previous = entry["digest"]
        return None
