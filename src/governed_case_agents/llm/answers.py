"""Reading a model's structured answer: the first complete JSON object in it, and nothing else."""

from __future__ import annotations

import json


def json_object(text: str | None) -> str:
    """The first complete JSON object in a model's answer, as text.

    Models sometimes wrap the object in a code fence or add a sentence after it, and that sentence may hold braces
    of its own. The answer is the first object that parses; whatever follows it is ignored, never merged in. Raises
    ValueError when there is none.
    """
    text = text or ""
    decoder = json.JSONDecoder()
    start = text.find("{")
    while start >= 0:
        try:
            _, end = decoder.raw_decode(text, start)
        except json.JSONDecodeError:
            start = text.find("{", start + 1)
            continue
        return text[start:end]
    raise ValueError("the answer contains no JSON object")
