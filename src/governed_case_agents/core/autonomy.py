"""Earned autonomy (ADR-003, WP-08): evidence, automatic demotion, and promotion only with a recorded approval.

Each time a person judges an agent's work (approves or changes its proposal, reviews what it did, or checks a matter
themselves), the scenario records an outcome here: whether the person agreed, and, if not, what kind of error it was.
Out-of-policy calls the middleware blocked are recorded too. After each record, the monitor looks at the evidence
since the agent's last change of mode:
- demotion is automatic: a critical error, drift (agreement over a full window below the threshold) or repeated
  denials moves the agent one step down the ladder at once, with no human action;
- promotion is never automatic: when the evidence meets every condition, the monitor proposes it, and only the
  governance role's recorded approval applies it.

Every change makes a new policy version, `<policy version>|gov-<n>`, which later audit events carry, and is written to
a hash-chained governance trail. The policy file stays the baseline; the changes are applied on top of it whenever a
runtime is built. A probability or a metric can only ever lower autonomy on its own.
"""

from __future__ import annotations

import json
import threading
import uuid
from collections.abc import Callable, Iterable, Mapping
from dataclasses import asdict, dataclass
from datetime import UTC, datetime
from pathlib import Path
from statistics import mean
from typing import Any

import yaml

from . import statefs
from .audit import AuditLog
from .policy import Mode, PolicyEngine
from .staging import CURRENT

MONITOR = {"kind": "system", "id": "autonomy_monitor", "role": "autonomy monitor"}
TRAIL = "governance"
JUDGED, DENIED = "judged", "denied"
_lock = threading.Lock()


@dataclass(frozen=True)
class AgentRules:
    highest: Mode
    min_outcomes: int
    min_precision: float
    max_critical: int
    critical: frozenset[str]
    window: int
    drift_precision: float
    denials: int


@dataclass(frozen=True)
class AutonomyRules:
    version: str
    governance_role: str
    ladder: tuple[Mode, ...]
    agents: Mapping[str, AgentRules]
    profile: str = "production"

    @classmethod
    def from_yaml(cls, path: Path, profile: str | None = None) -> AutonomyRules:
        doc = yaml.safe_load(Path(path).read_text(encoding="utf-8"))
        profile = profile or "production"
        profiles = doc.get("profiles") or {}
        if profile != "production" and profile not in profiles:
            raise ValueError(f"Unknown autonomy profile '{profile}'. Choose production or one of {sorted(profiles)}")
        overrides = profiles.get(profile, {})
        ladder = tuple(Mode(mode) for mode in doc["ladder"])
        if Mode.SUSPENDED in ladder:
            raise ValueError("Suspension is a person's decision, so it cannot be on the demotion ladder")
        agents = {}
        for agent_id, spec in doc["agents"].items():
            override = overrides.get(agent_id) or {}
            promotion = {**spec["promotion"], **(override.get("promotion") or {})}
            demotion = {**spec["demotion"], **(override.get("demotion") or {})}
            highest = Mode(spec["highest"])
            if highest not in ladder:
                raise ValueError(f"{agent_id}: the highest mode must be on the ladder")
            agents[agent_id] = AgentRules(
                highest, int(promotion["min_outcomes"]), float(promotion["min_precision"]),
                int(promotion["max_critical"]), frozenset(demotion["critical"]), int(demotion["window"]),
                float(demotion["min_precision"]), int(demotion["denials"]))
        return cls(doc["version"], doc["governance_role"], ladder, agents, profile)


@dataclass(frozen=True)
class Evidence:
    """What people found about an agent's work since its last change of mode."""

    agent_id: str
    mode: str
    outcomes: int
    agreed: int
    critical: int
    denials: int
    window: int
    window_precision: float | None  # over the last `window` outcomes, once there are that many
    mean_confidence: float | None

    @property
    def precision(self) -> float | None:
        return self.agreed / self.outcomes if self.outcomes else None

    def describe(self) -> str:
        if not self.outcomes:
            return f"no outcomes yet, {self.denials} denial(s)"
        return (f"{self.agreed} of {self.outcomes} proposals agreed with ({self.precision:.0%}), "
                f"{self.critical} critical error(s), {self.denials} denial(s)")


