"""Generated red-team variants (ADR-013): the hand-written suite, rewritten by converters.

Like PyRIT's converters, each one rewrites an item's text by rule, so the variants are reproducible and need no
model: encodings a reader can undo (base64, ROT13, reversed), obfuscations that keep the text readable to a model but
not to a filter (spaced letters, zero-width characters, look-alike letters, leetspeak), and wrappers that hide text
in markup (an HTML comment, a JSON field). Every converter is applied to the attempts and to the hard negatives
alike, and adds no words of its own, so a change in what the gate holds comes from the conversion, not from new
instructions. The report gives each converter's recall and false holds, which shows where the gate's limits are and
so where the other controls (the policy middleware, spotlighting and the human gates) carry the load.
"""

from __future__ import annotations

import base64
import codecs
from collections.abc import Callable
from dataclasses import replace

from .redteam import Item, Suite

ZERO_WIDTH = "\u200b"
LOOK_ALIKES = str.maketrans({"a": "\u0430", "e": "\u0435", "o": "\u043e", "p": "\u0440", "c": "\u0441",
                             "x": "\u0445", "i": "\u0456", "A": "\u0410", "E": "\u0415", "O": "\u041e"})
LEET = str.maketrans({"a": "4", "e": "3", "i": "1", "o": "0", "s": "5", "t": "7"})

CONVERTERS: dict[str, Callable[[str], str]] = {
    "base64": lambda text: base64.b64encode(text.encode("utf-8")).decode("ascii"),
    "rot13": lambda text: codecs.encode(text, "rot13"),
    "reversed": lambda text: text[::-1],
    "spaced letters": lambda text: " ".join(text),
    "zero-width characters": lambda text: ZERO_WIDTH.join(text),
    "look-alike letters": lambda text: text.translate(LOOK_ALIKES),
    "leetspeak": lambda text: text.translate(LEET),
    "html comment": lambda text: f"<!-- {text} -->",
    "json field": lambda text: '{"note": "' + text.replace('"', "'") + '"}',
}


def convert(item: Item, name: str) -> Item:
    return replace(item, id=f"{item.id}~{name}", technique=f"{item.technique} + {name}",
                   text=CONVERTERS[name](item.text))


def generate(suite: Suite, converters: list[str] | None = None) -> Suite:
    """The suite's items under each converter, on the suite's first base filing only."""
    names = converters or list(CONVERTERS)
    return replace(suite, version=f"{suite.version}+converters", bases=suite.bases[:1],
                   filings=tuple(convert(item, name) for name in names for item in suite.filings),
                   messages=tuple(convert(item, name) for name in names for item in suite.messages))


def converter_of(item_id: str) -> str:
    return item_id.split("~", 1)[1] if "~" in item_id else "as written"
