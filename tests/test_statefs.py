"""WP-10: the state directory on a storage backend. Everything the court keeps goes through it, nothing reaches the
local disk, the audit trails and the ledger only ever grow, and a new worker carries on from what the backend holds.
In Azure the backend is Blob Storage (statefs.BlobBackend), or Cosmos DB for every file but the append-only ones
(statefs.SplitBackend with statefs.CosmosBackend). These tests use the in-memory backend and a stand-in for a Cosmos DB
container."""

from datetime import timedelta

import pytest

from governed_case_agents.core import statefs
from governed_case_agents.core.clock import CourtClock
from governed_case_agents.scenarios.eu_payment_order.models import AllocationDecision, OrderDecision, SignatureDecision
from governed_case_agents.scenarios.eu_payment_order.runtime import Runtime
from governed_case_agents.scenarios.eu_payment_order.workflow import (
    decide_allocation,
    expire_time_limit,
    record_service,
    sign,
    sign_order,
    start_matter,
)

CASE = "EPO-2026-0001"
CRITICAL = ["claimant", "defendant", "principal", "interest", "opposition"]


class FakeContainer:
    """Enough of an azure.cosmos ContainerProxy: items by partition and ID, with ETags and Cosmos DB's ID rules."""

    def __init__(self) -> None:
        self.items: dict[tuple[str, str], dict] = {}
        self.etag = 0
        self.interfere = 0  # how many replaces to fail as if another writer got there first

    def _key(self, item_id: str, partition: str) -> tuple[str, str]:
        assert not set(item_id) & set("/\\?#"), f"Cosmos DB refuses the ID {item_id!r}"
        return partition, item_id

    def _store(self, body: dict) -> None:
        self.etag += 1
        self.items[self._key(body["id"], body["pk"])] = {**body, "_etag": str(self.etag)}

    def read_item(self, item_id, partition_key):
        from azure.cosmos.exceptions import CosmosResourceNotFoundError

        try:
            return dict(self.items[self._key(item_id, partition_key)])
        except KeyError:
            raise CosmosResourceNotFoundError(message="not found") from None

    def create_item(self, body):
        from azure.cosmos.exceptions import CosmosResourceExistsError

        if self._key(body["id"], body["pk"]) in self.items:
            raise CosmosResourceExistsError(message="exists")
        self._store(body)

    def upsert_item(self, body):
        self._store(body)

    def replace_item(self, item_id, body, etag=None, match_condition=None):
        from azure.cosmos.exceptions import CosmosAccessConditionFailedError

        current = self.items[self._key(item_id, body["pk"])]
        if self.interfere or (etag is not None and etag != current["_etag"]):
            self.interfere = max(0, self.interfere - 1)
            raise CosmosAccessConditionFailedError(message="precondition failed")
        self._store({key: value for key, value in body.items() if not key.startswith("_")})

    def delete_item(self, item_id, partition_key):
        from azure.cosmos.exceptions import CosmosResourceNotFoundError

        if self.items.pop(self._key(item_id, partition_key), None) is None:
            raise CosmosResourceNotFoundError(message="not found")

    def query_items(self, query, parameters, enable_cross_partition_query=None):
        prefix = parameters[0]["value"]
        return [item["name"] for item in self.items.values() if item["name"].startswith(prefix)]


async def run_to_enforceable(state, filing):
    """The happy path, with every step in a new worker that has only what the backend holds."""
    await start_matter(Runtime.create(state), filing(CASE))
    await decide_allocation(Runtime.create(state), CASE, AllocationDecision(decision="approve", by="president-1"))
    judge = Runtime.create(state).store.get(CASE)["judge"]
    await sign_order(Runtime.create(state), CASE, OrderDecision(decision="sign", by=judge, confirmed=CRITICAL))
    await record_service(Runtime.create(state), CASE)
    CourtClock(state / "clock.json").advance(timedelta(days=31))
    await expire_time_limit(Runtime.create(state), CASE)
    return await sign(Runtime.create(state), CASE, SignatureDecision(decision="sign", by=judge))


async def test_everything_the_court_keeps_goes_through_the_state_backend(tmp_path, filing):
    state, backend = tmp_path / "state", statefs.MemoryBackend()
    statefs.mount(state, backend)
    try:
        run = await run_to_enforceable(state, filing)
        assert run.state == "Enforceable", "each step ran in a new worker, from what the backend held"

        assert not [path for path in tmp_path.rglob("*") if path.is_file()], "nothing reached the local disk"
        logs = [name for name in backend.files if name.startswith(statefs.BlobBackend.APPEND_ONLY)]
        assert {"audit/EPO-2026-0001.jsonl", "ledger/ledger.jsonl"} <= set(logs)
        assert not set(logs) & backend.replaced, "the audit trails and the ledger were only ever appended to"
        assert {"cases/EPO-2026-0001.json", "outbox/EPO-2026-0001.jsonl", "clock.json",
                "witness/witness.json"} <= set(backend.files)
        assert any(name.startswith("checkpoints/index/") for name in backend.files)
        assert any(name.startswith("checkpoints/") and name.endswith(".json") for name in backend.files)
        assert Runtime.create(state).audit.verify(CASE).ok
    finally:
        statefs.unmount(state)


