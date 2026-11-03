"""Randomness published after a commitment (ADR-004, step 4), from one of two pluggable sources.

- `DrandBeacon`: the League of Entropy's public quicknet beacon, a new value every three seconds. Each value is the
  SHA-256 of a threshold BLS signature. The hash is checked here; checking the BLS signature itself against the
  beacon's public key needs a pairing library and is still open.
- `HashChainWitness`: an offline witness for tests and demonstrations without a network. It writes the end of a
  hash chain to the ledger once, then reveals the chain backwards, one link per round, and only for a round that a
  commitment already targets. Anyone can check a value by hashing it forward to the anchor, and nobody can compute
  a future value from past ones. It runs in the same process, so it shows the protocol but not independence.
"""

from __future__ import annotations

import asyncio
import hashlib
import json
import secrets
import threading
import urllib.request
from dataclasses import asdict, dataclass, field
from datetime import UTC, datetime
from pathlib import Path
from typing import Any, Protocol

from .ledger import Ledger, receipt


class EntropyUnavailable(RuntimeError):
    """The source could not supply a usable value for the target round. A draw never proceeds without one."""


@dataclass(frozen=True)
class Entropy:
    source: str
    round: int
    value: str
    published_at: str
    proof: dict[str, Any] = field(default_factory=dict)

    def as_dict(self) -> dict[str, Any]:
        return asdict(self)


class EntropySource(Protocol):
    name: str

    def target_round(self, after: datetime) -> int: ...

    async def fetch(self, round_number: int) -> Entropy: ...

    def check(self, entropy: Entropy, ledger: Ledger, commit: dict[str, Any]) -> str | None:
        """None if the value is authentic and was published after `commit`; otherwise the problem."""
        ...


class DrandBeacon:
    name = "drand-quicknet"
    chain = "52db9ba70e0cc0f6eaf7803dd07447a1f5477735fd3f661792ba94600c84e971"
    genesis = 1692803367
    period = 3

    def __init__(self, *, base_url: str = "https://api.drand.sh", timeout: float = 10.0, attempts: int = 6) -> None:
        self.base_url = base_url.rstrip("/")
        self.timeout = timeout
        self.attempts = attempts

    def url(self, round_number: int) -> str:
        return f"{self.base_url}/{self.chain}/public/{round_number}"

    def round_time(self, round_number: int) -> datetime:
        return datetime.fromtimestamp(self.genesis + (round_number - 1) * self.period, UTC)

    def target_round(self, after: datetime) -> int:
        """The first round published strictly after `after`."""
        return int((after.timestamp() - self.genesis) // self.period) + 2

    def _get(self, round_number: int) -> dict[str, Any]:
        with urllib.request.urlopen(self.url(round_number), timeout=self.timeout) as response:
            return json.load(response)

    async def fetch(self, round_number: int) -> Entropy:
        wait = (self.round_time(round_number) - datetime.now(UTC)).total_seconds()
        if wait > 0:
            await asyncio.sleep(wait + 0.3)
        error: Exception | None = None
        for _ in range(self.attempts):
            try:
                data = await asyncio.to_thread(self._get, round_number)
            except Exception as exc:  # not published yet, or the network failed
                error = exc
                await asyncio.sleep(1)
                continue
            entropy = Entropy(self.name, round_number, str(data.get("randomness", "")),
                              self.round_time(round_number).isoformat(),
                              {"signature": str(data.get("signature", "")), "chain": self.chain,
                               "url": self.url(round_number)})
            problem = ("the beacon returned another round" if data.get("round") != round_number
                       else self.authentic(entropy))
            if problem:
                raise EntropyUnavailable(problem)
            return entropy
        raise EntropyUnavailable(f"drand round {round_number} could not be fetched ({type(error).__name__})")

    def authentic(self, entropy: Entropy) -> str | None:
        try:
            digest = hashlib.sha256(bytes.fromhex(entropy.proof["signature"])).hexdigest()
        except (KeyError, ValueError):
            return "the beacon's signature is missing"
        if digest != entropy.value:
            return "the value is not the hash of the beacon's signature"
        if entropy.published_at != self.round_time(entropy.round).isoformat():
            return "the publication time does not match the round"
        return None

    def check(self, entropy: Entropy, ledger: Ledger, commit: dict[str, Any]) -> str | None:
        problem = self.authentic(entropy)
        if problem:
            return problem
        if self.round_time(entropy.round) <= datetime.fromisoformat(commit["time"]):
            return "the round was published before the commitment"
        return None


def hash_forward(value_hex: str, times: int) -> str:
    value = bytes.fromhex(value_hex)
    for _ in range(times):
        value = hashlib.sha256(value).digest()
    return value.hex()


class HashChainWitness:
    name = "witness"

    def __init__(self, root: Path, ledger: Ledger, *, length: int = 100_000) -> None:
        self.path = Path(root) / "witness.json"
        self.ledger = ledger
        self.length = length
        self._lock = threading.Lock()

    def _state(self) -> dict[str, Any]:
        if self.path.exists():
            return json.loads(self.path.read_text(encoding="utf-8"))
        self.path.parent.mkdir(parents=True, exist_ok=True)
        seed = secrets.token_hex(32)
        anchor = hash_forward(seed, self.length)
        written = self.ledger.append("entropy.anchor", {"source": self.name, "anchor": anchor, "length": self.length})
        state = {"seed": seed, "anchor": anchor, "anchor_seq": written["seq"], "next": 1}
        self._save(state)
        return state

    def _save(self, state: dict[str, Any]) -> None:
        self.path.write_text(json.dumps(state), encoding="utf-8")

    def target_round(self, after: datetime) -> int:
        """Reserve the next round nobody has seen, so no two draws target the same one."""
        with self._lock:
            state = self._state()
            round_number = state["next"]
            state["next"] = round_number + 1
            self._save(state)
            return round_number

    async def fetch(self, round_number: int) -> Entropy:
        with self._lock:
            state = self._state()
            if not 1 <= round_number <= self.length:
                raise EntropyUnavailable("the witness's chain has no such round")
            targeted = [c for c in self.ledger.entries("draw.commit", source=self.name)
                        if c["body"].get("target_round") == round_number]
            if not targeted:
                raise EntropyUnavailable("the witness reveals a round only after a commitment targets it")
            value = hash_forward(state["seed"], self.length - round_number)
            revealed = self.ledger.entries("entropy.reveal", source=self.name, round=round_number)
            written = receipt(revealed[0]) if revealed else self.ledger.append(
                "entropy.reveal", {"source": self.name, "round": round_number, "value": value})
        return Entropy(self.name, round_number, value, written["time"],
                       {"anchor": state["anchor"], "anchor_seq": state["anchor_seq"], "reveal_seq": written["seq"]})

    def check(self, entropy: Entropy, ledger: Ledger, commit: dict[str, Any]) -> str | None:
        anchor = entropy.proof.get("anchor")
        if not ledger.entries("entropy.anchor", source=self.name, anchor=anchor):
            return "the witness's anchor is not in the ledger"
        if hash_forward(entropy.value, entropy.round) != anchor:
            return "the value does not hash forward to the witness's anchor"
        revealed = ledger.entries("entropy.reveal", source=self.name, round=entropy.round)
        if not revealed or revealed[0]["body"]["value"] != entropy.value:
            return "the value was not revealed in the ledger"
        if revealed[0]["seq"] <= commit["seq"]:
            return "the value was revealed before the commitment"
        return None
