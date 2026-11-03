"""A cached Microsoft Entra bearer token for the REST calls made outside the model clients (translator, decisions)."""

from __future__ import annotations

import threading
import time
from typing import Any

SCOPE = "https://cognitiveservices.azure.com/.default"


class BearerToken:
    """Fetches a token on first use and again shortly before it expires. Safe to share between threads."""

    def __init__(self, credential: Any, scope: str = SCOPE, *, margin_seconds: int = 300) -> None:
        self.credential = credential
        self.scope = scope
        self.margin = margin_seconds
        self._token: Any = None
        self._lock = threading.Lock()

    def header(self) -> str:
        with self._lock:
            if self._token is None or self._token.expires_on - self.margin < time.time():
                self._token = self.credential.get_token(self.scope)
            return f"Bearer {self._token.token}"
