"""The Google sign-in protocol checks. Needs no database and no network."""

import base64
import json
import unittest
from types import SimpleNamespace
from urllib.parse import parse_qs, urlparse

from core import google_oidc as oidc

CLIENT = 'client-123.apps.googleusercontent.com'
NOW = 1_800_000_000


def token(claims):
    def part(data):
        raw = json.dumps(data).encode()
        return base64.urlsafe_b64encode(raw).rstrip(b'=').decode()
    return f'{part({"alg": "RS256"})}.{part(claims)}.signature'


def good(**changes):
    claims = {'iss': 'https://accounts.google.com', 'aud': CLIENT, 'exp': NOW + 300,
              'nonce': 'n-1', 'sub': '1100', 'email': 'Reader@Example.com',
              'email_verified': True}
    claims.update(changes)
    return claims


class CheckClaimsTest(unittest.TestCase):
    def check(self, **changes):
        return oidc.check_claims(good(**changes), CLIENT, 'n-1', now=NOW)

    def test_a_good_token_gives_the_subject_and_a_lowercase_address(self):
        self.assertEqual(self.check(), ('1100', 'reader@example.com'))

    def test_both_issuer_spellings_are_accepted(self):
        self.check(iss='accounts.google.com')

    def test_another_issuer_is_refused(self):
        with self.assertRaises(oidc.GoogleSignInError):
            self.check(iss='https://evil.example')

    def test_a_token_for_another_site_is_refused(self):
        with self.assertRaises(oidc.GoogleSignInError):
            self.check(aud='someone-else')

    def test_an_audience_list_containing_us_is_accepted(self):
        self.check(aud=['other', CLIENT])

    def test_an_expired_token_is_refused(self):
        with self.assertRaises(oidc.GoogleSignInError):
            self.check(exp=NOW - 3600)

    def test_a_few_seconds_of_clock_drift_is_forgiven(self):
        self.check(exp=NOW - 10)

    def test_a_missing_expiry_is_refused(self):
        claims = good()
        del claims['exp']
        with self.assertRaises(oidc.GoogleSignInError):
            oidc.check_claims(claims, CLIENT, 'n-1', now=NOW)

    def test_the_wrong_nonce_is_refused(self):
        with self.assertRaises(oidc.GoogleSignInError):
            self.check(nonce='replayed')

    def test_a_missing_nonce_is_refused(self):
        claims = good()
        del claims['nonce']
        with self.assertRaises(oidc.GoogleSignInError):
            oidc.check_claims(claims, CLIENT, 'n-1', now=NOW)

    def test_an_unverified_address_is_refused(self):
        with self.assertRaises(oidc.GoogleSignInError):
            self.check(email_verified=False)

    def test_a_missing_verified_flag_is_refused(self):
        claims = good()
        del claims['email_verified']
        with self.assertRaises(oidc.GoogleSignInError):
            oidc.check_claims(claims, CLIENT, 'n-1', now=NOW)

    def test_the_verified_flag_as_a_string_is_understood(self):
        self.check(email_verified='true')

    def test_no_subject_is_refused(self):
        with self.assertRaises(oidc.GoogleSignInError):
            self.check(sub='')

    def test_no_address_is_refused(self):
        with self.assertRaises(oidc.GoogleSignInError):
            self.check(email='')


class DecodeTest(unittest.TestCase):
    def test_reads_the_payload(self):
        self.assertEqual(oidc.decode_id_token(token(good()))['sub'], '1100')

    def test_garbage_is_an_error_not_a_traceback(self):
        for bad in ('', 'abc', 'a.b.c', 'a.!!!.c'):
            with self.assertRaises(oidc.GoogleSignInError):
                oidc.decode_id_token(bad)


