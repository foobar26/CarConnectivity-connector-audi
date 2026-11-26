"""Audi EU — interactive myAudi Auth0 login (authorization code + PKCE).

Since 2026-10 the CARIAD BFF refuses the IDK token exchange (both the
``authorization_code`` exchange and, since 2026-10-12, the ``refresh_token``
grant) with ``400 invalid assertion headers``: it wants a Google Play Integrity
attestation that only the official app on a genuine phone can produce. The
device-code grant was revoked for this client before that (``403
unauthorized_client``). Neither cold-start nor refresh can complete off-device
on the IDK endpoint any more, which broke the Architecture-A refresh path.

What the vendor left open is the login the myAudi app itself uses: the **Auth0
tenant at ``group.identity.vwgroup.io``**, with the same myAudi public client,
PKCE, and a ``localhost`` callback URL registered on that client. That token
endpoint does **not** ask for an assertion header, and the access token it
issues (audience ``https://api.cariad.com``) is accepted by the CARIAD vehicle
API (``emea.bff.cariad.digital/vehicle/v1/...``) directly — no AZS / MBB
exchange in between. Its refresh grant is also un-attested, so once a refresh
token is obtained the connector self-refreshes off-device indefinitely.

Credit: the discovery and design are @majd's, shipped in
audiconnect/audi_connect_ha PR #905 (MIT, merged 2026-11-08) and ported into
its-me-prash/vwgroup-connect-ha PR #2060. This module ports that design into
this connector's sync/``requests`` session model.

Flow (one-time, via ``tools/audi_auth0_login.py``):

1. Generate a PKCE verifier/challenge pair and an OAuth ``state``.
2. Open the ``/authorize`` URL in a browser and sign in with the myAudi account.
   Auth0 redirects to ``http://localhost:8080/myaudi-callback?code=...&state=...``,
   which the browser cannot load — an expected connection error.
3. Copy the full URL from the address bar. ``parse_callback_url`` checks
   host/path/state and extracts the code.
4. ``AudiAuth0Grant.exchange_code`` trades code + verifier for tokens. The
   refresh token is seeded into the connector, which refreshes it here (not at
   the IDK endpoint) from then on.

This module logs no token material (see the ``*_rejected`` branches, which log
only the HTTP status and the OAuth ``error`` code).
"""

from __future__ import annotations

import base64
import hashlib
import json
import logging
import secrets
import time
from typing import TYPE_CHECKING
from urllib.parse import parse_qs, quote, urlencode, urlparse

import requests
from carconnectivity.errors import AuthenticationError, TemporaryAuthenticationError

if TYPE_CHECKING:
    from typing import Any, Dict, Optional, Tuple

LOG: logging.Logger = logging.getLogger("carconnectivity.connectors.audi.auth")

# ``session.metadata`` key marking a session whose tokens were minted by the
# Auth0 flow, so refresh() routes to the Auth0 endpoint (not the dead IDK one)
# and the routing survives restarts (metadata is persisted by session_manager).
STRATEGY_AUDI_AUTH0 = "audi_auth0"
# ``session.metadata[METADATA_STRATEGY_KEY]`` holds that marker.
METADATA_STRATEGY_KEY = "auth_strategy"

AUTH0_AUTHORIZE_URL = "https://group.identity.vwgroup.io/authorize"
AUTH0_TOKEN_URL = "https://group.identity.vwgroup.io/oauth/token"
AUTH0_AUDIENCE = "https://api.cariad.com"
# ``email`` is requested on top of ``openid profile offline_access`` so the
# id_token carries the account e-mail (used only to confirm the sign-in to the
# user; the tenant accepts the scope and returns the claim).
AUTH0_SCOPE = "openid profile email offline_access"
# Registered on the myAudi public client — a different localhost port answers
# ``unauthorized_client - Callback URL mismatch`` (upstream live-checked
# 2026-11-08), so this exact value matters.
AUTH0_REDIRECT_URI = "http://localhost:8080/myaudi-callback"

# The myAudi Android public (PKCE) client, same id used by the IDK flow.
AUDI_AUTH0_CLIENT_ID = "09b6cbec-cd19-4589-82fd-363dfa8c24da@apps_vw-dilab_com"

_USER_AGENT = "Android/5.8.1 (Build 800344777.root project 'myaudi_android'.ext.buildTime) Android/13"
_REQUEST_TIMEOUT_S = 30

