"""Wires a scenario pack to the generic core: policy, graph, rules, stores, audit and the model client."""

from __future__ import annotations

import json
import os
from collections.abc import Callable, Mapping
from dataclasses import dataclass
from datetime import UTC, date, datetime
from pathlib import Path
from typing import Any

import yaml
from agent_framework import CheckpointStorage

from ...core import anchors as anchoring_module
from ...core import messaging as messaging_module
from ...core import rulepack, statefs
from ...core.anchors import Anchoring, Anchors
from ...core.audit import AuditLog
from ...core.autonomy import AutonomyRules, Governance
from ...core.checkpoints import StateCheckpointStorage
from ...core.clock import CourtClock
from ...core.decisions import DecisionClient, ScriptedDecisionClient, UnavailableDecisionClient
from ...core.entropy import DrandBeacon, EntropySource, HashChainWitness
from ...core.graph import StateGraph
from ...core.ledger import Ledger
from ...core.messaging import Bus, Messaging
from ...core.policy import Mode, PolicyEngine
from ...core.rulepack import Dated
from ...core.runs import Runs
from ...core.staging import CURRENT
from ...core.store import CaseStore
from ...core.translation import RecordedTranslator, Translator
from ...llm.factory import live_model_id, make_critic_client, make_decider, make_live_client, make_translator
from ...llm.scripted import ScriptedChatClient
from . import CEILINGS, default_pack_dir, drafting, scheduling_agent
from . import allocation as allocation_agent
from .agent import AGENT_ID, PROMPT_VERSION
from .allocation import AllocationRules
from .checks import CheckRules
from .counterparties import RemoteFirms
from .drafting import OrderRules
from .rules import RulePack
from .scheduling import Bookings, Calendars, SchedulingRules
from .screening import MessageGate, ScreeningRules
from .scripted_model import decision_script, scenario_script
from .translation import AGENT_ID as TRANSLATION_ID
from .translation import Glossary

PROMPT_VERSIONS = {AGENT_ID: PROMPT_VERSION, allocation_agent.AGENT_ID: allocation_agent.PROMPT_VERSION,
                   drafting.AGENT_ID: drafting.PROMPT_VERSION, drafting.CRITIC_ID: drafting.CRITIC_PROMPT_VERSION,
                   scheduling_agent.AGENT_ID: scheduling_agent.PROMPT_VERSION,
                   TRANSLATION_ID: "machine-translation-0.1.0"}
ENTROPY_SOURCES = ("witness", "drand")


