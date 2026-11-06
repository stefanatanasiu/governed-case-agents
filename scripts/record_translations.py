"""Record Azure AI Translator output for the scenario pack's texts, so offline runs and tests can replay it.

Translates the free text of every seed filing, of every filing with its demonstration corrections applied, and of
every DL-14 filing into Lithuanian (with the glossary markup the Translation agent sends) and, unless it is English,
into English, then writes scenarios/eu-payment-order/data/translations.json. Needs the live settings and an Azure CLI
sign-in:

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

BATCH = 25  # texts per request; Translator accepts up to 1,000 texts and 50,000 characters


async def translate_all(translator, texts: list[str], target: str) -> list:
    out = []
    for start in range(0, len(texts), BATCH):
        out += await translator.translate(texts[start:start + BATCH], target)
    return out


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
    documents += [json.loads(path.read_text(encoding="utf-8"))
                  for path in sorted((pack / "data" / "dl14" / "filings").glob("*.json"))]
    pairs: dict[str, tuple[str, str, str]] = {}  # marked text's key -> (marked text, original, declared language)
    for document in filter(needs_translation, documents):
        for _, original, marked, _ in requests(document, glossary):
            pairs[text_key(marked)] = (marked, original, document["language"])
    keys = sorted(pairs)
    table: dict[str, dict[str, str]] = {}
    for key, result in zip(keys, await translate_all(translator, [pairs[k][0] for k in keys], COURT_LANGUAGE),
                           strict=True):
        table[key] = {COURT_LANGUAGE: result.text, "detected": result.detected or pairs[key][2]}
    # The English copy is asked for only when the text is not English (translate_application).
    originals = sorted({pairs[k][1] for k in keys if table[k]["detected"] != DEMO_LANGUAGE})
    for original, result in zip(originals, await translate_all(translator, originals, DEMO_LANGUAGE), strict=True):
        table.setdefault(text_key(original), {})[DEMO_LANGUAGE] = result.text
    target = pack / "data" / "translations.json"
    target.write_text(json.dumps(table, ensure_ascii=False, indent=1, sort_keys=True) + "\n", encoding="utf-8")
    print(f"Recorded {len(table)} texts from {len(documents)} documents in {target}")
    return 0


if __name__ == "__main__":
    raise SystemExit(asyncio.run(main()))
