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

It then offers to install the token for the connector service and restart it
(``sudo install -o carconnect ... /etc/carconnect/audi_auth0_refresh_token`` +
``sudo systemctl restart carconnectivity-mqtt``; sudo asks for your password) and
watches the journal until the connector confirms an Auth0 refresh. Use
``--no-install`` to only write the file, or ``--install-path`` / ``--service`` /
``--service-user`` for a different setup. The service must point at the installed
file via ``AUDI_AUTH0_REFRESH_TOKEN_FILE`` (or ``auth0_refresh_token_file``).

This script is self-contained: it imports only the connector's ``audi_auth0``
module (no running connector needed) plus ``requests``.
"""

from __future__ import annotations

import argparse
import os
import shlex
import subprocess
import sys
import time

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
    parser.add_argument(
        "--install-path",
        default="/etc/carconnect/audi_auth0_refresh_token",
        help="Where the connector service reads the token (default: /etc/carconnect/audi_auth0_refresh_token).",
    )
    parser.add_argument(
        "--service",
        default="carconnectivity-mqtt",
        help="systemd unit to restart after installing (default: carconnectivity-mqtt).",
    )
    parser.add_argument(
        "--service-user",
        default="carconnect",
        help="User the service runs as; it must own the installed token file (default: carconnect).",
    )
    parser.add_argument(
        "--no-install",
        action="store_true",
        help="Only write the token file; do not offer to install it and restart the service.",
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

    install_cmd = [
        "sudo",
        "install",
        "-o",
        args.service_user,
        "-g",
        args.service_user,
        "-m",
        "600",
        out_path,
        args.install_path,
    ]
    restart_cmd = ["sudo", "systemctl", "restart", args.service]

    if args.no_install:
        _print_manual_steps(install_cmd, restart_cmd, args.install_path)
        return 0
    try:
        answer = input(
            f"\nInstall the token to {args.install_path} (owner {args.service_user}) "
            f"and restart {args.service} now? sudo will ask for your password. [Y/n] "
        )
    except (EOFError, KeyboardInterrupt):
        answer = "n"
    if answer.strip().lower() not in ("", "y", "yes"):
        _print_manual_steps(install_cmd, restart_cmd, args.install_path)
        return 0
    return _install_and_restart(install_cmd, restart_cmd, args.service)


def _print_manual_steps(install_cmd: "list[str]", restart_cmd: "list[str]", install_path: str) -> None:
    print(
        "\nTo install it on the connector host later:\n"
        f"  {shlex.join(install_cmd)}\n"
        f"  {shlex.join(restart_cmd)}\n"
        f"The service must have AUDI_AUTH0_REFRESH_TOKEN_FILE={install_path} in its environment\n"
        f'(or "auth0_refresh_token_file": "{install_path}" in the connector config).\n'
    )


def _install_and_restart(install_cmd: "list[str]", restart_cmd: "list[str]", service: str) -> int:
    """Copy the token into place and restart the service, then confirm Auth0 refresh in the journal."""
    since = time.strftime("%Y-%m-%d %H:%M:%S")
    for cmd in (install_cmd, restart_cmd):
        print(f"+ {shlex.join(cmd)}")
        if subprocess.run(cmd, check=False).returncode != 0:
            print(f"\nCommand failed: {shlex.join(cmd)}", file=sys.stderr)
            return 1

    print(f"\nWaiting for {service} to refresh with the new token...")
    deadline = time.monotonic() + 60
    while time.monotonic() < deadline:
        time.sleep(3)
        log = subprocess.run(
            ["journalctl", "-u", service, "--since", since, "--no-pager", "-o", "cat"],
            capture_output=True,
            text=True,
            check=False,
        ).stdout
        if "Token refresh successful (Auth0)" in log:
            applied = "Applied a new Audi refresh token" in log
            print("OK: the connector refreshed via Auth0" + (" with the new token." if applied else "."))
            if not applied:
                print(
                    "Note: no 'Applied a new Audi refresh token' line; the file content may be unchanged "
                    "or the service may not point at this file (AUDI_AUTH0_REFRESH_TOKEN_FILE).",
                    file=sys.stderr,
                )
            return 0
        if "Attempting token refresh using refresh_token grant" in log:
            print(
                "\nThe connector refreshed via the old IDK grant, not Auth0: the service is not configured "
                "with AUDI_AUTH0_REFRESH_TOKEN_FILE (or cannot read the file).",
                file=sys.stderr,
            )
            return 1
        if "Token refresh failed" in log or "Login rejected" in log:
            print(f"\nThe connector's token refresh failed; check: journalctl -u {service} -n 100", file=sys.stderr)
            return 1
    print(f"\nNo Auth0 refresh seen in the log within 60s; check: journalctl -u {service} -n 100", file=sys.stderr)
    return 1


if __name__ == "__main__":
    raise SystemExit(main())
