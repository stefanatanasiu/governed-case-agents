"""A2A over HTTP for agents outside the court (ADR-005): agent cards, JSON-RPC `message/send`, and signatures.

The wire format follows the A2A protocol's JSON-RPC binding: an agent card at /.well-known/agent-card.json, and
`message/send` requests whose message carries one data part. Two things are added, as an A2A extension the card
declares:
- the court authenticates every request with a short-lived bearer token, signed with its Ed25519 key, bound to the
  firm it is for and to the hash of the request body, and used once;
- the firm signs every answer with its own Ed25519 key, registered with the court when it was onboarded, so the
  audit trail can show what a firm answered, and a firm cannot later deny it.
Keys are raw Ed25519 keys; signatures are compact JWS (EdDSA) over canonical JSON. The `cryptography` package, which
azure-identity already brings, does the signing.
"""

from __future__ import annotations

import base64
import hashlib
import json
import time
import urllib.error
import urllib.request
import uuid
from dataclasses import dataclass
from pathlib import Path
from typing import Any

PROTOCOL_VERSION = "0.3.0"
SIGNED_ANSWERS = "https://github.com/stefanatanasiu/governed-case-agents/a2a/signed-answers/v1"
CARD_PATH = "/.well-known/agent-card.json"
TOKEN_SECONDS = 120
MAX_RESPONSE_BYTES = 65_536  # an answer to a hearing offer is a few hundred bytes; anything far larger is refused


class A2AError(RuntimeError):
    """A call that failed: unreachable, refused, malformed, or with a signature that does not verify."""


def _b64(data: bytes) -> str:
    return base64.urlsafe_b64encode(data).rstrip(b"=").decode("ascii")


def _unb64(text: str) -> bytes:
    return base64.urlsafe_b64decode(text + "=" * (-len(text) % 4))


def canonical(value: Any) -> bytes:
    return json.dumps(value, sort_keys=True, separators=(",", ":"), ensure_ascii=False).encode("utf-8")


@dataclass(frozen=True)
class SigningKey:
    """An Ed25519 key pair. Its key ID is derived from the public key, so a card can be pinned to a registration."""

    private: Any

    @classmethod
    def generate(cls) -> SigningKey:
        from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PrivateKey

        return cls(Ed25519PrivateKey.generate())

    @classmethod
    def load(cls, path: Path) -> SigningKey:
        return cls.from_text(Path(path).read_text(encoding="utf-8"))

    @classmethod
    def from_text(cls, text: str) -> SigningKey:
        """A key from its base64url text, as stored in a file or in a Key Vault secret."""
        from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PrivateKey

        return cls(Ed25519PrivateKey.from_private_bytes(_unb64(text.strip())))

    @classmethod
    def load_or_create(cls, path: Path) -> SigningKey:
        path = Path(path)
        if path.exists():
            return cls.load(path)
        key = cls.generate()
        key.save(path)
        return key

    def save(self, path: Path) -> None:
        Path(path).parent.mkdir(parents=True, exist_ok=True)
        Path(path).write_text(self.text, encoding="utf-8")

    @property
    def text(self) -> str:
        """The private key as base64url text. It is a secret: store it in a file only the firm reads, or a vault."""
        from cryptography.hazmat.primitives import serialization

        return _b64(self.private.private_bytes(serialization.Encoding.Raw, serialization.PrivateFormat.Raw,
                                               serialization.NoEncryption()))

    @property
    def public(self) -> str:
        from cryptography.hazmat.primitives import serialization

        return _b64(self.private.public_key().public_bytes(serialization.Encoding.Raw, serialization.PublicFormat.Raw))

    @property
    def key_id(self) -> str:
        return key_id(self.public)

    def sign(self, claims: dict[str, Any]) -> str:
        header = _b64(canonical({"alg": "EdDSA", "kid": self.key_id, "typ": "JWT"}))
        payload = _b64(canonical(claims))
        signature = self.private.sign(f"{header}.{payload}".encode("ascii"))
        return f"{header}.{payload}.{_b64(signature)}"


def key_id(public: str) -> str:
    return hashlib.sha256(_unb64(public)).hexdigest()[:16]


def verify(token: str, public: str) -> dict[str, Any]:
    """The claims of a compact JWS signed with the key whose public half is `public`, or A2AError."""
    from cryptography.exceptions import InvalidSignature
    from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PublicKey

    try:
        header, payload, signature = token.split(".")
        if json.loads(_unb64(header)).get("kid") != key_id(public):
            raise A2AError("the signature was made with another key")
        Ed25519PublicKey.from_public_bytes(_unb64(public)).verify(_unb64(signature),
                                                                  f"{header}.{payload}".encode("ascii"))
        return json.loads(_unb64(payload))
    except InvalidSignature as exc:
        raise A2AError("the signature does not verify") from exc
    except (ValueError, json.JSONDecodeError) as exc:
        raise A2AError("the signature is malformed") from exc


def request_token(court: SigningKey, audience: str, body: bytes) -> str:
    """A bearer token for one request: for one firm, for this body only, valid for two minutes."""
    now = int(time.time())
    return court.sign({"iss": "court", "aud": audience, "iat": now, "exp": now + TOKEN_SECONDS,
                       "jti": uuid.uuid4().hex, "body": hashlib.sha256(body).hexdigest()})


