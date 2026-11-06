"""Secrets from Azure Key Vault, read with the app's managed identity when it starts (WP-10).

The vault accepts no public traffic, so the platform's Key Vault references cannot reach it: the app reads the
secrets itself, over the private endpoint in its virtual network. `GCA_KEY_VAULT_URL` names the vault. Each secret
fills an environment variable that is not already set, so local settings always win. A secret that is missing from
the vault is skipped; any other failure is reported and the app starts without that secret.
"""

from __future__ import annotations

import json
import os
import urllib.error
import urllib.request

from .entra import BearerToken

SCOPE = "https://vault.azure.net/.default"
API_VERSION = "7.4"
# Environment variable: secret name in the vault.
SECRETS = {
    "APPLICATIONINSIGHTS_CONNECTION_STRING": "appinsights-connection-string",
    "GCA_COURT_A2A_KEY": "court-a2a-key",  # the court's A2A signing key, once firms are onboarded over HTTP
}


def read_secret(vault_url: str, name: str, token: BearerToken, *, timeout: float = 10.0) -> str | None:
    """The secret's current value, or None if the vault has no such secret."""
    request = urllib.request.Request(f"{vault_url.rstrip('/')}/secrets/{name}?api-version={API_VERSION}",
                                     headers={"Authorization": token.header(), "Accept": "application/json"})
    try:
        with urllib.request.urlopen(request, timeout=timeout) as response:
            return json.load(response)["value"]
    except urllib.error.HTTPError as exc:
        if exc.code == 404:
            return None
        raise


def load_into_environment(credential: object | None = None) -> list[str]:
    """Set each missing environment variable from the vault. Returns what happened, one line per secret."""
    vault_url = os.environ.get("GCA_KEY_VAULT_URL", "").strip()
    wanted = {variable: name for variable, name in SECRETS.items() if not os.environ.get(variable)}
    if not vault_url or not wanted:
        return []
    if credential is None:
        from azure.identity import DefaultAzureCredential

        credential = DefaultAzureCredential()
    token = BearerToken(credential, SCOPE)
    notes = []
    for variable, name in wanted.items():
        try:
            value = read_secret(vault_url, name, token)
        except Exception as exc:  # only the type: a message can name the principal or the network
            notes.append(f"{variable}: not read from the vault ({type(exc).__name__})")
            continue
        if value is None:
            continue
        os.environ[variable] = value
        notes.append(f"{variable}: read from the vault ({name})")
    return notes
