"""A verifiable weighted draw (ADR-004): commit, take later randomness, select deterministically, reveal, verify.

Nothing here knows about courts. A scenario supplies the eligible pool with integer weights, a subject and a
sequence number. The draw commits the pool's hash and the target round to the ledger before the randomness
exists, then derives the seed, selects, and records the outcome. Anyone with the proof bundle and the ledger can
check every step; an authorised auditor who also holds the pool can recompute the selection itself.
"""

from __future__ import annotations

import hashlib
from collections import defaultdict
from collections.abc import Iterable, Mapping
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from typing import Any

from .audit import sha256_of
from .entropy import Entropy, EntropySource, EntropyUnavailable, bls_available
from .ledger import Ledger, receipt

ALGORITHM = "gca-weighted-draw-1"
COMMIT_MARGIN = timedelta(seconds=1)


class DrawRefused(ValueError):
    """A second draw for the same subject and sequence would be a re-roll, so it is refused."""


@dataclass(frozen=True)
class Check:
    name: str
    ok: bool | None  # None when the check needs the pool, which only authorised auditors hold
    detail: str = ""


def canonical_pool(pool: Iterable[Mapping[str, Any]]) -> list[dict[str, Any]]:
    return sorted(({"id": str(m["id"]), "weight": int(m["weight"])} for m in pool), key=lambda m: m["id"])


def pool_hash(pool: Iterable[Mapping[str, Any]]) -> str:
    return sha256_of(canonical_pool(pool))


def derive_seed(pool_digest: str, entropy_value: str) -> str:
    return hashlib.sha256(bytes.fromhex(pool_digest) + bytes.fromhex(entropy_value)).hexdigest()


def uniform(seed: str, bound: int) -> int:
    """A uniform integer in [0, bound), by rejection sampling over SHA-256 output, so there is no modulo bias."""
    limit = (1 << 256) - (1 << 256) % bound
    counter = 0
    while True:
        value = int.from_bytes(hashlib.sha256(bytes.fromhex(seed) + counter.to_bytes(4, "big")).digest(), "big")
        if value < limit:
            return value % bound
        counter += 1


def select(pool: Iterable[Mapping[str, Any]], seed: str) -> tuple[str, int]:
    """The member whose cumulative weight range, over the pool sorted by ID, contains the drawn point."""
    members = canonical_pool(pool)
    point = remaining = uniform(seed, sum(m["weight"] for m in members))
    for member in members:
        if remaining < member["weight"]:
            return member["id"], point
        remaining -= member["weight"]
    raise AssertionError("unreachable: the point lies below the total weight")


def next_sequence(ledger: Ledger, subject: str) -> int:
    return 1 + max((c["body"]["sequence"] for c in ledger.entries("draw.commit", subject=subject)), default=0)


def unfinished(ledger: Ledger, subject: str, recorded: Iterable[int]) -> dict[str, Any] | None:
    """The latest commitment for this subject that no recorded result and no abandonment closes.

    Only a run that died after committing leaves one. The next draw for the subject must complete it: drawing again
    would be a re-roll, which killing a worker at the right moment must not be able to buy.
    """
    closed = set(recorded) | {a["body"]["sequence"] for a in ledger.entries("draw.abandoned", subject=subject)}
    commits = [c for c in ledger.entries("draw.commit", subject=subject) if c["body"]["sequence"] not in closed]
    return commits[-1] if commits else None


async def _reveal(ledger: Ledger, source: EntropySource, commit: Mapping[str, Any], body: Mapping[str, Any],
                  members: list[dict[str, Any]]) -> dict[str, Any]:
    """Take the committed round's randomness, select, and record the outcome once."""
    entropy = await source.fetch(body["target_round"])
    problem = source.check(entropy, ledger, commit)
    if problem:
        raise EntropyUnavailable(problem)
    seed = derive_seed(body["pool_hash"], entropy.value)
    outcome, point = select(members, seed)
    revealed = ledger.entries("draw.reveal", subject=body["subject"], sequence=body["sequence"])
    reveal = receipt(revealed[0]) if revealed else ledger.append("draw.reveal", {
        "subject": body["subject"], "sequence": body["sequence"], "commit_seq": commit["seq"],
        "source": entropy.source, "round": entropy.round, "entropy": entropy.value, "seed": seed, "point": point,
        "outcome": outcome})
    return {"algorithm": body["algorithm"], "subject": body["subject"], "sequence": body["sequence"],
            "pool_hash": body["pool_hash"], "pool_size": body["pool_size"], "total_weight": body["total_weight"],
            "context": dict(body.get("context") or {}),
            "commit": {**receipt(commit), "source": body["source"], "target_round": body["target_round"]},
            "entropy": entropy.as_dict(), "seed": seed, "point": point, "outcome": outcome, "reveal": reveal}


async def draw(ledger: Ledger, source: EntropySource, *, subject: str, sequence: int,
               pool: Iterable[Mapping[str, Any]], context: Mapping[str, Any] | None = None) -> dict[str, Any]:
    """Run one draw and return its proof bundle. Raises EntropyUnavailable, leaving the commitment unrevealed."""
    members = canonical_pool(pool)
    if not members or any(m["weight"] < 1 for m in members):
        raise ValueError("A draw needs at least one member, each with a positive integer weight")
    if ledger.entries("draw.commit", subject=subject, sequence=sequence):
        raise DrawRefused(f"Draw {sequence} for {subject} is already committed: drawing again would be a re-roll")
    body = {"subject": subject, "sequence": sequence, "algorithm": ALGORITHM, "pool_hash": pool_hash(members),
            "pool_size": len(members), "total_weight": sum(m["weight"] for m in members), "source": source.name,
            "target_round": source.target_round(datetime.now(UTC) + COMMIT_MARGIN), "context": dict(context or {})}
    commit = ledger.append("draw.commit", body)
    return await _reveal(ledger, source, commit, body, members)


