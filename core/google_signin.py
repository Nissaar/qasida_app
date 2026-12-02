"""
Joining a Google sign-in to an account on this site.

The protocol is in core.google_oidc; this is the part that has to agree with
the rest of the site's account rules (core.verification, the sign-in backend).

Who a Google sign-in becomes, in order:

1. The account already linked to that Google id. Google's id never changes,
   so this still works after the person changes their address on either side.
2. The one account holding that address as a *confirmed* address. Google has
   verified the address, so it is as good as following our own confirmation
   link, and someone who registered with a password and later presses
   "Continue with Google" gets their own library back instead of a second,
   empty account. If the account is already linked to a different Google id,
   or more than one account holds the address, nobody is signed in: handing
   over an account on a guess is worse than asking them to use their password.
3. Otherwise a new account, with no usable password (it can be given one
   through "Forgotten your password?"), a confirmed address, and a username
   derived from the address.

Only Google's id and the address are kept; no name or picture is asked for.
"""

from itertools import islice

from django.conf import settings
from django.contrib.auth import get_user_model
from django.db import IntegrityError, transaction

from . import verification
from .google_oidc import GoogleSignInError, username_candidates
from .models import ReaderProfile


def enabled():
    """Whether this deployment has Google credentials configured."""
    return bool(getattr(settings, 'GOOGLE_CLIENT_ID', '')
                and getattr(settings, 'GOOGLE_CLIENT_SECRET', ''))


def user_for(subject, address, may_create=True):
    """
    The account for this Google identity. Returns (user, created).

    Raises GoogleSignInError for the cases that must not guess, and when a new
    account is needed but `may_create` is False (the caller's rate limit).
    """
    user_model = get_user_model()

    linked = (ReaderProfile.objects.filter(google_sub=subject)
              .select_related('user').first())
    if linked is not None:
        return _usable(linked.user), False

    holders = list(verification.confirmed_holders(address)[:2])
    if len(holders) > 1:
        raise GoogleSignInError(
            'More than one account on this site uses that email address, so we '
            'cannot tell which is yours. Sign in with your username and password '
            'instead.')
    if holders:
        user = _usable(holders[0])
        with transaction.atomic():
            profile = ReaderProfile.objects.select_for_update().get(
                pk=ReaderProfile.for_user(user).pk)
            if profile.google_sub and profile.google_sub != subject:
                raise GoogleSignInError(
                    'That account is already linked to a different Google account. '
                    'Sign in with the Google account you used before, or with your '
                    'username and password.')
            profile.google_sub = subject
            profile.email_verified = True
            try:
                profile.save(update_fields=['google_sub', 'email_verified'])
            except IntegrityError:
                # Two sign-ins for one Google id raced; the other won.
                raise GoogleSignInError('Please try signing in again.')
        return user, False

    if not may_create:
        raise GoogleSignInError("Several accounts have been opened from here in the last "
                                "hour. Please try again later.")
    return _create(user_model, subject, address), True


def _usable(user):
    if not user.is_active:
        raise GoogleSignInError('That account has been switched off.')
    return user


def _create(user_model, subject, address):
    def taken(name):
        return user_model._default_manager.filter(username__iexact=name).exists()

    for name in islice(username_candidates(address, taken), 50):
        try:
            with transaction.atomic():
                user = user_model(username=name, email=address)
                user.set_unusable_password()
                user.save()
                ReaderProfile.objects.create(user=user, google_sub=subject,
                                             email_verified=True)
            return user
        except IntegrityError:
            # Either the username was taken a moment ago, or this Google id
            # was linked by a parallel request. The second is not recoverable
            # by trying another name.
            if ReaderProfile.objects.filter(google_sub=subject).exists():
                raise GoogleSignInError('Please try signing in again.')
            continue
    raise GoogleSignInError('Please try signing in again.')