# Refresh rejections that mean the refresh token itself is dead and only a new
# interactive sign-in can help. Anything else degrades to a transient retry.
_HARD_REFRESH_ERRORS = frozenset({"invalid_grant"})

# Error keys raised by parse_callback_url, mapped to messages by the helper CLI.
ERR_INVALID_CALLBACK = "invalid_auth0_callback"
ERR_DENIED = "auth0_denied"


def generate_pkce() -> "Tuple[str, str, str]":
    """Return ``(code_verifier, code_challenge, state)`` for one sign-in."""
    verifier = secrets.token_urlsafe(48)
    digest = hashlib.sha256(verifier.encode("ascii")).digest()
    challenge = base64.urlsafe_b64encode(digest).decode("ascii").rstrip("=")
    return verifier, challenge, secrets.token_urlsafe(24)


def build_authorization_url(client_id: str, code_challenge: str, state: str, *, ui_locales: str = "") -> str:
    """Return the ``/authorize`` URL the user opens in a browser."""
    params: "Dict[str, str]" = {
        "client_id": client_id,
        "audience": AUTH0_AUDIENCE,
        "redirect_uri": AUTH0_REDIRECT_URI,
        "response_type": "code",
        "scope": AUTH0_SCOPE,
        "code_challenge": code_challenge,
        "code_challenge_method": "S256",
        "state": state,
    }
    if ui_locales:
        params["ui_locales"] = ui_locales
    return f"{AUTH0_AUTHORIZE_URL}?{urlencode(params, quote_via=quote)}"


def parse_callback_url(callback_url: str, expected_state: str) -> str:
    """Validate the pasted callback URL and return its authorization code.

    Raises:
        ValueError(ERR_INVALID_CALLBACK): the URL is not the registered callback,
            carries no code, or its ``state`` is not the one this sign-in issued
            (a stale paste would otherwise be exchanged against the wrong verifier).
        ValueError(ERR_DENIED): Auth0 reported an ``error`` (user cancelled or
            consent refused).
    """
    raw = (callback_url or "").strip()
    # Tolerate a paste without the scheme ("localhost:8080/myaudi-callback?...").
    if raw.startswith("localhost"):
        raw = "http://" + raw
    parsed = urlparse(raw)
    expected = urlparse(AUTH0_REDIRECT_URI)
    if (parsed.scheme, parsed.hostname, parsed.port, parsed.path.rstrip("/")) != (
        expected.scheme,
        expected.hostname,
        expected.port,
        expected.path,
    ):
        raise ValueError(ERR_INVALID_CALLBACK)
    params = parse_qs(parsed.query)
    if params.get("error"):
        raise ValueError(ERR_DENIED)
    state = (params.get("state") or [""])[0]
    code = (params.get("code") or [""])[0]
    if not code or not state or not secrets.compare_digest(state, expected_state):
        raise ValueError(ERR_INVALID_CALLBACK)
    return code


def id_token_claims(id_token: "Optional[str]") -> "Dict[str, Any]":
    """Decode the public payload of a JWT (no signature check). Never raises."""
    try:
        parts = (id_token or "").split(".")
        if len(parts) < 2:
            return {}
        payload = parts[1] + "=" * (-len(parts[1]) % 4)
        claims = json.loads(base64.urlsafe_b64decode(payload))
    except (ValueError, TypeError, json.JSONDecodeError):
        return {}
    return claims if isinstance(claims, dict) else {}


def _oauth_error(payload: "Any") -> "Tuple[str, str]":
    if not isinstance(payload, dict):
        return "", ""
    return str(payload.get("error") or ""), str(payload.get("error_description") or "")


