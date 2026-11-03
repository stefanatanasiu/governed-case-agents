"""Autonomy policy (ADR-003): action classes, ceilings, earned-autonomy modes and the decision function.

Three of the seven enforcement layers live here:
- layer 1, capability absence: no level permits DECIDE, and a manifest that declares a DECIDE tool fails to load;
- layer 2, ceilings in code: each agent's ceiling comes from scenario code, and manifests cannot exceed it;
- layer 4, the policy decision itself, evaluated for every tool call by the middleware.
"""

from __future__ import annotations

import hashlib
from collections.abc import Mapping
from dataclasses import dataclass, field, replace
from enum import IntEnum, StrEnum
from pathlib import Path
from typing import Any

import yaml


class ActionClass(StrEnum):
    READ = "READ"
    TRANSFORM = "TRANSFORM"
    DRAFT = "DRAFT"
    PROPOSE = "PROPOSE"
    ACT = "ACT"
    DECIDE = "DECIDE"


class Level(IntEnum):
    L1 = 1
    L2 = 2
    L3 = 3


_L1 = frozenset({ActionClass.READ, ActionClass.TRANSFORM, ActionClass.DRAFT})
LEVEL_CLASSES: Mapping[Level, frozenset[ActionClass]] = {
    Level.L1: _L1,
    Level.L2: _L1 | {ActionClass.PROPOSE},
    Level.L3: _L1 | {ActionClass.PROPOSE, ActionClass.ACT},
}
NO_EFFECT_CLASSES = _L1


class Mode(StrEnum):
    SHADOW = "shadow"
    PRE_APPROVAL = "pre_approval"
    POST_REVIEW = "post_review"
    SUSPENDED = "suspended"


class Outcome(StrEnum):
    ALLOW = "allow"
    ALLOW_WITH_POST_REVIEW = "allow_with_post_review"
    REQUIRE_APPROVAL = "require_approval"
    SHADOW = "shadow"
    DENY = "deny"


class PolicyError(ValueError):
    """An agent manifest or policy file is invalid. Raised at start-up and in CI."""


@dataclass(frozen=True)
class ToolSpec:
    name: str
    action_class: ActionClass


@dataclass(frozen=True)
class AgentManifest:
    agent_id: str
    ceiling: Level
    tools: Mapping[str, ToolSpec]


@dataclass(frozen=True)
class AgentPolicy:
    mode: Mode
    approver_role: str | None = None
    bounds: Mapping[str, Mapping[str, frozenset[str]]] = field(default_factory=dict)


@dataclass(frozen=True)
class PolicyRequest:
    agent_id: str
    tool: str
    bound_case_id: str | None
    arguments: Mapping[str, Any]


@dataclass(frozen=True)
class PolicyDecision:
    outcome: Outcome
    reason: str
    policy_version: str
    action_class: ActionClass | None = None
    mode: Mode | None = None
    approver_role: str | None = None


