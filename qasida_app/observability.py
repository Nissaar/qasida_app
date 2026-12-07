"""
Optional error reporting to Sentry (Sentry cloud, free Developer plan).

SENTRY_DSN unset or empty means OFF: sentry_sdk is not even imported and
nothing leaves the container. To turn it on set SENTRY_DSN on the web, worker
and beat containers (the DSN is a send-only key, but keep it out of git); to
turn it off again unset it and recreate them.

Written for a small free quota and for private data (reader accounts, mail
addresses):

* nothing is collected automatically except the error and its stack trace
  (data_collection: no user, cookies, headers, bodies, query strings,
  database or task arguments, local variables) and before_send removes the
  same things again, in case a future SDK default changes;
* no tracing unless SENTRY_TRACES_SAMPLE_RATE is set above 0 (every sampled
  request would also eat quota);
* one release tag: the image's git commit (SENTRY_RELEASE, set at image build).

A bad DSN must never stop the site: init failures are logged and swallowed.
"""

import logging
import os
import re

logger = logging.getLogger(__name__)

# What the SDK may NOT collect on its own (sentry-sdk 3.x `data_collection`;
# 3.x has no `send_default_pii`, its defaults collect much more than 2.x did).
DATA_COLLECTION = {
    "user_info": False,
    "cookies": {"mode": "off"},
    "http_headers": {"request": {"mode": "off"}},
    "http_bodies": [],
    "url_query_params": {"mode": "off"},
    "database_query_data": False,
    "queues": False,
    "stack_frame_variables": False,
}

# Request fields that can carry personal data; only method and URL stay.
_REQUEST_DROP = ("data", "cookies", "headers", "query_string", "env")
_EMAIL = re.compile(r"[\w.+-]+@[\w-]+(?:\.[\w-]+)+")
_LONG_NUMBER = re.compile(r"\d{6,}")


def _redact(text):
    return _LONG_NUMBER.sub("[number]", _EMAIL.sub("[email]", text))


def scrub_event(event, hint=None):
    """before_send: strip everything but the error, its stack and the URL path."""
    request = event.get("request")
    if isinstance(request, dict):
        for key in _REQUEST_DROP:
            request.pop(key, None)
        url = request.get("url")
        if isinstance(url, str):
            request["url"] = url.split("?", 1)[0].split("#", 1)[0]
    for key in ("user", "breadcrumbs", "extra", "server_name"):
        event.pop(key, None)
    for exc in (event.get("exception") or {}).get("values") or []:
        if isinstance(exc.get("value"), str):
            exc["value"] = _redact(exc["value"])[:500]
        for frame in (exc.get("stacktrace") or {}).get("frames") or []:
            frame.pop("vars", None)
    entry = event.get("logentry")
    if isinstance(entry, dict):
        for key in ("message", "formatted"):
            if isinstance(entry.get(key), str):
                entry[key] = _redact(entry[key])[:500]
    if isinstance(event.get("message"), str):
        event["message"] = _redact(event["message"])[:500]
    return event


def _rate(raw):
    try:
        return min(max(float((raw or "").strip() or 0), 0.0), 1.0)
    except ValueError:
        return 0.0


def build_options(environ):
    """The init() options from the environment, or None when SENTRY_DSN is not set."""
    dsn = (environ.get("SENTRY_DSN") or "").strip()
    if not dsn:
        return None
    rate = _rate(environ.get("SENTRY_TRACES_SAMPLE_RATE"))
    return {
        "dsn": dsn,
        "environment": (environ.get("SENTRY_ENVIRONMENT") or "production").strip(),
        "release": (environ.get("SENTRY_RELEASE") or "").strip() or None,
        # None = tracing fully off (0.0 would still create spans).
        "traces_sample_rate": rate or None,
        "data_collection": DATA_COLLECTION,
        "max_breadcrumbs": 0,
        "before_send": scrub_event,
    }


def init_sentry(environ=None, transport=None):
    """Start Sentry if SENTRY_DSN is set. Returns True when it is on."""
    options = build_options(os.environ if environ is None else environ)
    if options is None:
        return False
    if transport is not None:
        options["transport"] = transport
    try:
        import sentry_sdk
        from sentry_sdk.integrations.logging import ignore_logger

        sentry_sdk.init(**options)
        # Bots sending a wrong Host header would burn the monthly quota.
        ignore_logger("django.security.DisallowedHost")
    except Exception as exc:  # a broken DSN or SDK must not stop the site
        logger.warning("Sentry not started: %s", type(exc).__name__)
        return False
    return True
