"""Policy enforcement point for agent tool calls (ADR-003, layer 4, plus layer 7 detection).

The middleware runs before every tool call an agent makes. It asks the policy engine for a decision and
records the decision, with the policy version, in the case's audit trail. Then:
- allow: the tool runs;
- allow with post-review: the tool runs and a review task goes to the approver role;
- require approval or shadow: the tool does not run; the call is stored as a proposal for a human;
- deny: the tool does not run; the attempt is recorded as a security event.

The case the agent works on is bound by the supervisor through `function_invocation_kwargs`, never taken from
the model, so a manipulated model cannot widen its own scope.
"""

from __future__ import annotations

import json
from collections.abc import Awaitable, Callable, Mapping
from typing import Any

from agent_framework import FunctionInvocationContext, FunctionMiddleware

from .audit import AuditLog
from .policy import Outcome, PolicyEngine, PolicyRequest
from .store import CaseStore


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
    ) -> None:
        self.engine = engine
        self.audit = audit
        self.store = store
        self.agent_id = agent_id
        self.versions = dict(versions)
        self.denials: dict[str, int] = {}

    async def process(self, context: FunctionInvocationContext, call_next: Callable[[], Awaitable[None]]) -> None:
        case_id = context.kwargs.get("case_id")
        tool = context.function.name
        args = _as_dict(context.arguments)
        decision = self.engine.evaluate(PolicyRequest(self.agent_id, tool, case_id, args))
        log_case = case_id or "unbound"
        actor = {"kind": "agent", "id": self.agent_id, "role": self.agent_id}
        versions = {**self.versions, "policy_version": decision.policy_version}
        action_class = decision.action_class.value if decision.action_class else None
        self.audit.append(log_case, "policy.decision", actor=actor, summary=decision.reason, action_class=action_class,
                          decision=decision.outcome.value, inputs={"tool": tool, "arguments": args},
                          versions=versions, details={"tool": tool})

        if decision.outcome in (Outcome.ALLOW, Outcome.ALLOW_WITH_POST_REVIEW):
            await call_next()
            self.audit.append(log_case, "tool.call", actor=actor, summary=f"{tool} executed", action_class=action_class,
                              inputs=args, outputs=context.result, versions=versions, details={"tool": tool})
            if decision.outcome is Outcome.ALLOW_WITH_POST_REVIEW:
                self.store.add_review_task(log_case, role=decision.approver_role or "supervisor",
                                           subject=f"Review {tool} executed by {self.agent_id}", reference=tool)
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
