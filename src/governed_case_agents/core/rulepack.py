"""Signed rule packs with effective dates (ADR-012).

**Integrity.** A change to the rules takes effect only once two people have approved it. A curator proposes it
(`gca rules propose`), which records the SHA-256 of every file of the scenario pack that the runtime reads: the
scenario manifest, the graph, the agents and the policy, the rule files and their earlier versions, and the
templates. A second person approves it (`gca rules approve`) with the rule authority's Ed25519 key, which turns the
proposal into a signed manifest, `rules.manifest.json`. At load, the runtime recomputes every hash and checks the
signature against the authority's public key. The key comes from deployment configuration (GCA_RULES_AUTHORITY,
from Key Vault in Azure) or, failing that, from the pack's own `rules.authority.pub`. The pack's own key stops a
change nobody approved, but not someone who can rewrite the whole pack. A file changed, added or removed since the
approval, a missing or broken signature, or one person in both roles, and the runtime refuses to start.
GCA_RULES_INTEGRITY=warn only warns, for a rule author at work. Line endings are normalised before hashing, so a
checkout on Windows matches one on Linux.

**Effective dates.** A rule file states the day it takes effect (`effective_from`) and may list the earlier versions
it replaces (`history`). A case uses the version in force on the day its application was received.
"""

from __future__ import annotations

import hashlib
import json
import os
from collections.abc import Callable
from dataclasses import dataclass
from datetime import UTC, date, datetime
from pathlib import Path
from typing import Any, Generic, TypeVar

import yaml

from .a2a import A2AError, SigningKey, verify

MANIFEST = "rules.manifest.json"
PROPOSAL = "rules.proposal.json"
AUTHORITY = "rules.authority.pub"
RULE_KEYS = ("graph", "agents", "policy", "rules", "allocation_rules", "order_rules", "glossary", "decisions",
             "autonomy", "scheduling")
EARLIEST = date(1900, 1, 1)
T = TypeVar("T")


class RulePackRejected(RuntimeError):
    """The scenario pack is not the one that was approved."""


def _scenario(pack_dir: Path) -> dict[str, Any]:
    return yaml.safe_load((pack_dir / "scenario.yaml").read_text(encoding="utf-8"))


def governed_files(pack_dir: Path) -> list[str]:
    """Every file of the pack that the runtime reads to decide anything, relative to the pack, in a stable order."""
    pack_dir = Path(pack_dir)
    scenario = _scenario(pack_dir)
    files = {"scenario.yaml"}
    for key in RULE_KEYS:
        if scenario.get(key):
            files.add(scenario[key])
            history = (yaml.safe_load((pack_dir / scenario[key]).read_text(encoding="utf-8")) or {}).get("history")
            files.update(history or [])
    files.update((scenario.get("templates") or {}).values())
    return sorted(files)


def digest(path: Path) -> str:
    return hashlib.sha256(Path(path).read_bytes().replace(b"\r\n", b"\n")).hexdigest()


def _hashes(pack_dir: Path) -> dict[str, str]:
    return {name: digest(pack_dir / name) for name in governed_files(pack_dir)}


def propose(pack_dir: Path, *, by: str) -> dict[str, Any]:
    """A curator's proposal: the pack as it is now, for a second person to approve."""
    pack_dir = Path(pack_dir)
    scenario = _scenario(pack_dir)
    proposal = {"pack": scenario["id"], "pack_version": scenario["version"], "files": _hashes(pack_dir),
                "proposed_by": by, "proposed_at": datetime.now(UTC).isoformat(timespec="seconds")}
    (pack_dir / PROPOSAL).write_text(json.dumps(proposal, indent=2) + "\n", encoding="utf-8")
    return proposal


def approve(pack_dir: Path, key: SigningKey, *, by: str, role: str) -> dict[str, Any]:
    """Approve the pending proposal, if the pack has not changed since it was made, and sign the manifest."""
    pack_dir = Path(pack_dir)
    proposal_path = pack_dir / PROPOSAL
    if not proposal_path.exists():
        raise RulePackRejected("There is no proposal to approve: a curator runs `gca rules propose` first")
    proposal = json.loads(proposal_path.read_text(encoding="utf-8"))
    if by == proposal["proposed_by"]:
        raise RulePackRejected("The person who proposed the change cannot also approve it")
    if proposal["files"] != _hashes(pack_dir):
        raise RulePackRejected("The pack changed after the proposal was made: propose it again")
    body = {**proposal, "approved_by": {"id": by, "role": role},
            "approved_at": datetime.now(UTC).isoformat(timespec="seconds"), "key_id": key.key_id}
    manifest = {**body, "signature": key.sign(body)}
    (pack_dir / MANIFEST).write_text(json.dumps(manifest, indent=2) + "\n", encoding="utf-8")
    proposal_path.unlink()
    return manifest


