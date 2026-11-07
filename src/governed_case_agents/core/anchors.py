"""Anchors in an independent ledger: Azure Confidential Ledger (ADR-010, tier 3; ADR-004; threats T-10, T-22).

The audit trails and the local ledger are hash chains in storage the court's operators can reach. A chain verifies
by itself, so an operator who cut it short, or rewrote it and recomputed every hash, would leave a chain that still
verifies. An anchor copies a chain's head into Azure Confidential Ledger, which runs in trusted execution environments
outside the operators' reach and returns a receipt: a Merkle proof, signed by the ledger's nodes, that the entry is
committed. A chain that was cut short or rewritten no longer matches its anchors.

Two kinds of anchor:
- every entry of the local ledger (draw commitments and outcomes, rule-pack approvals), as it is written;
- a case's audit head after every run that commits events, with the number of events it covers.

An anchor follows the write it anchors, and never blocks it: if Confidential Ledger cannot be reached, the anchor is
kept in the state directory and written later (`retry`, run by `gca anchors`). `verify_case` and `verify_ledger`
compare the chains with their anchors. Each demonstration session has collections of its own (`core/statefs.session`),
because every session starts its ledger and its case trails afresh.
"""

from __future__ import annotations

import json
import logging
import tempfile
import threading
from collections.abc import Iterable
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Protocol

from . import statefs

PENDING = Path("anchors") / "pending.jsonl"
log = logging.getLogger(__name__)


def _in_session(name: str) -> str:
    current = statefs.session()
    return f"{current}-{name}" if current else name


def ledger_collection() -> str:
    """The collection that anchors the local ledger's entries."""
    return _in_session("ledger")


def audit_collection(case_id: str) -> str:
    """The collection that anchors one case's audit heads."""
    return _in_session(f"audit-{case_id}")


class Anchors(Protocol):
    def anchor(self, collection: str, record: dict[str, Any]) -> str:
        """Write the record; return its transaction ID."""

    def records(self, collection: str) -> list[dict[str, Any]]:
        """The collection's records in order, each with its "transaction_id"."""


@dataclass
class MemoryAnchors:
    """Anchors in memory, for tests. `fail` makes the next writes fail, as if the ledger could not be reached."""

    collections: dict[str, list[dict[str, Any]]] = field(default_factory=dict)
    fail: int = 0

    def anchor(self, collection: str, record: dict[str, Any]) -> str:
        if self.fail:
            self.fail -= 1
            raise ConnectionError("the ledger cannot be reached")
        rows = self.collections.setdefault(collection, [])
        transaction_id = f"2.{sum(len(items) for items in self.collections.values()) + 1}"
        rows.append({**record, "transaction_id": transaction_id})
        return transaction_id

    def records(self, collection: str) -> list[dict[str, Any]]:
        return [dict(row) for row in self.collections.get(collection, [])]


class ConfidentialLedgerAnchors:
    """Azure Confidential Ledger, reached with Microsoft Entra ID. Needs the "azure" extra.

    The client trusts the ledger's own TLS certificate, which it fetches from the ledger identity service by the
    ledger's name, so a server presenting another certificate is refused.
    """

    def __init__(self, endpoint: str, *, credential: Any = None) -> None:
        from azure.confidentialledger import ConfidentialLedgerClient
        from azure.confidentialledger.certificate import ConfidentialLedgerCertificateClient
        from azure.identity import DefaultAzureCredential

        self.endpoint = endpoint.rstrip("/")
        self.ledger_id = self.endpoint.split("://", 1)[-1].split(".", 1)[0]
        identity = ConfidentialLedgerCertificateClient().get_ledger_identity(ledger_id=self.ledger_id)
        self.service_certificate = identity["ledgerTlsCertificate"]
        with tempfile.NamedTemporaryFile("w", suffix=".pem", delete=False, encoding="utf-8") as fh:
            fh.write(self.service_certificate)
        self.client = ConfidentialLedgerClient(self.endpoint, credential=credential or DefaultAzureCredential(),
                                               ledger_certificate_path=fh.name)

    def anchor(self, collection: str, record: dict[str, Any]) -> str:
        contents = json.dumps(record, sort_keys=True, separators=(",", ":"))
        result = self.client.create_ledger_entry({"contents": contents}, collection_id=collection)
        return result["transactionId"]

    def records(self, collection: str) -> list[dict[str, Any]]:
        rows = []
        for entry in self.client.list_ledger_entries(collection_id=collection):
            rows.append({**json.loads(entry["contents"]), "transaction_id": entry["transactionId"]})
        return rows

    def receipt(self, transaction_id: str) -> tuple[dict[str, Any], bool]:
        """The receipt for a transaction, and whether it verifies against the ledger's certificate."""
        from azure.confidentialledger.receipt import verify_receipt

        receipt = self.client.begin_get_receipt(transaction_id).result()
        try:
            verify_receipt(receipt["receipt"], self.service_certificate)
            return receipt, True
        except ValueError:
            return receipt, False


