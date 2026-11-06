"""WP-10: the state directory on a storage backend. Everything the court keeps goes through it, nothing reaches the
local disk, the audit trails and the ledger only ever grow, and a new worker carries on from what the backend holds.
Azure Blob Storage is the backend in Azure (statefs.BlobBackend); this test uses the in-memory one."""

from datetime import timedelta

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


async def test_everything_the_court_keeps_goes_through_the_state_backend(tmp_path, filing):
    state, backend = tmp_path / "state", statefs.MemoryBackend()
    statefs.mount(state, backend)
    try:
        await start_matter(Runtime.create(state), filing(CASE))
        await decide_allocation(Runtime.create(state), CASE, AllocationDecision(decision="approve", by="president-1"))
        judge = Runtime.create(state).store.get(CASE)["judge"]
        await sign_order(Runtime.create(state), CASE, OrderDecision(decision="sign", by=judge, confirmed=CRITICAL))
        await record_service(Runtime.create(state), CASE)
        CourtClock(state / "clock.json").advance(timedelta(days=31))
        await expire_time_limit(Runtime.create(state), CASE)
        run = await sign(Runtime.create(state), CASE, SignatureDecision(decision="sign", by=judge))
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
