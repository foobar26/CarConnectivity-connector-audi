"""Tests for the myAudi Auth0 (authorization code + PKCE) authentication path.

Since 2026-10 CARIAD gates the IDK token exchange (cold start and the
``refresh_token`` grant) behind Play Integrity attestation, which cannot be
produced off-device. The myAudi app's Auth0 login at ``group.identity.vwgroup.io``
is un-attested and its access token is accepted by the CARIAD vehicle API
directly, so the connector obtains a refresh token once via the Auth0 flow and
refreshes itself there from then on. These tests cover that seam offline (no
network): PKCE/URL building, callback parsing, the token client (exchange +
refresh classification), the session's refresh routing (strategy marker selects
Auth0 vs IDK), and the Auth0 seeding helpers.
"""

from __future__ import annotations

from unittest.mock import MagicMock

import pytest

from carconnectivity.errors import AuthenticationError, TemporaryAuthenticationError

from carconnectivity_connectors.audi.auth.audi_auth0 import (
    AUDI_AUTH0_CLIENT_ID,
    AUTH0_AUDIENCE,
    AUTH0_TOKEN_URL,
    ERR_DENIED,
    ERR_INVALID_CALLBACK,
    METADATA_STRATEGY_KEY,
    STRATEGY_AUDI_AUTH0,
    AudiAuth0Grant,
    build_authorization_url,
    generate_pkce,
    id_token_claims,
    parse_callback_url,
)
from carconnectivity_connectors.audi.auth.session_manager import SessionUser
from carconnectivity_connectors.audi.auth.token_provider import (
    seed_auth0_refresh_token,
    seed_auth0_refresh_token_from_file,
)
from carconnectivity_connectors.audi.auth.we_connect_session_audi import (
    StrategyNotSupportedError,
    WeConnectSession,
)


def _session() -> WeConnectSession:
    """A session with no network set up (its websession is mocked per-test)."""
    return WeConnectSession(session_user=SessionUser("user@example.com", "secret-pw"), cache={})


def _response(status: int, payload):
    """A fake ``requests`` response whose ``.json()`` returns `payload`."""
    resp = MagicMock()
    resp.status_code = status
    if payload is None:
        resp.json.side_effect = ValueError("no json")
    else:
        resp.json.return_value = payload
    return resp


# --------------------------------------------------------------------------- PKCE / URL


class TestPkceAndUrl:
    def test_generate_pkce_shapes(self) -> None:
        verifier, challenge, state = generate_pkce()
        assert len(verifier) >= 43  # 48 bytes url-safe
        assert "=" not in challenge  # base64url, no padding
        assert verifier != challenge != state

    def test_authorization_url_carries_pkce_and_fixed_params(self) -> None:
        url = build_authorization_url("CID", "CHAL", "STATE")
        assert url.startswith("https://group.identity.vwgroup.io/authorize?")
        # Spaces in the scope travel as %20, not '+'.
        assert "scope=openid%20profile%20email%20offline_access" in url
        assert "code_challenge=CHAL" in url
        assert "code_challenge_method=S256" in url
        assert "state=STATE" in url
        assert "audience=https%3A%2F%2Fapi.cariad.com" in url
        assert "response_type=code" in url

    def test_authorization_url_optional_ui_locales(self) -> None:
        assert "ui_locales" not in build_authorization_url("C", "H", "S")
        assert "ui_locales=de-DE" in build_authorization_url("C", "H", "S", ui_locales="de-DE")


# --------------------------------------------------------------------------- callback


class TestParseCallback:
    def test_happy_path(self) -> None:
        assert parse_callback_url("http://localhost:8080/myaudi-callback?code=ABC&state=S", "S") == "ABC"

    def test_tolerates_missing_scheme(self) -> None:
        assert parse_callback_url("localhost:8080/myaudi-callback?code=ABC&state=S", "S") == "ABC"

    def test_tolerates_trailing_slash(self) -> None:
        assert parse_callback_url("http://localhost:8080/myaudi-callback/?code=ABC&state=S", "S") == "ABC"

    def test_wrong_host_or_port_rejected(self) -> None:
        with pytest.raises(ValueError, match=ERR_INVALID_CALLBACK):
            parse_callback_url("http://localhost:9999/myaudi-callback?code=X&state=S", "S")
        with pytest.raises(ValueError, match=ERR_INVALID_CALLBACK):
            parse_callback_url("http://evil.example/myaudi-callback?code=X&state=S", "S")

    def test_state_mismatch_rejected(self) -> None:
        with pytest.raises(ValueError, match=ERR_INVALID_CALLBACK):
            parse_callback_url("http://localhost:8080/myaudi-callback?code=X&state=OTHER", "S")

    def test_missing_code_rejected(self) -> None:
        with pytest.raises(ValueError, match=ERR_INVALID_CALLBACK):
            parse_callback_url("http://localhost:8080/myaudi-callback?state=S", "S")

    def test_error_param_is_denied(self) -> None:
        with pytest.raises(ValueError, match=ERR_DENIED):
            parse_callback_url("http://localhost:8080/myaudi-callback?error=access_denied&state=S", "S")


