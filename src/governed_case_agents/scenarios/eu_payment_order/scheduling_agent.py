"""The Scheduling agent (ceiling L3; ADR-005): it proposes the booking the solver resolved, and explains it.

The solver computes every slot and resolves the parties' answers; the agent never chooses one. It reads the scheduling
state, calls book_hearing for the resolved slot, and writes a short explanation for the parties and the registrar. A
validator in the policy middleware denies a booking of any other slot, and in pre-approval mode the registrar approves
the booking before it takes effect.
"""

from __future__ import annotations

import json
import re
from collections.abc import Callable, Mapping
from typing import TYPE_CHECKING, Any

from agent_framework import Agent, tool
from pydantic import BaseModel

from ...core.middleware import PolicyEnforcementMiddleware, Validator

if TYPE_CHECKING:
    from .runtime import Runtime

AGENT_ID = "scheduling"
PROMPT_VERSION = "scheduling-0.2.0"
AGENT_ACTOR = {"kind": "agent", "id": AGENT_ID, "role": "scheduling"}
TASK = "Propose the hearing booking"

INSTRUCTIONS = """\
You are the Scheduling agent of a Lithuanian district court. A constraint solver chose the slots offered to the
parties and resolved their answers. You never choose a slot yourself.

Procedure:
1. Call get_scheduling_state for the case you were given.
2. If the state has a resolved slot, call book_hearing once with exactly that slot_id.
3. Answer with one JSON object and nothing else:
   {"case_id": "...", "slot_id": "...", "explanation": "..."}
   The explanation is two or three plain sentences for the parties and the registrar, from the facts in the state:
   which slot, why it suits every party, and in which round it was agreed.

Rules:
- The state holds only the offer, the parties' structured answers and the solver's resolution. Never reveal anything
  about judges, calendars or other cases.
- Work only on the case you were given.
"""


class SchedulingAnswer(BaseModel):
    case_id: str
    slot_id: str
    explanation: str


def state_facts(record: Mapping[str, Any]) -> dict[str, Any]:
    """The latest round as the agent may see it: the offer, the structured answers and the solver's resolution.

    The parties' free text is left out. The message gate screened it for the registrar, and the explanation the
    agent writes goes into the notice to both parties, so no party's words may steer it.
    """
    rounds = record.get("hearing_rounds") or []
    if not rounds:
        return {"error": "no hearing has been offered for this case"}
    latest = rounds[-1]
    return {"round": latest["round"], "offered": latest["offer"]["slots"], "respond_by": latest["offer"]["respond_by"],
            "answers": {party: entry.get("answers") or {} for party, entry in latest.get("parties", {}).items()},
            "resolution": latest.get("resolution")}


def build_tools(rt: Runtime, book: Callable[[str, str], bool]) -> list[Any]:
    @tool(name="get_scheduling_state",
          description="Read the latest hearing offer for a case: the slots, the parties' answers and the solver's "
                      "resolution.")
    def get_scheduling_state(case_id: str) -> str:
        return json.dumps(state_facts(rt.store.get(case_id)), ensure_ascii=False)

    @tool(name="book_hearing", description="Book the hearing in the slot the solver resolved, and notify the parties.")
    def book_hearing(case_id: str, slot_id: str) -> str:
        return "booked" if book(case_id, slot_id) else "already booked"

    return [get_scheduling_state, book_hearing]


def build_agent(rt: Runtime, *, validators: Mapping[str, Validator],
                book: Callable[[str, str], bool]) -> tuple[Agent, PolicyEnforcementMiddleware]:
    guard = PolicyEnforcementMiddleware(engine=rt.engine, audit=rt.audit, store=rt.store, agent_id=AGENT_ID,
                                        versions=rt.versions(AGENT_ID), validators=validators)
    agent = Agent(rt.client, INSTRUCTIONS, name=AGENT_ID, description="Proposes hearing bookings the solver resolved",
                  tools=build_tools(rt, book), middleware=[guard])
    return agent, guard


def parse_answer(text: str, case_id: str) -> SchedulingAnswer:
    match = re.search(r"\{.*\}", text or "", re.S)
    if not match:
        raise ValueError("the answer contains no JSON object")
    answer = SchedulingAnswer.model_validate_json(match.group(0))
    if answer.case_id != case_id:
        raise ValueError("the answer is about another case")
    return answer
