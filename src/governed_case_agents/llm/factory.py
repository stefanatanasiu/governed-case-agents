"""Chat-client factory. `scripted` needs nothing; the live providers need the optional extras and an Entra sign-in.

Environment variables:
- azure_openai (pip install -e .[openai,foundry]):
  GCA_AZURE_OPENAI_MODEL      lead deployment, e.g. mistral-large-4-latest
  GCA_AZURE_OPENAI_BASE_URL   full v1 base URL, e.g. https://<resource>.services.ai.azure.com/openai/v1
  or GCA_AZURE_OPENAI_ENDPOINT (+ optional GCA_AZURE_OPENAI_API_VERSION) for a classic resource endpoint
- foundry (pip install -e .[foundry]):
  GCA_FOUNDRY_PROJECT_ENDPOINT, GCA_FOUNDRY_MODEL
- GCA_CRITIC_MODEL (optional, azure_openai only): a deployment from another model family on the same resource,
  such as gpt-6.3-astra, for the critics that review drafts. Without it, critics use the main model.
- GCA_DECISION_MODEL (optional, azure_openai only): a Microsoft-Decision-1 deployment on the same resource, such as
  Decision-1, for the injection gate (ADR-013). Without it, the gate takes the safe path for every filing. The
  caller needs a role with the AIServices provider action, such as Foundry User.

Credentials (Microsoft Entra ID only; no API keys):
- GCA_AZURE_SUBSCRIPTION  use the Azure CLI account that owns this subscription, without changing the CLI's
                          default account. Use it when the model lives in another tenant.
- GCA_AZURE_TENANT_ID     use the Azure CLI's current account, with a token for this tenant.
- neither                 DefaultAzureCredential.
The caller needs a data-plane role on the resource, such as Cognitive Services OpenAI User. Owner is not enough.
"""

from __future__ import annotations

import os
from typing import Any
from urllib.parse import urlsplit

PROVIDERS = ("scripted", "azure_openai", "foundry")
CLI_TIMEOUT_SECONDS = 60
CHAT_COMPLETIONS_FAMILIES = ("grok", "gpt-oss", "mistral", "deepseek", "llama")


def _require(name: str) -> str:
    value = os.environ.get(name)
    if not value:
        raise RuntimeError(f"Set {name} to use this model provider")
    return value


def make_credential() -> Any:
    from azure.identity import AzureCliCredential, DefaultAzureCredential

    subscription = os.environ.get("GCA_AZURE_SUBSCRIPTION")
    if subscription:
        return AzureCliCredential(subscription=subscription, process_timeout=CLI_TIMEOUT_SECONDS)
    tenant = os.environ.get("GCA_AZURE_TENANT_ID")
    if tenant:
        return AzureCliCredential(tenant_id=tenant, process_timeout=CLI_TIMEOUT_SECONDS)
    return DefaultAzureCredential()


def _uses_chat_completions(model: str) -> bool:
    """Families for which this workflow uses the Chat Completions tool loop."""
    return model.lower().startswith(CHAT_COMPLETIONS_FAMILIES)


def make_live_client(provider: str, model: str | None = None) -> Any:
    """The generative model's client. `model` names another deployment on the same resource, for the bake-off."""
    if provider == "azure_openai":
        from agent_framework.openai import OpenAIChatClient, OpenAIChatCompletionClient

        model = model or _require("GCA_AZURE_OPENAI_MODEL")
        kind = OpenAIChatCompletionClient if _uses_chat_completions(model) else OpenAIChatClient
        base_url = os.environ.get("GCA_AZURE_OPENAI_BASE_URL")
        if base_url:
            return kind(model=model, base_url=base_url, credential=make_credential())
        return kind(model=model, azure_endpoint=_require("GCA_AZURE_OPENAI_ENDPOINT"),
                    api_version=os.environ.get("GCA_AZURE_OPENAI_API_VERSION"), credential=make_credential())
    if provider == "foundry":
        from agent_framework.foundry import FoundryChatClient

        return FoundryChatClient(project_endpoint=_require("GCA_FOUNDRY_PROJECT_ENDPOINT"),
                                 model=model or _require("GCA_FOUNDRY_MODEL"), credential=make_credential())
    raise ValueError(f"Unknown live provider '{provider}'. Choose one of {PROVIDERS[1:]}")


def live_model_id(provider: str) -> str:
    variable = {"azure_openai": "GCA_AZURE_OPENAI_MODEL", "foundry": "GCA_FOUNDRY_MODEL"}.get(provider)
    return f"{provider}:{os.environ.get(variable, 'unknown') if variable else 'unknown'}"


def make_critic_client(provider: str) -> tuple[Any, str] | None:
    """A second model family for critics (ADR-007, ADR-008), if GCA_CRITIC_MODEL names one on the same resource.

    The tool-free reviewer uses Chat Completions, including when a GPT deployment reviews a Mistral draft.
    """
    model = os.environ.get("GCA_CRITIC_MODEL")
    if provider != "azure_openai" or not model:
        return None
    from agent_framework.openai import OpenAIChatCompletionClient

    base_url = os.environ.get("GCA_AZURE_OPENAI_BASE_URL")
    if base_url:
        client = OpenAIChatCompletionClient(model=model, base_url=base_url, credential=make_credential())
    else:
        client = OpenAIChatCompletionClient(model=model, azure_endpoint=_require("GCA_AZURE_OPENAI_ENDPOINT"),
                                            api_version=os.environ.get("GCA_AZURE_OPENAI_API_VERSION"),
                                            credential=make_credential())
    return client, f"{provider}:{model}"


def make_translator(provider: str) -> Any | None:
    """Azure AI Translator on the same AI Services resource as the model, or GCA_TRANSLATOR_URL; None offline."""
    if provider != "azure_openai":
        return None
    url = os.environ.get("GCA_TRANSLATOR_URL")
    if not url:
        base = os.environ.get("GCA_AZURE_OPENAI_BASE_URL") or os.environ.get("GCA_AZURE_OPENAI_ENDPOINT")
        if not base:
            return None
        url = f"https://{urlsplit(base).netloc}/translator/text/v3.0/translate"
    from ..core.translation import AzureTranslator

    return AzureTranslator(url, make_credential())


def make_decider(provider: str) -> Any | None:
    """Microsoft-Decision-1 (ADR-013) on the model's resource, if GCA_DECISION_MODEL names its deployment."""
    deployment = os.environ.get("GCA_DECISION_MODEL")
    if provider != "azure_openai" or not deployment:
        return None
    url = os.environ.get("GCA_DECISION_URL")
    if not url:
        base = os.environ.get("GCA_AZURE_OPENAI_BASE_URL") or os.environ.get("GCA_AZURE_OPENAI_ENDPOINT")
        if not base:
            return None
        url = f"https://{urlsplit(base).netloc}/providers/microsoft/v1/systemone"
    from ..core.decisions import FoundryDecisionClient

    return FoundryDecisionClient(url, deployment, make_credential())