class Governance:
    """The governance store for one deployment: outcomes, proposals and changes, each an append-only file."""

    def __init__(self, state_dir: Path, rules: AutonomyRules, base: PolicyEngine, *,
                 clock: Callable[[], datetime] | None = None) -> None:
        self.dir = Path(state_dir) / "governance"
        statefs.mkdir(self.dir)
        self.rules = rules
        self.base = base  # the policy file's engine: governance applies its changes on top
        self.base_version = base.version
        self.clock = clock or (lambda: datetime.now(UTC))
        self.audit = AuditLog(self.dir / "audit", clock=self.clock)

    def _read(self, name: str) -> list[dict[str, Any]]:
        try:
            text = statefs.read_text(self.dir / f"{name}.jsonl")
        except FileNotFoundError:
            return []
        return [json.loads(line) for line in text.splitlines() if line.strip()]

    def _append(self, name: str, entry: Mapping[str, Any]) -> None:
        statefs.append_text(self.dir / f"{name}.jsonl", json.dumps(entry, ensure_ascii=False) + "\n")

    def _rewrite(self, name: str, entries: Iterable[Mapping[str, Any]]) -> None:
        statefs.write_text(self.dir / f"{name}.jsonl",
                           "".join(json.dumps(e, ensure_ascii=False) + "\n" for e in entries))

    def changes(self) -> list[dict[str, Any]]:
        return self._read("changes")

    def proposals(self, *, status: str | None = None) -> list[dict[str, Any]]:
        return [p for p in self._read("proposals") if status is None or p["status"] == status]

    def outcomes(self) -> list[dict[str, Any]]:
        """Every outcome so far; inside a run, with the run's own, not yet committed, after them."""
        run = CURRENT.get()
        return self._read("outcomes") + (list(run.outcomes) if run is not None else [])

    def version(self) -> str:
        """The policy version the changes so far produce."""
        changes = self.changes()
        return f"{self.base_version}|gov-{len(changes)}" if changes else self.base_version

    def apply(self, engine: PolicyEngine | None = None) -> PolicyEngine:
        """The policy as governed: the file's modes with every recorded change on top."""
        engine = engine or self.base
        changes = self.changes()
        if not changes:
            return engine
        modes = {change["agent_id"]: Mode(change["to"]) for change in changes}
        return engine.with_modes(modes, f"gov-{len(changes)}")

    def mode(self, agent_id: str) -> Mode:
        """The agent's governed mode, whatever a single run overrides."""
        return self.apply().mode_for(agent_id)

    def record(self, *, agent_id: str, case_id: str, kind: str, mode: Mode, policy_version: str,
               agreed: bool | None = None, error: str | None = None, basis: str = "", confidence: float | None = None,
               count: int = 1) -> dict[str, Any]:
        """Record an outcome. Inside a run of the case it is written when the run commits (core/runs.py), so a run
        that is refused, or dies and is delivered again, never counts its evidence twice."""
        entry = {"id": uuid.uuid4().hex[:12], "at": self.clock().isoformat(), "agent_id": agent_id,
                 "case_id": case_id, "kind": kind, "agreed": agreed, "error": error, "basis": basis,
                 "confidence": confidence, "count": count, "mode": mode.value, "policy_version": policy_version}
        run = CURRENT.get()
        if run is not None and run.case_id == case_id:
            run.outcomes.append(entry)
            return entry
        with _lock:
            self._append("outcomes", entry)
        return entry

    def write_outcomes(self, entries: Iterable[Mapping[str, Any]]) -> None:
        """Write a committed run's outcomes. Writing them again adds nothing."""
        with _lock:
            present = {outcome["id"] for outcome in self._read("outcomes")}
            for entry in entries:
                if entry["id"] not in present:
                    self._append("outcomes", entry)

    def evidence(self, agent_id: str, mode: Mode) -> Evidence:
        rules = self.rules.agents[agent_id]
        changes = [change for change in self.changes() if change["agent_id"] == agent_id]
        start = changes[-1]["outcomes_before"] if changes else 0
        items = [item for item in self.outcomes()[start:] if item["agent_id"] == agent_id]
        judged = [item for item in items if item["kind"] == JUDGED]
        window = judged[-rules.window:] if len(judged) >= rules.window else []
        confidences = [item["confidence"] for item in judged if item.get("confidence") is not None]
        return Evidence(
            agent_id, mode.value, len(judged), sum(bool(item["agreed"]) for item in judged),
            sum(item.get("error") in rules.critical for item in judged),
            sum(item.get("count", 1) for item in items if item["kind"] == DENIED), rules.window,
            sum(bool(item["agreed"]) for item in window) / len(window) if window else None,
            mean(confidences) if confidences else None)

    def monitor(self, agent_id: str) -> dict[str, Any] | None:
        """Demote at once if the evidence calls for it; otherwise propose a promotion it supports. Never promotes."""
        rules = self.rules.agents.get(agent_id)
        mode = self.mode(agent_id)
        if rules is None or mode not in self.rules.ladder:
            return None  # an agent without earned autonomy, or a suspended one, which only a person reinstates
        evidence = self.evidence(agent_id, mode)
        step = self.rules.ladder.index(mode)
        reason = None
        if evidence.critical:
            reason = f"{evidence.critical} critical error(s)"
        elif evidence.window_precision is not None and evidence.window_precision < rules.drift_precision:
            reason = (f"drift: people agreed with {evidence.window_precision:.0%} of the last {rules.window} "
                      f"proposals, below {rules.drift_precision:.0%}")
        elif evidence.denials >= rules.denials:
            reason = f"{evidence.denials} out-of-policy calls were blocked"
        if reason is not None:
            if step == 0:
                return None
            return self._change(agent_id, mode, self.rules.ladder[step - 1], "demotion", reason, evidence, MONITOR)
        if mode is rules.highest or any(p["agent_id"] == agent_id for p in self.proposals(status="pending")):
            return None
        if (evidence.outcomes >= rules.min_outcomes and (evidence.precision or 0) >= rules.min_precision
                and evidence.critical <= rules.max_critical):
            return self._propose(agent_id, mode, self.rules.ladder[step + 1], evidence)
        return None

    def _propose(self, agent_id: str, current: Mode, target: Mode, evidence: Evidence) -> dict[str, Any]:
        proposal = {"proposal_id": f"promo-{uuid.uuid4().hex[:10]}", "at": self.clock().isoformat(),
                    "agent_id": agent_id, "from": current.value, "to": target.value, "status": "pending",
                    "evidence": asdict(evidence), "rules_version": self.rules.version, "profile": self.rules.profile}
        with _lock:
            self._append("proposals", proposal)
        self.audit.append(TRAIL, "autonomy.proposed", actor=MONITOR, decision="proposed",
                          versions={"policy_version": self.version(), "rules_version": self.rules.version},
                          summary=f"The monitor proposed promoting {agent_id} from {current.value} to "
                                  f"{target.value}: {evidence.describe()}. A {self.rules.governance_role} decides.",
                          details={"proposal_id": proposal["proposal_id"], "agent_id": agent_id,
                                   "from": current.value, "to": target.value, "evidence": asdict(evidence)})
        return {"action": "proposal", **proposal}

    def _change(self, agent_id: str, current: Mode, target: Mode, kind: str, reason: str,
                evidence: Evidence | Mapping[str, Any], actor: Mapping[str, str],
                approver: Mapping[str, str] | None = None) -> dict[str, Any]:
        with _lock:
            number = len(self.changes()) + 1
            change = {"version": number, "policy_version": f"{self.base_version}|gov-{number}",
                      "at": self.clock().isoformat(), "agent_id": agent_id, "from": current.value,
                      "to": target.value, "kind": kind, "reason": reason, "by": dict(actor),
                      "approved_by": dict(approver) if approver else None, "rules_version": self.rules.version,
                      "evidence": asdict(evidence) if isinstance(evidence, Evidence) else dict(evidence),
                      "outcomes_before": len(self.outcomes())}
            self._append("changes", change)
            # A change starts the evidence afresh, so a pending promotion no longer rests on current evidence.
            self._rewrite("proposals", [{**p, "status": "withdrawn", "decided_at": change["at"]}
                                        if p["status"] == "pending" and p["agent_id"] == agent_id else p
                                        for p in self._read("proposals")])
        self.audit.append(TRAIL, f"autonomy.{kind}", actor=actor, approver=approver, decision=target.value,
                          versions={"policy_version": change["policy_version"], "rules_version": self.rules.version},
                          summary=f"{agent_id} moved from {current.value} to {target.value} ({kind}): {reason}.",
                          details={key: change[key] for key in ("version", "agent_id", "from", "to", "kind",
                                                                "reason", "evidence")})
        return {"action": "change", **change}

    def _person(self, by: str, role: str, what: str) -> dict[str, str]:
        if role != self.rules.governance_role:
            raise PermissionError(f"Only the {self.rules.governance_role.replace('_', ' ')} role can {what}")
        return {"kind": "human", "id": by, "role": role}

    def approve(self, proposal_id: str, *, by: str, role: str) -> dict[str, Any]:
        """Apply a pending promotion. Only the governance role can; the approval is recorded with the change."""
        human = self._person(by, role, "approve a promotion")
        proposal = next((p for p in self.proposals(status="pending") if p["proposal_id"] == proposal_id), None)
        if proposal is None:
            raise ValueError(f"No pending promotion {proposal_id}")
        current = self.mode(proposal["agent_id"])
        if current.value != proposal["from"]:
            raise ValueError(f"{proposal['agent_id']} is now in {current.value}, not {proposal['from']}")
        change = self._change(proposal["agent_id"], current, Mode(proposal["to"]), "promotion",
                              f"approved by {by}, on the evidence proposed at {proposal['at'][:16]}",
                              proposal["evidence"], human, human)
        with _lock:
            self._rewrite("proposals", [{**p, "status": "approved", "decided_by": human, "decided_at": change["at"],
                                         "change": change["version"]} if p["proposal_id"] == proposal_id else p
                                        for p in self._read("proposals")])
        return change

    def decline(self, proposal_id: str, *, by: str, role: str, note: str = "") -> dict[str, Any]:
        human = self._person(by, role, "decline a promotion")
        proposals = self._read("proposals")
        proposal = next((p for p in proposals if p["proposal_id"] == proposal_id and p["status"] == "pending"), None)
        if proposal is None:
            raise ValueError(f"No pending promotion {proposal_id}")
        declined = {**proposal, "status": "declined", "decided_by": human, "decided_at": self.clock().isoformat(),
                    "note": note}
        with _lock:
            self._rewrite("proposals", [declined if p["proposal_id"] == proposal_id else p for p in proposals])
        self.audit.append(TRAIL, "autonomy.declined", actor=human, approver=human, decision="declined",
                          versions={"policy_version": self.version(), "rules_version": self.rules.version},
                          summary=f"A {role.replace('_', ' ')} declined promoting {proposal['agent_id']} to "
                                  f"{proposal['to']}{': ' + note if note else ''}.",
                          details={"proposal_id": proposal_id, "agent_id": proposal["agent_id"]})
        return declined

    def suspend(self, agent_id: str, *, by: str, role: str, reason: str) -> dict[str, Any]:
        """The stop button: the agent's actions are blocked and its matters go to people (AI Act Art. 14(4)(e))."""
        human = self._person(by, role, "suspend an agent")
        current = self.mode(agent_id)
        if current is Mode.SUSPENDED:
            raise ValueError(f"{agent_id} is already suspended")
        return self._change(agent_id, current, Mode.SUSPENDED, "suspension", reason or "stopped by a person",
                            self.evidence(agent_id, current) if agent_id in self.rules.agents else {}, human, human)

    def reinstate(self, agent_id: str, *, by: str, role: str) -> dict[str, Any]:
        """Lift a suspension, back to the mode the agent had before it, and never higher."""
        human = self._person(by, role, "reinstate an agent")
        if self.mode(agent_id) is not Mode.SUSPENDED:
            raise ValueError(f"{agent_id} is not suspended")
        before = next((Mode(c["from"]) for c in reversed(self.changes())
                       if c["agent_id"] == agent_id and c["to"] == Mode.SUSPENDED.value), Mode.PRE_APPROVAL)
        return self._change(agent_id, Mode.SUSPENDED, before, "reinstatement", "reinstated by a person", {}, human,
                            human)
