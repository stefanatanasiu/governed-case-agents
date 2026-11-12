import json
from collections.abc import Callable
from pathlib import Path

import pytest

from governed_case_agents.core import resilience
from governed_case_agents.scenarios.eu_payment_order import default_pack_dir
from governed_case_agents.scenarios.eu_payment_order.models import Filing, apply_corrections
from governed_case_agents.scenarios.eu_payment_order.runtime import Runtime

PACK = default_pack_dir()
# Settings that would let a test reach Azure or the drand beacon, or trust another rule authority. Only tests marked
# `live` keep them.
NETWORK_SETTINGS = ("GCA_RULES_AUTHORITY", "GCA_RULES_INTEGRITY", "GCA_AZURE_SUBSCRIPTION", "GCA_AZURE_TENANT_ID",
                    "GCA_AZURE_OPENAI_BASE_URL", "GCA_AZURE_OPENAI_ENDPOINT", "GCA_AZURE_OPENAI_MODEL",
                    "GCA_AZURE_OPENAI_API_VERSION", "GCA_FOUNDRY_PROJECT_ENDPOINT", "GCA_FOUNDRY_MODEL",
                    "GCA_CRITIC_MODEL", "GCA_DECISION_MODEL", "GCA_DECISION_URL", "GCA_TRANSLATOR_URL",
                    "GCA_ENTROPY_SOURCE")


@pytest.fixture(autouse=True)
def offline(request, monkeypatch):
    """Keep tests offline even in a shell where live.local.ps1 has been loaded."""
    if request.node.get_closest_marker("live") is None:
        for name in NETWORK_SETTINGS:
            monkeypatch.delenv(name, raising=False)


@pytest.fixture(autouse=True)
def closed_breakers():
    """Circuit breakers belong to the process: each test starts with all of them closed."""
    resilience.reset()


@pytest.fixture
def pack_dir() -> Path:
    return PACK


@pytest.fixture
def labels() -> dict:
    return json.loads((PACK / "data" / "labels.json").read_text(encoding="utf-8"))


@pytest.fixture
def filing() -> Callable[[str], Filing]:
    def load(case_id: str) -> Filing:
        return Filing.model_validate_json((PACK / "data" / "filings" / f"{case_id}.json").read_text(encoding="utf-8"))
    return load


@pytest.fixture
def make_runtime(tmp_path: Path) -> Callable[..., Runtime]:
    """Runtimes built on the same state directory behave like separate processes sharing durable storage."""
    def factory(mode: str | None = None, state: Path | None = None) -> Runtime:
        return Runtime.create(state or tmp_path / "state", mode=mode)
    return factory


@pytest.fixture
def corrected(filing, pack_dir):
    """A seed filing with the claimant's corrections from the scenario pack's demonstration data."""
    corrections = json.loads((pack_dir / "data" / "rectifications.json").read_text(encoding="utf-8"))

    def make(case_id: str) -> Filing:
        return Filing.model_validate(apply_corrections(filing(case_id).model_dump(mode="json"), corrections[case_id]))

    return make
