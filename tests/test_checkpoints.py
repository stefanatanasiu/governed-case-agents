"""Checkpoints are plain JSON with no pickled data, and loading builds only registered types (threat T-05, gap
G-19). Checkpoints in Agent Framework's pickle-based encoding, from older sessions, still load unless refused."""

import json
from datetime import UTC, datetime
from decimal import Decimal
from enum import Enum

import pytest
from agent_framework import WorkflowCheckpoint
from agent_framework._workflows._checkpoint_encoding import encode_checkpoint_value
from pydantic import BaseModel

from governed_case_agents.core import checkpoints
from governed_case_agents.core.checkpoints import CheckpointEncodingError, StateCheckpointStorage
from governed_case_agents.scenarios.eu_payment_order.models import CompletenessStatus, GateDecision, Interest
from governed_case_agents.scenarios.eu_payment_order.workflow import decide, start_matter


class Unregistered(BaseModel):
    note: str = "never registered"


def checkpoint(**state) -> WorkflowCheckpoint:
    return WorkflowCheckpoint(workflow_name="matter-test", graph_signature_hash="h", state=state)


async def test_a_matter_resumes_from_checkpoints_that_hold_no_pickled_data(make_runtime, filing):
    rt = make_runtime()
    await start_matter(rt, filing("EPO-2026-0002"))
    run = await decide(rt, "EPO-2026-0002", GateDecision(decision="approve", by="registrar-7"))
    assert run.state == "AwaitingRectification", "the gate resumed from a checkpoint in this format"
    stored = [path.read_text(encoding="utf-8") for path in (rt.state_dir / "checkpoints").glob("*.json")]
    assert stored and all(json.loads(text)["format"] == checkpoints.FORMAT for text in stored)
    assert not any("__pickled__" in text for text in stored)
    assert any('"__gca__": "request"' in text for text in stored), "the pending request is stored as JSON"


def test_values_round_trip_with_their_types():
    values = {"amount": Decimal("37892.99"), "status": CompletenessStatus("deficient"),
              "interest": Interest(demanded=True, rate_percent=Decimal("8.5"), basis="statutory",
                                   from_date="2026-03-10"),
              "pair": ("a", 1), "days": {3, 5}, "numbered": {1: "one"}, "at": datetime(2026, 11, 6, 19, 0, tzinfo=UTC),
              "plain": {"nested": [1, 2.5, None, True, "text"]}}
    decoded = checkpoints.decode(json.loads(json.dumps(checkpoints.encode(values))))
    assert decoded == values
    assert type(decoded["status"]) is CompletenessStatus and type(decoded["interest"]) is Interest


async def test_a_value_with_no_registered_encoding_is_refused_at_save(tmp_path):
    storage = StateCheckpointStorage(tmp_path)
    for value in (Unregistered(), object(), Enum("Loose", "a b").a):
        with pytest.raises(CheckpointEncodingError):
            await storage.save(checkpoint(value=value))
    assert not list(tmp_path.glob("*.json")), "nothing was written"


async def test_loading_refuses_a_type_that_is_not_registered(tmp_path):
    storage = StateCheckpointStorage(tmp_path)
    saved = await storage.save(checkpoint(decision=GateDecision(decision="approve", by="registrar-7")))
    path = tmp_path / f"{saved}.json"
    tampered = path.read_text(encoding="utf-8").replace(checkpoints.type_key(GateDecision), "builtins.object")
    path.write_text(tampered, encoding="utf-8")
    with pytest.raises(CheckpointEncodingError, match="not registered"):
        await storage.load(saved)


async def test_an_older_pickled_checkpoint_loads_unless_pickle_is_refused(tmp_path, monkeypatch):
    storage = StateCheckpointStorage(tmp_path)
    old = checkpoint(decision=GateDecision(decision="approve", by="registrar-7"))
    stored = json.dumps(encode_checkpoint_value(old.to_dict()))
    assert "__pickled__" in stored, "Agent Framework's encoding pickles the model"
    (tmp_path / f"{old.checkpoint_id}.json").write_text(stored, encoding="utf-8")
    loaded = await storage.load(old.checkpoint_id)
    assert loaded.state["decision"] == old.state["decision"]
    monkeypatch.setenv("GCA_CHECKPOINT_PICKLE", "refuse")
    with pytest.raises(CheckpointEncodingError, match="pickle"):
        await storage.load(old.checkpoint_id)
