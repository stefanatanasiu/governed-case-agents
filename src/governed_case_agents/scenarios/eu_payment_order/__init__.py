"""First scenario pack: European Payment Orders (Regulation (EC) No 1896/2006) at a Lithuanian district court."""

from __future__ import annotations

import os
from pathlib import Path

from ...core.policy import Level

SCENARIO_ID = "eu-payment-order"

# Each agent's ceiling, fixed in code (ADR-003, layer 2). Policy files can lower autonomy, never raise it.
CEILINGS: dict[str, Level] = {
    "filing_completeness": Level.L3,
    "translation": Level.L3,
    "allocation": Level.L2,
    "scheduling": Level.L3,
    "order_drafting": Level.L2,
}


def default_pack_dir() -> Path:
    override = os.environ.get("GCA_SCENARIO_DIR")
    if override:
        return Path(override)
    return Path(__file__).resolve().parents[4] / "scenarios" / SCENARIO_ID
