"""The Translation agent (ceiling L3; ADR-006): Lithuanian working copies of the claimant's free text.

Structured Form A fields need no machine translation: the multilingual standard form maps them (tier 0). The free
text is machine-translated into Lithuanian as a working copy for the registrar and the judge (tier 1), with an English
copy for this demonstration, and the evidence description gets a certified translator's review (tier 3). The original
stays authoritative, and a translation that loses a number, a reference or a name is withheld.
"""

from __future__ import annotations

from collections.abc import Mapping
from dataclasses import dataclass
from pathlib import Path
from typing import TYPE_CHECKING, Any

import yaml

from ...core.audit import sha256_of
from ...core.translation import check_translation, with_glossary

if TYPE_CHECKING:
    from .runtime import Runtime

AGENT_ID = "translation"
AGENT_ACTOR = {"kind": "agent", "id": AGENT_ID, "role": "translation"}
COURT_LANGUAGE = "lt"
DEMO_LANGUAGE = "en"
FIELDS = ("claim_description", "evidence_description")
LANGUAGE_NAMES = {"de": "German", "en": "English", "es": "Spanish", "fr": "French", "it": "Italian",
                  "lt": "Lithuanian", "lv": "Latvian", "pl": "Polish"}


@dataclass(frozen=True)
class Glossary:
    version: str
    terms: dict[str, str]

    @classmethod
    def from_yaml(cls, path: Path) -> Glossary:
        doc = yaml.safe_load(Path(path).read_text(encoding="utf-8"))
        return cls(doc["version"], dict(doc["to_lt"]))


def needs_translation(document: Mapping[str, Any]) -> bool:
    return (document.get("language") or COURT_LANGUAGE) != COURT_LANGUAGE and any(document.get(f) for f in FIELDS)


def requests(document: Mapping[str, Any], glossary: Glossary) -> list[tuple[str, str, str, dict[str, str]]]:
    """(field, original, text sent for the Lithuanian copy with glossary markup, glossary terms found) per field."""
    out = []
    for field in FIELDS:
        if document.get(field):
            marked, hits = with_glossary(str(document[field]), glossary.terms)
            out.append((field, str(document[field]), marked, hits))
    return out


async def translate_application(rt: Runtime, document: Mapping[str, Any]) -> dict[str, Any]:
    """Working copies of the free text, each with ADR-006's checks. Raises TranslatorUnavailable if the engine fails."""
    parts = requests(document, rt.glossary)
    lithuanian = await rt.translator.translate([marked for _, _, marked, _ in parts], COURT_LANGUAGE)
    detected = next((t.detected for t in lithuanian if t.detected), None) or document.get("language")
    english = []
    if detected != DEMO_LANGUAGE:
        english = await rt.translator.translate([original for _, original, _, _ in parts], DEMO_LANGUAGE)
    names = [str((document.get(role) or {}).get("name") or "") for role in ("claimant", "defendant")]
    fields = {}
    for index, (field, original, _, hits) in enumerate(parts):
        checks = check_translation(original, lithuanian[index].text, hits, names)
        fields[field] = {"original": original, "lt": lithuanian[index].text,
                         "en": english[index].text if english else None, "checks": checks,
                         "blocked": any(c["blocking"] and not c["ok"] for c in checks)}
    return {"engine": rt.translator.name, "glossary_version": rt.glossary.version, "target": COURT_LANGUAGE,
            "declared": document.get("language"), "detected": detected,
            "original_hash": sha256_of({field: original for field, original, _, _ in parts}),
            "characters": sum(len(original) for _, original, _, _ in parts), "fields": fields,
            "blocked": any(entry["blocked"] for entry in fields.values()),
            "certified_review": ["evidence_description"] if "evidence_description" in fields else []}
