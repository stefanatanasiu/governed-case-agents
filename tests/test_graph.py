"""ADR-001 confirmation (gate invariant, by exhaustive search) and graph validation."""

from pathlib import Path

import pytest

from governed_case_agents.core.graph import GraphError, IllegalTransition, StateGraph, Transition


@pytest.fixture
def graph(pack_dir: Path) -> StateGraph:
    return StateGraph.from_yaml(pack_dir / "graph.yaml")


def test_no_decision_state_is_reachable_without_a_human(graph):
    reachable, frontier = {graph.initial}, [graph.initial]
    while frontier:
        state = frontier.pop()
        for (source, target), t in graph.transitions.items():
            if source == state and t.actors & {"agent", "system"} and target not in reachable:
                reachable.add(target)
                frontier.append(target)
    assert not reachable & graph.decision_states
    assert {"Checked", "Deficient", "AwaitingRectification", "ReferredToJudge"} <= reachable


def test_a_graph_letting_an_agent_decide_fails_to_load():
    with pytest.raises(GraphError, match="Only humans"):
        StateGraph("v", "A", "X", ["A", "B", "X"], ["B"], [Transition("A", "B", "t", frozenset({"agent"}))])


def test_transitions_outside_the_graph_are_illegal(graph):
    with pytest.raises(IllegalTransition):
        graph.check("Received", "Issued", "human")
    with pytest.raises(IllegalTransition):
        graph.check("OrderDrafted", "Issued", "agent")
    assert graph.check("OrderDrafted", "Issued", "human").trigger == "judge_signs_form_e"


def test_only_the_court_system_records_a_reply_and_only_a_judge_rejects(graph):
    assert graph.check("AwaitingRectification", "Received", "system").trigger == "rectified_filing_received"
    for actor in ("agent", "human"):
        with pytest.raises(IllegalTransition):
            graph.check("AwaitingRectification", "Received", actor)
    for actor in ("agent", "system"):
        with pytest.raises(IllegalTransition):
            graph.check("RejectionDrafted", "Rejected", actor)
    assert graph.check("RejectionDrafted", "Rejected", "human").trigger == "judge_signs_form_d"


def test_exception_route_is_open_from_every_state(graph):
    assert all(graph.check(s, graph.exception_state, "system") for s in graph.states)