class ExchangeTest(unittest.TestCase):
    def post_returning(self, status, payload):
        self.sent = None

        def post(url, data=None, timeout=None):
            self.sent = (url, data, timeout)
            return SimpleNamespace(status_code=status, json=lambda: payload)
        return post

    def test_sends_the_code_secret_and_verifier_and_returns_the_claims(self):
        post = self.post_returning(200, {'id_token': token(good())})
        claims = oidc.exchange_code(CLIENT, 's3cret', 'https://x/cb/', 'the-code', 'ver', post=post)
        self.assertEqual(claims['email'], 'Reader@Example.com')
        url, data, timeout = self.sent
        self.assertEqual(url, oidc.TOKEN_URL)
        self.assertEqual(data['code'], 'the-code')
        self.assertEqual(data['client_secret'], 's3cret')
        self.assertEqual(data['code_verifier'], 'ver')
        self.assertEqual(data['grant_type'], 'authorization_code')
        self.assertTrue(timeout)

    def test_a_refusal_from_google_is_an_error(self):
        post = self.post_returning(400, {'error': 'invalid_grant'})
        with self.assertRaises(oidc.GoogleSignInError):
            oidc.exchange_code(CLIENT, 's', 'u', 'c', 'v', post=post)

    def test_a_200_without_a_token_is_an_error(self):
        post = self.post_returning(200, {})
        with self.assertRaises(oidc.GoogleSignInError):
            oidc.exchange_code(CLIENT, 's', 'u', 'c', 'v', post=post)

    def test_a_network_failure_is_an_error_not_a_traceback(self):
        def post(*args, **kwargs):
            raise OSError('unreachable')
        with self.assertRaises(oidc.GoogleSignInError):
            oidc.exchange_code(CLIENT, 's', 'u', 'c', 'v', post=post)


class AuthorizationUrlTest(unittest.TestCase):
    def test_carries_state_nonce_and_an_s256_challenge_but_never_the_verifier(self):
        flow = oidc.new_flow()
        url = oidc.authorization_url(CLIENT, 'https://x/cb/', flow)
        query = {k: v[0] for k, v in parse_qs(urlparse(url).query).items()}
        self.assertEqual(query['state'], flow['state'])
        self.assertEqual(query['nonce'], flow['nonce'])
        self.assertEqual(query['code_challenge_method'], 'S256')
        self.assertEqual(query['code_challenge'], oidc.code_challenge(flow['verifier']))
        self.assertNotIn(flow['verifier'], url)
        self.assertEqual(query['scope'], 'openid email')
        self.assertEqual(query['redirect_uri'], 'https://x/cb/')

    def test_challenge_matches_the_rfc_7636_example(self):
        self.assertEqual(
            oidc.code_challenge('dBjftJeZ4CVP-mB92K27uhbUJU1p1r_wW1gFWFOEjXk'),
            'E9Melhoa2OwvFrEMTJguCHaoeK1t8URWbuGJSstw-cM')

    def test_every_flow_is_different(self):
        self.assertNotEqual(oidc.new_flow()['state'], oidc.new_flow()['state'])


class UsernameTest(unittest.TestCase):
    def names(self, address, taken=(), count=3):
        gen = oidc.username_candidates(address, lambda n: n.lower() in taken)
        return [next(gen) for _ in range(count)]

    def test_uses_the_part_before_the_at_sign(self):
        self.assertEqual(self.names('Ali.Khan@example.com')[0], 'Ali.Khan')

    def test_numbers_it_when_taken_ignoring_case(self):
        self.assertEqual(self.names('ali@example.com', taken={'ali'})[0], 'ali2')

    def test_never_contains_an_at_sign_or_odd_characters(self):
        for name in self.names('we ird/na@me@example.com'):
            self.assertNotIn('@', name)
            self.assertRegex(name, r'^[A-Za-z0-9._+-]+$')

    def test_falls_back_when_nothing_usable_is_left(self):
        self.assertTrue(self.names('---@example.com')[0].startswith('reader'))

    def test_is_cut_to_a_sensible_length(self):
        self.assertLessEqual(len(self.names('a' * 80 + '@example.com')[0]), 30)

    def test_never_runs_out(self):
        taken = {f'ali{n}' for n in range(2, 30)} | {'ali'}
        self.assertEqual(len(self.names('ali@example.com', taken=taken, count=5)), 5)


if __name__ == '__main__':
    unittest.main()
