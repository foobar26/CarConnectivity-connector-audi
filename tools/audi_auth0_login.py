#!/usr/bin/env python3
"""One-time myAudi Auth0 (authorization code + PKCE) sign-in helper.

Since 2026-10 CARIAD gates the IDK token exchange (cold start *and* the
``refresh_token`` grant) behind Google Play Integrity attestation, which cannot
be produced off-device. The myAudi app's Auth0 login at
``group.identity.vwgroup.io`` is **not** attested, and the access token it issues
is accepted by the CARIAD vehicle API directly. This script performs that login
interactively once and writes the resulting **refresh token** to a file; seed
that file into the connector with the ``auth0_refresh_token_file`` option and the
connector refreshes itself off-device from then on — no rooted phone, no Frida.

Credit: the flow is @majd's (audiconnect/audi_connect_ha PR #905, MIT).

Usage::

    python3 tools/audi_auth0_login.py [--out audi_auth0_refresh_token.txt]

It prints an ``/authorize`` URL. Open it in any browser, sign in with your myAudi
account. The browser then tries to load
``http://localhost:8080/myaudi-callback?code=...`` and shows a connection error —
that is expected. Copy the **full URL from the address bar** and paste it back
here. The refresh token is written to the output file (mode 0600).

This script is self-contained: it imports only the connector's ``audi_auth0``
module (no running connector needed) plus ``requests``.
"""

from __future__ import annotations

import argparse
import os
import sys

# Make ``src`` importable when run from a checkout without an install.
sys.path.insert(0, os.path.join(os.path.dirname(__file__), "..", "src"))

import requests  # noqa: E402

from carconnectivity_connectors.audi.auth.audi_auth0 import (  # noqa: E402
    ERR_DENIED,
    ERR_INVALID_CALLBACK,
    AudiAuth0Grant,
    generate_pkce,
    id_token_claims,
    parse_callback_url,
)


def main() -> int:
    parser = argparse.ArgumentParser(description="One-time myAudi Auth0 sign-in to obtain a refresh token.")
    parser.add_argument(
        "--out",
        default="audi_auth0_refresh_token.txt",
        help="File to write the refresh token to (default: ./audi_auth0_refresh_token.txt).",
    )
    parser.add_argument(
        "--ui-locales",
        default="",
        help="Optional locale(s) for the login page, e.g. 'de-DE' or 'en-GB'.",
    )
    args = parser.parse_args()

    verifier, challenge, state = generate_pkce()
    session = requests.Session()
    grant = AudiAuth0Grant(session)
    url = grant.authorization_url(challenge, state, ui_locales=args.ui_locales)

    print("\n1. Open this URL in a browser and sign in with your myAudi account:\n")
    print(url)
    print(
        "\n2. After signing in, the browser will try to open "
        "'http://localhost:8080/myaudi-callback?...' and show a connection error.\n"
        "   That is expected. Copy the FULL URL from the browser's address bar.\n"
    )

    try:
        callback = input("3. Paste the callback URL here: ").strip()
    except (EOFError, KeyboardInterrupt):
        print("\nAborted.", file=sys.stderr)
        return 1

    try:
        code = parse_callback_url(callback, state)
    except ValueError as err:
        if str(err) == ERR_DENIED:
            print("\nSign-in was cancelled or consent was denied. Nothing written.", file=sys.stderr)
        elif str(err) == ERR_INVALID_CALLBACK:
            print(
                "\nThat does not look like the expected callback URL (wrong host/path, "
                "missing code, or a mismatched state from an old attempt). Re-run and paste "
                "the URL from the address bar after this run's sign-in.",
                file=sys.stderr,
            )
        else:  # pragma: no cover - defensive
            print(f"\nInvalid callback: {err}", file=sys.stderr)
        return 1

    try:
        token = grant.exchange_code(code, verifier)
    except Exception as err:  # noqa: BLE001 - surface any auth/network failure to the user
        print(f"\nToken exchange failed: {err}", file=sys.stderr)
        return 1

    refresh_token = token.get("refresh_token", "")
    if not refresh_token:
        print("\nAuth0 did not return a refresh token. Nothing written.", file=sys.stderr)
        return 1

    # Write with restrictive permissions; the token is a credential.
    out_path = os.path.abspath(args.out)
    fd = os.open(out_path, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
    try:
        os.write(fd, (refresh_token + "\n").encode("utf-8"))
    finally:
        os.close(fd)

    claims = id_token_claims(token.get("id_token"))
    email = claims.get("email") or claims.get("sub") or "(unknown)"
    print(f"\nSuccess. Signed in as: {email}")
    print(f"Refresh token written to: {out_path}  (mode 0600)")
    print(
        "\nNext steps on the connector host:\n"
        f"  sudo cp {out_path} /etc/carconnect/audi_auth0_refresh_token\n"
        '  # set in the connector config:  "auth0_refresh_token_file": "/etc/carconnect/audi_auth0_refresh_token"\n'
        "  sudo systemctl restart carconnectivity-mqtt.service\n"
    )
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
