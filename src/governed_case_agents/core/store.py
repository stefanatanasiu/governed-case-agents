"""File-based stand-in for the system of record (mock LITEKO in the first scenario).

It holds case records, proposals awaiting a human, review tasks, and an outbox for side effects. Sends are
idempotent: an idempotency key that has already been used never produces a second message, so a replayed
workflow step cannot send a notice twice (ADR-001).

Inside a run of a matter (core/runs.py) the store stages that case's writes (core/staging.py): the run reads its own
writes, everyone else reads the committed record, and the run's record and messages are written together when it
commits. Each committed write raises the record's version, so a run that started from an older version cannot
overwrite a newer record.
"""

from __future__ import annotations

import json
import uuid
from pathlib import Path
from typing import Any

from . import statefs
from .staging import CURRENT, WRITE_LOCK, staging, write_atomically


class CaseStore:
    def __init__(self, root: Path) -> None:
        self.root = Path(root)
        statefs.mkdir(self.root / "cases")
        statefs.mkdir(self.root / "outbox")

    def _case_path(self, case_id: str) -> Path:
        return self.root / "cases" / f"{case_id}.json"

    def _outbox_path(self, case_id: str) -> Path:
        return self.root / "outbox" / f"{case_id}.jsonl"

    def exists(self, case_id: str) -> bool:
        run = staging(self, case_id)
        return (run is not None and run.record is not None) or statefs.exists(self._case_path(case_id))

    def case_ids(self) -> list[str]:
        ids = {path.stem for path in statefs.glob(self.root / "cases", "*.json")}
        run = CURRENT.get()
        if run is not None and run.store is self and run.record is not None:
            ids.add(run.case_id)
        return sorted(ids)

    def create(self, case_id: str, document: dict[str, Any], state: str, **fields: Any) -> dict[str, Any]:
        record = {"case_id": case_id, "state": state, "document": document, "proposals": [], "review_tasks": [],
                  "pending_gate": None, **fields}
        self.save(record)
        return record

    def get(self, case_id: str) -> dict[str, Any]:
        run = staging(self, case_id)
        if run is not None and run.record is not None:
            return json.loads(run.record)
        try:
            return json.loads(statefs.read_text(self._case_path(case_id)))
        except FileNotFoundError:
            raise KeyError(f"Unknown case '{case_id}'") from None

    def version(self, case_id: str) -> int:
        """The committed record's version: 0 before the case exists."""
        try:
            return json.loads(statefs.read_text(self._case_path(case_id))).get("version", 0)
        except FileNotFoundError:
            return 0

    def save(self, record: dict[str, Any]) -> None:
        case_id = record["case_id"]
        run = staging(self, case_id)
        if run is not None:
            run.record = json.dumps(record, default=str)
            return
        with WRITE_LOCK:
            record = {**record, "version": self.version(case_id) + 1}
            write_atomically(self._case_path(case_id), json.dumps(record, indent=2, default=str))

    def update(self, case_id: str, **fields: Any) -> dict[str, Any]:
        record = self.get(case_id)
        record.update(fields)
        self.save(record)
        return record

    def add_proposal(self, case_id: str, *, agent_id: str, tool: str, arguments: dict[str, Any], status: str,
                     approver_role: str | None) -> str:
        record = self.get(case_id)
        proposal_id = f"prop-{uuid.uuid4().hex[:12]}"
        record["proposals"].append({"proposal_id": proposal_id, "agent_id": agent_id, "tool": tool,
                                    "arguments": arguments, "status": status, "approver_role": approver_role})
        self.save(record)
        return proposal_id

    def proposals(self, case_id: str, *, tool: str | None = None, status: str | None = None) -> list[dict[str, Any]]:
        return [p for p in self.get(case_id)["proposals"]
                if (tool is None or p["tool"] == tool) and (status is None or p["status"] == status)]

    def set_proposal_status(self, case_id: str, proposal_id: str, status: str) -> None:
        record = self.get(case_id)
        for proposal in record["proposals"]:
            if proposal["proposal_id"] == proposal_id:
                proposal["status"] = status
        self.save(record)

    def add_review_task(self, case_id: str, *, role: str, subject: str, reference: str,
                        confidence: float | None = None) -> None:
        """A post-review task. Its confidence, when known, orders the queue: the least certain are reviewed first."""
        record = self.get(case_id)
        task = {"role": role, "subject": subject, "reference": reference, "status": "open"}
        if confidence is not None:
            task["confidence"] = confidence
        record["review_tasks"].append(task)
        self.save(record)

    def send(self, case_id: str, kind: str, payload: dict[str, Any], *, idempotency_key: str) -> bool:
        """Append a message to the outbox. Returns False, and sends nothing, if the key was already used."""
        if any(m["idempotency_key"] == idempotency_key for m in self.outbox(case_id)):
            return False
        message = {"kind": kind, "idempotency_key": idempotency_key, "payload": payload}
        run = staging(self, case_id)
        if run is not None:
            run.outbox.append(json.loads(json.dumps(message, default=str)))
            return True
        with WRITE_LOCK:
            self._append(case_id, [message])
        return True

    def _append(self, case_id: str, messages: list[dict[str, Any]]) -> None:
        statefs.append_text(self._outbox_path(case_id),
                            "".join(json.dumps(message, default=str) + "\n" for message in messages))

    def _committed_outbox(self, case_id: str) -> list[dict[str, Any]]:
        try:
            text = statefs.read_text(self._outbox_path(case_id))
        except FileNotFoundError:
            return []
        return [json.loads(line) for line in text.splitlines() if line.strip()]

    def outbox(self, case_id: str) -> list[dict[str, Any]]:
        run = staging(self, case_id)
        return self._committed_outbox(case_id) + (list(run.outbox) if run is not None else [])

    def write(self, case_id: str, record: dict[str, Any] | None, messages: list[dict[str, Any]]) -> None:
        """Apply a committed run: its messages, then its record. Applying it again changes nothing."""
        sent = {m["idempotency_key"] for m in self._committed_outbox(case_id)}
        new = [m for m in messages if m["idempotency_key"] not in sent]
        if new:
            self._append(case_id, new)
        if record is not None:
            write_atomically(self._case_path(case_id), json.dumps(record, indent=2, default=str))
