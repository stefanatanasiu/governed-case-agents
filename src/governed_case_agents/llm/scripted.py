"""A deterministic stand-in for an LLM.

The client is composed from the same Agent Framework layers as the production clients (function invocation
and chat middleware on top of `BaseChatClient`), so agents, tools and policy middleware run their real code
paths. Only the "model" is replaced: a script decides the next assistant message from the conversation.
"""

from __future__ import annotations

import json
from collections.abc import Callable, Sequence
from typing import Any

from agent_framework import BaseChatClient, ChatMiddlewareLayer, ChatResponse, Content, FunctionInvocationLayer, Message

Script = Callable[[list[Message]], Message]


class ScriptedChatClient(FunctionInvocationLayer, ChatMiddlewareLayer, BaseChatClient):
    def __init__(self, script: Script, *, model_id: str = "scripted-model-0.1", **kwargs: Any) -> None:
        super().__init__(**kwargs)
        self._script = script
        self.model_id = model_id

    async def _inner_get_response(self, *, messages: Sequence[Message], stream: bool, options: Any,
                                  **kwargs: Any) -> ChatResponse:
        if stream:
            raise NotImplementedError("The scripted model does not stream")
        # A real model gets the agent's instructions as its system prompt; the script sees them the same way.
        instructions = options.get("instructions") if isinstance(options, dict) else None
        conversation = [Message("system", [Content.from_text(instructions)]), *messages] if instructions else list(
            messages)
        return ChatResponse(messages=[self._script(conversation)], model=self.model_id)


def tool_results(messages: list[Message]) -> list[tuple[str, dict[str, Any], str]]:
    """Return (tool name, arguments, result) for every completed tool call in the conversation, in order."""
    calls: dict[str, tuple[str, dict[str, Any]]] = {}
    results = []
    for message in messages:
        for content in message.contents:
            if content.type == "function_call":
                args = content.arguments
                if isinstance(args, str):
                    args = json.loads(args or "{}")
                calls[content.call_id] = (content.name, dict(args or {}))
            elif content.type == "function_result" and content.call_id in calls:
                name, args = calls[content.call_id]
                results.append((name, args, str(content.result)))
    return results


def first_user_text(messages: list[Message]) -> str:
    for message in messages:
        if message.role == "user":
            return " ".join(c.text for c in message.contents if c.type == "text" and c.text)
    return ""


def system_text(messages: list[Message]) -> str:
    """The agent's instructions, as the model receives them."""
    return " ".join(c.text for message in messages if message.role == "system"
                    for c in message.contents if c.type == "text" and c.text)
