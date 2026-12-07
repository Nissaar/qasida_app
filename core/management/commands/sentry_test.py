"""Send one test message and one test error to Sentry, to check the DSN and the project.

    python manage.py sentry_test

Does nothing (and says so) while SENTRY_DSN is unset. The events carry the
message "Qasida Sentry test": mark them resolved afterwards.
"""

from django.core.management.base import BaseCommand, CommandError


class Command(BaseCommand):
    help = "Send a test event to Sentry (needs SENTRY_DSN)."

    def handle(self, *args, **options):
        import sentry_sdk

        client = sentry_sdk.get_client()
        if not client.is_active():
            raise CommandError("Sentry is off: SENTRY_DSN is not set (or was rejected, see the log).")
        message_id = sentry_sdk.capture_message("Qasida Sentry test (message)", level="info")
        try:
            raise RuntimeError("Qasida Sentry test (error)")
        except RuntimeError as exc:
            error_id = sentry_sdk.capture_exception(exc)
        sentry_sdk.flush(timeout=10)
        self.stdout.write(f"sent: message {message_id}, error {error_id}, environment "
                          f"{client.options.get('environment')}, release {client.options.get('release')}")
