"""Per-case, hash-chained audit trail (ADR-010, tier 2) and the party view derived from it.

Each event is a CloudEvents 1.0 envelope. The extension attributes `prevhash` and `hash` link it to the
previous event, so altering, deleting or reordering any event breaks the chain. Events hold hashes of
inputs and outputs, never their contents: the trail is meant to carry almost no personal data.
"""

from __future__ import annotations

import hashlib
import json
import uuid
from collections.abc import Callable, Mapping
from dataclasses import dataclass
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

GENESIS = "0" * 64
INTERNAL_TYPE_PREFIXES = ("gca.policy.", "gca.security.", "gca.tool.", "gca.decision.", "gca.autonomy.")


def canonical_json(value: Any) -> bytes:
    return json.dumps(value, sort_keys=True, separators=(",", ":"), ensure_ascii=False, default=str).encode()


def sha256_of(value: Any) -> str:
    return hashlib.sha256(canonical_json(value)).hexdigest()


@dataclass(frozen=True)
class ChainVerification:
    ok: bool
    events: int
    head: str
    error: str | None = None
    index: int | None = None


class AuditLog:
    def __init__(
        self,
        root: Path,
        *,
        source: str = "urn:governed-case-agents",
        clock: Callable[[], datetime] | None = None,
    ) -> None:
        self.root = Path(root)
        self.root.mkdir(parents=True, exist_ok=True)
        self.source = source
        self._clock = clock or (lambda: datetime.now(UTC))

    def _path(self, case_id: str) -> Path:
        return self.root / f"{case_id}.jsonl"

    def events(self, case_id: str) -> list[dict[str, Any]]:
        path = self._path(case_id)
        if not path.exists():
            return []
        return [json.loads(line) for line in path.read_text(encoding="utf-8").splitlines() if line.strip()]

    def head(self, case_id: str) -> str:
        events = self.events(case_id)
        return events[-1]["hash"] if events else GENESIS

    def append(
        self,
        case_id: str,
        event_type: str,
        *,
        actor: Mapping[str, str],
        summary: str,
        action_class: str | None = None,
        from_state: str | None = None,
        to_state: str | None = None,
        trigger: str | None = None,
        inputs: Any = None,
        outputs: Any = None,
        decision: str | None = None,
        approver: Mapping[str, str] | None = None,
        versions: Mapping[str, str] | None = None,
        party_visible: bool = False,
        details: Mapping[str, Any] | None = None,
    ) -> dict[str, Any]:
        event: dict[str, Any] = {
            "specversion": "1.0",
            "id": str(uuid.uuid4()),
            "source": self.source,
            "type": f"gca.{event_type}",
            "subject": case_id,
            "time": self._clock().isoformat(),
            "datacontenttype": "application/json",
            "data": {
                "case_id": case_id,
                "actor": dict(actor),
                "action_class": action_class,
                "from_state": from_state,
                "to_state": to_state,
                "trigger": trigger,
                "inputs_hash": None if inputs is None else sha256_of(inputs),
                "outputs_hash": None if outputs is None else sha256_of(outputs),
                "decision": decision,
                "approver": dict(approver) if approver else None,
                "versions": dict(versions or {}),
                "party_visible": party_visible and not f"gca.{event_type}".startswith(INTERNAL_TYPE_PREFIXES),
                "summary": summary,
                "details": dict(details or {}),
                "ledger_receipt_ref": None,
            },
            "prevhash": self.head(case_id),
        }
        event["hash"] = sha256_of(event)
        with self._path(case_id).open("a", encoding="utf-8") as fh:
            fh.write(json.dumps(event, ensure_ascii=False) + "\n")
        return event

    def verify(self, case_id: str) -> ChainVerification:
        return verify_chain(self.events(case_id))


def verify_chain(events: list[dict[str, Any]]) -> ChainVerification:
    previous = GENESIS
    for index, event in enumerate(events):
        if event.get("prevhash") != previous:
            return ChainVerification(False, len(events), previous, "broken link to the previous event", index)
        body = {k: v for k, v in event.items() if k != "hash"}
        if sha256_of(body) != event.get("hash"):
            return ChainVerification(False, len(events), previous, "event content does not match its hash", index)
        previous = event["hash"]
    return ChainVerification(True, len(events), previous)


def party_view(events: list[dict[str, Any]]) -> list[dict[str, Any]]:
    """What a party to the case may see (ADR-010): plain-language entries with roles, versions and receipts.

    Internal events (policy decisions, security events, tool calls) and identities of individual officials
    are never included, whatever flags an event carries.
    """
    view = []
    for event in events:
        data = event.get("data", {})
        if not data.get("party_visible") or event.get("type", "").startswith(INTERNAL_TYPE_PREFIXES):
            continue
        actor = data.get("actor", {})
        who = {"agent": f"AI agent ({actor.get('id')})",
               "human": (actor.get("role") or "court official").replace("_", " ").capitalize(),
               "system": "Court system"}.get(actor.get("kind"), "Court system")
        view.append({
            "time": event.get("time"),
            "who": who,
            "what": data.get("summary"),
            "state": data.get("to_state"),
            "versions": data.get("versions", {}),
            "receipt": event.get("hash"),
        })
    return view