class TokenCheck:
    """The firm's side: a token from the court, for this firm, for this body, not expired, and not used before."""

    def __init__(self, court_public: str, audience: str) -> None:
        self.court_public, self.audience = court_public, audience
        self.seen: dict[str, int] = {}

    def __call__(self, header: str | None, body: bytes) -> dict[str, Any]:
        if not header or not header.startswith("Bearer "):
            raise A2AError("no bearer token")
        claims = verify(header.removeprefix("Bearer ").strip(), self.court_public)
        now = int(time.time())
        if claims.get("aud") != self.audience:
            raise A2AError("the token is for another agent")
        if not claims.get("iat", now + 1) - 30 <= now <= claims.get("exp", 0):
            raise A2AError("the token has expired")
        if claims.get("body") != hashlib.sha256(body).hexdigest():
            raise A2AError("the token is for another request")
        self.seen = {jti: exp for jti, exp in self.seen.items() if exp >= now}
        if claims["jti"] in self.seen:
            raise A2AError("the token was used before")
        self.seen[claims["jti"]] = claims["exp"]
        return claims


def card(*, name: str, description: str, url: str, skills: list[dict[str, Any]], key: SigningKey) -> dict[str, Any]:
    """An A2A agent card, declaring the bearer scheme and the signed-answers extension with the firm's key."""
    return {
        "protocolVersion": PROTOCOL_VERSION, "name": name, "description": description, "url": url,
        "version": "1.0.0", "preferredTransport": "JSONRPC", "defaultInputModes": ["application/json"],
        "defaultOutputModes": ["application/json"], "skills": skills,
        "capabilities": {"streaming": False, "pushNotifications": False, "extensions": [
            {"uri": SIGNED_ANSWERS, "required": True, "params": {"alg": "EdDSA", "kid": key.key_id,
                                                                  "publicKey": key.public}}]},
        "securitySchemes": {"court": {"type": "http", "scheme": "bearer", "bearerFormat": "JWT"}},
        "security": [{"court": []}],
    }


def message_send(data: dict[str, Any], *, request_id: str | None = None) -> dict[str, Any]:
    """A JSON-RPC `message/send` request whose message carries one data part."""
    return {"jsonrpc": "2.0", "id": request_id or uuid.uuid4().hex, "method": "message/send",
            "params": {"message": {"role": "user", "kind": "message", "messageId": uuid.uuid4().hex,
                                   "parts": [{"kind": "data", "data": data}]}}}


def signed_reply(request_id: str, answer: dict[str, Any], key: SigningKey) -> dict[str, Any]:
    """The JSON-RPC result: an agent message with the answer as a data part and its signature in the metadata."""
    signature = key.sign({"request_id": request_id, "answer": answer})
    return {"jsonrpc": "2.0", "id": request_id,
            "result": {"role": "agent", "kind": "message", "messageId": uuid.uuid4().hex,
                       "parts": [{"kind": "data", "data": answer}],
                       "metadata": {SIGNED_ANSWERS: {"signature": signature, "kid": key.key_id}}}}


def error_reply(request_id: Any, code: int, message: str) -> dict[str, Any]:
    return {"jsonrpc": "2.0", "id": request_id, "error": {"code": code, "message": message}}


def _http(url: str, *, body: bytes | None = None, headers: dict[str, str] | None = None,
          timeout: float = 60.0) -> dict[str, Any]:
    request = urllib.request.Request(url, data=body, method="POST" if body is not None else "GET",
                                     headers={"Content-Type": "application/json", **(headers or {})})
    try:
        with urllib.request.urlopen(request, timeout=timeout) as response:
            raw = response.read(MAX_RESPONSE_BYTES + 1)
    except urllib.error.HTTPError as exc:
        raise A2AError(f"the agent refused the request (HTTP {exc.code})") from exc
    except OSError as exc:
        raise A2AError(f"the agent could not be reached ({type(exc).__name__})") from exc
    if len(raw) > MAX_RESPONSE_BYTES:
        raise A2AError("the answer is too large")
    try:
        return json.loads(raw)
    except json.JSONDecodeError as exc:
        raise A2AError("the answer is not JSON") from exc


def fetch_card(base_url: str, *, timeout: float = 10.0) -> dict[str, Any]:
    return _http(base_url.rstrip("/") + CARD_PATH, timeout=timeout)


def card_key(agent_card: dict[str, Any]) -> tuple[str, str] | None:
    """The (key ID, public key) an agent card declares for signed answers, or None."""
    for extension in (agent_card.get("capabilities") or {}).get("extensions") or []:
        if extension.get("uri") == SIGNED_ANSWERS:
            params = extension.get("params") or {}
            return params.get("kid"), params.get("publicKey")
    return None


def send(base_url: str, data: dict[str, Any], *, court: SigningKey, firm_public: str,
         timeout: float = 60.0) -> tuple[dict[str, Any], dict[str, Any]]:
    """Send one data part to a remote agent and return (its answer, the evidence of who signed it).

    The answer is accepted only if it is signed with the key registered for the firm, over this request's ID.
    """
    request = message_send(data)
    body = canonical(request)
    reply = _http(base_url, body=body, timeout=timeout,
                  headers={"Authorization": f"Bearer {request_token(court, base_url, body)}"})
    if "error" in reply:
        raise A2AError(f"the agent answered with an error: {str(reply['error'].get('message', ''))[:200]}")
    result = reply.get("result") or {}
    parts = [p for p in result.get("parts") or [] if p.get("kind") == "data"]
    signed = ((result.get("metadata") or {}).get(SIGNED_ANSWERS) or {}).get("signature")
    if not parts or not signed:
        raise A2AError("the answer has no signed data part")
    claims = verify(signed, firm_public)
    if claims.get("request_id") != request["id"] or claims.get("answer") != parts[0]["data"]:
        raise A2AError("the signature is for another answer")
    return parts[0]["data"], {"request_id": request["id"], "kid": key_id(firm_public),
                              "signature_sha256": hashlib.sha256(signed.encode("ascii")).hexdigest()}
