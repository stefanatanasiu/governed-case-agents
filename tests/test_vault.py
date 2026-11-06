"""WP-10: secrets come from Key Vault when the app starts; local settings win, and a failure never stops the app."""

import urllib.error

from governed_case_agents.core import vault


class Credential:
    def get_token(self, scope):
        assert scope == vault.SCOPE

        class Token:
            token, expires_on = "t", 10**10

        return Token()


def test_missing_settings_are_read_from_the_vault_and_local_ones_win(monkeypatch):
    monkeypatch.setenv("GCA_KEY_VAULT_URL", "https://kv-test.vault.azure.net/")
    monkeypatch.delenv("APPLICATIONINSIGHTS_CONNECTION_STRING", raising=False)
    monkeypatch.setenv("GCA_COURT_A2A_KEY", "local")
    asked = []

    def read(url, name, token, timeout=10.0):
        asked.append(name)
        return "InstrumentationKey=from-the-vault"

    monkeypatch.setattr(vault, "read_secret", read)
    notes = vault.load_into_environment(Credential())
    assert asked == ["appinsights-connection-string"], "a variable already set is not read"
    assert vault.os.environ["APPLICATIONINSIGHTS_CONNECTION_STRING"] == "InstrumentationKey=from-the-vault"
    assert vault.os.environ["GCA_COURT_A2A_KEY"] == "local" and len(notes) == 1


def test_a_missing_secret_is_skipped_and_a_failure_is_reported(monkeypatch):
    monkeypatch.setenv("GCA_KEY_VAULT_URL", "https://kv-test.vault.azure.net/")
    monkeypatch.delenv("APPLICATIONINSIGHTS_CONNECTION_STRING", raising=False)
    monkeypatch.delenv("GCA_COURT_A2A_KEY", raising=False)

    def read(url, name, token, timeout=10.0):
        if name == "court-a2a-key":
            return None
        raise urllib.error.URLError("unreachable")

    monkeypatch.setattr(vault, "read_secret", read)
    notes = vault.load_into_environment(Credential())
    assert notes == ["APPLICATIONINSIGHTS_CONNECTION_STRING: not read from the vault (URLError)"]
    assert "APPLICATIONINSIGHTS_CONNECTION_STRING" not in vault.os.environ


def test_without_a_vault_nothing_is_read(monkeypatch):
    monkeypatch.delenv("GCA_KEY_VAULT_URL", raising=False)
    assert vault.load_into_environment(Credential()) == []