async def test_with_cosmos_db_the_records_are_items_and_the_logs_stay_append_only(tmp_path, filing):
    pytest.importorskip("azure.cosmos", reason='needs the "azure" extra')
    state, logs, container = tmp_path / "state", statefs.MemoryBackend(), FakeContainer()
    statefs.mount(state, statefs.SplitBackend(log=logs, state=statefs.CosmosBackend(container, prefix="demo/")))
    try:
        run = await run_to_enforceable(state, filing)
        assert run.state == "Enforceable"
        assert not [path for path in tmp_path.rglob("*") if path.is_file()], "nothing reached the local disk"
        assert set(logs.files) == set(logs.appended) and not logs.replaced, "the logs were only ever appended to"
        assert {"audit/EPO-2026-0001.jsonl", "ledger/ledger.jsonl"} <= set(logs.files)
        names = {item["name"] for item in container.items.values()}
        assert {"demo/cases/EPO-2026-0001.json", "demo/outbox/EPO-2026-0001.jsonl", "demo/clock.json"} <= names
        assert not any(name.startswith(("demo/audit/", "demo/ledger/")) for name in names)
        partitions = {item["pk"] for item in container.items.values()}
        assert {"demo/cases", "demo/checkpoints", "demo/clock.json"} <= partitions
        assert Runtime.create(state).audit.verify(CASE).ok
    finally:
        statefs.unmount(state)


def test_an_append_that_meets_another_writer_reads_again_and_loses_nothing():
    pytest.importorskip("azure.cosmos", reason='needs the "azure" extra')
    container = FakeContainer()
    backend = statefs.CosmosBackend(container)
    backend.append("outbox/A.jsonl", "one\n")
    container.interfere = 2  # two other writers change the item between our read and our replace
    backend.append("outbox/A.jsonl", "two\n")
    assert backend.read("outbox/A.jsonl") == "one\ntwo\n"
    assert backend.names("outbox/") == ["outbox/A.jsonl"] and backend.exists("outbox/A.jsonl")
    backend.delete("outbox/A.jsonl")
    backend.delete("outbox/A.jsonl")  # deleting what is gone is not an error, as with a local file
    assert backend.read("outbox/A.jsonl") is None and backend.names("") == []


def test_the_split_lists_each_kind_of_file_from_its_own_side():
    logs, others = statefs.MemoryBackend(), statefs.MemoryBackend()
    logs.files.update({"audit/A.jsonl": "", "cases/stale.json": ""})  # a record the log store held before the split
    others.files.update({"cases/A.json": "", "audit/stray.jsonl": ""})
    split = statefs.SplitBackend(log=logs, state=others)
    assert split.names("") == ["audit/A.jsonl", "cases/A.json"]
    split.append("audit/A.jsonl", "event\n")
    split.write("cases/B.json", "{}")
    assert logs.files["audit/A.jsonl"] == "event\n" and others.files["cases/B.json"] == "{}"


def test_the_environment_chooses_blob_storage_or_cosmos_db_with_blob_storage(tmp_path, monkeypatch):
    blob, cosmos = statefs.MemoryBackend(), statefs.MemoryBackend()
    monkeypatch.setattr(statefs, "BlobBackend", lambda url, prefix="": blob)
    monkeypatch.setattr(statefs.CosmosBackend, "connect", classmethod(lambda cls, url, **settings: cosmos))
    monkeypatch.delenv("GCA_STATE_BLOB_URL", raising=False)
    monkeypatch.setenv("GCA_STATE_COSMOS_URL", "https://account.documents.azure.com:443/")
    with pytest.raises(RuntimeError, match="GCA_STATE_BLOB_URL"):
        statefs.mount_from_environment(tmp_path / "a")
    monkeypatch.setenv("GCA_STATE_BLOB_URL", "https://account.blob.core.windows.net/")
    try:
        assert statefs.mount_from_environment(tmp_path / "a")
        statefs.write_text(tmp_path / "a" / "cases" / "X.json", "{}")
        statefs.append_text(tmp_path / "a" / "audit" / "X.jsonl", "event\n")
        assert cosmos.files == {"cases/X.json": "{}"} and blob.files == {"audit/X.jsonl": "event\n"}
    finally:
        statefs.unmount(tmp_path / "a")


def test_a_path_outside_any_mounted_directory_stays_local(tmp_path):
    statefs.mount(tmp_path / "mounted", statefs.MemoryBackend())
    try:
        statefs.write_text(tmp_path / "local" / "a.txt", "local")
        assert (tmp_path / "local" / "a.txt").read_text(encoding="utf-8") == "local"
        statefs.append_text(tmp_path / "mounted" / "b.txt", "x\n")
        assert not (tmp_path / "mounted").exists() and statefs.read_text(tmp_path / "mounted" / "b.txt") == "x\n"
        assert statefs.glob(tmp_path / "mounted", "*.txt") == [tmp_path / "mounted" / "b.txt"]
    finally:
        statefs.unmount(tmp_path / "mounted")


def test_the_command_line_mounts_the_state_before_a_command_touches_it(tmp_path, monkeypatch):
    from governed_case_agents.cli import main

    state, backend = tmp_path / "state", statefs.MemoryBackend()
    monkeypatch.setenv("GCA_STATE_BLOB_URL", "https://account.blob.core.windows.net/")
    monkeypatch.setattr(statefs, "BlobBackend", lambda url, prefix="": backend)
    try:
        assert main(["--state", str(state), "clock", "--advance", "31"]) == 0
        assert "clock.json" in backend.files, "the court clock moved in the backend, where every process reads it"
        assert not [path for path in tmp_path.rglob("*") if path.is_file()]
    finally:
        statefs.unmount(state)