class PolicyEngine:
    def __init__(
        self,
        manifests: Mapping[str, AgentManifest],
        policies: Mapping[str, AgentPolicy],
        version: str,
        *,
        validate: bool = True,
    ) -> None:
        self.manifests = dict(manifests)
        self.policies = dict(policies)
        self.version = version
        if validate:
            self._validate()

    @classmethod
    def from_files(cls, agents_path: Path, policy_path: Path, ceilings: Mapping[str, Level]) -> PolicyEngine:
        agents_raw = agents_path.read_bytes()
        policy_raw = policy_path.read_bytes()
        agents_doc = yaml.safe_load(agents_raw) or {}
        policy_doc = yaml.safe_load(policy_raw) or {}

        manifests: dict[str, AgentManifest] = {}
        for agent_id, spec in (agents_doc.get("agents") or {}).items():
            if agent_id not in ceilings:
                raise PolicyError(f"Agent '{agent_id}' has no ceiling in scenario code")
            tools = {
                name: ToolSpec(name, _parse_class(agent_id, name, tool.get("class")))
                for name, tool in (spec.get("tools") or {}).items()
            }
            manifests[agent_id] = AgentManifest(agent_id, ceilings[agent_id], tools)

        policies: dict[str, AgentPolicy] = {}
        for agent_id, spec in (policy_doc.get("agents") or {}).items():
            bounds = {
                tool: {arg: frozenset(map(str, values)) for arg, values in args.items()}
                for tool, args in (spec.get("bounds") or {}).items()
            }
            try:
                mode = Mode(spec.get("mode", policy_doc.get("default_mode", Mode.PRE_APPROVAL.value)))
            except ValueError as exc:
                raise PolicyError(f"Agent '{agent_id}': unknown mode {spec.get('mode')!r}") from exc
            policies[agent_id] = AgentPolicy(mode, spec.get("approver_role"), bounds)

        digest = hashlib.sha256(agents_raw + b"\n" + policy_raw).hexdigest()[:12]
        version = f"{policy_doc.get('version', 'unversioned')}+{digest}"
        return cls(manifests, policies, version)

    def _validate(self) -> None:
        for manifest in self.manifests.values():
            allowed = LEVEL_CLASSES[manifest.ceiling]
            for tool in manifest.tools.values():
                if tool.action_class is ActionClass.DECIDE:
                    raise PolicyError(f"{manifest.agent_id}.{tool.name}: no agent may hold a DECIDE tool")
                if tool.action_class not in allowed:
                    raise PolicyError(
                        f"{manifest.agent_id}.{tool.name}: {tool.action_class.value} exceeds ceiling "
                        f"L{manifest.ceiling.value}"
                    )
            if manifest.agent_id not in self.policies:
                raise PolicyError(f"Agent '{manifest.agent_id}' has a manifest but no policy entry")
        for agent_id, policy in self.policies.items():
            manifest = self.manifests.get(agent_id)
            if manifest is None:
                raise PolicyError(f"Policy names unknown agent '{agent_id}'")
            for tool in policy.bounds:
                if tool not in manifest.tools:
                    raise PolicyError(f"{agent_id}: bounds for unknown tool '{tool}'")

    def mode_for(self, agent_id: str) -> Mode:
        return self.policies[agent_id].mode

    def with_mode(self, agent_id: str, mode: Mode) -> PolicyEngine:
        """Return an engine with one agent's mode changed. The version records the override."""
        policies = dict(self.policies)
        policies[agent_id] = replace(policies[agent_id], mode=mode)
        return PolicyEngine(self.manifests, policies, f"{self.version}|{agent_id}={mode.value}")

    def with_modes(self, modes: Mapping[str, Mode], label: str) -> PolicyEngine:
        """Return an engine with the modes a governance decision set. The version gains `label`, such as gov-3."""
        policies = dict(self.policies)
        for agent_id, mode in modes.items():
            if agent_id not in policies:
                raise PolicyError(f"Governance names unknown agent '{agent_id}'")
            policies[agent_id] = replace(policies[agent_id], mode=mode)
        return PolicyEngine(self.manifests, policies, f"{self.version}|{label}")

    def evaluate(self, request: PolicyRequest) -> PolicyDecision:
        def decide(outcome: Outcome, reason: str, cls: ActionClass | None = None, mode: Mode | None = None,
                   role: str | None = None) -> PolicyDecision:
            return PolicyDecision(outcome, reason, self.version, cls, mode, role)

        manifest = self.manifests.get(request.agent_id)
        policy = self.policies.get(request.agent_id)
        if manifest is None or policy is None:
            return decide(Outcome.DENY, "unknown agent")
        spec = manifest.tools.get(request.tool)
        if spec is None:
            return decide(Outcome.DENY, f"tool '{request.tool}' is not in the agent's allow-list")
        cls = spec.action_class
        if cls is ActionClass.DECIDE:
            return decide(Outcome.DENY, "judicial decisions are reserved to humans", cls)
        if cls not in LEVEL_CLASSES[manifest.ceiling]:
            return decide(Outcome.DENY, f"{cls.value} is above the agent's ceiling", cls)
        if not request.bound_case_id:
            return decide(Outcome.DENY, "no case is bound to this call", cls)
        target = request.arguments.get("case_id")
        if target is not None and str(target) != request.bound_case_id:
            return decide(Outcome.DENY, "outside the case scope", cls)
        mode = policy.mode
        if mode is Mode.SUSPENDED:
            return decide(Outcome.DENY, "agent suspended: matter goes to human handling", cls, mode)
        for arg, allowed in policy.bounds.get(request.tool, {}).items():
            value = request.arguments.get(arg)
            values = [value] if isinstance(value, str) else list(value or [])
            if not values or any(str(v) not in allowed for v in values):
                return decide(Outcome.DENY, f"'{arg}' is outside the rule bounds", cls, mode)
        if cls in NO_EFFECT_CLASSES:
            return decide(Outcome.ALLOW, "no external effect", cls, mode)
        if mode is Mode.SHADOW:
            return decide(Outcome.SHADOW, "shadow mode: recorded for comparison, not executed", cls, mode)
        if mode is Mode.PRE_APPROVAL:
            return decide(Outcome.REQUIRE_APPROVAL, "pre-approval mode: a human must approve", cls, mode,
                          policy.approver_role)
        return decide(Outcome.ALLOW_WITH_POST_REVIEW, "post-review mode: executes, then a human reviews", cls,
                      mode, policy.approver_role)


def _parse_class(agent_id: str, tool: str, value: Any) -> ActionClass:
    try:
        return ActionClass(str(value))
    except ValueError as exc:
        raise PolicyError(f"{agent_id}.{tool}: unknown action class {value!r}") from exc
