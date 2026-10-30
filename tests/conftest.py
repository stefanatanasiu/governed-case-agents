import json
from collections.abc import Callable
from pathlib import Path

import pytest

from governed_case_agents.scenarios.eu_payment_order import default_pack_dir
from governed_case_agents.scenarios.eu_payment_order.models import Filing
from governed_case_agents.scenarios.eu_payment_order.runtime import Runtime

PACK = default_pack_dir()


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