class AudiAuth0Grant:
    """Token client for the myAudi Auth0 public client (sync / ``requests``).

    ``websession`` is a :class:`requests.Session`; the connector passes its own
    ``self.websession`` so the grant shares its retry/proxy configuration, while
    the standalone login helper passes a throwaway session.
    """

    def __init__(self, websession: "requests.Session", client_id: "Optional[str]" = None) -> None:
        self._session = websession
        self._client_id = client_id or AUDI_AUTH0_CLIENT_ID

    @property
    def client_id(self) -> str:
        return self._client_id

    def authorization_url(self, code_challenge: str, state: str, *, ui_locales: str = "") -> str:
        return build_authorization_url(self._client_id, code_challenge, state, ui_locales=ui_locales)

    def _post_token(self, data: "Dict[str, str]", context: str) -> "Tuple[int, Any]":
        # Encode by hand so the scope's spaces travel as %20 (what the app sends)
        # rather than requests' form-encoding "+".
        body = urlencode(data, quote_via=quote)
        headers = {
            "Accept": "application/json",
            "Accept-Charset": "utf-8",
            "Content-Type": "application/x-www-form-urlencoded",
            "User-Agent": _USER_AGENT,
        }
        try:
            response = self._session.post(
                AUTH0_TOKEN_URL,
                data=body,
                headers=headers,
                allow_redirects=False,
                timeout=_REQUEST_TIMEOUT_S,
            )
        except requests.RequestException as exc:
            raise TemporaryAuthenticationError(f"{context}: request failed ({type(exc).__name__})") from exc
        try:
            payload = response.json()
        except ValueError:
            payload = None
        return response.status_code, payload

    @staticmethod
    def _to_token(payload: "Dict[str, Any]", *, fallback_refresh: str = "", fallback_id: str = "") -> "Dict[str, Any]":
        """Shape an Auth0 token response like the session's stored token dict."""
        expires_in = int(payload.get("expires_in") or 3600)
        token: "Dict[str, Any]" = {
            "access_token": str(payload.get("access_token") or ""),
            "token_type": str(payload.get("token_type") or "bearer"),
            "id_token": str(payload.get("id_token") or "") or fallback_id,
            "refresh_token": str(payload.get("refresh_token") or "") or fallback_refresh,
            "expires_in": expires_in,
            # Mirror the session's own 60s safety margin on IDK refreshes.
            "expires_at": time.time() + expires_in - 60,
        }
        return token

    def exchange_code(self, code: str, code_verifier: str) -> "Dict[str, Any]":
        """Trade the authorization code for a token dict. Raises on refusal."""
        status, payload = self._post_token(
            {
                "client_id": self._client_id,
                "grant_type": "authorization_code",
                "code": code,
                "code_verifier": code_verifier,
                "redirect_uri": AUTH0_REDIRECT_URI,
            },
            "Auth0 code exchange",
        )
        if status != 200 or not isinstance(payload, dict) or "access_token" not in payload:
            err, desc = _oauth_error(payload)
            LOG.warning(
                "Audi Auth0 code exchange rejected: HTTP %d %s (%d-byte description withheld)",
                status,
                err or "(no error code)",
                len(desc),
            )
            raise AuthenticationError(f"Auth0 code exchange rejected: HTTP {status} {err}".rstrip())
        token = self._to_token(payload)
        if not token["refresh_token"]:
            raise AuthenticationError("Auth0 did not issue a refresh token")
        if not token["id_token"]:
            raise AuthenticationError("Auth0 did not issue an id_token")
        LOG.info("Audi Auth0 sign-in succeeded (expires_in=%ss)", payload.get("expires_in"))
        return token

    def refresh(self, refresh_token: str, *, id_token: str = "") -> "Dict[str, Any]":
        """Refresh at the Auth0 token endpoint.

        ``invalid_grant`` means the refresh token is dead -> ``AuthenticationError``
        so the caller stops and a new browser sign-in is required. Everything else
        (5xx, network, odd body) -> ``TemporaryAuthenticationError`` so the next
        poll simply retries. An unrotated refresh token is kept, and so is the
        previous ``id_token`` when the response carries none.
        """
        status, payload = self._post_token(
            {
                "client_id": self._client_id,
                "grant_type": "refresh_token",
                "refresh_token": refresh_token,
                "audience": AUTH0_AUDIENCE,
                "scope": AUTH0_SCOPE,
            },
            "Auth0 refresh",
        )
        if status != 200 or not isinstance(payload, dict) or "access_token" not in payload:
            err, desc = _oauth_error(payload)
            if err in _HARD_REFRESH_ERRORS:
                LOG.warning(
                    "Audi Auth0 refresh token rejected (%s) - a new browser sign-in is needed",
                    err,
                )
                raise AuthenticationError(f"Auth0 refresh rejected: HTTP {status} {err}")
            raise TemporaryAuthenticationError(
                f"Auth0 refresh: transient rejection HTTP {status} "
                f"{err or '(no error code)'} ({len(desc)}-byte description withheld)"
            )
        return self._to_token(payload, fallback_refresh=refresh_token, fallback_id=id_token)
