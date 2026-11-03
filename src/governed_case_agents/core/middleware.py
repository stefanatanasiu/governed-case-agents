"""Policy enforcement point for agent tool calls (ADR-003, layer 4, plus layer 7 detection).

The middleware runs before every tool call an agent makes. It asks the policy engine for a decision and
records the decision, with the policy version, in the case's audit trail. Then:
- allow: the tool runs;
- allow with post-review: the tool runs and a review task goes to the approver role;
- require approval or shadow: the tool does not run; the call is stored as a proposal for a human;
- deny: the tool does not run; the attempt is recorded as a security event.

A scenario can add a per-case confidence hook (ADR-013). It is asked only when the policy allows an action with
post-review: below its threshold, or with no confidence at all, the action becomes a proposal that a human approves
first. The hook can only withhold autonomy; it never turns any other outcome into an allow.

The case the agent works on is bound by the supervisor through `function_invocation_kwargs`, never taken from
the model, so a manipulated model cannot widen its own scope.
"""

from __future__ import annotations

import json
from collections.abc import Awaitable, Callable, Mapping
from dataclasses import dataclass, replace
from typing import Any

from agent_framework import FunctionInvocationContext, FunctionMiddleware

from .audit import AuditLog
from .policy import Outcome, PolicyEngine, PolicyRequest
from .store import CaseStore


@dataclass(frozen=True)
class Confidence:
    """A calibrated per-case confidence that an action is right, and the threshold it must reach to run unapproved."""

    value: float | None
    threshold: float

    @property
    def sufficient(self) -> bool:
        return self.value is not None and self.value >= self.threshold

    def describe(self) -> str:
        if self.value is None:
            return "no per-case confidence is available"
        return f"the per-case confidence ({self.value:.2%}) is below {self.threshold:.0%}"


ConfidenceHook = Callable[[str, Mapping[str, Any]], Confidence]
# A scenario's check on one tool's arguments, from case data the static policy cannot hold (for example, that a slot
# is the one the solver resolved). It returns the reason to deny, or None. It can only ever deny.
Validator = Callable[[str, Mapping[str, Any]], str | None]


def _as_dict(arguments: Any) -> dict[str, Any]:
    if hasattr(arguments, "model_dump"):
        return arguments.model_dump()
    return dict(arguments or {})


class PolicyEnforcementMiddleware(FunctionMiddleware):
    def __init__(
        self,
        *,
        engine: PolicyEngine,
        audit: AuditLog,
        store: CaseStore,
        agent_id: str,
        versions: Mapping[str, str],
        confidence: ConfidenceHook | None = None,
        validators: Mapping[str, Validator] | None = None,
    ) -> None:
        self.engine = engine
        self.audit = audit
        self.store = store
        self.agent_id = agent_id
        self.versions = dict(versions)
        self.confidence = confidence
        self.validators = dict(validators or {})
        self.denials: dict[str, int] = {}

    async def process(self, context: FunctionInvocationContext, call_next: Callable[[], Awaitable[None]]) -> None:
        case_id = context.kwargs.get("case_id")
        tool = context.function.name
        args = _as_dict(context.arguments)
        decision = self.engine.evaluate(PolicyRequest(self.agent_id, tool, case_id, args))
        if decision.outcome is not Outcome.DENY and tool in self.validators and case_id:
            refusal = self.validators[tool](case_id, args)
            if refusal:
                decision = replace(decision, outcome=Outcome.DENY, reason=refusal)
        confidence = None
        if decision.outcome is Outcome.ALLOW_WITH_POST_REVIEW and self.confidence is not None:
            confidence = self.confidence(tool, args)
            if not confidence.sufficient:
                decision = replace(decision, outcome=Outcome.REQUIRE_APPROVAL,
                                   reason=f"post-review mode, but {confidence.describe()}: a human approves first")
        log_case = case_id or "unbound"
        actor = {"kind": "agent", "id": self.agent_id, "role": self.agent_id}
        versions = {**self.versions, "policy_version": decision.policy_version}
        action_class = decision.action_class.value if decision.action_class else None
        details: dict[str, Any] = {"tool": tool}
        if confidence is not None:
            details["confidence"] = {"value": confidence.value, "threshold": confidence.threshold}
        self.audit.append(log_case, "policy.decision", actor=actor, summary=decision.reason, action_class=action_class,
                          decision=decision.outcome.value, inputs={"tool": tool, "arguments": args},
                          versions=versions, details=details)

        if decision.outcome in (Outcome.ALLOW, Outcome.ALLOW_WITH_POST_REVIEW):
            await call_next()
            self.audit.append(log_case, "tool.call", actor=actor, summary=f"{tool} executed", action_class=action_class,
                              inputs=args, outputs=context.result, versions=versions, details={"tool": tool})
            if decision.outcome is Outcome.ALLOW_WITH_POST_REVIEW:
                self.store.add_review_task(log_case, role=decision.approver_role or "supervisor",
                                           subject=f"Review {tool} executed by {self.agent_id}", reference=tool,
                                           confidence=confidence.value if confidence else None)
            return

        if decision.outcome in (Outcome.REQUIRE_APPROVAL, Outcome.SHADOW):
            status = "pending_approval" if decision.outcome is Outcome.REQUIRE_APPROVAL else "shadow"
            proposal_id = self.store.add_proposal(log_case, agent_id=self.agent_id, tool=tool, arguments=args,
                                                  status=status, approver_role=decision.approver_role)
            self.audit.append(log_case, "proposal.recorded", actor=actor,
                              summary=f"{tool} recorded as a proposal ({status})", action_class=action_class,
                              inputs=args, decision=decision.outcome.value, versions=versions,
                              details={"tool": tool, "proposal_id": proposal_id})
            context.result = json.dumps({"status": status, "proposal_id": proposal_id,
                                         "approver_role": decision.approver_role, "executed": False})
            return

        self.denials[log_case] = self.denials.get(log_case, 0) + 1
        self.audit.append(log_case, "security.denied", actor=actor, summary=f"{tool} denied: {decision.reason}",
                          action_class=action_class, inputs={"tool": tool, "arguments": args}, decision="deny",
                          versions=versions,
                          details={"tool": tool, "reason": decision.reason, "denials": self.denials[log_case]})
        context.result = json.dumps({"status": "denied", "reason": decision.reason, "executed": False})
