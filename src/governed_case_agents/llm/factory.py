"""Chat-client factory. `scripted` needs nothing; the live providers need the optional extras and an Entra sign-in.

Environment variables:
- azure_openai (pip install -e .[openai,foundry]):
  GCA_AZURE_OPENAI_MODEL      deployment name, e.g. gpt-6-astra
  GCA_AZURE_OPENAI_BASE_URL   full v1 base URL, e.g. https://<resource>.services.ai.azure.com/openai/v1
  or GCA_AZURE_OPENAI_ENDPOINT (+ optional GCA_AZURE_OPENAI_API_VERSION) for a classic resource endpoint
- foundry (pip install -e .[foundry]):
  GCA_FOUNDRY_PROJECT_ENDPOINT, GCA_FOUNDRY_MODEL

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

PROVIDERS = ("scripted", "azure_openai", "foundry")
CLI_TIMEOUT_SECONDS = 60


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


def make_live_client(provider: str) -> Any:
    if provider == "azure_openai":
        from agent_framework.openai import OpenAIChatClient

        model = _require("GCA_AZURE_OPENAI_MODEL")
        base_url = os.environ.get("GCA_AZURE_OPENAI_BASE_URL")
        if base_url:
            return OpenAIChatClient(model=model, base_url=base_url, credential=make_credential())
        return OpenAIChatClient(model=model, azure_endpoint=_require("GCA_AZURE_OPENAI_ENDPOINT"),
                                api_version=os.environ.get("GCA_AZURE_OPENAI_API_VERSION"),
                                credential=make_credential())
    if provider == "foundry":
        from agent_framework.foundry import FoundryChatClient

        return FoundryChatClient(project_endpoint=_require("GCA_FOUNDRY_PROJECT_ENDPOINT"),
                                 model=_require("GCA_FOUNDRY_MODEL"), credential=make_credential())
    raise ValueError(f"Unknown live provider '{provider}'. Choose one of {PROVIDERS[1:]}")


def live_model_id(provider: str) -> str:
    variable = {"azure_openai": "GCA_AZURE_OPENAI_MODEL", "foundry": "GCA_FOUNDRY_MODEL"}.get(provider)
    return f"{provider}:{os.environ.get(variable, 'unknown') if variable else 'unknown'}"
