"""Model-client factory: endpoint and credential selection (offline), plus an opt-in live end-to-end check.

The model clients and azure-identity come from optional extras, so these tests skip when an extra is missing.
"""

import importlib
import os

import pytest

from governed_case_agents.llm import factory

LIVE_VARS = ("GCA_AZURE_SUBSCRIPTION", "GCA_AZURE_TENANT_ID", "GCA_AZURE_OPENAI_BASE_URL", "GCA_AZURE_OPENAI_ENDPOINT",
             "GCA_AZURE_OPENAI_MODEL", "GCA_AZURE_OPENAI_API_VERSION")


def _installed(module: str, name: str) -> bool:
    try:
        return hasattr(importlib.import_module(module), name)
    except ImportError:
        return False


needs_identity = pytest.mark.skipif(not _installed("azure.identity", "AzureCliCredential"),
                                    reason='needs azure-identity (the "foundry" extra)')
needs_openai = pytest.mark.skipif(not _installed("agent_framework.openai", "OpenAIChatClient"),
                                  reason='needs the "openai" extra')


@pytest.fixture
def clean_env(monkeypatch):
    for name in LIVE_VARS:
        monkeypatch.delenv(name, raising=False)
    return monkeypatch


@needs_identity
def test_subscription_selects_that_cli_account(clean_env):
    from azure.identity import AzureCliCredential

    clean_env.setenv("GCA_AZURE_SUBSCRIPTION", "00000000-0000-0000-0000-000000000001")
    credential = factory.make_credential()
    assert isinstance(credential, AzureCliCredential)
    assert credential.subscription == "00000000-0000-0000-0000-000000000001"


@needs_identity
def test_tenant_selects_a_tenant_for_the_current_cli_account(clean_env):
    from azure.identity import AzureCliCredential

    clean_env.setenv("GCA_AZURE_TENANT_ID", "00000000-0000-0000-0000-000000000002")
    assert isinstance(factory.make_credential(), AzureCliCredential)


@needs_identity
def test_default_credential_without_hints(clean_env):
    from azure.identity import DefaultAzureCredential

    assert isinstance(factory.make_credential(), DefaultAzureCredential)


@needs_identity
@needs_openai
def test_v1_base_url_builds_a_client_without_network(clean_env):
    from agent_framework.openai import OpenAIChatClient

    clean_env.setenv("GCA_AZURE_OPENAI_MODEL", "gpt-test")
    clean_env.setenv("GCA_AZURE_OPENAI_BASE_URL", "https://example.services.ai.azure.com/openai/v1")
    clean_env.setenv("GCA_AZURE_SUBSCRIPTION", "00000000-0000-0000-0000-000000000001")
    assert isinstance(factory.make_live_client("azure_openai"), OpenAIChatClient)
    assert factory.live_model_id("azure_openai") == "azure_openai:gpt-test"


@needs_openai
def test_missing_settings_fail_with_a_clear_message(clean_env):
    with pytest.raises(RuntimeError, match="GCA_AZURE_OPENAI_MODEL"):
        factory.make_live_client("azure_openai")


@needs_identity
@needs_openai
@pytest.mark.live
@pytest.mark.skipif(os.environ.get("GCA_LIVE_TESTS") != "1", reason="set GCA_LIVE_TESTS=1 and the GCA_* model settings")
async def test_live_model_runs_the_slice_end_to_end(tmp_path, filing):
    from governed_case_agents.scenarios.eu_payment_order.runtime import Runtime
    from governed_case_agents.scenarios.eu_payment_order.workflow import start_matter

    rt = Runtime.create(tmp_path, provider="azure_openai")
    run = await start_matter(rt, filing("EPO-2026-0002"))
    assert run.state in {"Deficient", "NeedsAttention"}
    assert rt.store.outbox("EPO-2026-0002") == []
    assert rt.audit.verify("EPO-2026-0002").ok
