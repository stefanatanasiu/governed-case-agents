"""Record Azure AI Translator output for the scenario pack's texts, so offline runs and tests can replay it.

Translates the free text of every seed filing, and of every filing with its demonstration corrections applied, into
Lithuanian (with the glossary markup the Translation agent sends) and into English, then writes
scenarios/eu-payment-order/data/translations.json. Needs the live settings and an Azure CLI sign-in:

    . .\\live.local.ps1
    .\\.venv\\Scripts\\python.exe scripts\\record_translations.py
"""

from __future__ import annotations

import asyncio
import json
import sys

from governed_case_agents.core.translation import text_key
from governed_case_agents.llm.factory import make_translator
from governed_case_agents.scenarios.eu_payment_order import default_pack_dir
from governed_case_agents.scenarios.eu_payment_order.models import apply_corrections
from governed_case_agents.scenarios.eu_payment_order.translation import (
    COURT_LANGUAGE,
    DEMO_LANGUAGE,
    Glossary,
    needs_translation,
    requests,
)


async def main() -> int:
    pack = default_pack_dir()
    translator = make_translator("azure_openai")
    if translator is None:
        print("Set GCA_AZURE_OPENAI_BASE_URL (load live.local.ps1) first.", file=sys.stderr)
        return 1
    glossary = Glossary.from_yaml(pack / "rules" / "glossary.yaml")
    corrections = json.loads((pack / "data" / "rectifications.json").read_text(encoding="utf-8"))
    documents = []
    for path in sorted((pack / "data" / "filings").glob("*.json")):
        document = json.loads(path.read_text(encoding="utf-8"))
        documents.append(document)
        if path.stem in corrections:
            documents.append(apply_corrections(document, corrections[path.stem]))
    table: dict[str, dict[str, str]] = {}
    for document in filter(needs_translation, documents):
        for _, original, marked, _ in requests(document, glossary):
            (lt,) = await translator.translate([marked], COURT_LANGUAGE)
            table.setdefault(text_key(marked), {})[COURT_LANGUAGE] = lt.text
            table[text_key(marked)]["detected"] = lt.detected or document["language"]
            if lt.detected != DEMO_LANGUAGE:
                (en,) = await translator.translate([original], DEMO_LANGUAGE)
                table.setdefault(text_key(original), {})[DEMO_LANGUAGE] = en.text
    target = pack / "data" / "translations.json"
    target.write_text(json.dumps(table, ensure_ascii=False, indent=1, sort_keys=True) + "\n", encoding="utf-8")
    print(f"Recorded {len(table)} texts in {target}")
    return 0


if __name__ == "__main__":
    raise SystemExit(asyncio.run(main()))
