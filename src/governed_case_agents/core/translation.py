"""Machine translation for working copies (ADR-006): an engine, a glossary, and the checks every translation passes.

The original is always authoritative. Glossary terms are enforced with Azure AI Translator's dynamic dictionary and
checked afterwards; every number and reference in the source must appear unchanged in the target, or the working
copy is withheld. Offline, recorded Azure output stands in for the engine, so demonstrations and tests behave the
same without a network.
"""

from __future__ import annotations

import asyncio
import hashlib
import json
import re
import urllib.parse
import urllib.request
from collections.abc import Mapping
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Protocol

from . import resilience
from .entra import BearerToken

TOKEN = re.compile(r"\d[\d/.-]*\d|\d")
# An amount written with thousands separators, such as 4 800 or 4,800.00, or with only a decimal mark, such as
# 37892,99, compared as its digits alone: a translation may add or drop the separators without changing the amount.
SEPARATED = re.compile(r"(?<![\d/])\d{1,3}(?:[ \u00a0\u202f,.]\d{3})+(?:[.,]\d{1,2})?(?![\d/])")
DECIMAL = re.compile(r"(?<![\d/.,])\d+[.,]\d{2}(?![\d/.,])")


class TranslatorUnavailable(RuntimeError):
    """The engine could not translate. The matter goes on with the original, which is authoritative anyway."""


@dataclass(frozen=True)
class Translation:
    text: str
    detected: str | None = None


class Translator(Protocol):
    name: str

    async def translate(self, texts: list[str], target: str, source: str | None = None) -> list[Translation]: ...


def text_key(text: str) -> str:
    return hashlib.sha256(text.encode("utf-8")).hexdigest()


class AzureTranslator:
    """Azure AI Translator, signed in with Microsoft Entra ID through the AI Services resource (no keys). Failures
    that may pass are retried, and a service that keeps failing is left alone a while (core/resilience.py)."""

    name = "azure-ai-translator-3.0"

    def __init__(self, url: str, credential: Any, *, timeout: float = 20.0) -> None:
        self.url = url
        self.token = BearerToken(credential)
        self.timeout = timeout

    def _post(self, texts: list[str], target: str, source: str | None) -> list[dict[str, Any]]:
        query = {"api-version": "3.0", "to": target, **({"from": source} if source else {})}
        request = urllib.request.Request(
            f"{self.url}?{urllib.parse.urlencode(query)}", method="POST",
            data=json.dumps([{"Text": text} for text in texts]).encode("utf-8"),
            headers={"Authorization": self.token.header(), "Content-Type": "application/json; charset=utf-8"})
        with urllib.request.urlopen(request, timeout=self.timeout) as response:
            return json.load(response)

    async def translate(self, texts: list[str], target: str, source: str | None = None) -> list[Translation]:
        try:
            rows = await resilience.call(self.name, lambda: asyncio.to_thread(self._post, texts, target, source))
        except Exception as exc:
            raise TranslatorUnavailable(f"Azure AI Translator failed ({resilience.cause(exc)})") from exc
        return [Translation(row["translations"][0]["text"], (row.get("detectedLanguage") or {}).get("language"))
                for row in rows]


class RecordedTranslator:
    """Translations recorded from Azure AI Translator, looked up by the source text: the offline stand-in."""

    name = "recorded-azure-ai-translator"

    def __init__(self, path: Path) -> None:
        self.table = json.loads(Path(path).read_text(encoding="utf-8")) if Path(path).exists() else {}

    async def translate(self, texts: list[str], target: str, source: str | None = None) -> list[Translation]:
        out = []
        for text in texts:
            entry = self.table.get(text_key(text), {})
            if target not in entry:
                raise TranslatorUnavailable("no recorded translation for this text")
            out.append(Translation(entry[target], entry.get("detected")))
        return out


def with_glossary(text: str, glossary: Mapping[str, str]) -> tuple[str, dict[str, str]]:
    """Mark glossary terms for Translator's dynamic dictionary. Returns the marked text and the terms found."""
    hits: dict[str, str] = {}
    for term in sorted(glossary, key=len, reverse=True):
        pattern = re.compile(rf"(?<![\w>]){re.escape(term)}(?![\w<])", re.IGNORECASE)
        if pattern.search(text):
            hits[term] = glossary[term]
            text = pattern.sub(lambda m, term=term: f'<mstrans:dictionary translation="{glossary[term]}">'
                                                    f"{m.group(0)}</mstrans:dictionary>", text)
    return text, hits


def numbers(text: str) -> set[str]:
    def digits(match: re.Match[str]) -> str:
        return re.sub(r"\D", "", match.group(0))

    return set(TOKEN.findall(DECIMAL.sub(digits, SEPARATED.sub(digits, text))))


def check_translation(source: str, target: str, glossary_hits: Mapping[str, str],
                      names: list[str]) -> list[dict[str, Any]]:
    """ADR-006's checks on every machine translation; the first two block the working copy if they fail."""
    lost = sorted(numbers(source) - numbers(target))
    renamed = [name for name in names if name and name in source and name not in target]
    missing = [term for term, wanted in glossary_hits.items() if wanted.lower() not in target.lower()]
    ratio = len(target) / max(1, len(source))
    return [
        {"name": "Every number and reference survives", "ok": not lost, "blocking": True,
         "detail": f"missing in the translation: {', '.join(lost)}" if lost else f"{len(numbers(source))} kept"},
        {"name": "Party names are unchanged", "ok": not renamed, "blocking": True,
         "detail": f"changed: {', '.join(renamed)}" if renamed else "none changed"},
        {"name": "Glossary terms are used", "ok": not missing, "blocking": False,
         "detail": f"not found: {', '.join(missing)}" if missing
         else ", ".join(f"{term} → {wanted}" for term, wanted in glossary_hits.items()) or "no glossary terms"},
        {"name": "Length is in proportion", "ok": 0.5 <= ratio <= 2.0, "blocking": False,
         "detail": f"the translation is {ratio:.0%} of the original's length"},
    ]