class Anchoring:
    """When to anchor, and what to do when the ledger cannot be reached."""

    def __init__(self, state_dir: Path, anchors: Anchors | None) -> None:
        self.pending_path = Path(state_dir) / PENDING
        self.anchors = anchors
        self._lock = threading.Lock()

    @property
    def enabled(self) -> bool:
        return self.anchors is not None

    def _write(self, collection: str, record: dict[str, Any]) -> str | None:
        if self.anchors is None:
            return None
        try:
            return self.anchors.anchor(collection, record)
        except Exception as exc:  # the write it anchors stays; the anchor is kept for later
            log.warning("Anchor to %s not written (%s); kept to retry", collection, type(exc).__name__)
            with self._lock:
                statefs.append_text(self.pending_path, json.dumps({"collection": collection, "record": record}) + "\n")
            return None

    def ledger_entry(self, entry: dict[str, Any]) -> str | None:
        return self._write(ledger_collection(), {"kind": "ledger.entry", "seq": entry["seq"],
                                               "entry_kind": entry["kind"], "digest": entry["digest"]})

    def audit_head(self, case_id: str, events: int, head: str) -> str | None:
        """Anchor a case's audit head: after `events` events, the last one's hash is `head`."""
        return self._write(audit_collection(case_id), {"kind": "audit.head", "case_id": case_id, "events": events,
                                                       "head": head})

    def pending(self) -> list[dict[str, Any]]:
        try:
            text = statefs.read_text(self.pending_path)
        except FileNotFoundError:
            return []
        return [json.loads(line) for line in text.splitlines() if line.strip()]

    def retry(self) -> tuple[int, int]:
        """Write the anchors kept while the ledger could not be reached. Returns (written, still pending)."""
        if self.anchors is None:
            return 0, len(self.pending())
        with self._lock:
            waiting, kept = self.pending(), []
            for item in waiting:
                try:
                    self.anchors.anchor(item["collection"], item["record"])
                except Exception:
                    kept.append(item)
            statefs.write_text(self.pending_path, "".join(json.dumps(item) + "\n" for item in kept))
        return len(waiting) - len(kept), len(kept)

    def backfill(self, cases: dict[str, list[dict[str, Any]]], ledger: list[dict[str, Any]]) -> tuple[int, int]:
        """Anchor what was written before anchoring began: each ledger entry with no anchor, and the current head of
        each case whose trail has none. It proves those chains from now on, not what they were before."""
        if self.anchors is None:
            return 0, 0
        anchored = {row["seq"] for row in self.anchors.records(ledger_collection())}
        entries = [entry for entry in ledger if entry["seq"] not in anchored]
        for entry in entries:
            self.ledger_entry(entry)
        heads = 0
        for case_id, events in cases.items():
            if events and not self.anchors.records(audit_collection(case_id)):
                self.audit_head(case_id, len(events), events[-1]["hash"])
                heads += 1
        return len(entries), heads


@dataclass(frozen=True)
class AnchorCheck:
    ok: bool
    anchored: int
    problems: list[str]

    def describe(self, subject: str) -> str:
        if self.anchored == 0:
            return f"{subject}: no anchors yet"
        if self.ok:
            return f"{subject}: matches all {self.anchored} anchor(s)"
        return f"{subject}: does NOT match its anchors: " + "; ".join(self.problems)


def verify_case(events: list[dict[str, Any]], anchors: Iterable[dict[str, Any]]) -> AnchorCheck:
    """Compare a case's audit trail with its anchored heads. Each anchor says: after N events, the head was H."""
    problems, count = [], 0
    for anchor in anchors:
        count += 1
        covered, head = anchor["events"], anchor["head"]
        if len(events) < covered:
            problems.append(f"the trail has {len(events)} events, but an anchor covers {covered}: it was cut short")
        elif events[covered - 1].get("hash") != head:
            problems.append(f"event {covered} differs from the anchored head: the trail was rewritten")
    return AnchorCheck(not problems, count, problems)


def verify_ledger(entries: list[dict[str, Any]], anchors: Iterable[dict[str, Any]]) -> AnchorCheck:
    """Compare the local ledger with the anchored digests of its entries."""
    by_seq = {entry["seq"]: entry for entry in entries}
    problems, count = [], 0
    for anchor in anchors:
        count += 1
        entry = by_seq.get(anchor["seq"])
        if entry is None:
            problems.append(f"entry {anchor['seq']} is anchored but missing: the ledger was cut short")
        elif entry["digest"] != anchor["digest"]:
            problems.append(f"entry {anchor['seq']} differs from its anchor: the ledger was rewritten")
    return AnchorCheck(not problems, count, problems)


_CLIENTS: dict[str, ConfidentialLedgerAnchors] = {}


def from_environment() -> Anchors | None:
    """Confidential Ledger when GCA_ANCHOR_LEDGER_URL is set, as in Azure; otherwise none. One client per process."""
    import os

    endpoint = os.environ.get("GCA_ANCHOR_LEDGER_URL")
    if not endpoint:
        return None
    if endpoint not in _CLIENTS:
        _CLIENTS[endpoint] = ConfidentialLedgerAnchors(endpoint)
    return _CLIENTS[endpoint]
