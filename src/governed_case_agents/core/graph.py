"""The legal state graph as data (ADR-001).

The scenario pack declares every state and every permitted transition, with the kinds of actor allowed to
make it. The runtime checks each state change against the graph, and loading fails if any transition into
a judicial-decision state could be made by anyone but a human.
"""

from __future__ import annotations

from collections.abc import Iterable
from dataclasses import dataclass
from pathlib import Path

import yaml

ACTOR_KINDS = frozenset({"agent", "human", "system"})


class GraphError(ValueError):
    """The graph definition is invalid."""


class IllegalTransition(RuntimeError):
    """A component tried to make a transition the graph does not permit."""


@dataclass(frozen=True)
class Transition:
    source: str
    target: str
    trigger: str
    actors: frozenset[str]


class StateGraph:
    def __init__(self, version: str, initial: str, exception_state: str, states: Iterable[str],
                 decision_states: Iterable[str], transitions: Iterable[Transition]) -> None:
        self.version = version
        self.initial = initial
        self.exception_state = exception_state
        self.states = frozenset(states)
        self.decision_states = frozenset(decision_states)
        self.transitions = {(t.source, t.target): t for t in transitions}
        self._validate()

    @classmethod
    def from_yaml(cls, path: Path) -> StateGraph:
        doc = yaml.safe_load(Path(path).read_text(encoding="utf-8"))
        transitions = [
            Transition(t["from"], t["to"], t["trigger"], frozenset(t["actors"])) for t in doc["transitions"]
        ]
        return cls(doc["version"], doc["initial"], doc["exception_state"], doc["states"],
                   doc.get("decision_states", []), transitions)

    def _validate(self) -> None:
        for name in (self.initial, self.exception_state, *self.decision_states):
            if name not in self.states:
                raise GraphError(f"Unknown state '{name}'")
        for t in self.transitions.values():
            if t.source not in self.states or t.target not in self.states:
                raise GraphError(f"Transition {t.source} -> {t.target} uses an unknown state")
            if not t.actors or not t.actors <= ACTOR_KINDS:
                raise GraphError(f"Transition {t.source} -> {t.target} has invalid actors {sorted(t.actors)}")
            if t.target in self.decision_states and t.actors != {"human"}:
                raise GraphError(f"Only humans may move a matter into decision state '{t.target}'")

    def check(self, source: str, target: str, actor_kind: str) -> Transition:
        """Return the permitted transition, or raise IllegalTransition."""
        if target == self.exception_state and source in self.states:
            return Transition(source, target, "exception", frozenset(ACTOR_KINDS))
        transition = self.transitions.get((source, target))
        if transition is None:
            raise IllegalTransition(f"{source} -> {target} is not in graph {self.version}")
        if actor_kind not in transition.actors:
            raise IllegalTransition(f"{actor_kind} may not make the transition {source} -> {target}")
        return transition