class TestIdTokenClaims:
    def test_decodes_payload(self) -> None:
        # {"email":"a@b.c"} base64url, no padding, as the middle JWT segment.
        jwt = "h.eyJlbWFpbCI6ImFAYi5jIn0.s"
        assert id_token_claims(jwt).get("email") == "a@b.c"

    def test_garbage_returns_empty(self) -> None:
        assert id_token_claims("not-a-jwt") == {}
        assert id_token_claims(None) == {}


# --------------------------------------------------------------------------- grant client


class TestAudiAuth0Grant:
    def _grant(self, post_return):
        ws = MagicMock()
        ws.post.return_value = post_return
        return AudiAuth0Grant(ws), ws

    def test_exchange_code_success(self) -> None:
        grant, ws = self._grant(
            _response(200, {"access_token": "AT", "refresh_token": "RT", "id_token": "IT", "expires_in": 3600})
        )
        token = grant.exchange_code("CODE", "VERIFIER")
        assert token["access_token"] == "AT"
        assert token["refresh_token"] == "RT"
        assert token["id_token"] == "IT"
        assert token["expires_at"] > 0
        # Posts to the Auth0 endpoint with the authorization_code grant.
        args, kwargs = ws.post.call_args
        assert args[0] == AUTH0_TOKEN_URL
        assert "grant_type=authorization_code" in kwargs["data"]
        assert "code_verifier=VERIFIER" in kwargs["data"]

    def test_exchange_code_rejected_raises_auth_error(self) -> None:
        grant, _ = self._grant(_response(403, {"error": "invalid_grant", "error_description": "bad"}))
        with pytest.raises(AuthenticationError):
            grant.exchange_code("CODE", "VERIFIER")

    def test_exchange_code_missing_refresh_token_raises(self) -> None:
        grant, _ = self._grant(_response(200, {"access_token": "AT", "id_token": "IT"}))
        with pytest.raises(AuthenticationError, match="refresh token"):
            grant.exchange_code("CODE", "VERIFIER")

    def test_refresh_success_rotates_and_keeps_fallbacks(self) -> None:
        grant, ws = self._grant(_response(200, {"access_token": "AT2", "expires_in": 3600}))
        token = grant.refresh("RT", id_token="OLD_ID")
        assert token["access_token"] == "AT2"
        # No rotated refresh/id token in the response -> keep the ones we had.
        assert token["refresh_token"] == "RT"
        assert token["id_token"] == "OLD_ID"
        _, kwargs = ws.post.call_args
        assert "grant_type=refresh_token" in kwargs["data"]
        assert f"audience={AUTH0_AUDIENCE}".replace(":", "%3A").replace("/", "%2F") in kwargs["data"]

    def test_refresh_invalid_grant_is_hard_auth_error(self) -> None:
        grant, _ = self._grant(_response(403, {"error": "invalid_grant"}))
        with pytest.raises(AuthenticationError) as exc:
            grant.refresh("RT")
        assert not isinstance(exc.value, TemporaryAuthenticationError)

    def test_refresh_transient_is_temporary_error(self) -> None:
        grant, _ = self._grant(_response(503, {"error": "server_error"}))
        with pytest.raises(TemporaryAuthenticationError):
            grant.refresh("RT")

    def test_refresh_non_json_body_is_temporary_error(self) -> None:
        grant, _ = self._grant(_response(500, None))
        with pytest.raises(TemporaryAuthenticationError):
            grant.refresh("RT")


# --------------------------------------------------------------------------- refresh routing


