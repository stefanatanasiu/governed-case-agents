"""Each run of a matter commits as one unit, and a run a dead worker left behind is finished later (ADR-001).

A run is the work between two pauses. Before it starts, a marker records what was delivered (the filing, the event or
the decision) and the version of the record it starts from. The case store and the audit trail stage the run's writes
(core/staging.py). When the run ends, its record, messages and events go into a journal in one atomic write, which is
the commit point, and are then applied; applying a journal again changes nothing. A run that fails leaves nothing and
clears its marker: the event was refused, and the matter still waits where it waited.

A worker that dies leaves its marker, and perhaps a journal. Recovery (`recover` in the scenario's workflow) applies
every journal, then delivers each remaining marker's event again. The run ID is a pure function of the marker, so the
second delivery has the same ID, and the earned-autonomy evidence the run produced is written with its commit.
"""

from __future__ import annotations

import asyncio
import hashlib
import json
from collections.abc import AsyncIterator, Callable
from contextlib import asynccontextmanager
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

from . import statefs
from .audit import AuditLog, canonical_json
from .autonomy import Governance
from .staging import CURRENT, WRITE_LOCK, Staging, write_atomically
from .store import CaseStore


class RunConflict(RuntimeError):
    """The record changed while the run was in progress, so the run's writes were dropped."""


class Runs:
    def __init__(self, root: Path, store: CaseStore, audit: AuditLog, governance: Governance | None = None) -> None:
        self.markers_dir = Path(root) / "runs"
        self.journal_dir = Path(root) / "journal"
        statefs.mkdir(self.markers_dir)
        statefs.mkdir(self.journal_dir)
        self.store = store
        self.audit = audit
        self.governance = governance
        self._locks: dict[str, asyncio.Lock] = {}
        # Called with each journal once it is applied, for effects that follow a commit and never precede it, such as
        # publishing the run's notices (core/messaging.py). A journal applied again after a crash calls them again.
        self.after_commit: list[Callable[[dict[str, Any]], None]] = []

    def _marker(self, case_id: str) -> Path:
        return self.markers_dir / f"{case_id}.json"

    def _journal(self, case_id: str) -> Path:
        return self.journal_dir / f"{case_id}.json"

    @staticmethod
    def _read(directory: Path) -> list[dict[str, Any]]:
        return [json.loads(statefs.read_text(path)) for path in statefs.glob(directory, "*.json")]

    def markers(self) -> list[dict[str, Any]]:
        """Runs that started and have neither committed nor failed: a worker died, or is still working."""
        return self._read(self.markers_dir)

    def journals(self) -> list[dict[str, Any]]:
        """Runs that committed but were not fully applied."""
        return self._read(self.journal_dir)

    @asynccontextmanager
    async def exclusive(self, case_id: str) -> AsyncIterator[None]:
        """One run of a case at a time in this process, after anything a dead worker committed is applied.

        Across processes, the version check at commit catches a second run.
        """
        async with self._locks.setdefault(case_id, asyncio.Lock()):
            self.finish(case_id)
            yield

    @asynccontextmanager
    async def unit(self, case_id: str, kind: str, payload: dict[str, Any]) -> AsyncIterator[Staging]:
        """Stage a run's writes and commit them when it ends. The caller holds `exclusive(case_id)`."""
        base = self.store.version(case_id)
        run_id = hashlib.sha256(canonical_json({"case_id": case_id, "kind": kind, "payload": payload,
                                                "base_version": base})).hexdigest()[:16]
        marker = {"run_id": run_id, "case_id": case_id, "kind": kind, "payload": payload, "base_version": base,
                  "started_at": datetime.now(UTC).isoformat()}
        write_atomically(self._marker(case_id), json.dumps(marker, ensure_ascii=False, default=str))
        staged = Staging(case_id, run_id, self.store, self.audit, base)
        token = CURRENT.set(staged)
        try:
            yield staged
        except Exception:
            CURRENT.reset(token)
            self.clear(case_id, run_id)
            raise
        except BaseException:
            CURRENT.reset(token)  # the worker died or was cancelled: the marker stays for recovery
            raise
        CURRENT.reset(token)
        self.commit(staged)

    def commit(self, staged: Staging) -> None:
        with WRITE_LOCK:
            if self.store.version(staged.case_id) != staged.base_version:
                self.clear(staged.case_id, staged.run_id)
                raise RunConflict(f"Case {staged.case_id} changed while this run was in progress; nothing was "
                                  "applied. Deliver the event again.")
            record = json.loads(staged.record) if staged.record is not None else None
            if record is not None:
                record.update(version=staged.base_version + 1, last_run=staged.run_id)
            journal = {"run_id": staged.run_id, "case_id": staged.case_id, "record": record,
                       "outbox": staged.outbox, "events": staged.events, "outcomes": staged.outcomes}
            write_atomically(self._journal(staged.case_id), json.dumps(journal, ensure_ascii=False, default=str))
            self.apply(journal)

    def apply(self, journal: dict[str, Any]) -> None:
        """Write a committed run's events, messages and record. Safe to repeat after a crash part-way through."""
        case_id = journal["case_id"]
        with WRITE_LOCK:
            self.audit.write(case_id, journal["events"])
            if self.governance is not None:
                self.governance.write_outcomes(journal.get("outcomes", []))
            self.store.write(case_id, journal["record"], journal["outbox"])
            statefs.unlink(self._journal(case_id))
            self.clear(case_id, journal["run_id"])
            for effect in self.after_commit:
                effect(journal)

    def finish(self, case_id: str) -> bool:
        """Apply the case's journal, if a worker died after committing. True if there was one."""
        try:
            journal = json.loads(statefs.read_text(self._journal(case_id)))
        except FileNotFoundError:
            return False
        self.apply(journal)
        return True

    def clear(self, case_id: str, run_id: str) -> None:
        """Remove the case's marker if it is this run's: a later run's marker belongs to that run."""
        path = self._marker(case_id)
        with WRITE_LOCK:
            try:
                current = json.loads(statefs.read_text(path)).get("run_id")
            except FileNotFoundError:
                return
            if current == run_id:
                statefs.unlink(path)