async def complete(ledger: Ledger, source: EntropySource, commit: Mapping[str, Any],
                   pool: Iterable[Mapping[str, Any]]) -> dict[str, Any]:
    """Finish a committed draw (see `unfinished`): the same round and pool give the same outcome as before.

    Raises DrawRefused if the eligible pool is no longer the one committed to; the caller abandons the draw then.
    """
    members, body = canonical_pool(pool), commit["body"]
    if pool_hash(members) != body["pool_hash"]:
        raise DrawRefused(f"The eligible pool changed after draw {body['sequence']} for {body['subject']} was "
                          "committed")
    return await _reveal(ledger, source, commit, body, members)


def verify(bundle: Mapping[str, Any], ledger: Ledger, sources: Mapping[str, EntropySource],
           pool: Iterable[Mapping[str, Any]] | None = None) -> list[Check]:
    """The independent verifier (ADR-004, step 9). Every check reads only the bundle, the ledger and the pool."""
    checks: list[Check] = []
    problem = ledger.verify()
    checks.append(Check("The ledger is intact", problem is None,
                        problem or f"{len(ledger.entries())} entries, each linked to the one before"))
    subject, sequence = bundle["subject"], bundle["sequence"]
    commits = ledger.entries("draw.commit", subject=subject, sequence=sequence)
    commit = commits[0] if len(commits) == 1 and commits[0]["digest"] == bundle["commit"]["digest"] else None
    checks.append(Check("Exactly one commitment for this draw", commit is not None,
                        f"{len(commits)} commitment(s) in the ledger for draw {sequence} of {subject}"))
    if commit is None:
        return checks
    body, entropy = commit["body"], Entropy(**bundle["entropy"])
    same = (body["pool_hash"], body["target_round"], body["source"]) == (bundle["pool_hash"], entropy.round,
                                                                         entropy.source)
    checks.append(Check("The commitment fixed the pool and the round in advance", same,
                        f"ledger entry {commit['seq']} at {commit['time']}: pool {body['pool_hash'][:16]}, "
                        f"{body['source']} round {body['target_round']}"))
    source = sources.get(entropy.source)
    problem = f"unknown source '{entropy.source}'" if source is None else source.check(entropy, ledger, commit)
    signed = ""
    if entropy.proof.get("signature"):
        signed = ("; the BLS signature verified against the beacon group's key" if bls_available() else
                  "; the BLS signature was not checked (install the drand extra)")
    checks.append(Check("The randomness is authentic and was published after the commitment", problem is None,
                        problem or f"{entropy.source} round {entropy.round}, published {entropy.published_at}{signed}"))
    checks.append(Check("The seed comes from the pool and the randomness",
                        derive_seed(bundle["pool_hash"], entropy.value) == bundle["seed"],
                        "SHA-256 of the pool hash followed by the random value"))
    reveals = ledger.entries("draw.reveal", subject=subject, sequence=sequence)
    recorded = (len(reveals) == 1 and reveals[0]["digest"] == bundle["reveal"]["digest"]
                and (reveals[0]["body"]["seed"], reveals[0]["body"]["outcome"]) == (bundle["seed"], bundle["outcome"]))
    checks.append(Check("The outcome is recorded in the ledger", recorded,
                        f"ledger entry {bundle['reveal']['seq']}: {bundle['outcome']}"))
    if pool is None:
        checks.append(Check("Recomputing the selection gives the same result", None,
                            "Needs the list of eligible members and weights, which authorised auditors receive"))
    elif pool_hash(pool) != bundle["pool_hash"]:
        checks.append(Check("Recomputing the selection gives the same result", False,
                            "the pool does not match the committed hash"))
    else:
        outcome, point = select(pool, bundle["seed"])
        checks.append(Check("Recomputing the selection gives the same result",
                            (outcome, point) == (bundle["outcome"], bundle["point"]),
                            f"point {point} of {bundle['total_weight']} falls to {outcome}"))
    return checks


def audit_draws(ledger: Ledger) -> list[dict[str, Any]]:
    """Commitments without exactly one reveal, duplicates and stray reveals: possible re-rolls (ADR-004, test 3)."""
    flags: list[dict[str, Any]] = []
    commits = ledger.entries("draw.commit")
    by_draw: dict[tuple[str, int], list[dict[str, Any]]] = defaultdict(list)
    for commit in commits:
        by_draw[(commit["body"]["subject"], commit["body"]["sequence"])].append(commit)
    for (subject, sequence), items in by_draw.items():
        if len(items) > 1:
            flags.append({"subject": subject, "sequence": sequence, "issue": f"{len(items)} commitments for one draw"})
    revealed = {r["body"]["commit_seq"] for r in ledger.entries("draw.reveal")}
    for commit in commits:
        if commit["seq"] in revealed:
            continue
        subject, sequence = commit["body"]["subject"], commit["body"]["sequence"]
        reasons = [a["body"]["reason"] for a in ledger.entries("draw.abandoned", subject=subject, sequence=sequence)]
        issue = f"abandoned: {reasons[0]}" if reasons else "committed but never revealed"
        flags.append({"subject": subject, "sequence": sequence, "issue": issue})
    known = {c["seq"] for c in commits}
    for reveal in ledger.entries("draw.reveal"):
        if reveal["body"]["commit_seq"] not in known:
            flags.append({"subject": reveal["body"]["subject"], "sequence": reveal["body"]["sequence"],
                          "issue": "revealed without a commitment"})
    return flags