class TestSessionRefreshRouting:
    def test_auth0_marker_routes_to_auth0_refresh(self) -> None:
        session = _session()
        session.metadata[METADATA_STRATEGY_KEY] = STRATEGY_AUDI_AUTH0
        session.token = {"refresh_token": "RT", "token_type": "bearer"}
        session._refresh_with_auth0 = MagicMock(  # type: ignore[attr-defined]
            side_effect=lambda: setattr(session, "token", {"access_token": "AT", "expires_in": 3600})
        )
        session._refresh_with_refresh_token = MagicMock()  # type: ignore[attr-defined]

        session.refresh()

        session._refresh_with_auth0.assert_called_once()
        session._refresh_with_refresh_token.assert_not_called()

    def test_no_marker_uses_idk_refresh(self) -> None:
        session = _session()
        session.token = {"refresh_token": "RT", "token_type": "bearer"}
        session._refresh_with_auth0 = MagicMock()  # type: ignore[attr-defined]
        session._refresh_with_refresh_token = MagicMock(  # type: ignore[attr-defined]
            side_effect=lambda: setattr(session, "token", {"access_token": "AT", "expires_in": 3600})
        )

        session.refresh()

        session._refresh_with_refresh_token.assert_called_once()
        session._refresh_with_auth0.assert_not_called()

    def test_auth0_invalid_grant_becomes_strategy_not_supported(self) -> None:
        session = _session()
        session.metadata[METADATA_STRATEGY_KEY] = STRATEGY_AUDI_AUTH0
        session.token = {"refresh_token": "RT", "token_type": "bearer"}
        session._refresh_with_auth0 = MagicMock(side_effect=AuthenticationError("dead"))  # type: ignore[attr-defined]

        with pytest.raises(StrategyNotSupportedError):
            session.refresh()

    def test_auth0_transient_error_propagates_for_retry(self) -> None:
        session = _session()
        session.metadata[METADATA_STRATEGY_KEY] = STRATEGY_AUDI_AUTH0
        session.token = {"refresh_token": "RT", "token_type": "bearer"}
        session._refresh_with_auth0 = MagicMock(  # type: ignore[attr-defined]
            side_effect=TemporaryAuthenticationError("later")
        )

        with pytest.raises(TemporaryAuthenticationError):
            session.refresh()

    def test_refresh_with_auth0_posts_to_auth0_endpoint(self) -> None:
        session = _session()
        session.metadata[METADATA_STRATEGY_KEY] = STRATEGY_AUDI_AUTH0
        session.token = {"refresh_token": "RT", "id_token": "IT", "token_type": "bearer", "expires_in": 3600}
        session.websession = MagicMock()
        session.websession.post.return_value = _response(200, {"access_token": "AT2", "expires_in": 3600})

        session._refresh_with_auth0()

        assert session.token["access_token"] == "AT2"
        assert session.token["refresh_token"] == "RT"  # kept (not rotated by server)
        args, kwargs = session.websession.post.call_args
        assert args[0] == AUTH0_TOKEN_URL
        assert f"client_id={AUDI_AUTH0_CLIENT_ID}".split("@")[0] in kwargs["data"]


# --------------------------------------------------------------------------- seeding


class TestAuth0Seeding:
    def test_seed_marks_strategy_and_seeds_when_empty(self) -> None:
        session = _session()
        assert seed_auth0_refresh_token(session, "RT") is True
        assert session.metadata[METADATA_STRATEGY_KEY] == STRATEGY_AUDI_AUTH0
        assert session.token["refresh_token"] == "RT"

    def test_seed_empty_token_is_noop(self) -> None:
        session = _session()
        assert seed_auth0_refresh_token(session, "") is False
        assert METADATA_STRATEGY_KEY not in session.metadata

    def test_seed_does_not_clobber_live_token_but_marks_strategy(self) -> None:
        session = _session()
        session.token = {"refresh_token": "LIVE", "access_token": "AT", "token_type": "bearer"}
        # Not seeded (a token is present) but the strategy is still set so refresh routes right.
        assert seed_auth0_refresh_token(session, "NEW") is False
        assert session.token["refresh_token"] == "LIVE"
        assert session.metadata[METADATA_STRATEGY_KEY] == STRATEGY_AUDI_AUTH0

    def test_seed_from_file_applies_and_marks(self, tmp_path) -> None:
        f = tmp_path / "tok"
        f.write_text("FILE_RT\n")
        session = _session()
        assert seed_auth0_refresh_token_from_file(session, str(f)) is True
        assert session.token["refresh_token"] == "FILE_RT"
        assert session.metadata[METADATA_STRATEGY_KEY] == STRATEGY_AUDI_AUTH0

    def test_seed_from_file_reapplies_only_on_change(self, tmp_path) -> None:
        f = tmp_path / "tok"
        f.write_text("FILE_RT\n")
        session = _session()
        assert seed_auth0_refresh_token_from_file(session, str(f)) is True
        # Connector rotates its own token; the unchanged file must not clobber it.
        session.token = {"refresh_token": "ROTATED", "access_token": "AT", "token_type": "bearer"}
        assert seed_auth0_refresh_token_from_file(session, str(f)) is False
        assert session.token["refresh_token"] == "ROTATED"
        # A new file content re-provisions.
        f.write_text("FILE_RT2\n")
        assert seed_auth0_refresh_token_from_file(session, str(f)) is True
        assert session.token["refresh_token"] == "FILE_RT2"

    def test_seed_from_missing_file_is_noop(self, tmp_path) -> None:
        session = _session()
        assert seed_auth0_refresh_token_from_file(session, str(tmp_path / "nope")) is False
        assert METADATA_STRATEGY_KEY not in session.metadata
