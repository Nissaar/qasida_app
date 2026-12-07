import json
import os
from unittest import mock

import sentry_sdk
from django.core.management import call_command
from django.core.management.base import CommandError
from django.http import HttpResponse
from django.test import SimpleTestCase, override_settings
from django.urls import path

from qasida_app import observability

DSN = "https://publickey@o0.ingest.example.invalid/1"


def _boom(request):
    raise RuntimeError("view failed")


urlpatterns = [path("boom/", _boom)]


class _Capture(sentry_sdk.transport.Transport):
    """Keeps what would have gone to Sentry; sends nothing."""

    def __init__(self, options=None):
        super().__init__(options)
        self.sent = []

    def capture_envelope(self, envelope):
        for item in envelope.items:
            if item.headers.get("type") == "event":
                self.sent.append(item.payload.json)

    def flush(self, timeout, callback=None):
        pass

    def kill(self):
        pass


def _start(**env):
    transport = _Capture()
    on = observability.init_sentry({"SENTRY_DSN": DSN, **env}, transport=transport)
    return on, transport


class ObservabilityTests(SimpleTestCase):
    def tearDown(self):
        sentry_sdk.get_global_scope().set_client(None)

    def test_off_without_dsn(self):
        for env in ({}, {"SENTRY_DSN": ""}, {"SENTRY_DSN": "   "}):
            self.assertIsNone(observability.build_options(env))
            self.assertFalse(observability.init_sentry(env))
        self.assertFalse(sentry_sdk.get_client().is_active())

    def test_options_are_privacy_first(self):
        options = observability.build_options({"SENTRY_DSN": DSN, "SENTRY_RELEASE": "abc1234"})
        self.assertEqual(options["environment"], "production")
        self.assertEqual(options["release"], "abc1234")
        self.assertIsNone(options["traces_sample_rate"])
        self.assertEqual(options["max_breadcrumbs"], 0)
        dc = options["data_collection"]
        self.assertFalse(dc["user_info"])
        self.assertEqual(dc["http_bodies"], [])
        self.assertEqual(dc["cookies"], {"mode": "off"})
        self.assertFalse(dc["stack_frame_variables"])

    def test_trace_rate_is_clamped_and_tolerant(self):
        rates = {"0.05": 0.05, "7": 1.0, "-1": None, "abc": None, "": None}
        for raw, want in rates.items():
            got = observability.build_options({"SENTRY_DSN": DSN, "SENTRY_TRACES_SAMPLE_RATE": raw})
            self.assertEqual(got["traces_sample_rate"], want, raw)

    def test_a_bad_dsn_does_not_stop_the_site(self):
        self.assertFalse(observability.init_sentry({"SENTRY_DSN": "not a dsn"}))

    def test_nothing_private_leaves(self):
        on, transport = _start(SENTRY_ENVIRONMENT="test", SENTRY_RELEASE="abc1234")
        self.assertTrue(on)
        address = "reader" + "@example.org"   # built, so the source lines the SDK attaches do not contain it
        card = "1234" + "5678"
        sentry_sdk.set_user({"email": address, "id": "42"})
        try:
            raise ValueError(f"no row for {address} / card {card}")
        except ValueError:
            sentry_sdk.capture_exception()
        sentry_sdk.flush()
        self.assertEqual(len(transport.sent), 1)
        event = transport.sent[0]
        blob = json.dumps(event)
        self.assertNotIn(address, blob)
        self.assertNotIn(card, blob)
        self.assertNotIn("user", event)
        self.assertEqual(event["environment"], "test")
        self.assertEqual(event["release"], "abc1234")

    def test_scrub_event_removes_request_and_task_data(self):
        event = {
            "request": {"url": "https://x.example/search/?q=secret", "method": "POST",
                        "data": {"password": "hunter2"}, "cookies": {"sessionid": "s"},
                        "headers": {"Authorization": "Bearer t"}, "query_string": "q=secret"},
            "extra": {"celery-job": {"args": ["private poem"]}},
            "breadcrumbs": {"values": [{"message": "x"}]},
            "server_name": "host-1",
            "exception": {"values": [{"value": "bad", "stacktrace": {"frames": [{"vars": {"a": 1}}]}}]},
        }
        out = observability.scrub_event(event)
        self.assertEqual(out["request"], {"url": "https://x.example/search/", "method": "POST"})
        for key in ("extra", "breadcrumbs", "server_name"):
            self.assertNotIn(key, out)
        self.assertNotIn("vars", out["exception"]["values"][0]["stacktrace"]["frames"][0])

    def test_test_command_refuses_when_off(self):
        with self.assertRaises(CommandError):
            call_command("sentry_test")

    def test_test_command_sends_two_events(self):
        _, transport = _start()
        call_command("sentry_test", stdout=mock.MagicMock())
        self.assertEqual(len(transport.sent), 2)

    @override_settings(ROOT_URLCONF="core.test_observability", ALLOWED_HOSTS=["testserver"], MIDDLEWARE=[])
    def test_a_failing_request_is_reported_without_its_data(self):
        from django.test import Client
        _, transport = _start()
        client = Client(raise_request_exception=False)
        client.cookies["sessionid"] = "cookie-value-1"
        client.post("/boom/?q=poem-title", {"password": "hunter2-value"}, HTTP_AUTHORIZATION="Bearer token-value-1")
        sentry_sdk.flush()
        self.assertEqual(len(transport.sent), 1)
        blob = json.dumps(transport.sent[0])
        for leaked in ("cookie-value-1", "hunter2-value", "token-value-1", "poem-title"):
            self.assertNotIn(leaked, blob)
        self.assertEqual(transport.sent[0].get("transaction"), "/boom/")