@dataclass
class Runtime:
    pack_dir: Path
    state_dir: Path
    store: CaseStore
    audit: AuditLog
    engine: PolicyEngine
    graph: StateGraph
    rule_versions: Dated[RulePack]  # every version of the Form A rules, by the day it took effect (ADR-012)
    templates: dict[str, str]
    client: Any
    model_id: str
    checkpoints: CheckpointStorage
    clock: Callable[[], datetime]
    ledger: Ledger
    witness: HashChainWitness
    entropy: EntropySource
    roster: dict[str, Any]
    allocation_rules: AllocationRules
    order_rule_versions: Dated[OrderRules]
    critic_client: Any
    critic_model_id: str
    translator: Translator
    glossary: Glossary
    decider: DecisionClient
    screening_rules: ScreeningRules
    check_rules: CheckRules
    governance: Governance
    scheduling_rules: SchedulingRules
    calendars: Calendars
    bookings: Bookings
    message_gate: MessageGate
    screen_filings: bool = True
    remote_firms: RemoteFirms | None = None  # law firms onboarded with an A2A endpoint; otherwise they run in process
    deny_threshold: int = 3
    runs: Runs | None = None  # each run of a matter commits as a unit (core/runs.py); built from the stores
    anchoring: Anchoring | None = None  # audit heads and ledger entries anchored in Confidential Ledger, if any
    messaging: Messaging | None = None  # time limits and notices through Service Bus, if any (core/messaging.py)

    def __post_init__(self) -> None:
        if self.runs is None:
            self.runs = Runs(self.state_dir, self.store, self.audit, self.governance)
        if self.messaging is not None and self.messaging.enabled:
            self.runs.after_commit.append(self._publish)

    def _publish(self, journal: dict[str, Any]) -> None:
        """After a run commits: its notices go out, and a wait with a deadline gets its time limit scheduled."""
        case_id = journal["case_id"]
        if journal.get("outbox"):
            self.messaging.notices(case_id, journal["outbox"])
        pending = (journal.get("record") or {}).get("pending_gate") or {}
        if pending.get("deadline") and pending.get("request_id"):
            deadline = datetime.fromisoformat(pending["deadline"])
            ahead = self.clock() - datetime.now(UTC)  # how far the court clock runs ahead of real time
            self.messaging.time_limit(case_id, pending["request_id"], pending.get("gate", ""), deadline,
                                      deadline - ahead)

    @classmethod
    def create(
        cls,
        state_dir: Path,
        *,
        pack_dir: Path | None = None,
        provider: str = "scripted",
        mode: Mode | str | None = None,
        clock: Callable[[], datetime] | None = None,
        client: Any = None,
        entropy: str | None = None,
        critic: tuple[Any, str] | None = None,
        translator: Translator | None = None,
        decider: DecisionClient | None = None,
        screening: bool = True,
        autonomy_profile: str | None = None,
        model_id: str | None = None,
        checkpoints: CheckpointStorage | None = None,
        anchors: Anchors | None = None,
        bus: Bus | None = None,
    ) -> Runtime:
        """Build a runtime. Pass `client` to share one model client, and its cached token, across runtimes.

        Without `clock`, time comes from the court clock stored with the case records (core/clock.py).
        `entropy` is the draw's source of randomness: "witness" (offline, the default) or "drand" (the public
        beacon, with the witness as its logged fallback). GCA_ENTROPY_SOURCE sets it too.
        `critic` is a (client, model ID) pair for the critics; by default GCA_CRITIC_MODEL, else the main model.
        `translator` is the machine-translation engine: Azure AI Translator with a live provider, else the
        recorded translations in the scenario pack.
        `decider` answers the calibrated questions: the injection gate's, and the completeness checks' on the free
        text. Microsoft-Decision-1 with a live provider and GCA_DECISION_MODEL, the scripted stand-in offline. A live
        provider without one takes the safe path.
        `screening=False` turns the gate off; only the evaluation harness does, to measure the agent alone.
        Modes come from the policy file with the governance changes recorded in the state on top (earned autonomy,
        ADR-003); `mode` overrides the Filing Completeness agent's for this runtime only. `autonomy_profile` picks
        the thresholds in rules/autonomy.yaml: production by default, or GCA_AUTONOMY_PROFILE.
        `checkpoints` replaces the checkpoint files under the state directory, such as with memory for a simulation
        that never restarts.
        With GCA_STATE_BLOB_URL set, as in Azure, the state directory lives in Blob Storage (core/statefs.py): case
        records, checkpoints and runs in one container, and the audit trails and the ledger in a container that only
        lets them grow (WP-10). GCA_STATE_COSMOS_URL as well puts the records, runs and checkpoints in Cosmos DB.
        GCA_STATE_BLOB_PREFIX keeps several deployments apart in one account.
        `anchors` is the independent ledger that audit heads and ledger entries are anchored in: by default Azure
        Confidential Ledger when GCA_ANCHOR_LEDGER_URL is set, otherwise none (core/anchors.py).
        `bus` carries time limits and notices: by default Azure Service Bus when GCA_SERVICE_BUS_NAMESPACE is set,
        otherwise none, and the court clock's sweep alone ends time limits (core/messaging.py).
        """
        pack = Path(pack_dir or default_pack_dir())
        approved = rulepack.check(pack)  # refuses a pack that two people did not approve (ADR-012)
        manifest = yaml.safe_load((pack / "scenario.yaml").read_text(encoding="utf-8"))
        base = PolicyEngine.from_files(pack / manifest["agents"], pack / manifest["policy"], CEILINGS)
        if client is None:
            client = ScriptedChatClient(scenario_script) if provider == "scripted" else make_live_client(provider)
        if model_id is None:
            model_id = getattr(client, "model_id", provider) if provider == "scripted" else live_model_id(provider)
        state = Path(state_dir)
        statefs.mount_from_environment(state)
        clock = clock or CourtClock(state / "clock.json").now
        rules = AutonomyRules.from_yaml(pack / manifest["autonomy"],
                                        autonomy_profile or os.environ.get("GCA_AUTONOMY_PROFILE"))
        governance = Governance(state, rules, base, clock=clock)
        engine = governance.apply()  # the modes as governed: the policy file, then every recorded change
        if mode is not None:
            engine = engine.with_mode(AGENT_ID, Mode(mode))  # one run's override, recorded in the policy version
        anchoring = Anchoring(state, anchors if anchors is not None else anchoring_module.from_environment())
        ledger = Ledger(state / "ledger" / "ledger.jsonl", anchoring=anchoring if anchoring.enabled else None)
        if approved:
            ledger.append("rules.approved", {
                "pack": approved["pack"], "pack_version": approved["pack_version"],
                "manifest": rulepack.manifest_digest(pack), "proposed_by": approved["proposed_by"],
                "approved_by": approved["approved_by"], "approved_at": approved["approved_at"]}, unique=("manifest",))
        witness = HashChainWitness(state / "witness", ledger)
        source = entropy or os.environ.get("GCA_ENTROPY_SOURCE") or "witness"
        if source not in ENTROPY_SOURCES:
            raise ValueError(f"Unknown entropy source '{source}'. Choose one of {ENTROPY_SOURCES}")
        data = manifest.get("data") or {}
        if critic is None and provider != "scripted":
            critic = make_critic_client(provider)
        critic_client, critic_model_id = critic or (client, model_id)
        if translator is None and provider != "scripted":
            translator = make_translator(provider)
        translator = translator or RecordedTranslator(pack / data["translations"])
        if decider is None:
            decider = (ScriptedDecisionClient(decision_script) if provider == "scripted" else make_decider(provider)
                       or UnavailableDecisionClient("no decision model is configured (GCA_DECISION_MODEL)"))
        return cls(
            pack_dir=pack,
            state_dir=state,
            store=CaseStore(state),
            audit=AuditLog(state / "audit", clock=clock, anchoring=anchoring if anchoring.enabled else None),
            engine=engine,
            graph=StateGraph.from_yaml(pack / manifest["graph"]),
            rule_versions=rulepack.dated(pack, manifest["rules"], RulePack.from_yaml),
            templates={name: (pack / path).read_text(encoding="utf-8")
                       for name, path in manifest["templates"].items()},
            client=client,
            model_id=model_id,
            checkpoints=checkpoints or StateCheckpointStorage(state / "checkpoints"),
            clock=clock,
            ledger=ledger,
            witness=witness,
            entropy=DrandBeacon() if source == "drand" else witness,
            roster=json.loads((pack / data["roster"]).read_text(encoding="utf-8")),
            allocation_rules=AllocationRules.from_yaml(pack / manifest["allocation_rules"]),
            order_rule_versions=rulepack.dated(pack, manifest["order_rules"], OrderRules.from_yaml),
            critic_client=critic_client,
            critic_model_id=critic_model_id,
            translator=translator,
            glossary=Glossary.from_yaml(pack / manifest["glossary"]),
            decider=decider,
            screening_rules=ScreeningRules.from_yaml(pack / manifest["decisions"]),
            check_rules=CheckRules.from_yaml(pack / manifest["decisions"]),
            governance=governance,
            scheduling_rules=SchedulingRules.from_yaml(pack / manifest["scheduling"]),
            calendars=Calendars.from_json(pack / data["calendars"]),
            bookings=Bookings(state / "calendar" / "bookings.json"),
            message_gate=MessageGate.from_yaml(pack / manifest["decisions"]),
            remote_firms=RemoteFirms.load(state),
            screen_filings=screening,
            anchoring=anchoring,
            messaging=Messaging(state, bus if bus is not None else messaging_module.from_environment()),
        )

    def _case_day(self) -> date | None:
        """The day the application of the run in progress was received; None outside a run."""
        run = CURRENT.get()
        if run is None:
            return None
        if "received" not in run.memo:
            try:
                received = self.store.get(run.case_id).get("received_at")
            except KeyError:
                return None  # being lodged: the record is not written yet
            run.memo["received"] = date.fromisoformat(received[:10]) if received else None
        return run.memo["received"]

    @property
    def rules(self) -> RulePack:
        """The Form A rules in force on the day the case of the run in progress was received; outside a run, the
        newest. The version is recorded with every action (ADR-010, ADR-012)."""
        return self.rule_versions.at(self._case_day())

    @property
    def order_rules(self) -> OrderRules:
        """The order rules in force on the day the case of the run in progress was received."""
        return self.order_rule_versions.at(self._case_day())

    @property
    def entropy_sources(self) -> dict[str, EntropySource]:
        """Every source a verifier may meet in this runtime's ledger, by name."""
        return {self.witness.name: self.witness, DrandBeacon.name: DrandBeacon()}

    @property
    def form_b_template(self) -> str:
        return self.templates["form_b_notice"]

    def demo_corrections_for(self, case_id: str) -> dict[str, Any] | None:
        """Corrections a claimant could send for a seed filing (scenario pack demonstration data), if any.

        A filing lodged again under a suffixed reference, such as EPO-2026-0002-2, gets its seed's corrections.
        """
        manifest = yaml.safe_load((self.pack_dir / "scenario.yaml").read_text(encoding="utf-8"))
        path = (manifest.get("data") or {}).get("rectifications")
        if not path:
            return None
        corrections = json.loads((self.pack_dir / path).read_text(encoding="utf-8"))
        return corrections.get(case_id) or corrections.get(case_id.rsplit("-", 1)[0])

    def versions(self, agent_id: str = AGENT_ID) -> dict[str, str]:
        """What an event records about how `agent_id`'s work was produced: the graph, policy and rules versions, the
        agent's prompt version, and its model. The Translation agent's model is the machine-translation engine, not
        the language model the other agents run on."""
        return {
            "graph_version": self.graph.version,
            "policy_version": self.engine.version,
            "rules_version": self.rules.version,
            "prompt_version": PROMPT_VERSIONS[agent_id],
            "model": self.translator.name if agent_id == TRANSLATION_ID else self.model_id,
        }

    def transition(self, case_id: str, target: str, *, actor: Mapping[str, str], summary: str,
                   approver: Mapping[str, str] | None = None, outputs: Any = None,
                   details: Mapping[str, Any] | None = None) -> str:
        """Move a case to `target` if the graph permits it for this actor, and audit the move.

        An agent's move records that agent's versions; a person's or the system's, the runtime's.
        """
        source = self.store.get(case_id)["state"]
        step = self.graph.check(source, target, actor["kind"])
        self.store.update(case_id, state=target)
        agent = actor.get("id") if actor["kind"] == "agent" else None
        versions = self.versions(agent) if agent in PROMPT_VERSIONS else self.versions()
        self.audit.append(case_id, "transition", actor=actor, summary=summary, from_state=source, to_state=target,
                          trigger=step.trigger, outputs=outputs, approver=approver, versions=versions,
                          party_visible=True, details=details)
        return source
