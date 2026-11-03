"""File-based stand-in for the system of record (mock LITEKO in the first scenario).

It holds case records, proposals awaiting a human, review tasks, and an outbox for side effects. Sends are
idempotent: an idempotency key that has already been used never produces a second message, so a replayed
workflow step cannot send a notice twice (ADR-001).
"""

from __future__ import annotations

import json
import uuid
from pathlib import Path
from typing import Any


class CaseStore:
    def __init__(self, root: Path) -> None:
        self.root = Path(root)
        (self.root / "cases").mkdir(parents=True, exist_ok=True)
        (self.root / "outbox").mkdir(parents=True, exist_ok=True)

    def _case_path(self, case_id: str) -> Path:
        return self.root / "cases" / f"{case_id}.json"

    def _outbox_path(self, case_id: str) -> Path:
        return self.root / "outbox" / f"{case_id}.jsonl"

    def exists(self, case_id: str) -> bool:
        return self._case_path(case_id).exists()

    def case_ids(self) -> list[str]:
        return sorted(path.stem for path in (self.root / "cases").glob("*.json"))

    def create(self, case_id: str, document: dict[str, Any], state: str) -> dict[str, Any]:
        record = {"case_id": case_id, "state": state, "document": document, "proposals": [], "review_tasks": [],
                  "pending_gate": None}
        self.save(record)
        return record

    def get(self, case_id: str) -> dict[str, Any]:
        path = self._case_path(case_id)
        if not path.exists():
            raise KeyError(f"Unknown case '{case_id}'")
        return json.loads(path.read_text(encoding="utf-8"))

    def save(self, record: dict[str, Any]) -> None:
        self._case_path(record["case_id"]).write_text(json.dumps(record, indent=2, default=str), encoding="utf-8")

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
        with self._outbox_path(case_id).open("a", encoding="utf-8") as fh:
            fh.write(json.dumps(message, default=str) + "\n")
        return True

    def outbox(self, case_id: str) -> list[dict[str, Any]]:
        path = self._outbox_path(case_id)
        if not path.exists():
            return []
        return [json.loads(line) for line in path.read_text(encoding="utf-8").splitlines() if line.strip()]