def authority(pack_dir: Path) -> tuple[str | None, str]:
    """The rule authority's public key, and where it came from."""
    configured = os.environ.get("GCA_RULES_AUTHORITY", "").strip()
    if configured:
        return configured, "deployment configuration (GCA_RULES_AUTHORITY)"
    path = Path(pack_dir) / AUTHORITY
    return (path.read_text(encoding="utf-8").strip(), f"the pack's {AUTHORITY}") if path.exists() else (None, "")


def problems(pack_dir: Path) -> list[str]:
    """Why the pack is not the approved one; empty if it is."""
    pack_dir = Path(pack_dir)
    path = pack_dir / MANIFEST
    if not path.exists():
        return [f"the pack has no signed manifest ({MANIFEST})"]
    manifest = json.loads(path.read_text(encoding="utf-8"))
    public, _ = authority(pack_dir)
    if public is None:
        return ["no rule authority key is configured (GCA_RULES_AUTHORITY) or in the pack"]
    found = []
    try:
        signed = verify(manifest.get("signature", ""), public)
    except A2AError as exc:
        return [f"the manifest's signature is not the rule authority's: {exc}"]
    if signed != {key: value for key, value in manifest.items() if key != "signature"}:
        found.append("the manifest was edited after it was signed")
    if signed.get("proposed_by") == (signed.get("approved_by") or {}).get("id"):
        found.append("one person both proposed and approved the change")
    approved, now = signed.get("files", {}), _hashes(pack_dir)
    for name in sorted(set(approved) | set(now)):
        if name not in now:
            found.append(f"{name} was approved but is no longer read")
        elif name not in approved:
            found.append(f"{name} is read but was never approved")
        elif approved[name] != now[name]:
            found.append(f"{name} changed after it was approved")
    return found


def manifest_digest(pack_dir: Path) -> str:
    return digest(Path(pack_dir) / MANIFEST)


def check(pack_dir: Path) -> dict[str, Any] | None:
    """The approved manifest, if the pack is intact. Otherwise raise RulePackRejected, or only warn when
    GCA_RULES_INTEGRITY=warn (None is returned then)."""
    found = problems(pack_dir)
    if not found:
        return json.loads((Path(pack_dir) / MANIFEST).read_text(encoding="utf-8"))
    message = "The scenario pack is not the approved one: " + "; ".join(found)
    if os.environ.get("GCA_RULES_INTEGRITY", "enforce").lower() == "warn":
        import warnings

        warnings.warn(message, stacklevel=2)
        return None
    raise RulePackRejected(message)


@dataclass(frozen=True)
class Dated(Generic[T]):
    """The versions of one rule file, each in force from its date, oldest first."""

    versions: tuple[tuple[date, T], ...]

    def at(self, day: date | None) -> T:
        """The version in force on `day`: the latest that took effect on or before it. Without a day, the newest."""
        if day is None:
            return self.versions[-1][1]
        chosen = self.versions[0][1]
        for start, version in self.versions:
            if start <= day:
                chosen = version
        return chosen

    @property
    def current(self) -> T:
        return self.versions[-1][1]


def dated(pack_dir: Path, name: str, load: Callable[[Path], T]) -> Dated[T]:
    """Load a rule file and the earlier versions it lists, keyed by the day each takes effect."""
    path = Path(pack_dir) / name
    files = [path, *(Path(pack_dir) / earlier for earlier in
                     (yaml.safe_load(path.read_text(encoding="utf-8")) or {}).get("history") or [])]
    versions = []
    for file in files:
        start = (yaml.safe_load(file.read_text(encoding="utf-8")) or {}).get("effective_from")
        versions.append((date.fromisoformat(str(start)) if start else EARLIEST, load(file)))
    starts = [start for start, _ in versions]
    if len(set(starts)) != len(starts):
        raise RulePackRejected(f"Two versions of {name} take effect on the same day")
    return Dated(tuple(sorted(versions, key=lambda version: version[0])))
