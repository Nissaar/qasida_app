"""
The protocol half of "Sign in with Google": nothing here touches Django.

It is the OpenID Connect authorization-code flow with PKCE, done by hand on
top of `requests` rather than with a social-login package. The site needs one
provider and three round trips, and a package that brings its own user model
hooks, templates and migrations would be much more code to keep in step with
the sign-in rules this site already has (confirmed addresses, attempt
limits, unusable-password accounts).

Why the ID token is not signature-checked: it is received straight from
Google's token endpoint over TLS in answer to a request carrying this
site's client secret. OpenID Connect Core 3.1.3.7 says a client may rely on
that channel instead of verifying the signature, and doing so avoids fetching
and caching Google's rotating signing keys. What still has to be checked, and
is here, is who issued it, who it is for, that it has not expired, that it
answers *this* sign-in (the nonce), and that Google vouches for the address.

Kept free of Django so the checks can be tested without a database:
`PYTHONPATH=. python3 -m unittest core.test_google_oidc`.
"""

import base64
import hashlib
import json
import logging
import re
import secrets
import time
from urllib.parse import urlencode

logger = logging.getLogger(__name__)

AUTH_URL = 'https://accounts.google.com/o/oauth2/v2/auth'
TOKEN_URL = 'https://oauth2.googleapis.com/token'
ISSUERS = ('https://accounts.google.com', 'accounts.google.com')
SCOPE = 'openid email'

# Seconds of clock difference between this server and Google's that is
# forgiven when checking expiry.
LEEWAY = 60

# Longest a sign-in may take between leaving the site and coming back.
MAX_FLOW_AGE = 10 * 60


class GoogleSignInError(Exception):
    """A sign-in that cannot go on; the text is safe to show the reader."""


def new_flow():
    """Fresh single-use values for one sign-in attempt."""
    return {
        'state': secrets.token_urlsafe(32),
        'nonce': secrets.token_urlsafe(32),
        'verifier': secrets.token_urlsafe(64),
        'started': int(time.time()),
    }


def code_challenge(verifier):
    """The S256 PKCE challenge for `verifier`."""
    digest = hashlib.sha256(verifier.encode('ascii')).digest()
    return base64.urlsafe_b64encode(digest).rstrip(b'=').decode('ascii')


def authorization_url(client_id, redirect_uri, flow):
    """Where to send the browser to start the sign-in."""
    return AUTH_URL + '?' + urlencode({
        'client_id': client_id,
        'redirect_uri': redirect_uri,
        'response_type': 'code',
        'scope': SCOPE,
        'state': flow['state'],
        'nonce': flow['nonce'],
        'code_challenge': code_challenge(flow['verifier']),
        'code_challenge_method': 'S256',
        # Offered the account chooser every time: someone with a personal and
        # a work Google account must not be signed in as whichever is current.
        'prompt': 'select_account',
    })


def exchange_code(client_id, client_secret, redirect_uri, code, verifier, post=None):
    """
    Trade the one-time `code` for the ID token's claims.

    `post` stands in for requests.post in tests. Any failure to reach Google
    or any answer that is not a usable token becomes a GoogleSignInError, never
    a traceback: the reader is told to try again and nothing else changes.
    """
    if post is None:
        import requests
        post = requests.post
    try:
        response = post(TOKEN_URL, data={
            'code': code,
            'client_id': client_id,
            'client_secret': client_secret,
            'redirect_uri': redirect_uri,
            'grant_type': 'authorization_code',
            'code_verifier': verifier,
        }, timeout=10)
        payload = response.json()
    except Exception as error:  # network error, bad JSON, anything
        logger.warning('Google sign-in: token request failed: %s: %s',
                       type(error).__name__, error)
        raise GoogleSignInError(
            'Google could not be reached. Please try again in a moment.') from error
    id_token = payload.get('id_token') if isinstance(payload, dict) else None
    if response.status_code != 200 or not id_token:
        # Google's own reason (invalid_client, redirect_uri_mismatch,
        # invalid_grant ...) is what tells an operator what to fix. It names
        # the problem, never carries the secret or the code.
        detail = payload if isinstance(payload, dict) else {}
        logger.warning('Google sign-in: token request refused (HTTP %s): %s %s',
                       response.status_code, str(detail.get('error'))[:80],
                       str(detail.get('error_description'))[:200])
        raise GoogleSignInError('Google did not accept that sign-in. Please try again.')
    return decode_id_token(id_token)


def decode_id_token(token):
    """The claims in a JWT's payload. The signature is not checked; see above."""
    try:
        segment = token.split('.')[1]
        segment += '=' * (-len(segment) % 4)
        claims = json.loads(base64.urlsafe_b64decode(segment.encode('ascii')))
    except Exception as error:
        raise GoogleSignInError('Google sent something we could not read.') from error
    if not isinstance(claims, dict):
        raise GoogleSignInError('Google sent something we could not read.')
    return claims


def check_claims(claims, client_id, nonce, now=None):
    """
    Refuse a token that is not a fresh, vouched-for answer to this sign-in.

    Returns (subject, address): Google's permanent id for the person, and
    their address lower-cased. The address must be one Google says it has
    verified, because that is the only thing that lets a sign-in be joined to
    an account that already holds it.
    """
    now = time.time() if now is None else now
    if claims.get('iss') not in ISSUERS:
        raise GoogleSignInError('That sign-in did not come from Google.')
    audience = claims.get('aud')
    audiences = audience if isinstance(audience, list) else [audience]
    if client_id not in audiences:
        raise GoogleSignInError('That sign-in was not meant for this site.')
    try:
        expires = float(claims.get('exp'))
    except (TypeError, ValueError):
        raise GoogleSignInError('That sign-in has no expiry.')
    if expires + LEEWAY < now:
        raise GoogleSignInError('That sign-in has expired. Please try again.')
    given = claims.get('nonce')
    if not given or not nonce or not secrets.compare_digest(str(given), str(nonce)):
        raise GoogleSignInError('That sign-in does not match the one we started.')
    subject = claims.get('sub')
    if not subject or not isinstance(subject, str) or len(subject) > 64:
        raise GoogleSignInError('Google did not say who you are.')
    address = claims.get('email')
    verified = claims.get('email_verified')
    # Google has sent this as the string "true" as well as a boolean.
    if verified is not True and str(verified).lower() != 'true':
        raise GoogleSignInError(
            'Google has not confirmed the email address on that account, so it '
            'cannot be used here.')
    if not address or not isinstance(address, str) or '@' not in address:
        raise GoogleSignInError('Google did not share an email address.')
    return subject, address.strip().lower()


def username_candidates(address, taken, limit=30):
    """
    Usernames to try for a new account made from `address`, best first.

    The part before the @ is what people recognise as theirs. It is cut down
    to what the sign-up form allows (and never contains an @, which the
    sign-in field reserves for addresses), then numbered until `taken` - a
    function answering "is this name in use, ignoring case" - lets one
    through. A random tail is the last resort so the loop always ends.
    """
    base = re.sub(r'[^A-Za-z0-9._+-]', '', address.split('@')[0])[:limit - 5].strip('.+-_')
    base = base or 'reader'
    if not taken(base):
        yield base
    for number in range(2, 30):
        name = f'{base}{number}'
        if not taken(name):
            yield name
    while True:
        yield f'{base}{secrets.randbelow(10 ** 6):06d}'
