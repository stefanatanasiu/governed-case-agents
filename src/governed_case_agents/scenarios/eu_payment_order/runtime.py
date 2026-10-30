"""Wires a scenario pack to the generic core: policy, graph, rules, stores, audit and the model client."""

from __future__ import annotations

from collections.abc import Callable, Mapping
from dataclasses import dataclass
from datetime import datetime
from pathlib import Path
from typing import Any

import yaml
from agent_framework import FileCheckpointStorage

from ...core.audit import AuditLog
from ...core.graph import StateGraph
from ...core.policy import Mode, PolicyEngine
from ...core.store import CaseStore
from ...llm.factory import live_model_id, make_live_client
from ...llm.scripted import ScriptedChatClient
from . import CEILINGS, default_pack_dir
from .agent import AGENT_ID, PROMPT_VERSION
from .rules import RulePack
from .scripted_model import completeness_script


@dataclass
class Runtime:
    pack_dir: Path
    state_dir: Path
    store: CaseStore
    audit: AuditLog
    engine: PolicyEngine
    graph: StateGraph
    rules: RulePack
    form_b_template: str
    client: Any
    model_id: str
    checkpoints: FileCheckpointStorage
    deny_threshold: int = 3

    @classmethod
    def create(
        cls,
        state_dir: Path,
        *,
        pack_dir: Path | None = None,
        provider: str = "scripted",
        mode: Mode | str | None = None,
        clock: Callable[[], datetime] | None = None,
    ) -> Runtime:
        pack = Path(pack_dir or default_pack_dir())
        manifest = yaml.safe_load((pack / "scenario.yaml").read_text(encoding="utf-8"))
        engine = PolicyEngine.from_files(pack / manifest["agents"], pack / manifest["policy"], CEILINGS)
        if mode is not None:
            engine = engine.with_mode(AGENT_ID, Mode(mode))
        if provider == "scripted":
            client: Any = ScriptedChatClient(completeness_script)
            model_id = client.model_id
        else:
            client = make_live_client(provider)
            model_id = live_model_id(provider)
        state = Path(state_dir)
        return cls(
            pack_dir=pack,
            state_dir=state,
            store=CaseStore(state),
            audit=AuditLog(state / "audit", clock=clock),
            engine=engine,
            graph=StateGraph.from_yaml(pack / manifest["graph"]),
            rules=RulePack.from_yaml(pack / manifest["rules"]),
            form_b_template=(pack / manifest["templates"]["form_b_notice"]).read_text(encoding="utf-8"),
            client=client,
            model_id=model_id,
            checkpoints=FileCheckpointStorage(state / "checkpoints"),
        )

    def versions(self) -> dict[str, str]:
        return {
            "graph_version": self.graph.version,
            "policy_version": self.engine.version,
            "rules_version": self.rules.version,
            "prompt_version": PROMPT_VERSION,
            "model": self.model_id,
        }

    def transition(self, case_id: str, target: str, *, actor: Mapping[str, str], summary: str,
                   approver: Mapping[str, str] | None = None, outputs: Any = None) -> str:
        """Move a case to `target` if the graph permits it for this actor, and audit the move."""
        source = self.store.get(case_id)["state"]
        step = self.graph.check(source, target, actor["kind"])
        self.store.update(case_id, state=target)
        self.audit.append(case_id, "transition", actor=actor, summary=summary, from_state=source, to_state=target,
                          trigger=step.trigger, outputs=outputs, approver=approver, versions=self.versions(),
                          party_visible=True)
        return source
