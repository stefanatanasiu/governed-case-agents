"""Writes staged by a run of a matter, so that the run commits as one unit or not at all (ADR-001).

A run is the work between two pauses: an event or a decision arrives, the workflow resumes from its checkpoint, and
it stops at the next gate or wait. While it runs, the case store and the audit trail hold that case's writes here, in
memory. Only code inside the run sees them: a context variable carries them into every task the run starts, while
everyone else, such as the console, reads the last committed record. core/runs.py then commits them together.
"""

from __future__ import annotations

import threading
from contextvars import ContextVar
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

from . import statefs

# Serialises a commit with writes made outside any run, such as a review recorded from another thread.
WRITE_LOCK = threading.RLock()


@dataclass
class Staging:
    case_id: str
    run_id: str
    store: Any  # the CaseStore and AuditLog whose writes for this case are held here
    audit: Any
    base_version: int  # the record's version when the run started; a commit needs it unchanged
    record: str | None = None  # the record as the run last wrote it, as JSON; None until the run writes it
    outbox: list[dict[str, Any]] = field(default_factory=list)
    events: list[dict[str, Any]] = field(default_factory=list)
    outcomes: list[dict[str, Any]] = field(default_factory=list)  # earned-autonomy evidence (core/autonomy.py)
    memo: dict[str, Any] = field(default_factory=dict)  # facts about the case worked out once per run


CURRENT: ContextVar[Staging | None] = ContextVar("gca_staging", default=None)


def staging(owner: Any, case_id: str) -> Staging | None:
    """The run that stages this case's writes through `owner`, if the caller is inside one."""
    run = CURRENT.get()
    if run is None or run.case_id != case_id or (owner is not run.store and owner is not run.audit):
        return None
    return run


def write_atomically(path: Path, text: str) -> None:
    """Replace a file in one step, so neither a reader nor a crash ever meets half of it (core/statefs.py)."""
    statefs.write_text(path, text)
