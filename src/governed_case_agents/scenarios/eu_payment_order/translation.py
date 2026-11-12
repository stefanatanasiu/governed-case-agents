"""The Translation agent (ceiling L3; ADR-006): Lithuanian working copies of the claimant's free text, and drafts of
the translations a court translator approves.

Structured Form A fields need no machine translation: the multilingual standard form maps them (tier 0). The free
text is machine-translated into Lithuanian as a working copy for the registrar and the judge (tier 1), with an English
copy for this demonstration. A document served on a party abroad (a notice or an order) is drafted in the party's
language for a court translator, and only the translation the translator approves is sent (tier 2). The evidence
description's translation counts as certified only once a court translator has reviewed it (tier 3). The original
stays authoritative, and a machine translation that loses a number, a reference or a name is withheld.
"""

from __future__ import annotations

from collections.abc import Mapping
from dataclasses import dataclass
from pathlib import Path
from typing import TYPE_CHECKING, Any

import yaml

from ...core.audit import sha256_of
from ...core.translation import check_translation, text_key, with_glossary

if TYPE_CHECKING:
    from .runtime import Runtime

AGENT_ID = "translation"
AGENT_ACTOR = {"kind": "agent", "id": AGENT_ID, "role": "translation"}
COURT_LANGUAGE = "lt"
DEMO_LANGUAGE = "en"
TRANSLATOR_ROLE = "certified_translator"  # when the policy names no approver for the Translation agent
# Documents are rendered from English templates, which stand in for the court's Lithuanian ones (README, "Orders in
# English"). Tier 2 translates from it, so a party whose language is English needs no translation in this
# demonstration.
DOCUMENT_LANGUAGE = DEMO_LANGUAGE
FIELDS = ("claim_description", "evidence_description")
# The EU's official languages.
LANGUAGE_NAMES = {"bg": "Bulgarian", "cs": "Czech", "da": "Danish", "de": "German", "el": "Greek", "en": "English",
                  "es": "Spanish", "et": "Estonian", "fi": "Finnish", "fr": "French", "ga": "Irish",
                  "hr": "Croatian", "hu": "Hungarian", "it": "Italian", "lt": "Lithuanian", "lv": "Latvian",
                  "mt": "Maltese", "nl": "Dutch", "pl": "Polish", "pt": "Portuguese", "ro": "Romanian",
                  "sk": "Slovak", "sl": "Slovenian", "sv": "Swedish"}
# The documents served on a party (tier 2), by outbox kind.
SERVED = {"form_b_notice": "Form B request", "form_d_rejection": "rejection (Form D)",
          "form_e_order": "order for payment (Form E)", "form_g_enforceability": "declaration of enforceability "
                                                                                 "(Form G)",
          "hearing_notice": "notice of hearing", "adjournment_order": "order adjourning the hearing"}
# A party other than the claimant is served in an official language of its country: the country's one, or English
# where that is official everywhere. Belgium, Cyprus, Finland and Luxembourg are missing on purpose: there the place
# of service decides, so the court translator chooses. [verify] with a legal expert: the Service Regulation also
# allows a language the addressee understands.
COUNTRY_LANGUAGES = {"AT": "de", "BG": "bg", "CZ": "cs", "DE": "de", "DK": "da", "EE": "et", "ES": "es", "FR": "fr",
                     "GR": "el", "HR": "hr", "HU": "hu", "IE": "en", "IT": "it", "LT": "lt", "LV": "lv", "MT": "en",
                     "NL": "nl", "PL": "pl", "PT": "pt", "RO": "ro", "SE": "sv", "SI": "sl", "SK": "sk"}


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
    names = party_names(document)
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


def party_names(document: Mapping[str, Any]) -> list[str]:
    return [str((document.get(role) or {}).get("name") or "") for role in ("claimant", "defendant")]


def abroad(document: Mapping[str, Any], role: str) -> bool:
    """Whether a party is served outside the court's country. A party without a country counts as abroad, so a
    person decides its language rather than nobody."""
    country = str((document.get(role) or {}).get("country") or "").strip().upper()
    return country != str(document.get("court_country") or "LT").strip().upper()


def party_language(document: Mapping[str, Any], role: str) -> str | None:
    """The language a party abroad is served in, where the court can tell: the claimant's is the application's,
    another party's that of its country (COUNTRY_LANGUAGES). None: the court translator chooses it."""
    if role == "claimant" and document.get("language"):
        return str(document["language"])
    return COUNTRY_LANGUAGES.get(str((document.get(role) or {}).get("country") or "").strip().upper())


def served_abroad(document: Mapping[str, Any],
                  messages: list[dict[str, Any]]) -> list[tuple[dict[str, Any], str, str | None]]:
    """(message, party, language) for each document among `messages` served on a party abroad in a language other
    than the document's own (tier 2). The language is None where the court cannot tell it: such a party gets a task
    too, and the court translator chooses."""
    found = []
    for message in messages:
        payload = message.get("payload") or {}
        if message.get("kind") not in SERVED or not payload.get("text"):
            continue
        for party in dict.fromkeys(p for p in (payload.get("to"), payload.get("copy_to")) if p):
            language = party_language(document, party)
            if abroad(document, party) and language not in (COURT_LANGUAGE, DOCUMENT_LANGUAGE):
                found.append((message, party, language))
    return found


def served_task(message: Mapping[str, Any], party: str, language: str | None) -> dict[str, Any]:
    """Tier 2: a document served on a party abroad, for a court translator to translate before it is sent."""
    text = message["payload"]["text"]
    return {"task_id": f"{message['idempotency_key']}:{party}", "tier": 2, "kind": message["kind"],
            "document": SERVED[message["kind"]], "message_key": message["idempotency_key"], "party": party,
            "language": language, "source": DOCUMENT_LANGUAGE, "original": text, "original_hash": text_key(text),
            "draft": None, "engine": None, "checks": [], "blocked": False, "note": None, "status": "open"}


def evidence_task(case_id: str, document: Mapping[str, Any], copy: Mapping[str, Any] | None,
                  note: str | None = None) -> dict[str, Any] | None:
    """Tier 3: the evidence description's translation, for a court translator to certify. Its working copy is the
    draft, if it passed the checks."""
    original = str(document.get("evidence_description") or "")
    if not original:
        return None
    entry = ((copy or {}).get("fields") or {}).get("evidence_description") or {}
    usable = bool(entry) and not entry.get("blocked")
    return {"task_id": f"{case_id}:evidence:{text_key(original)[:12]}", "tier": 3, "kind": "evidence_description",
            "document": "evidence description", "message_key": None, "party": None, "language": COURT_LANGUAGE,
            "source": (copy or {}).get("detected") or document.get("language"), "original": original,
            "original_hash": text_key(original), "draft": entry.get("lt") if usable else None,
            "engine": (copy or {}).get("engine") if usable else None, "checks": entry.get("checks", []),
            "blocked": bool(entry.get("blocked")), "note": note, "status": "open"}


async def draft_translation(rt: Runtime, task: Mapping[str, Any], names: list[str]) -> dict[str, Any]:
    """A machine draft for the court translator, with ADR-006's checks: a draft that fails one is withheld from the
    translator too. Raises TranslatorUnavailable if the engine fails."""
    [result] = await rt.translator.translate([task["original"]], task["language"], task["source"])
    checks = check_translation(task["original"], result.text, {}, names)
    blocked = any(check["blocking"] and not check["ok"] for check in checks)
    return {"draft": None if blocked else result.text, "engine": rt.translator.name, "checks": checks,
            "blocked": blocked}
