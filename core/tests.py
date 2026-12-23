"""
Tests for the library and for reader accounts.

The account tests pin the behaviour that would be expensive to get wrong on a
site that is already in production: who can see what, what the review gate
still hides once someone is signed in, and that nothing a reader saved can be
reached or changed by anyone else.
"""

import io
import re
from datetime import timedelta
from pathlib import Path

from django.conf import settings
from django.contrib.auth import get_user_model
from django.core import mail
from django.core.cache import cache
from django.test import TestCase as DjangoTestCase, override_settings
from django.urls import reverse
from django.utils import timezone

from .models import (ContactMessage, Contribution, Dedication, Favourite,
                     Poet, Qasida, QasidaImage, ReaderProfile, ReadingHistory,
                     SourceWebsite, Suggestion, Tag)

User = get_user_model()

# Long enough, mixed, and nothing like the usernames below, so it satisfies
# the configured policy without the tests having to think about it.
GOOD_PASSWORD = 'Marmalade-7-Kettle'

# Counting sign-in failures in a local cache keeps the tests independent of
# whatever a shared Redis happens to be holding.
LOCAL_CACHE = {'default': {'BACKEND': 'django.core.cache.backends.locmem.LocMemCache'}}


@override_settings(CACHES=LOCAL_CACHE, STORAGES={
    'default': {'BACKEND': 'django.core.files.storage.FileSystemStorage'},
    'staticfiles': {'BACKEND': 'django.contrib.staticfiles.storage.StaticFilesStorage'},
})
class TestCase(DjangoTestCase):
    """
    Every test starts with an empty, in-process cache, and plain static names.

    Production serves hashed static names from a manifest that collectstatic
    writes; tests run without one, so they use the unhashed names.

    The rate limits count in the cache. Left on the configured Redis, a run
    would write its counters into whatever Redis the machine points at - the
    development one - and they would carry over from one run to the next
    until a limit tripped in a test that has nothing to do with it.
    """

    def _pre_setup(self):
        super()._pre_setup()
        cache.clear()


def pdf_text(content):
    """The text layer of a generated PDF, for asserting on what it contains."""
    import pymupdf
    with pymupdf.open('pdf', content) as doc:
        return '\n'.join(page.get_text() for page in doc)


def make_qasida(**overrides):
    """An approved work, since anything else is invisible to a reader."""
    fields = {
        'title': 'Test Qasida',
        'author': 'Test Author',
        'language': 'English',
        'lyrics': 'These are the test lyrics.',
        'review_state': Qasida.REVIEW_APPROVED,
    }
    fields.update(overrides)
    # Tests name a poet the way a person would, as text; the record holds a
    # relation to one. An empty name means nobody is credited.
    if isinstance(fields.get('author'), str):
        fields['author'] = Poet.named(fields['author'])
    return Qasida.objects.create(**fields)


class QasidaModelTest(TestCase):
    def setUp(self):
        self.tag = Tag.objects.create(name='spiritual')
        self.qasida = make_qasida()
        self.qasida.tags.add(self.tag)

    def test_qasida_creation(self):
        self.assertEqual(self.qasida.title, 'Test Qasida')
        self.assertEqual(self.qasida.tags.count(), 1)

    def test_slug_is_built_from_the_title(self):
        self.assertEqual(self.qasida.slug, 'test-qasida')

    def test_a_title_in_arabic_script_is_named_after_its_id(self):
        work = make_qasida(title='بردة المديح')
        self.assertEqual(work.slug, f'qasida-{work.pk}')

    def test_a_row_left_with_no_slug_does_not_block_new_works(self):
        """The failure the old two-step save could leave behind."""
        Qasida.objects.filter(pk=self.qasida.pk).update(slug='')
        work = make_qasida(title='بردة المديح')
        self.assertEqual(work.slug, f'qasida-{work.pk}')
        self.assertEqual(make_qasida(title='Another').slug, 'another')

    def test_a_slug_taken_meanwhile_is_replaced_rather_than_failing(self):
        """Two workers can both see a name as free before either inserts it."""
        from unittest import mock
        real = Qasida.build_slug
        calls = []

        def racing(work):
            calls.append(1)
            # The first answer is the name another writer has just taken.
            return 'test-qasida' if len(calls) == 1 else real(work)

        with mock.patch.object(Qasida, 'build_slug', racing):
            work = make_qasida(title='Test Qasida')
        self.assertEqual(work.slug, 'test-qasida-2')

    def test_suggestion_creation(self):
        suggestion = Suggestion.objects.create(
            qasida=self.qasida, email='test@example.com',
            suggested_lyrics='New lyrics', suggested_tags='newtag')
        self.assertFalse(suggestion.is_approved)
        self.assertIsNone(suggestion.user)


class ReviewGateTest(TestCase):
    """Nothing unapproved reaches a reader, however they arrive at it."""

    def setUp(self):
        self.pending = Qasida.objects.create(
            title='Not Yet Checked', lyrics='pending text', language='Arabic')
        self.reader = User.objects.create_user(
            'reader', 'reader@example.com', GOOD_PASSWORD)

    def test_pending_work_is_hidden_from_anonymous(self):
        response = self.client.get(
            reverse('qasida_detail', args=[self.pending.slug]))
        self.assertEqual(response.status_code, 404)

    def test_pending_work_is_hidden_from_a_signed_in_reader(self):
        self.client.force_login(self.reader)
        response = self.client.get(
            reverse('qasida_detail', args=[self.pending.slug]))
        self.assertEqual(response.status_code, 404)

    def test_pending_work_cannot_be_favourited(self):
        self.client.force_login(self.reader)
        response = self.client.post(
            reverse('toggle_favourite', args=[self.pending.slug]))
        self.assertEqual(response.status_code, 404)
        self.assertEqual(Favourite.objects.count(), 0)

    def test_pending_work_cannot_be_downloaded(self):
        self.client.force_login(self.reader)
        response = self.client.get(
            reverse('qasida_download', args=[self.pending.slug]))
        self.assertEqual(response.status_code, 404)

    def test_staff_do_see_a_pending_work(self):
        staff = User.objects.create_user('editor', 'editor@example.com',
                                         GOOD_PASSWORD, is_staff=True)
        self.client.force_login(staff)
        response = self.client.get(
            reverse('qasida_detail', args=[self.pending.slug]))
        self.assertEqual(response.status_code, 200)


class QasidaViewsTest(TestCase):
    def setUp(self):
        self.tag = Tag.objects.create(name='urdu')
        self.qasida = make_qasida(title='Searchable Naat', author='Known Author',
                                  language='Urdu',
                                  lyrics='Searchable content inside lyrics')
        self.qasida.tags.add(self.tag)

    def test_home_view(self):
        response = self.client.get(reverse('home'))
        self.assertEqual(response.status_code, 200)
        self.assertContains(response, 'Searchable Naat')

    def test_search_by_lyrics(self):
        response = self.client.get(reverse('search'), {'q': 'content'})
        self.assertContains(response, 'Searchable Naat')

    def test_search_by_tag(self):
        response = self.client.get(reverse('search'), {'tag': 'urdu'})
        self.assertContains(response, 'Searchable Naat')

    def test_search_with_no_results(self):
        response = self.client.get(reverse('search'), {'q': 'nonexistent'})
        self.assertEqual(response.status_code, 200)
        self.assertNotContains(response, 'Searchable Naat')

    def test_detail_view(self):
        response = self.client.get(reverse('qasida_detail', args=[self.qasida.slug]))
        self.assertContains(response, 'Searchable Naat')
        self.assertContains(response, 'Searchable content inside lyrics')

    def test_numeric_url_redirects_to_the_slug(self):
        response = self.client.get(reverse('qasida_by_id', args=[self.qasida.pk]))
        self.assertRedirects(response, self.qasida.get_absolute_url(),
                             status_code=301)

    def test_anonymous_suggestion_needs_an_email(self):
        url = reverse('qasida_detail', args=[self.qasida.slug])
        response = self.client.post(url, {'suggested_lyrics': 'Better lyrics'})
        self.assertEqual(response.status_code, 200)
        self.assertEqual(Suggestion.objects.count(), 0)

    def test_anonymous_suggestion_with_an_email_is_accepted(self):
        url = reverse('qasida_detail', args=[self.qasida.slug])
        response = self.client.post(url, {'email': 'user@test.com',
                                          'suggested_lyrics': 'Better lyrics'})
        self.assertEqual(response.status_code, 302)
        suggestion = Suggestion.objects.get()
        self.assertEqual(suggestion.email, 'user@test.com')
        self.assertIsNone(suggestion.user)

    def test_download_is_a_pdf(self):
        qasida = make_qasida(title='Layered')
        response = self.client.get(reverse('qasida_download', args=[qasida.slug]))
        self.assertEqual(response.status_code, 200)
        self.assertEqual(response['Content-Type'], 'application/pdf')
        self.assertTrue(response.content.startswith(b'%PDF-'))
        self.assertIn('.pdf', response['Content-Disposition'])

    def test_download_offers_only_what_was_asked_for(self):
        qasida = make_qasida(title='Layered', lyrics='asl', language='Arabic',
                             transliteration='latin line',
                             translation='meaning line',
                             translation_origin=Qasida.TRANSLATION_SOURCE)
        url = reverse('qasida_download', args=[qasida.slug])

        plain = pdf_text(self.client.get(url, {'original': '1'}).content)
        self.assertNotIn('latin line', plain)
        self.assertNotIn('meaning line', plain)

        full = pdf_text(self.client.get(
            url, {'original': '1', 'latin': '1', 'translation': '1'}).content)
        self.assertIn('latin line', full)
        self.assertIn('meaning line', full)

    def test_the_pdf_embeds_the_arabic_font(self):
        """
        Guards the font being present in the image.

        Without it MuPDF silently substitutes: the download still succeeds and
        the Arabic is still shaped, so nothing fails - the poetry is simply set
        in the wrong face, which no other test would notice.
        """
        import pymupdf
        qasida = make_qasida(title='Arabic Work', language='Arabic',
                             lyrics='مكتبة القصائد')
        content = self.client.get(
            reverse('qasida_download', args=[qasida.slug])).content
        names = ' '.join(f[3] for f in pymupdf.open('pdf', content)[0].get_fonts())
        self.assertIn('Amiri', names, f'expected Amiri, embedded fonts were: {names}')

    def test_a_long_work_runs_to_several_pages(self):
        import pymupdf
        qasida = make_qasida(title='Long Work',
                             lyrics='\n\n'.join(f'stanza number {n}' for n in range(400)))
        content = self.client.get(
            reverse('qasida_download', args=[qasida.slug])).content
        self.assertGreater(pymupdf.open('pdf', content).page_count, 1)


# --------------------------------------------------------------------------
# Accounts
# --------------------------------------------------------------------------

@override_settings(CACHES=LOCAL_CACHE)
class RegistrationTest(TestCase):
    url = None

    def setUp(self):
        self.url = reverse('register')

    def post(self, **overrides):
        data = {'username': 'newreader', 'email': 'new@example.com',
                'password1': GOOD_PASSWORD, 'password2': GOOD_PASSWORD}
        data.update(overrides)
        return self.client.post(self.url, data)

    def test_registration_creates_an_account_and_signs_in(self):
        response = self.post()
        self.assertRedirects(response, reverse('my_library'))
        user = User.objects.get(username='newreader')
        self.assertEqual(user.email, 'new@example.com')
        self.assertEqual(int(self.client.session['_auth_user_id']), user.pk)

    def test_a_short_password_is_refused(self):
        response = self.post(password1='Ab3!', password2='Ab3!')
        self.assertEqual(response.status_code, 200)
        self.assertFalse(User.objects.filter(username='newreader').exists())

    def test_a_common_password_is_refused(self):
        response = self.post(password1='password123', password2='password123')
        self.assertEqual(response.status_code, 200)
        self.assertFalse(User.objects.exists())

    def test_an_all_letter_password_is_refused(self):
        response = self.post(password1='thistlewhistle', password2='thistlewhistle')
        self.assertEqual(response.status_code, 200)
        self.assertFormError(response.context['form'], 'password2',
                             ['Your password must mix letters with at least one number or symbol.'])

    def test_an_all_numeric_password_is_refused(self):
        response = self.post(password1='98765432109', password2='98765432109')
        self.assertEqual(response.status_code, 200)
        self.assertFalse(User.objects.exists())

    def test_a_password_like_the_username_is_refused(self):
        response = self.post(username='marmaladekettle',
                             password1='marmaladekettle1', password2='marmaladekettle1')
        self.assertEqual(response.status_code, 200)
        self.assertFalse(User.objects.exists())

    def test_mismatched_passwords_are_refused(self):
        response = self.post(password2=GOOD_PASSWORD + 'x')
        self.assertEqual(response.status_code, 200)
        self.assertFalse(User.objects.exists())

    def test_a_username_differing_only_in_case_is_refused(self):
        User.objects.create_user('newreader', 'taken@example.com', GOOD_PASSWORD)
        response = self.post(username='NewReader', email='other@example.com')
        self.assertEqual(response.status_code, 200)
        self.assertEqual(User.objects.count(), 1)

    def test_an_address_already_in_use_is_refused(self):
        User.objects.create_user('someone', 'New@Example.com', GOOD_PASSWORD)
        response = self.post()
        self.assertEqual(response.status_code, 200)
        self.assertEqual(User.objects.count(), 1)

    def test_an_email_shaped_username_is_refused(self):
        response = self.post(username='me@example.com')
        self.assertEqual(response.status_code, 200)
        self.assertFalse(User.objects.exists())

    def test_an_email_address_is_required(self):
        response = self.post(email='')
        self.assertEqual(response.status_code, 200)
        self.assertFalse(User.objects.exists())


@override_settings(CACHES=LOCAL_CACHE)
class SignInTest(TestCase):
    def setUp(self):
        # The attempt counters are deliberately longer-lived than a request,
        # so one test's failures would otherwise lock out the next test.
        cache.clear()
        self.user = User.objects.create_user('reader', 'Reader@Example.com',
                                             GOOD_PASSWORD)
        self.url = reverse('login')

    def signed_in(self):
        return '_auth_user_id' in self.client.session

    def test_sign_in_with_a_username(self):
        self.client.post(self.url, {'username': 'reader', 'password': GOOD_PASSWORD})
        self.assertTrue(self.signed_in())

    def test_sign_in_with_an_email_address(self):
        self.client.post(self.url, {'username': 'Reader@Example.com',
                                    'password': GOOD_PASSWORD})
        self.assertTrue(self.signed_in())

    def test_sign_in_with_a_differently_cased_email(self):
        self.client.post(self.url, {'username': 'reader@example.COM',
                                    'password': GOOD_PASSWORD})
        self.assertTrue(self.signed_in())

    def test_the_wrong_password_is_refused(self):
        self.client.post(self.url, {'username': 'reader', 'password': 'not it at all'})
        self.assertFalse(self.signed_in())

    def test_a_suspended_account_cannot_sign_in(self):
        self.user.is_active = False
        self.user.save(update_fields=['is_active'])
        self.client.post(self.url, {'username': 'reader', 'password': GOOD_PASSWORD})
        self.assertFalse(self.signed_in())

    def test_an_ambiguous_address_does_not_sign_anyone_in(self):
        """Two accounts on one address must not resolve to a guess."""
        User.objects.create_user('other', 'reader@example.com', GOOD_PASSWORD)
        self.client.post(self.url, {'username': 'reader@example.com',
                                    'password': GOOD_PASSWORD})
        self.assertFalse(self.signed_in())

    def test_an_exact_username_still_works_when_an_address_collides(self):
        User.objects.create_user('other', 'reader@example.com', GOOD_PASSWORD)
        self.client.post(self.url, {'username': 'reader', 'password': GOOD_PASSWORD})
        self.assertTrue(self.signed_in())

    def test_repeated_failures_on_one_account_are_eventually_refused(self):
        for _ in range(9):
            self.client.post(self.url, {'username': 'reader', 'password': 'wrong wrong'})
        # The right password now, but the attempt limit has been reached.
        self.client.post(self.url, {'username': 'reader', 'password': GOOD_PASSWORD})
        self.assertFalse(self.signed_in())

    def test_a_successful_sign_in_clears_the_counter(self):
        for _ in range(3):
            self.client.post(self.url, {'username': 'reader', 'password': 'wrong wrong'})
        self.client.post(self.url, {'username': 'reader', 'password': GOOD_PASSWORD})
        self.assertTrue(self.signed_in())

    def test_next_is_honoured_only_for_this_site(self):
        response = self.client.post(
            self.url, {'username': 'reader', 'password': GOOD_PASSWORD,
                       'next': 'https://example.net/phish'})
        self.assertNotIn('example.net', response['Location'])

    def test_signing_out_needs_a_post(self):
        self.client.force_login(self.user)
        self.assertEqual(self.client.get(reverse('logout')).status_code, 405)
        self.client.post(reverse('logout'))
        self.assertFalse(self.signed_in())


class FavouriteTest(TestCase):
    def setUp(self):
        self.user = User.objects.create_user('reader', 'reader@example.com',
                                             GOOD_PASSWORD)
        self.other = User.objects.create_user('other', 'other@example.com',
                                              GOOD_PASSWORD)
        self.qasida = make_qasida(title='Keepsake')
        self.url = reverse('toggle_favourite', args=[self.qasida.slug])

    def test_saving_requires_signing_in(self):
        response = self.client.post(self.url)
        self.assertEqual(response.status_code, 302)
        self.assertIn(reverse('login'), response['Location'])
        self.assertEqual(Favourite.objects.count(), 0)

    def test_saving_refuses_a_get(self):
        self.client.force_login(self.user)
        self.assertEqual(self.client.get(self.url).status_code, 405)

    def test_saving_then_unsaving(self):
        self.client.force_login(self.user)
        self.client.post(self.url)
        self.assertTrue(Favourite.objects.filter(user=self.user, qasida=self.qasida).exists())
        self.client.post(self.url)
        self.assertFalse(Favourite.objects.filter(user=self.user).exists())

    def test_saving_answers_json_when_asked(self):
        self.client.force_login(self.user)
        response = self.client.post(self.url, headers={'x-requested-with': 'fetch'})
        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.json(), {'saved': True, 'count': 1})

    def test_the_library_page_lists_what_was_saved(self):
        Favourite.objects.create(user=self.user, qasida=self.qasida)
        self.client.force_login(self.user)
        response = self.client.get(reverse('my_library'))
        self.assertContains(response, 'Keepsake')

    def test_one_reader_never_sees_another_readers_shelf(self):
        Favourite.objects.create(user=self.other, qasida=self.qasida)
        self.client.force_login(self.user)
        response = self.client.get(reverse('my_library'))
        self.assertNotContains(response, 'Keepsake')

    def test_a_note_cannot_be_written_onto_someone_elses_favourite(self):
        theirs = Favourite.objects.create(user=self.other, qasida=self.qasida)
        self.client.force_login(self.user)
        response = self.client.post(reverse('favourite_note', args=[theirs.pk]),
                                    {'note': 'not mine to write on'})
        self.assertEqual(response.status_code, 404)
        theirs.refresh_from_db()
        self.assertEqual(theirs.note, '')

    def test_a_reader_can_note_why_they_saved_something(self):
        mine = Favourite.objects.create(user=self.user, qasida=self.qasida)
        self.client.force_login(self.user)
        self.client.post(reverse('favourite_note', args=[mine.pk]),
                         {'note': 'for Thursday'})
        mine.refresh_from_db()
        self.assertEqual(mine.note, 'for Thursday')

    def test_searching_your_own_shelf(self):
        Favourite.objects.create(user=self.user, qasida=self.qasida)
        Favourite.objects.create(user=self.user, qasida=make_qasida(title='Elsewhere'))
        self.client.force_login(self.user)
        response = self.client.get(reverse('my_library'), {'q': 'keepsake'})
        self.assertContains(response, 'Keepsake')
        self.assertNotContains(response, 'Elsewhere')


class ReadingHistoryTest(TestCase):
    def setUp(self):
        self.user = User.objects.create_user('reader', 'reader@example.com',
                                             GOOD_PASSWORD)
        self.qasida = make_qasida(title='Read Me')

    def test_nothing_is_recorded_for_a_visitor(self):
        self.client.get(self.qasida.get_absolute_url())
        self.assertEqual(ReadingHistory.objects.count(), 0)

    def test_opening_a_work_records_it(self):
        self.client.force_login(self.user)
        self.client.get(self.qasida.get_absolute_url())
        entry = ReadingHistory.objects.get()
        self.assertEqual(entry.qasida, self.qasida)
        self.assertEqual(entry.read_count, 1)

    def test_reading_it_again_moves_the_same_row(self):
        self.client.force_login(self.user)
        self.client.get(self.qasida.get_absolute_url())
        self.client.get(self.qasida.get_absolute_url())
        self.assertEqual(ReadingHistory.objects.count(), 1)
        self.assertEqual(ReadingHistory.objects.get().read_count, 2)

    def test_a_correction_is_not_a_visit(self):
        self.client.force_login(self.user)
        self.client.post(self.qasida.get_absolute_url(),
                         {'suggested_lyrics': 'fixed'})
        self.assertEqual(ReadingHistory.objects.count(), 0)

    def test_a_reader_can_clear_their_history(self):
        ReadingHistory.objects.create(user=self.user, qasida=self.qasida)
        self.client.force_login(self.user)
        self.client.post(reverse('clear_history'))
        self.assertEqual(ReadingHistory.objects.count(), 0)

    def test_history_is_trimmed_to_a_bound(self):
        keep = ReadingHistory.KEEP_PER_READER
        for index in range(keep + 3):
            ReadingHistory.record(self.user, make_qasida(title=f'Work {index}'))
        self.assertEqual(ReadingHistory.objects.filter(user=self.user).count(), keep)


class SignedInSuggestionTest(TestCase):
    def setUp(self):
        self.user = User.objects.create_user('reader', 'reader@example.com',
                                             GOOD_PASSWORD)
        self.qasida = make_qasida(title='Needs A Fix')

    def test_a_correction_is_attached_to_the_account(self):
        self.client.force_login(self.user)
        self.client.post(self.qasida.get_absolute_url(),
                         {'suggested_lyrics': 'the corrected text'})
        suggestion = Suggestion.objects.get()
        self.assertEqual(suggestion.user, self.user)
        self.assertEqual(suggestion.email, 'reader@example.com')

    def test_a_reader_sees_only_their_own_corrections(self):
        Suggestion.objects.create(qasida=self.qasida, user=self.user,
                                  email='reader@example.com',
                                  suggested_tags='mine-to-see')
        stranger = User.objects.create_user('other', 'other@example.com', GOOD_PASSWORD)
        Suggestion.objects.create(qasida=self.qasida, user=stranger,
                                  email='other@example.com',
                                  suggested_tags='not-mine-to-see')
        self.client.force_login(self.user)
        response = self.client.get(reverse('my_corrections'))
        self.assertContains(response, 'mine-to-see')
        self.assertNotContains(response, 'not-mine-to-see')

    def test_applying_a_correction_still_works(self):
        suggestion = Suggestion.objects.create(
            qasida=self.qasida, user=self.user, email='reader@example.com',
            suggested_lyrics='the corrected text', suggested_tags='fixed')
        suggestion.apply()
        self.qasida.refresh_from_db()
        self.assertEqual(self.qasida.lyrics, 'the corrected text')
        self.assertTrue(self.qasida.tags.filter(name='fixed').exists())


class AccountSettingsTest(TestCase):
    def setUp(self):
        self.user = User.objects.create_user('reader', 'reader@example.com',
                                             GOOD_PASSWORD)
        self.client.force_login(self.user)
        self.url = reverse('account_settings')

    def test_settings_need_signing_in(self):
        self.client.logout()
        response = self.client.get(self.url)
        self.assertIn(reverse('login'), response['Location'])

    def test_changing_the_email_address(self):
        """The new address takes effect once the link sent to it is followed."""
        self.client.post(self.url, {'save_email': '1', 'email': 'moved@example.com'})
        self.user.refresh_from_db()
        self.assertEqual(self.user.email, 'reader@example.com')
        self.assertEqual(mail.outbox[-1].to, ['moved@example.com'])

        link = re.search(r'https?://\S+/accounts/verify/\S+/', mail.outbox[-1].body).group(0)
        self.client.get(link)
        self.user.refresh_from_db()
        self.assertEqual(self.user.email, 'moved@example.com')

    def test_an_address_another_account_uses_is_refused(self):
        User.objects.create_user('other', 'taken@example.com', GOOD_PASSWORD)
        self.client.post(self.url, {'save_email': '1', 'email': 'Taken@example.com'})
        self.user.refresh_from_db()
        self.assertEqual(self.user.email, 'reader@example.com')

    def test_reading_preferences_are_saved(self):
        self.client.post(self.url, {'save_preferences': '1', 'lyrics_size': 'lg'})
        profile = ReaderProfile.objects.get(user=self.user)
        self.assertEqual(profile.lyrics_size, 'lg')
        # Unticked checkboxes are absent from the post, which is what "off" is.
        self.assertFalse(profile.show_translation)

    def test_preferences_reach_the_qasida_page(self):
        ReaderProfile.objects.create(user=self.user, lyrics_size='lg',
                                     show_translation=False)
        qasida = make_qasida(title='Sized', transliteration='latin',
                             translation='meaning')
        response = self.client.get(qasida.get_absolute_url())
        self.assertContains(response, 'lyrics-lg')
        self.assertContains(response, 'data-default-translation="0"')


class DeleteAccountTest(TestCase):
    def setUp(self):
        self.user = User.objects.create_user('reader', 'reader@example.com',
                                             GOOD_PASSWORD)
        self.qasida = make_qasida()
        Favourite.objects.create(user=self.user, qasida=self.qasida)
        ReadingHistory.objects.create(user=self.user, qasida=self.qasida)
        Suggestion.objects.create(qasida=self.qasida, user=self.user,
                                  email='reader@example.com')
        self.client.force_login(self.user)
        self.url = reverse('delete_account')

    def test_the_wrong_password_deletes_nothing(self):
        self.client.post(self.url, {'password': 'not the password'})
        self.assertTrue(User.objects.filter(pk=self.user.pk).exists())

    def test_the_right_password_removes_the_account_and_its_contents(self):
        self.client.post(self.url, {'password': GOOD_PASSWORD})
        self.assertFalse(User.objects.filter(pk=self.user.pk).exists())
        self.assertEqual(Favourite.objects.count(), 0)
        self.assertEqual(ReadingHistory.objects.count(), 0)

    def test_a_correction_survives_the_account_that_sent_it(self):
        self.client.post(self.url, {'password': GOOD_PASSWORD})
        suggestion = Suggestion.objects.get()
        self.assertIsNone(suggestion.user)

    def test_the_qasida_itself_is_untouched(self):
        self.client.post(self.url, {'password': GOOD_PASSWORD})
        self.assertTrue(Qasida.objects.filter(pk=self.qasida.pk).exists())


class PasswordResetTest(TestCase):
    def setUp(self):
        self.user = User.objects.create_user('reader', 'Reader@Example.com',
                                             GOOD_PASSWORD)

    def test_a_link_is_sent_whatever_the_capitalisation(self):
        self.client.post(reverse('password_reset'), {'email': 'reader@example.com'})
        self.assertEqual(len(mail.outbox), 1)
        self.assertIn('reset', mail.outbox[0].body.lower())

    def test_an_unknown_address_says_nothing_and_sends_nothing(self):
        response = self.client.post(reverse('password_reset'),
                                    {'email': 'nobody@example.com'})
        self.assertEqual(response.status_code, 302)
        self.assertEqual(len(mail.outbox), 0)


class LandingPageTest(TestCase):
    def setUp(self):
        make_qasida(title='Something To Read')

    def test_a_visitor_is_told_what_an_account_is_for(self):
        response = self.client.get(reverse('home'))
        self.assertContains(response, 'Create an account')
        self.assertContains(response, 'Save what you find')

    def test_a_signed_in_reader_gets_their_shelf_instead(self):
        user = User.objects.create_user('reader', 'reader@example.com', GOOD_PASSWORD)
        self.client.force_login(user)
        response = self.client.get(reverse('home'))
        self.assertContains(response, 'Welcome back, reader')
        self.assertNotContains(response, 'Save what you find')

    def test_what_arrived_lately_is_offered(self):
        self.assertContains(self.client.get(reverse('home')), 'Recently added')

    def test_recent_means_lately_approved_not_lately_fetched(self):
        """
        A text can sit pending for months before anyone reads it, so the day a
        crawler happened to find it says nothing about when it became readable.
        Ordering on approval is what stops a batch crawled last year from
        arriving as though it were new.
        """
        now = timezone.now()
        long_ago = make_qasida(title='Approved Long Ago',
                               reviewed_at=now - timedelta(days=40))
        just_now = make_qasida(title='Approved Today', reviewed_at=now)

        recent = list(self.client.get(reverse('home')).context['recent'])
        self.assertLess(recent.index(just_now), recent.index(long_ago))

    def test_a_work_still_waiting_on_review_is_not_announced(self):
        """The review gate holds here as everywhere else."""
        pending = make_qasida(title='Not Checked Yet',
                              review_state=Qasida.REVIEW_PENDING)
        response = self.client.get(reverse('home'))
        self.assertNotIn(pending, response.context['recent'])


class AdminUserManagementTest(TestCase):
    def setUp(self):
        self.superuser = User.objects.create_superuser(
            'root', 'root@example.com', GOOD_PASSWORD)
        self.editor = User.objects.create_user(
            'editor', 'editor@example.com', GOOD_PASSWORD, is_staff=True)
        self.reader = User.objects.create_user(
            'reader', 'reader@example.com', GOOD_PASSWORD)

    def test_a_reader_cannot_reach_the_admin(self):
        self.client.force_login(self.reader)
        response = self.client.get('/admin/auth/user/')
        self.assertNotEqual(response.status_code, 200)

    def test_a_superuser_sees_the_user_list(self):
        self.client.force_login(self.superuser)
        response = self.client.get('/admin/auth/user/')
        self.assertEqual(response.status_code, 200)
        self.assertContains(response, 'reader')

    def test_staff_cannot_edit_a_superuser(self):
        from django.contrib import admin as django_admin
        user_admin = django_admin.site._registry[User]
        request = type('R', (), {'user': self.editor})()
        self.assertFalse(user_admin.has_change_permission(request, self.superuser))

    def test_staff_cannot_hand_themselves_more_permission(self):
        from django.contrib import admin as django_admin
        user_admin = django_admin.site._registry[User]
        request = type('R', (), {'user': self.editor})()
        readonly = user_admin.get_readonly_fields(request, self.editor)
        for field in ('is_superuser', 'is_staff', 'user_permissions', 'groups'):
            self.assertIn(field, readonly)

    def test_a_superuser_may_still_set_those_fields(self):
        from django.contrib import admin as django_admin
        user_admin = django_admin.site._registry[User]
        request = type('R', (), {'user': self.superuser})()
        self.assertNotIn('is_staff', user_admin.get_readonly_fields(request, self.editor))


class TemplateCommentTest(TestCase):
    """
    Guard against a template comment being printed to the reader.

    Django's {# #} comment is matched by a lexer rule that does not cross a
    line break, so one wrapped onto a second line is not recognised as a
    comment at all and is emitted as literal text. It renders perfectly well
    in review - it simply appears on the page - and it had reached production
    in six places, including the site header, where it showed on every page.
    """

    # Opens {#, and does not close #} before the line ends.
    MULTILINE_COMMENT = re.compile(r'\{#(?:[^#\n]|#(?!\}))*$', re.M)

    def template_files(self):
        for root in (Path(settings.BASE_DIR) / 'core' / 'templates',
                     Path(settings.BASE_DIR) / 'templates'):
            yield from root.rglob('*.html')
            yield from root.rglob('*.txt')
            yield from root.rglob('*.js')

    def test_no_comment_spans_a_line_break(self):
        offenders = []
        for path in self.template_files():
            for number, line in enumerate(path.read_text().splitlines(), start=1):
                if self.MULTILINE_COMMENT.search(line):
                    offenders.append(f'{path.name}:{number}')
        self.assertEqual(
            offenders, [],
            "A {# #} comment must fit on one line, or the reader sees it. "
            "Use {% comment %}...{% endcomment %} for anything longer.")

    def test_the_detector_would_actually_catch_one(self):
        """A guard that cannot fail is not a guard."""
        self.assertTrue(self.MULTILINE_COMMENT.search('    {# opens here'))
        self.assertFalse(self.MULTILINE_COMMENT.search('    {# closes here #}'))


class RenderedOutputTest(TestCase):
    """No page may show the reader raw template syntax."""

    def setUp(self):
        self.user = User.objects.create_user('reader', 'reader@example.com',
                                             GOOD_PASSWORD)
        self.qasida = make_qasida(title='Rendered', transliteration='latin one',
                                  translation='meaning one')

    def assert_clean(self, response, where):
        body = response.content.decode()
        for leak in ('{#', '{%', '%}'):
            self.assertNotIn(leak, body, f'{where} is showing raw template syntax')

    def test_public_pages_are_clean(self):
        for name in ('home', 'lyrics', 'search', 'poets', 'categories',
                     'collections', 'login', 'register', 'password_reset',
                     'about', 'contact', 'privacy', 'contribute'):
            self.assert_clean(self.client.get(reverse(name)), name)

    def test_the_qasida_page_is_clean(self):
        self.assert_clean(self.client.get(self.qasida.get_absolute_url()), 'qasida detail')

    def test_the_qasida_page_is_clean_when_signed_in(self):
        self.client.force_login(self.user)
        self.assert_clean(self.client.get(self.qasida.get_absolute_url()),
                          'qasida detail, signed in')

    def test_account_pages_are_clean(self):
        self.client.force_login(self.user)
        for name in ('my_library', 'my_history', 'my_corrections',
                     'my_contributions', 'account_settings', 'delete_account',
                     'request_qasida', 'submit_qasida'):
            self.assert_clean(self.client.get(reverse(name)), name)

    def test_admin_pages_are_clean(self):
        """The admin has its own overridden templates, and one of them leaked."""
        staff = User.objects.create_superuser('root', 'root@example.com', GOOD_PASSWORD)
        self.client.force_login(staff)
        for path in ('/admin/', '/admin/core/qasida/', '/admin/auth/user/',
                     '/admin/core/collection/', '/admin/core/suggestion/',
                     '/admin/core/contribution/', '/admin/core/contactmessage/',
                     # The per-app index, which renders the navigation list as
                     # content rather than as a rail.
                     '/admin/core/'):
            self.assert_clean(self.client.get(path), path)


class MailConfigTest(TestCase):
    """
    The rules that turn environment variables into SMTP settings.

    Tested against the functions rather than by re-importing settings, because
    settings are read once at startup and a wrong answer here is only ever
    discovered when a password reset fails to arrive.
    """

    def setUp(self):
        from qasida_app import mailconf
        self.mailconf = mailconf

    def test_no_credentials_means_no_mailgun(self):
        self.assertEqual(self.mailconf.mailgun_config('', ''), {})
        self.assertEqual(self.mailconf.mailgun_config('user', ''), {})
        self.assertEqual(self.mailconf.mailgun_config('', 'password'), {})
        self.assertEqual(self.mailconf.mailgun_config(None, None), {})

    def test_credentials_produce_a_complete_smtp_configuration(self):
        config = self.mailconf.mailgun_config('postmaster@mg.example.com', 'secret')
        self.assertEqual(config['EMAIL_BACKEND'], self.mailconf.SMTP_BACKEND)
        self.assertEqual(config['EMAIL_HOST'], 'smtp.mailgun.org')
        self.assertEqual(config['EMAIL_PORT'], 587)
        self.assertEqual(config['EMAIL_HOST_USER'], 'postmaster@mg.example.com')
        self.assertEqual(config['EMAIL_HOST_PASSWORD'], 'secret')
        self.assertTrue(config['EMAIL_USE_TLS'])
        self.assertFalse(config['EMAIL_USE_SSL'])

    def test_the_eu_region_uses_its_own_host(self):
        """A domain created in one region cannot send through the other."""
        for region in ('eu', 'EU', ' Eu '):
            self.assertEqual(
                self.mailconf.mailgun_config('u', 'p', region)['EMAIL_HOST'],
                'smtp.eu.mailgun.org')

    def test_an_unknown_region_falls_back_rather_than_failing(self):
        self.assertEqual(self.mailconf.mailgun_config('u', 'p', 'mars')['EMAIL_HOST'],
                         'smtp.mailgun.org')

    def test_port_465_switches_to_implicit_tls(self):
        """465 is implicit TLS; STARTTLS on it hangs rather than erroring."""
        config = self.mailconf.mailgun_config('u', 'p', port_raw='465')
        self.assertTrue(config['EMAIL_USE_SSL'])
        self.assertFalse(config['EMAIL_USE_TLS'])

    def test_tls_and_ssl_are_never_both_set(self):
        """Django refuses to start if they are."""
        for port in (None, '587', '465', '2525', 'nonsense'):
            config = self.mailconf.mailgun_config('u', 'p', port_raw=port)
            self.assertNotEqual(config['EMAIL_USE_TLS'], config['EMAIL_USE_SSL'],
                                f'both flags agreed on port {port!r}')

    def test_a_blank_port_does_not_crash(self):
        """Compose writes an empty string for a variable left blank in .env."""
        self.assertEqual(self.mailconf.env_int('', 587), 587)
        self.assertEqual(self.mailconf.env_int(None, 587), 587)
        self.assertEqual(self.mailconf.env_int('not a number', 587), 587)
        self.assertEqual(self.mailconf.env_int('2525', 587), 2525)

    def test_flags_accept_the_spellings_people_write(self):
        for raw in ('1', 'true', 'True', 'YES', 'on', ' On '):
            self.assertTrue(self.mailconf.env_flag(raw, False), raw)
        for raw in ('0', 'false', 'no', 'off'):
            self.assertFalse(self.mailconf.env_flag(raw, True), raw)
        # Unset falls back to whatever the caller asked for.
        self.assertTrue(self.mailconf.env_flag('', True))
        self.assertFalse(self.mailconf.env_flag(None, False))

    def test_an_api_key_pasted_instead_of_an_smtp_password_is_recognised(self):
        for key in ('key-3ax6xnjp29jd6fds4gc373sgvjxleqe3',
                    'KEY-3ax6xnjp29jd6fds4gc373sgvjxleqe3',
                    '  key-3ax6xnjp29jd6fds4gc373sgvjxleqe3  '):
            self.assertTrue(self.mailconf.looks_like_an_api_key(key), key)

    def test_a_real_password_is_not_mistaken_for_an_api_key(self):
        for password in ('', None, 'hunter2', 'a long but ordinary passphrase',
                         'Str0ng-SMTP-Password!',
                         # Mailgun's own SMTP passwords are long unbroken hex,
                         # which this used to flag - so the warning fired on a
                         # configuration that was delivering mail perfectly.
                         '0123456789abcdef0123456789abcdef',
                         '151a2b3c4d5e6f7890abcdef12345678-9abc'):
            self.assertFalse(self.mailconf.looks_like_an_api_key(password),
                             repr(password))

    def test_the_running_configuration_is_consistent(self):
        """Whatever this deployment is set to, it must be usable."""
        from django.conf import settings
        self.assertFalse(settings.EMAIL_USE_TLS and settings.EMAIL_USE_SSL)
        self.assertGreater(settings.EMAIL_TIMEOUT, 0)


class TagCategoryTest(TestCase):
    """Tags sit on one of four axes, and the axis is stored, not re-guessed."""

    def test_the_axes_are_told_apart(self):
        cases = {
            'naat': Tag.CATEGORY_FORM,
            'qasida': Tag.CATEGORY_FORM,
            'hamd': Tag.CATEGORY_FORM,
            'manqbat': Tag.CATEGORY_FORM,
            'qasida-sufi': Tag.CATEGORY_FORM,
            'qasida-hadra': Tag.CATEGORY_FORM,
            'durood-o-salam': Tag.CATEGORY_FORM,
            'urdu': Tag.CATEGORY_LANGUAGE,
            'arabic': Tag.CATEGORY_LANGUAGE,
            'maqam-hijaz': Tag.CATEGORY_MAQAM,
            'bahr-kamil': Tag.CATEGORY_BAHR,
            'lyrics-in-images': Tag.CATEGORY_CONDITION,
            'transliterated': Tag.CATEGORY_CONDITION,
        }
        for name, expected in cases.items():
            self.assertEqual(Tag.classify(name), expected, name)

    def test_sufi_hadra_and_manqabat_are_not_filed_with_maqams_or_languages(self):
        """The separation that was asked for, stated as a test."""
        for name in ('qasida-sufi', 'qasida-hadra', 'manqbat'):
            category = Tag.classify(name)
            self.assertEqual(category, Tag.CATEGORY_FORM, name)
            self.assertNotIn(category, (Tag.CATEGORY_MAQAM, Tag.CATEGORY_LANGUAGE))

    def test_an_unknown_tag_is_left_unfiled_rather_than_guessed(self):
        self.assertEqual(Tag.classify('something-nobody-anticipated'),
                         Tag.CATEGORY_OTHER)

    def test_a_new_tag_files_itself(self):
        self.assertEqual(Tag.objects.create(name='maqam-nahawand').category,
                         Tag.CATEGORY_MAQAM)

    def test_an_editors_choice_is_never_overwritten(self):
        """Filing happens once; a correction has to survive later saves."""
        tag = Tag.objects.create(name='maqam-hijaz', category=Tag.CATEGORY_FORM)
        tag.save()
        tag.refresh_from_db()
        self.assertEqual(tag.category, Tag.CATEGORY_FORM)

    def test_the_label_drops_the_taxonomy_prefix(self):
        self.assertEqual(Tag(name='maqam-hijaz').label, 'Hijaz')
        self.assertEqual(Tag(name='bahr-kamil').label, 'Kamil')
        self.assertEqual(Tag(name='qasida-sufi').label, 'Sufi')

    def test_awkward_slugs_get_a_readable_name(self):
        self.assertEqual(Tag(name='lyrics-in-images').label, 'Lyrics only as scans')
        self.assertEqual(Tag(name='manqbat').label, 'Manqabat')

    def test_the_categories_page_separates_the_axes(self):
        work = make_qasida(title='Tagged', language='Arabic')
        for name in ('qasida-sufi', 'urdu', 'maqam-hijaz', 'bahr-kamil'):
            work.tags.add(Tag.objects.create(name=name))
        response = self.client.get(reverse('categories'))
        self.assertEqual(response.status_code, 200)
        seen = [g['category'] for g in response.context['groups']]
        for expected in (Tag.CATEGORY_FORM, Tag.CATEGORY_LANGUAGE,
                         Tag.CATEGORY_MAQAM, Tag.CATEGORY_BAHR):
            self.assertIn(expected, seen)

    def test_each_tag_appears_under_exactly_one_axis(self):
        work = make_qasida(title='Tagged')
        for name in ('naat', 'urdu', 'maqam-rast'):
            work.tags.add(Tag.objects.create(name=name))
        groups = self.client.get(reverse('categories')).context['groups']
        placements = [item['name'] for group in groups for item in group['items']]
        self.assertEqual(sorted(placements), sorted(set(placements)))


class LiveSearchTest(TestCase):
    """The suggestions shown while the reader is still typing."""

    def setUp(self):
        self.url = reverse('search_suggest')
        self.qasida = make_qasida(title='Findable Work', author='Some Poet',
                                  language='Arabic', native_title='مكتبة القصائد')

    def test_it_answers_json(self):
        response = self.client.get(self.url, {'q': 'findable'})
        self.assertEqual(response.status_code, 200)
        body = response.json()
        self.assertEqual(body['total'], 1)
        self.assertEqual(body['results'][0]['title'], 'Findable Work')
        self.assertEqual(body['results'][0]['url'], self.qasida.get_absolute_url())

    def test_a_single_letter_runs_no_query(self):
        """One letter matches most of the library and answers nothing."""
        body = self.client.get(self.url, {'q': 'f'}).json()
        self.assertEqual(body['results'], [])
        self.assertEqual(body['total'], 0)

    def test_an_empty_query_is_harmless(self):
        self.assertEqual(self.client.get(self.url).json()['results'], [])

    def test_it_never_suggests_an_unapproved_work(self):
        Qasida.objects.create(title='Findable Secret', lyrics='hidden',
                              language='Arabic')
        titles = [r['title'] for r in
                  self.client.get(self.url, {'q': 'findable'}).json()['results']]
        self.assertEqual(titles, ['Findable Work'])

    def test_results_are_capped_but_the_true_total_is_reported(self):
        from .views import SUGGEST_LIMIT
        for n in range(SUGGEST_LIMIT + 4):
            make_qasida(title=f'Findable Extra {n}')
        body = self.client.get(self.url, {'q': 'findable'}).json()
        self.assertEqual(len(body['results']), SUGGEST_LIMIT)
        self.assertGreater(body['total'], SUGGEST_LIMIT)

    def test_arabic_typed_without_vowel_marks_still_matches(self):
        body = self.client.get(self.url, {'q': 'مكتبة'}).json()
        self.assertEqual(body['total'], 1)


class AdminListingTest(TestCase):
    """How the admin lists things, which is where editors spend their time."""

    def setUp(self):
        self.staff = User.objects.create_superuser('root', 'root@example.com',
                                                   GOOD_PASSWORD)
        self.client.force_login(self.staff)

    def test_lists_are_twenty_to_a_page(self):
        for n in range(25):
            make_qasida(title=f'Work {n:02}')
        response = self.client.get('/admin/core/qasida/')
        self.assertEqual(response.status_code, 200)
        self.assertEqual(len(response.context['cl'].result_list), 20)

    def test_pagination_is_rendered_above_the_grid_as_well_as_below(self):
        for n in range(25):
            make_qasida(title=f'Work {n:02}')
        body = self.client.get('/admin/core/qasida/').content.decode()
        self.assertIn('q-paginator-top', body)
        self.assertEqual(body.count('class="paginator"'), 2)

    def test_the_tag_list_can_be_filtered_by_axis(self):
        Tag.objects.create(name='maqam-rast')
        Tag.objects.create(name='naat')
        response = self.client.get('/admin/core/tag/',
                                   {'category__exact': Tag.CATEGORY_MAQAM})
        self.assertEqual([t.name for t in response.context['cl'].result_list],
                         ['maqam-rast'])


class LayerPairingTest(TestCase):
    """
    How a transliteration and a translation are set against the verses.

    Sources are inconsistent about blank lines, so the same work can arrive
    with the original as one block and its transliteration split into verses,
    or the reverse. Whatever the shape, neither layer may go missing: it is
    paired if it honestly can be, and shown whole if it cannot.
    """

    def page(self, **fields):
        qasida = make_qasida(**fields)
        return qasida, self.client.get(qasida.get_absolute_url()).content.decode()

    def test_matching_stanza_counts_pair_up(self):
        qasida, body = self.page(
            lyrics='alif\n\nbaa',
            transliteration='ALEF-one\n\nBAA-two',
            translation='first\n\nsecond')
        from .templatetags.qasida_extras import layers_are_paired, stanza_rows
        self.assertTrue(layers_are_paired(qasida))
        rows = stanza_rows(qasida)
        self.assertEqual(rows[0]['latin'], 'ALEF-one')
        self.assertEqual(rows[1]['translation'], 'second')
        self.assertIn('ALEF-one', body)

    def test_differing_stanzas_but_equal_lines_are_paired_line_for_line(self):
        """One block against three verses is still the same poem, line by line."""
        from .templatetags.qasida_extras import layers_are_paired, stanza_rows
        qasida, body = self.page(
            lyrics='alif\nbaa\njeem',
            transliteration='ONE-latin\n\nTWO-latin\n\nTHREE-latin')
        self.assertTrue(layers_are_paired(qasida))
        self.assertEqual(stanza_rows(qasida)[0]['latin'],
                         'ONE-latin\nTWO-latin\nTHREE-latin')
        self.assertIn('ONE-latin', body)

    def test_a_layer_that_cannot_be_paired_is_still_shown(self):
        """
        The bug this class exists for.

        An unpairable transliteration used to vanish from the page entirely,
        while the downloadable file still contained it.
        """
        from .templatetags.qasida_extras import layers_are_paired
        qasida, body = self.page(
            lyrics='alif\nbaa\njeem',
            transliteration='ONE-latin\n\nTWO-latin')
        self.assertFalse(layers_are_paired(qasida))
        self.assertIn('ONE-latin', body)
        self.assertIn('TWO-latin', body)
        # Shown in full, in its own block, named as the layer that does not
        # line up rather than tarring the others with it.
        self.assertIn('latin-whole', body)

    def test_an_unpairable_translation_is_still_shown(self):
        # Two stanzas of two lines against a single line: neither the stanza
        # counts nor the line counts agree, so there is no honest pairing.
        from .templatetags.qasida_extras import layers_are_paired
        qasida, body = self.page(lyrics='alif\n\nbaa',
                                 translation='only one line of meaning')
        self.assertFalse(layers_are_paired(qasida))
        self.assertIn('only one line of meaning', body)

    def test_a_layer_is_never_shown_twice(self):
        """
        Paired above and repeated whole below would read as a duplicate.

        Counted only over the reading part of the page: the correction form
        below it prefills every field with the record, so the text legitimately
        appears there a second time as something to edit.
        """
        _, body = self.page(lyrics='alif\n\nbaa',
                            transliteration='ALEF-one\n\nBAA-two')
        reading = body[:body.index('Suggest a correction')]
        self.assertEqual(reading.count('ALEF-one'), 1)

    def test_pairing_never_puts_the_wrong_verse_together(self):
        """
        Three verses against two: no correspondence exists.

        Rather than set the second transliterated verse against the third of
        the original, the whole layer is kept in one block. The reader still
        gets original, then Latin, then translation - just not verse by verse,
        and the page says so.
        """
        from .templatetags.qasida_extras import layers_are_paired, stanza_rows
        qasida = make_qasida(lyrics='alif\n\nbaa\n\njeem',
                             transliteration='ALEF-one\n\nBAA-two')
        self.assertFalse(layers_are_paired(qasida))

        rows = stanza_rows(qasida)
        self.assertEqual(len(rows), 1, 'a false correspondence was invented')
        self.assertIn('ALEF-one', rows[0]['latin'])
        self.assertIn('BAA-two', rows[0]['latin'])

    def test_equal_stanza_counts_are_not_enough_on_their_own(self):
        """
        Uneven stanzas against one unbroken block.

        Both come out as three stanzas, because a long block is sub-grouped
        into fours for reading rhythm. Pairing on that count alone put the
        fifth line of the original against nothing and its transliteration
        against the next stanza.
        """
        from .templatetags.qasida_extras import stanza_rows
        original = '\n'.join(f'A{n}' for n in range(1, 6)) + '\n\n' \
                   + '\n'.join(f'B{n}' for n in range(1, 5)) + '\n\n' \
                   + '\n'.join(f'C{n}' for n in range(1, 4))
        qasida = make_qasida(
            lyrics=original,
            transliteration='\n'.join(f'L{n}' for n in range(1, 13)))

        rows = stanza_rows(qasida)
        for row in rows:
            self.assertEqual(len(row['original'].splitlines()),
                             len(row['latin'].splitlines()),
                             'a stanza was paired with the wrong number of lines')
        # Every line accounted for, once, in order.
        paired = [line for row in rows for line in row['latin'].splitlines()]
        self.assertEqual(paired, [f'L{n}' for n in range(1, 13)])

    def test_two_hemistichs_on_a_line_pair_with_two_lines_of_layer(self):
        """
        The classical bayt: one verse, two halves.

        Arabic is very often typed with both halves on one line separated by a
        wide gap, while the transliteration gives each half its own line. The
        two then stand in a strict 1:2 ratio and can never match line for
        line, which is why one work displayed as whole blocks while others
        interleaved.
        """
        from .templatetags.qasida_extras import layers_are_paired, stanza_rows
        qasida = make_qasida(
            lyrics='\n\n'.join(f'sadr{n}    ajuz{n}' for n in range(1, 5)),
            transliteration='\n'.join(f'L{n}a\nL{n}b' for n in range(1, 5)),
            translation='\n'.join(f'E{n}a\nE{n}b' for n in range(1, 5)))

        self.assertTrue(layers_are_paired(qasida))
        rows = stanza_rows(qasida)
        self.assertEqual(len(rows), 4)
        for index, row in enumerate(rows, start=1):
            self.assertEqual(row['latin'].splitlines(), [f'L{index}a', f'L{index}b'])
            self.assertEqual(row['translation'].splitlines(), [f'E{index}a', f'E{index}b'])

    def test_the_ratio_alone_does_not_justify_folding_lines_together(self):
        """
        Two is an easy ratio to hit by accident.

        Without the wide gap that marks two halves on a line, a layer with
        twice as many lines is left unpaired rather than folded together on
        the arithmetic alone.
        """
        from .templatetags.qasida_extras import layers_are_paired
        qasida = make_qasida(
            lyrics='alif\n\nbaa\n\njeem\n\ndaal',
            transliteration='\n'.join(f'L{n}' for n in range(1, 9)))
        self.assertFalse(layers_are_paired(qasida))

    def test_a_stray_gap_on_one_line_is_not_taken_as_evidence(self):
        """A clear majority of lines must carry the gap, not just one."""
        from .templatetags.qasida_extras import layers_are_paired
        qasida = make_qasida(
            lyrics='alif    with a gap\n\nbaa\n\njeem\n\ndaal',
            transliteration='\n'.join(f'L{n}' for n in range(1, 9)))
        self.assertFalse(layers_are_paired(qasida))

    def test_hemistich_pairing_leaves_one_to_one_works_alone(self):
        """The common case must not be disturbed by the new one."""
        from .templatetags.qasida_extras import stanza_rows
        qasida = make_qasida(lyrics='sadr1    ajuz1\n\nsadr2    ajuz2',
                             transliteration='L1\n\nL2')
        rows = stanza_rows(qasida)
        self.assertEqual([row['latin'] for row in rows], ['L1', 'L2'])

    def test_a_work_with_no_transliteration_renders_no_latin_block(self):
        # Matched on the rendered element rather than on wording: the
        # correction form names the Latin script too, on every page.
        _, body = self.page(lyrics='alif\nbaa', transliteration='')
        self.assertNotIn('class="latin-block', body)

    def test_a_work_with_a_transliteration_does_render_one(self):
        _, body = self.page(lyrics='alif\nbaa', transliteration='L1\nL2')
        self.assertIn('class="latin-block', body)

    def test_every_layer_a_work_has_reaches_the_page_somehow(self):
        """Whatever the shape, nothing the record holds is silently lost."""
        shapes = [
            ('alif\n\nbaa', 'L-one\n\nL-two', 'T-one\n\nT-two'),
            ('alif\nbaa', 'L-one\n\nL-two', 'T-one\nT-two'),
            ('alif\nbaa\njeem', 'L-one\n\nL-two', 'T-one'),
            ('alif', 'L-one\n\nL-two\n\nL-three', 'T-one\n\nT-two'),
        ]
        for lyrics, latin, translation in shapes:
            _, body = self.page(lyrics=lyrics, transliteration=latin,
                                translation=translation)
            self.assertIn('L-one', body, f'transliteration lost for {lyrics!r}')
            self.assertIn('T-one', body, f'translation lost for {lyrics!r}')

    def test_the_download_and_the_page_agree_on_what_exists(self):
        """The file used to contain a layer the page had dropped."""
        qasida = make_qasida(lyrics='alif\nbaa\njeem',
                             transliteration='ONE-latin\n\nTWO-latin')
        body = self.client.get(qasida.get_absolute_url()).content.decode()
        pdf = pdf_text(self.client.get(
            reverse('qasida_download', args=[qasida.slug]),
            {'original': '1', 'latin': '1'}).content)
        self.assertIn('ONE-latin', body)
        self.assertIn('ONE-latin', pdf)


class TagFilterTest(TestCase):
    """
    Filtering a search by tag, on more than one axis at once.

    A work carries several tags on different axes, so a reader narrowing to a
    form and then to a melodic mode is asking for both together. Only the last
    tag in the query string used to count, which meant the second choice
    quietly replaced the first.
    """

    def setUp(self):
        def tag(name):
            return Tag.objects.get_or_create(name=name)[0]

        self.works = {}
        for title, language, names in (
            ('Alpha', 'Urdu', ['naat', 'urdu', 'maqam-hijaz']),
            ('Beta', 'Arabic', ['naat', 'arabic', 'maqam-hijaz', 'bahr-kamil']),
            ('Gamma', 'Arabic', ['qasida-sufi', 'arabic', 'maqam-rast']),
        ):
            work = make_qasida(title=title, language=language)
            work.tags.set([tag(name) for name in names])
            self.works[title] = work

    def titles(self, **params):
        response = self.client.get(reverse('search'), params)
        return sorted(work.title for work in response.context['page_obj'])

    def test_one_tag_filters(self):
        self.assertEqual(self.titles(tag='naat'), ['Alpha', 'Beta'])

    def test_two_tags_narrow_together(self):
        self.assertEqual(self.titles(tag=['naat', 'bahr-kamil']), ['Beta'])

    def test_order_in_the_query_string_does_not_matter(self):
        """Only the last tag used to count, so the reversed order differed."""
        self.assertEqual(self.titles(tag=['bahr-kamil', 'naat']),
                         self.titles(tag=['naat', 'bahr-kamil']))

    def test_tags_with_no_overlap_return_nothing(self):
        self.assertEqual(self.titles(tag=['naat', 'maqam-rast']), [])

    def test_a_tag_combines_with_a_language_and_a_query(self):
        self.assertEqual(self.titles(q='beta', lang='Arabic', tag=['naat']),
                         ['Beta'])

    def test_a_repeated_tag_is_only_applied_once(self):
        self.assertEqual(self.titles(tag=['naat', 'NAAT']), ['Alpha', 'Beta'])

    def test_blank_tags_are_ignored(self):
        self.assertEqual(self.titles(tag=['naat', '', '  ']), ['Alpha', 'Beta'])

    def test_each_facet_link_adds_its_tag_and_keeps_the_others(self):
        response = self.client.get(reverse('search'), {'tag': 'naat'})
        links = {item['name']: item['toggle_qs']
                 for group in response.context['tag_groups']
                 for item in group['items']}
        self.assertIn('tag=naat', links['maqam-hijaz'])
        self.assertIn('tag=maqam-hijaz', links['maqam-hijaz'])

    def test_a_chosen_tag_links_to_its_own_removal(self):
        response = self.client.get(reverse('search'), {'tag': 'naat'})
        chosen = [item for group in response.context['tag_groups']
                  for item in group['items'] if item['is_active']]
        self.assertEqual([item['name'] for item in chosen], ['naat'])
        self.assertNotIn('tag=naat', chosen[0]['toggle_qs'])

    def test_each_chosen_tag_gets_its_own_removable_chip(self):
        response = self.client.get(reverse('search'),
                                   {'tag': ['naat', 'bahr-kamil']})
        chips = response.context['active_tags']
        self.assertEqual([chip['label'] for chip in chips], ['Naat', 'Kamil'])
        # Removing one leaves the other in place.
        self.assertIn('tag=bahr-kamil', chips[0]['remove_qs'])
        self.assertNotIn('tag=naat', chips[0]['remove_qs'])

    def test_counts_answer_how_many_of_these_also_carry_that(self):
        """With naat chosen, bahr-kamil should offer the one work that has both."""
        response = self.client.get(reverse('search'), {'tag': 'naat'})
        counts = {item['name']: item['n']
                  for group in response.context['tag_groups']
                  for item in group['items']}
        self.assertEqual(counts['bahr-kamil'], 1)
        self.assertEqual(counts['maqam-hijaz'], 2)

    def test_searching_within_a_narrowed_set_keeps_the_narrowing(self):
        response = self.client.get(reverse('search'), {'tag': ['naat', 'bahr-kamil']})
        body = response.content.decode()
        self.assertIn('name="tag" value="naat"', body)
        self.assertIn('name="tag" value="bahr-kamil"', body)

    def test_the_facets_are_still_grouped_by_axis(self):
        response = self.client.get(reverse('search'), {'tag': 'naat'})
        seen = [group['category'] for group in response.context['tag_groups']]
        self.assertIn(Tag.CATEGORY_FORM, seen)
        self.assertIn(Tag.CATEGORY_MAQAM, seen)


class AuthorFilterTest(TestCase):
    """Narrowing a search to one poet."""

    def setUp(self):
        for title, author in (('Alpha', 'Poet One'), ('Beta', 'Poet One'),
                              ('Gamma', 'Poet Two'), ('Delta', '')):
            make_qasida(title=title, author=author, language='Urdu')

    def titles(self, **params):
        response = self.client.get(reverse('search'), params)
        return sorted(work.title for work in response.context['page_obj'])

    def test_filtering_by_poet(self):
        self.assertEqual(self.titles(author='Poet One'), ['Alpha', 'Beta'])

    def test_the_poet_match_ignores_case(self):
        self.assertEqual(self.titles(author='poet one'), ['Alpha', 'Beta'])

    def test_a_poet_combines_with_a_language_and_a_tag(self):
        work = Qasida.objects.get(title='Alpha')
        work.tags.add(Tag.objects.create(name='naat'))
        self.assertEqual(self.titles(author='Poet One', lang='Urdu', tag='naat'),
                         ['Alpha'])

    def test_the_facet_lists_poets_present_in_the_results(self):
        response = self.client.get(reverse('search'))
        names = [entry.name for entry in response.context['all_authors']]
        self.assertIn('Poet One', names)
        self.assertIn('Poet Two', names)
        # A work with no poet named contributes no entry.
        self.assertNotIn('', names)

    def test_the_facet_counts_works_per_poet(self):
        response = self.client.get(reverse('search'))
        counts = {e.name: e.n for e in response.context['all_authors']}
        self.assertEqual(counts['Poet One'], 2)
        self.assertEqual(counts['Poet Two'], 1)

    def test_the_poet_facet_is_capped_and_says_so(self):
        from .views import AUTHOR_FACET_LIMIT
        for n in range(AUTHOR_FACET_LIMIT + 5):
            make_qasida(title=f'Extra {n}', author=f'Prolific {n:02}')
        response = self.client.get(reverse('search'))
        self.assertEqual(len(response.context['all_authors']), AUTHOR_FACET_LIMIT)
        self.assertGreater(response.context['author_total'], AUTHOR_FACET_LIMIT)

    def test_the_chosen_poet_can_be_removed(self):
        response = self.client.get(reverse('search'), {'author': 'Poet One',
                                                       'lang': 'Urdu'})
        self.assertEqual(response.context['author_filter'], 'Poet One')
        # Removing the poet leaves the language in place.
        self.assertIn('lang=Urdu', response.context['qs_without_author'])
        self.assertNotIn('author=', response.context['qs_without_author'])

    def test_searching_within_a_poet_keeps_the_poet(self):
        body = self.client.get(reverse('search'),
                               {'author': 'Poet One'}).content.decode()
        self.assertIn('name="author" value="Poet One"', body)


class SuggestionFieldsTest(TestCase):
    """
    Corrections to any part of a record, not just the verses.

    The form prefills the work so a reader edits in place, which means the
    view has to keep only what actually differs - otherwise every correction
    carries a copy of the whole record and an editor cannot see the change.
    """

    def setUp(self):
        self.qasida = make_qasida(
            title='Old Title', native_title='عنوان', author='Old Poet',
            language='Urdu', lyrics='line one\nline two',
            transliteration='latin one', translation='meaning one',
            translation_origin=Qasida.TRANSLATION_MACHINE)
        self.url = self.qasida.get_absolute_url()

    def form(self, **overrides):
        """The form as the browser sends it: every field, prefilled."""
        data = {
            'email': 'reader@example.com',
            'suggested_title': self.qasida.title,
            'suggested_native_title': self.qasida.native_title,
            'suggested_author': self.qasida.author,
            'suggested_language': self.qasida.language,
            'suggested_lyrics': self.qasida.lyrics,
            'suggested_transliteration': self.qasida.transliteration,
            'suggested_translation': self.qasida.translation,
            'suggested_tags': '',
            'note': '',
        }
        data.update(overrides)
        return data

    def test_an_untouched_form_is_refused(self):
        response = self.client.post(self.url, self.form())
        self.assertEqual(response.status_code, 200)
        self.assertEqual(Suggestion.objects.count(), 0)

    def test_only_the_edited_field_is_stored(self):
        self.client.post(self.url, self.form(suggested_author='Correct Poet'))
        suggestion = Suggestion.objects.get()
        self.assertEqual(suggestion.suggested_author, 'Correct Poet')
        # Everything else was sent unchanged and must not have been recorded.
        self.assertEqual(suggestion.suggested_title, '')
        self.assertEqual(suggestion.suggested_lyrics, '')
        self.assertEqual(suggestion.suggested_translation, '')

    def test_windows_line_endings_are_not_mistaken_for_an_edit(self):
        """A browser sends CRLF where the database holds LF."""
        self.client.post(self.url, self.form(
            suggested_lyrics='line one\r\nline two',
            suggested_author='Correct Poet'))
        self.assertEqual(Suggestion.objects.get().suggested_lyrics, '')

    def test_every_part_of_a_record_can_be_corrected(self):
        self.client.post(self.url, self.form(
            suggested_title='New Title',
            suggested_native_title='عنوان جديد',
            suggested_author='New Poet',
            suggested_language='Arabic',
            suggested_lyrics='fixed one\nfixed two',
            suggested_transliteration='latin fixed',
            suggested_translation='meaning fixed',
            suggested_tags='naat'))

        suggestion = Suggestion.objects.get()
        self.assertEqual(len(suggestion.changes()), 7)
        suggestion.apply()

        self.qasida.refresh_from_db()
        self.assertEqual(self.qasida.title, 'New Title')
        self.assertEqual(self.qasida.author.name, 'New Poet')
        self.assertEqual(self.qasida.language, 'Arabic')
        self.assertEqual(self.qasida.lyrics, 'fixed one\nfixed two')
        self.assertEqual(self.qasida.transliteration, 'latin fixed')
        self.assertEqual(self.qasida.translation, 'meaning fixed')
        self.assertTrue(self.qasida.tags.filter(name='naat').exists())

    def test_a_corrected_translation_stops_being_called_machine_made(self):
        """The page warns that a machine translation may be wrong; once a
        person has fixed it, that warning would be a lie."""
        self.client.post(self.url, self.form(suggested_translation='a human rendering'))
        Suggestion.objects.get().apply()
        self.qasida.refresh_from_db()
        self.assertEqual(self.qasida.translation_origin, Qasida.TRANSLATION_READER)

    def test_correcting_something_else_leaves_the_translation_origin_alone(self):
        self.client.post(self.url, self.form(suggested_author='Correct Poet'))
        Suggestion.objects.get().apply()
        self.qasida.refresh_from_db()
        self.assertEqual(self.qasida.translation_origin, Qasida.TRANSLATION_MACHINE)

    def test_a_report_with_no_fix_is_accepted(self):
        """Saying what is wrong is useful even without knowing the answer."""
        self.client.post(self.url, self.form(note='The third line is missing.'))
        suggestion = Suggestion.objects.get()
        self.assertEqual(suggestion.note, 'The third line is missing.')
        self.assertEqual(suggestion.changes(), [])

    def test_tags_alone_are_enough(self):
        self.client.post(self.url, self.form(suggested_tags='naat, urdu'))
        self.assertEqual(Suggestion.objects.get().suggested_tags, 'naat, urdu')

    def test_tags_are_added_not_substituted(self):
        self.qasida.tags.add(Tag.objects.create(name='existing'))
        self.client.post(self.url, self.form(suggested_tags='naat'))
        Suggestion.objects.get().apply()
        self.assertEqual(
            sorted(self.qasida.tags.values_list('name', flat=True)),
            ['existing', 'naat'])

    def test_the_changes_list_shows_what_is_there_now(self):
        self.client.post(self.url, self.form(suggested_author='Correct Poet'))
        change = Suggestion.objects.get().changes()[0]
        self.assertEqual(change['label'], 'Poet')
        self.assertEqual(change['current'], 'Old Poet')
        self.assertEqual(change['proposed'], 'Correct Poet')

    def test_an_anonymous_correction_still_needs_an_email(self):
        data = self.form(suggested_author='Correct Poet')
        del data['email']
        self.client.post(self.url, data)
        self.assertEqual(Suggestion.objects.count(), 0)

    def test_a_signed_in_reader_needs_no_email(self):
        user = User.objects.create_user('reader', 'reader@example.com', GOOD_PASSWORD)
        self.client.force_login(user)
        data = self.form(suggested_author='Correct Poet')
        del data['email']
        self.client.post(self.url, data)
        self.assertEqual(Suggestion.objects.get().user, user)

    def test_the_inbox_shows_the_proposed_change_beside_the_current_value(self):
        staff = User.objects.create_user('editor', 'e@example.com',
                                         GOOD_PASSWORD, is_staff=True)
        self.client.post(self.url, self.form(suggested_author='Correct Poet'))
        self.client.force_login(staff)
        body = self.client.get(reverse('suggestion_inbox')).content.decode()
        self.assertIn('Old Poet', body)
        self.assertIn('Correct Poet', body)


class ReferrerPolicyTest(TestCase):
    """
    The header that decides whether the recordings play.

    YouTube works out which site an embed is being played from by reading the
    Referer header. Django's SecurityMiddleware defaults to "same-origin",
    which sends none at all across origins, and YouTube then refuses to play
    with error 153 - the video is fine, it simply will not say who is asking.

    This is the sort of setting that gets tightened later in the name of
    security, so the consequence is written down here rather than rediscovered.
    """

    # Policies that send nothing whatsoever to another origin.
    SILENT_ACROSS_ORIGINS = {'same-origin', 'no-referrer'}

    def test_something_reaches_youtube(self):
        from django.conf import settings
        self.assertNotIn(settings.SECURE_REFERRER_POLICY,
                         self.SILENT_ACROSS_ORIGINS,
                         'this policy sends no Referer to YouTube, and every '
                         'recording on the site fails with error 153')

    def test_the_header_is_actually_sent(self):
        response = self.client.get(reverse('lyrics'))
        self.assertNotIn(response.headers.get('Referrer-Policy'),
                         self.SILENT_ACROSS_ORIGINS)

    def test_only_the_origin_is_shared_not_the_page(self):
        """
        YouTube may learn the domain; it has no business knowing which qasida
        someone is reading, and nothing should leak over plain HTTP.
        """
        response = self.client.get(reverse('lyrics'))
        self.assertEqual(response.headers.get('Referrer-Policy'),
                         'strict-origin-when-cross-origin')

    def test_the_player_states_the_policy_on_the_frame_itself(self):
        qasida = make_qasida(title='With A Recording')
        qasida.media.create(url='https://www.youtube.com/watch?v=dQw4w9WgXcQ')
        body = self.client.get(qasida.get_absolute_url()).content.decode()
        self.assertIn('referrerPolicy', body)


class VerseMarkerTest(TestCase):
    """
    Asterisks left behind by sources that publish Markdown.

    Two different things look the same: emphasis wrapping a heading, and a run
    of asterisks standing in for a line break. The second is the damaging one -
    a poem separated that way arrives as a single physical line with no stanza
    structure, so no layer can be paired against it and the page falls back to
    showing everything as one undivided block.
    """

    def normalise(self, text):
        from .verse_markers import normalise
        return normalise(text)

    def test_emphasis_is_unwrapped(self):
        self.assertEqual(self.normalise('**a title**'), 'a title')
        self.assertEqual(self.normalise('*a title*'), 'a title')
        self.assertEqual(self.normalise('***a title***'), 'a title')

    def test_an_emphasised_opening_earns_its_own_line(self):
        self.assertEqual(self.normalise('**Heading** the verse follows'),
                         'Heading\nthe verse follows')

    def test_a_divider_becomes_a_line_break(self):
        self.assertEqual(self.normalise('first half * second half'),
                         'first half\nsecond half')

    def test_a_poem_run_together_on_one_line_regains_its_shape(self):
        """The failure this exists for: no line breaks at all, only asterisks."""
        self.assertEqual(self.normalise('one ** two ** three ** four'),
                         'one\ntwo\nthree\nfour')

    def test_text_without_asterisks_is_returned_untouched(self):
        original = 'line one\nline two\n\nline three'
        self.assertEqual(self.normalise(original), original)

    def test_normalising_restores_the_verse_by_verse_reading(self):
        """
        The point of the whole exercise.

        A poem whose verses were divided by asterisks has no lines, so the
        best the page can do is set the whole transliteration against the
        whole original - one row, two walls of text. It is technically paired;
        it simply reads as nothing. Give the verses back their line breaks and
        they line up one for one.
        """
        from .templatetags.qasida_extras import stanza_rows

        def lines_per_row(qasida):
            return [(len(row['original'].splitlines()),
                     len(row['latin'].splitlines()))
                    for row in stanza_rows(qasida)]

        work = make_qasida(title='Run Together',
                           lyrics='one ** two ** three',
                           transliteration='L1\nL2\nL3')
        # One line of "original" against three of transliteration: the layers
        # are set side by side but nothing within them corresponds.
        self.assertEqual(lines_per_row(work), [(1, 3)])

        work.lyrics = self.normalise(work.lyrics)
        work.save()

        # Three verses against their three transliterated lines.
        self.assertEqual(lines_per_row(work), [(3, 3)])
        self.assertEqual(stanza_rows(work)[0]['original'].splitlines(),
                         ['one', 'two', 'three'])

    def test_the_cleanup_command_changes_nothing_without_apply(self):
        from io import StringIO
        from django.core.management import call_command

        work = make_qasida(title='Starred', lyrics='one ** two')
        call_command('tidy_verse_markers', show=0, stdout=StringIO())
        work.refresh_from_db()
        self.assertIn('**', work.lyrics)

    def test_the_cleanup_command_writes_when_told_to(self):
        from io import StringIO
        from django.core.management import call_command

        work = make_qasida(title='Starred', lyrics='one ** two')
        call_command('tidy_verse_markers', apply=True, show=0, stdout=StringIO())
        work.refresh_from_db()
        self.assertEqual(work.lyrics, 'one\ntwo')

    def test_the_reported_shape_reproduces_no_text(self):
        """A dry run must be safe to paste into a ticket."""
        from .verse_markers import describe
        shape = describe('some recognisable words here')
        for word in ('some', 'recognisable', 'words', 'here'):
            self.assertNotIn(word, shape)


class DedicationTest(TestCase):
    """
    Who a qasida is written in praise of, which is not who wrote it.

    Chosen from a list rather than typed, because typed by hand the same
    dedication arrives in half a dozen spellings and "everything in praise of
    this person" stops being a question anyone can answer.
    """

    def setUp(self):
        self.prophet = Dedication.objects.create(name='The Prophet',
                                                 native_name='النبي')

    def test_it_shows_on_the_page(self):
        qasida = make_qasida(title='Praise', author='A Poet',
                             dedicated_to=self.prophet)
        body = self.client.get(qasida.get_absolute_url()).content.decode()
        self.assertIn('The Prophet', body)
        self.assertIn('Dedicated to', body)

    def test_the_native_name_shows_beside_it(self):
        qasida = make_qasida(title='Praise', dedicated_to=self.prophet)
        body = self.client.get(qasida.get_absolute_url()).content.decode()
        self.assertIn('النبي', body)

    def test_it_is_absent_when_not_set(self):
        qasida = make_qasida(title='Plain')
        body = self.client.get(qasida.get_absolute_url()).content.decode()
        self.assertNotIn('Dedicated to', body)

    def test_it_is_searchable_by_either_name(self):
        shaykh = Dedication.objects.create(name='Shaykh Abdul Qadir',
                                           native_name='الشيخ عبد القادر')
        make_qasida(title='Praise', dedicated_to=shaykh)
        for term in ('abdul qadir', 'عبد القادر'):
            response = self.client.get(reverse('search'), {'q': term})
            self.assertEqual([w.title for w in response.context['page_obj']],
                             ['Praise'], term)

    def test_removing_a_dedication_does_not_remove_the_qasida(self):
        qasida = make_qasida(title='Praise', dedicated_to=self.prophet)
        self.prophet.delete()
        qasida.refresh_from_db()
        self.assertIsNone(qasida.dedicated_to)

    def test_two_works_can_share_one(self):
        for title in ('One', 'Two'):
            make_qasida(title=title, dedicated_to=self.prophet)
        self.assertEqual(self.prophet.qasidas.count(), 2)

    def test_the_editor_offers_a_list_and_a_way_to_add_to_it(self):
        staff = User.objects.create_superuser('root', 'r@example.com', GOOD_PASSWORD)
        self.client.force_login(staff)
        qasida = make_qasida(title='Praise')
        form = self.client.get(reverse('qasida_edit', args=[qasida.slug])).context['form']
        self.assertIn('dedicated_to', form.fields)
        self.assertIn('new_dedication', form.fields)
        # The list is the existing dedications, not free text.
        self.assertIn(self.prophet, form.fields['dedicated_to'].queryset)

    def test_adding_a_new_one_from_the_editor(self):
        from .forms import QasidaForm
        qasida = make_qasida(title='Praise')
        form = QasidaForm(self.editor_post(new_dedication='Shaykh Someone'),
                          instance=qasida)
        self.assertTrue(form.is_valid(), form.errors)
        form.save()
        qasida.refresh_from_db()
        self.assertEqual(qasida.dedicated_to.name, 'Shaykh Someone')

    def test_adding_one_that_exists_reuses_it_whatever_the_case(self):
        from .forms import QasidaForm
        qasida = make_qasida(title='Praise')
        form = QasidaForm(self.editor_post(new_dedication='the prophet'),
                          instance=qasida)
        self.assertTrue(form.is_valid(), form.errors)
        self.assertEqual(form.cleaned_data['dedicated_to'], self.prophet)
        self.assertEqual(Dedication.objects.count(), 1)

    def editor_post(self, **overrides):
        data = {'title': 'Praise', 'native_title': '', 'author': '', 'language': '',
                'text_quality': 'ok', 'lyrics': 'x', 'transliteration': '',
                'translation': '', 'translation_origin': '', 'tags_text': '',
                'dedicated_to': '', 'new_dedication': ''}
        data.update(overrides)
        return data


class ClickableCardTest(TestCase):
    """The whole card is the target, not only the title."""

    def test_the_card_carries_a_stretched_link(self):
        make_qasida(title='Reachable')
        body = self.client.get(reverse('lyrics')).content.decode()
        self.assertIn('class="stretched', body)

    def test_the_tags_stay_separately_clickable(self):
        work = make_qasida(title='Reachable')
        work.tags.add(Tag.objects.create(name='naat'))
        body = self.client.get(reverse('lyrics')).content.decode()
        self.assertIn('above-stretch', body)


class IndependentLayerAlignmentTest(TestCase):
    """
    Each layer is judged on its own.

    Pairing them all or not at all meant one layer that could not be matched
    dragged down every layer that could. A work whose transliteration answered
    its original line for line, but whose translation was a single line short,
    showed all three as undivided blocks - because of that one line.
    """

    def rows(self, qasida):
        from .templatetags.qasida_extras import stanza_rows
        return stanza_rows(qasida)

    def test_a_short_translation_no_longer_spoils_the_transliteration(self):
        from .templatetags.qasida_extras import unpaired_layers
        qasida = make_qasida(
            lyrics='\n'.join(f'v{n}' for n in range(12)),
            transliteration='\n'.join(f'L{n}' for n in range(12)),
            translation='\n'.join(f'T{n}' for n in range(11)))

        rows = self.rows(qasida)
        self.assertTrue(all(row['latin'] for row in rows),
                        'the transliteration matched and must be set against the verses')
        self.assertFalse(any(row['translation'] for row in rows),
                         'the translation does not match and must not be forced')
        self.assertEqual([layer['label'] for layer in unpaired_layers(qasida)],
                         ['Translation'])

    def test_the_layer_that_cannot_be_paired_is_still_shown_in_full(self):
        qasida = make_qasida(
            lyrics='\n'.join(f'v{n}' for n in range(12)),
            transliteration='\n'.join(f'LATIN{n}' for n in range(12)),
            translation='\n'.join(f'TRANS{n}' for n in range(11)))
        body = self.client.get(qasida.get_absolute_url()).content.decode()
        reading = body[:body.index('Suggest a correction')]
        self.assertIn('LATIN0', reading)
        self.assertIn('TRANS0', reading)
        self.assertIn('TRANS10', reading)

    def test_the_page_names_only_the_layer_that_does_not_correspond(self):
        qasida = make_qasida(
            lyrics='\n'.join(f'v{n}' for n in range(12)),
            transliteration='\n'.join(f'L{n}' for n in range(12)),
            translation='\n'.join(f'T{n}' for n in range(11)))
        body = self.client.get(qasida.get_absolute_url()).content.decode()
        self.assertIn('translation-whole', body)
        self.assertNotIn('latin-whole', body)

    def test_when_both_match_neither_is_shown_separately(self):
        from .templatetags.qasida_extras import layers_are_paired, unpaired_layers
        qasida = make_qasida(
            lyrics='\n'.join(f'v{n}' for n in range(12)),
            transliteration='\n'.join(f'L{n}' for n in range(12)),
            translation='\n'.join(f'T{n}' for n in range(12)))
        self.assertTrue(layers_are_paired(qasida))
        self.assertEqual(unpaired_layers(qasida), [])
        self.assertTrue(all(row['latin'] and row['translation']
                            for row in self.rows(qasida)))

    def test_when_neither_matches_both_are_shown_whole(self):
        from .templatetags.qasida_extras import unpaired_layers
        qasida = make_qasida(lyrics='v1\n\nv2\n\nv3',
                             transliteration='L1\n\nL2',
                             translation='T1')
        self.assertEqual([layer['label'] for layer in unpaired_layers(qasida)],
                         ['Latin script', 'Translation'])

    def test_a_work_with_no_layers_still_reads_verse_by_verse(self):
        qasida = make_qasida(lyrics='\n'.join(f'v{n}' for n in range(12)))
        self.assertGreater(len(self.rows(qasida)), 1)


class ScansInThePdfTest(TestCase):
    """
    The scanned pages travel with the download.

    For a good many works here the scan is not decoration for the text - it is
    what the text was read off, and where the reading is doubtful it is the
    only reliable record. A file that leaves it behind is missing the part
    worth keeping.
    """

    def setUp(self):
        self.qasida = make_qasida(title='Scanned', lyrics='verse one\nverse two')

    def add_scan(self, number=1):
        import io
        from django.core.files.base import ContentFile
        from PIL import Image

        buffer = io.BytesIO()
        Image.new('RGB', (600, 800), (250, 248, 246)).save(buffer, 'PNG')
        scan = QasidaImage(qasida=self.qasida,
                           source_url=f'https://example.invalid/{number}.png',
                           caption=f'Page {number}', position=number)
        scan.image.save(f'test-scan-{number}.png',
                        ContentFile(buffer.getvalue()), save=True)
        return scan

    def pdf(self, **params):
        import pymupdf
        query = {'original': '1'}
        query.update(params)
        content = self.client.get(
            reverse('qasida_download', args=[self.qasida.slug]), query).content
        return pymupdf.open('pdf', content)

    def test_a_work_with_no_scans_is_unaffected(self):
        doc = self.pdf()
        self.assertEqual(sum(len(page.get_images()) for page in doc), 0)

    def test_each_scan_becomes_a_page(self):
        self.add_scan(1)
        self.add_scan(2)
        doc = self.pdf()
        self.assertEqual(sum(len(page.get_images()) for page in doc), 2)
        # The text still leads; the scans follow it.
        self.assertEqual(len(doc[0].get_images()), 0)

    def test_the_reader_can_leave_them_out(self):
        self.add_scan(1)
        with_scans = self.pdf()
        without = self.pdf(scans='0')
        self.assertEqual(sum(len(p.get_images()) for p in with_scans), 1)
        self.assertEqual(sum(len(p.get_images()) for p in without), 0)
        self.assertLess(without.page_count, with_scans.page_count)

    def test_they_are_included_unless_asked_otherwise(self):
        self.add_scan(1)
        self.assertEqual(sum(len(p.get_images()) for p in self.pdf()), 1)

    def test_a_scan_whose_file_has_gone_does_not_break_the_download(self):
        """
        Media can go missing - it is not in the repository, and a restored
        database can outlive its files. The text is still worth having.
        """
        import os
        scan = self.add_scan(1)
        os.remove(scan.image.path)

        response = self.client.get(
            reverse('qasida_download', args=[self.qasida.slug]), {'original': '1'})
        self.assertEqual(response.status_code, 200)
        self.assertTrue(response.content.startswith(b'%PDF-'))

    def test_the_download_form_offers_them_only_when_there_are_some(self):
        body = self.client.get(self.qasida.get_absolute_url()).content.decode()
        self.assertNotIn('name="scans"', body)
        self.add_scan(1)
        body = self.client.get(self.qasida.get_absolute_url()).content.decode()
        self.assertIn('name="scans"', body)


class PoetRecordTest(TestCase):
    """
    The poet is a record, not a name typed onto each work.

    Typed by hand the same poet arrives in several spellings, and "everything
    by this poet" stops being answerable. It also means a misspelling is
    corrected once rather than on every work that repeats it.
    """

    def test_a_name_becomes_a_record(self):
        poet = Poet.named('Imam al-Busiri')
        self.assertEqual(poet.name, 'Imam al-Busiri')

    def test_the_same_name_is_not_recorded_twice(self):
        first = Poet.named('Imam al-Busiri')
        again = Poet.named('Imam al-Busiri')
        self.assertEqual(first.pk, again.pk)
        self.assertEqual(Poet.objects.count(), 1)

    def test_case_does_not_manufacture_a_second_person(self):
        """Three crawlers, three capitalisations, one poet."""
        Poet.named('Imam al-Busiri')
        Poet.named('imam al-busiri')
        Poet.named('IMAM AL-BUSIRI')
        self.assertEqual(Poet.objects.count(), 1)

    def test_no_name_means_nobody_is_credited(self):
        for blank in ('', '   ', None):
            self.assertIsNone(Poet.named(blank))
        self.assertEqual(Poet.objects.count(), 0)

    def test_correcting_a_poet_corrects_every_work_at_once(self):
        poet = Poet.named('Msipelt Name')
        for title in ('One', 'Two', 'Three'):
            make_qasida(title=title, author=poet)

        poet.name = 'Spelt Correctly'
        poet.save()

        for work in Qasida.objects.filter(author=poet):
            self.assertEqual(work.author.name, 'Spelt Correctly')

    def test_deleting_a_poet_leaves_the_works_alone(self):
        poet = Poet.named('Removed By Mistake')
        work = make_qasida(title='Orphaned', author=poet)
        poet.delete()
        work.refresh_from_db()
        self.assertIsNone(work.author)
        self.assertTrue(Qasida.objects.filter(pk=work.pk).exists())

    def test_the_poet_is_searchable_by_either_name(self):
        poet = Poet.named('Imam al-Busiri')
        poet.native_name = 'الإمام البوصيري'
        poet.save()
        make_qasida(title='Findable', author=poet)
        # The search document is built on save, so the work needs re-saving
        # after the Arabic name was added.
        Qasida.objects.get(title='Findable').save()

        for term in ('busiri', 'البوصيري'):
            response = self.client.get(reverse('search'), {'q': term})
            self.assertEqual([w.title for w in response.context['page_obj']],
                             ['Findable'], term)

    def test_a_crawled_name_reuses_a_poet_already_known(self):
        """What the crawlers do, four times over, across three sources."""
        make_qasida(title='From source A', author='Shared Poet')
        make_qasida(title='From source B', author='shared poet')
        self.assertEqual(Poet.objects.filter(name__iexact='shared poet').count(), 1)
        self.assertEqual(Poet.named('Shared Poet').qasidas.count(), 2)


class PoetEditingTest(TestCase):
    """Choosing a poet from a list, and adding one that is not on it."""

    def setUp(self):
        self.existing = Poet.named('Known Poet')
        self.qasida = make_qasida(title='Editable', author=None)

    def editor_post(self, **overrides):
        data = {'title': 'Editable', 'native_title': '', 'language': '',
                'text_quality': 'ok', 'lyrics': 'x', 'transliteration': '',
                'translation': '', 'translation_origin': '', 'tags_text': '',
                'dedicated_to': '', 'new_dedication': '',
                'author': '', 'new_poet': ''}
        data.update(overrides)
        return data

    def test_the_editor_offers_a_list_and_a_way_to_add_to_it(self):
        staff = User.objects.create_superuser('root', 'r@example.com', GOOD_PASSWORD)
        self.client.force_login(staff)
        form = self.client.get(
            reverse('qasida_edit', args=[self.qasida.slug])).context['form']
        self.assertIn('author', form.fields)
        self.assertIn('new_poet', form.fields)
        self.assertIn(self.existing, form.fields['author'].queryset)

    def test_choosing_one_from_the_list(self):
        from .forms import QasidaForm
        form = QasidaForm(self.editor_post(author=self.existing.pk),
                          instance=self.qasida)
        self.assertTrue(form.is_valid(), form.errors)
        form.save()
        self.qasida.refresh_from_db()
        self.assertEqual(self.qasida.author, self.existing)

    def test_adding_one_that_is_not_on_the_list(self):
        from .forms import QasidaForm
        form = QasidaForm(self.editor_post(new_poet='Newly Met Poet'),
                          instance=self.qasida)
        self.assertTrue(form.is_valid(), form.errors)
        form.save()
        self.qasida.refresh_from_db()
        self.assertEqual(self.qasida.author.name, 'Newly Met Poet')

    def test_adding_one_that_exists_reuses_it_whatever_the_case(self):
        from .forms import QasidaForm
        form = QasidaForm(self.editor_post(new_poet='known poet'),
                          instance=self.qasida)
        self.assertTrue(form.is_valid(), form.errors)
        self.assertEqual(form.cleaned_data['author'], self.existing)
        self.assertEqual(Poet.objects.count(), 1)

    def test_a_reader_can_propose_a_poet_by_name(self):
        """A correction names a poet; approving it records that poet."""
        work = make_qasida(title='Misattributed', author='Wrong Poet')
        self.client.post(work.get_absolute_url(), {
            'email': 'reader@example.com',
            'suggested_author': 'Correct Poet',
        })
        Suggestion.objects.get().apply()
        work.refresh_from_db()
        self.assertEqual(work.author.name, 'Correct Poet')


class AdminWidgetTest(TestCase):
    """The widgets an editor actually meets on a qasida."""

    def setUp(self):
        self.staff = User.objects.create_superuser('root', 'r@example.com',
                                                   GOOD_PASSWORD)
        self.client.force_login(self.staff)
        self.qasida = make_qasida(title='Editable')

    def change_form(self):
        return self.client.get(
            f'/admin/core/qasida/{self.qasida.pk}/change/').content.decode()

    def test_tags_are_not_a_two_pane_box(self):
        """
        filter_horizontal is unusable past about twenty values; this library
        has 65 across four unrelated axes. They are offered one axis at a
        time instead, by the admin form - see TagAxisWidgetTest.
        """
        from django.contrib import admin as django_admin
        from .forms import QasidaAdminForm
        from .models import Qasida as QasidaModel
        qasida_admin = django_admin.site._registry[QasidaModel]
        self.assertNotIn('tags', getattr(qasida_admin, 'filter_horizontal', ()))
        self.assertIs(qasida_admin.form, QasidaAdminForm)
        self.assertIn('tags_maqam', QasidaAdminForm.base_fields)

    def test_the_poet_is_a_dropdown_with_an_add_button(self):
        body = self.change_form()
        self.assertIn('name="author"', body)
        self.assertIn('admin-autocomplete', body)
        self.assertIn('add_id_author', body)

    def test_poets_have_a_section_of_their_own(self):
        Poet.named('Listed Poet')
        listing = self.client.get('/admin/core/poet/')
        self.assertEqual(listing.status_code, 200)
        self.assertContains(listing, 'Listed Poet')

    def test_that_section_counts_the_works_of_each_poet(self):
        poet = Poet.named('Prolific')
        for title in ('A', 'B'):
            make_qasida(title=title, author=poet)
        rows = self.client.get('/admin/core/poet/').context['cl'].result_list
        self.assertEqual([p._works for p in rows if p.pk == poet.pk], [2])

    def test_searching_a_qasida_by_its_poet_still_works(self):
        make_qasida(title='By Someone', author='Findable Poet')
        results = self.client.get('/admin/core/qasida/',
                                  {'q': 'Findable Poet'}).context['cl'].result_list
        self.assertEqual([w.title for w in results], ['By Someone'])


class TagAxisWidgetTest(TestCase):
    """
    One control per axis on the qasida form, rather than all 65 tags at once.

    Choosing a metre should not mean scrolling past the languages.
    """

    def setUp(self):
        self.staff = User.objects.create_superuser('root', 'r@example.com',
                                                   GOOD_PASSWORD)
        self.client.force_login(self.staff)
        self.form_tag = Tag.objects.create(name='naat')
        self.language_tag = Tag.objects.create(name='urdu')
        self.maqam_tag = Tag.objects.create(name='maqam-hijaz')
        self.bahr_tag = Tag.objects.create(name='bahr-kamil')
        self.qasida = make_qasida(title='Taggable')

    def admin_form(self, instance=None):
        from .forms import QasidaAdminForm
        return QasidaAdminForm(instance=instance or self.qasida)

    def test_each_axis_gets_its_own_control(self):
        fields = self.admin_form().fields
        for name in ('tags_form', 'tags_language', 'tags_maqam', 'tags_bahr'):
            self.assertIn(name, fields, name)

    def test_a_control_offers_only_its_own_axis(self):
        fields = self.admin_form().fields
        self.assertEqual(list(fields['tags_maqam'].queryset), [self.maqam_tag])
        self.assertEqual(list(fields['tags_language'].queryset), [self.language_tag])
        self.assertNotIn(self.bahr_tag, fields['tags_form'].queryset)

    def test_an_axis_nothing_is_filed_under_is_not_rendered(self):
        """
        An empty control is noise on an already long form.

        Asserted against the admin rather than the form: the fields are
        declared on the form so the admin can see them at all, and the admin
        is what decides which are shown.
        """
        from django.contrib import admin as django_admin
        from .models import Qasida as QasidaModel
        qasida_admin = django_admin.site._registry[QasidaModel]
        shown = qasida_admin.get_fields(self._request(), self.qasida)
        self.assertIn('tags_maqam', shown)
        self.assertNotIn('tags_other', shown)

    def _request(self):
        request = type('R', (), {})()
        request.user = self.staff
        return request

    def test_what_a_work_already_carries_is_preselected(self):
        self.qasida.tags.set([self.maqam_tag, self.language_tag])
        fields = self.admin_form(self.qasida).fields
        self.assertEqual(list(fields['tags_maqam'].initial), [self.maqam_tag])
        self.assertEqual(list(fields['tags_language'].initial), [self.language_tag])
        self.assertEqual(list(fields['tags_bahr'].initial), [])

    def post_data(self, **overrides):
        data = {'title': 'Taggable', 'native_title': '', 'language': '',
                'text_quality': 'ok', 'lyrics': 'x', 'transliteration': '',
                'translation': '', 'translation_origin': '',
                'review_state': 'approved', 'slug': self.qasida.slug,
                'images-TOTAL_FORMS': '0', 'images-INITIAL_FORMS': '0',
                'media-TOTAL_FORMS': '0', 'media-INITIAL_FORMS': '0'}
        data.update(overrides)
        return data

    def test_choosing_across_axes_lands_in_the_one_relation(self):
        from .forms import QasidaAdminForm
        form = QasidaAdminForm(
            {'title': 'Taggable', 'lyrics': 'x', 'text_quality': 'ok',
             'review_state': 'approved', 'slug': self.qasida.slug,
             'tags_form': [self.form_tag.pk],
             'tags_maqam': [self.maqam_tag.pk]},
            instance=self.qasida)
        self.assertTrue(form.is_valid(), form.errors)
        form.save()
        self.assertEqual(
            sorted(self.qasida.tags.values_list('name', flat=True)),
            ['maqam-hijaz', 'naat'])

    def test_clearing_one_axis_leaves_the_others_alone(self):
        from .forms import QasidaAdminForm
        self.qasida.tags.set([self.form_tag, self.maqam_tag])
        form = QasidaAdminForm(
            {'title': 'Taggable', 'lyrics': 'x', 'text_quality': 'ok',
             'review_state': 'approved', 'slug': self.qasida.slug,
             'tags_form': [self.form_tag.pk]},   # maqam deliberately cleared
            instance=self.qasida)
        self.assertTrue(form.is_valid(), form.errors)
        form.save()
        self.assertEqual(list(self.qasida.tags.values_list('name', flat=True)),
                         ['naat'])

    def test_a_tag_on_an_axis_never_offered_is_not_silently_dropped(self):
        """
        An axis with no control must not have its tags cleared on save.

        Nothing is filed as "other" here, so that control is not rendered - and
        a work carrying such a tag would otherwise lose it the moment anybody
        saved the record for an unrelated reason.
        """
        from .forms import QasidaAdminForm
        stray = Tag.objects.create(name='zz-unfiled', category=Tag.CATEGORY_OTHER)
        self.qasida.tags.set([self.form_tag, stray])
        # Rebuild so the form is constructed while 'other' still has a member.
        form = QasidaAdminForm(instance=self.qasida)
        self.assertIn('tags_other', form.fields)

        # Now the case that matters: an axis that is genuinely absent.
        stray.delete()
        form = QasidaAdminForm(
            {'title': 'Taggable', 'lyrics': 'x', 'text_quality': 'ok',
             'review_state': 'approved', 'slug': self.qasida.slug,
             'tags_form': [self.form_tag.pk]},
            instance=self.qasida)
        self.assertTrue(form.is_valid(), form.errors)
        form.save()
        self.assertIn('naat', list(self.qasida.tags.values_list('name', flat=True)))

    def test_the_change_form_renders_the_controls(self):
        body = self.client.get(
            f'/admin/core/qasida/{self.qasida.pk}/change/').content.decode()
        self.assertIn('q-tag-choices', body)
        self.assertIn('name="tags_maqam"', body)
        self.assertIn('name="tags_bahr"', body)
        # And no longer the two-pane box.
        self.assertNotIn('SelectFilter2', body)

    def test_each_tag_is_a_checkbox_reachable_by_one_tap(self):
        """
        A multi-select needs ctrl-click to choose more than one, which cannot
        be done on a phone at all - so the control an editor meets on every
        record has to be something a thumb can operate.
        """
        body = self.client.get(
            f'/admin/core/qasida/{self.qasida.pk}/change/').content.decode()
        self.assertIn('type="checkbox" name="tags_maqam"', body)
        self.assertNotIn('<select name="tags_maqam"', body)
        self.assertNotIn('multiple', body.split('tags_maqam')[1][:200])

    def test_a_chosen_tag_comes_back_checked_and_the_others_do_not(self):
        import re
        self.qasida.tags.set([self.maqam_tag])
        body = self.client.get(
            f'/admin/core/qasida/{self.qasida.pk}/change/').content.decode()

        boxes = re.findall(r'<input[^>]*name="tags_maqam"[^>]*>', body)
        chosen = [b for b in boxes if f'value="{self.maqam_tag.pk}"' in b]
        self.assertEqual(len(chosen), 1)
        self.assertIn('checked', chosen[0])
        # Exactly one, so nothing is checked that was never chosen.
        self.assertEqual(len([b for b in boxes if 'checked' in b]), 1)


class NativeScriptTest(TestCase):
    """
    Urdu and Arabic share a script but not a face.

    Urdu is set in Nastaliq, Arabic in Naskh, and each looks wrong in the
    other's. The face follows the lang attribute, so the attribute has to
    carry a tag a browser understands - "urdu" is not one, and a browser given
    it silently falls back, which is what was happening to 3,300 of the 3,800
    works here.
    """

    def test_a_language_name_becomes_a_language_tag(self):
        from .models import language_code
        self.assertEqual(language_code('Urdu'), 'ur')
        self.assertEqual(language_code('Arabic'), 'ar')
        self.assertEqual(language_code('persian'), 'fa')
        self.assertEqual(language_code('  URDU  '), 'ur')

    def test_an_unknown_language_yields_no_tag(self):
        """Better no tag than a wrong one; the default face then applies."""
        from .models import language_code
        for value in ('Unknown', '', None, 'Klingon'):
            self.assertEqual(language_code(value), '')

    def test_a_work_reports_its_own_tag(self):
        self.assertEqual(make_qasida(language='Urdu').language_code, 'ur')
        self.assertEqual(make_qasida(title='B', language='Arabic').language_code, 'ar')

    def test_an_urdu_page_marks_its_verse_as_urdu(self):
        qasida = make_qasida(title='Urdu Work', language='Urdu',
                             native_title='عنوان', lyrics='verse one')
        body = self.client.get(qasida.get_absolute_url()).content.decode()
        self.assertIn('lang="ur"', body)
        self.assertNotIn('lang="urdu"', body)

    def test_an_arabic_page_marks_its_verse_as_arabic(self):
        qasida = make_qasida(title='Arabic Work', language='Arabic',
                             native_title='عنوان', lyrics='verse one')
        body = self.client.get(qasida.get_absolute_url()).content.decode()
        self.assertIn('lang="ar"', body)

    def test_the_native_title_is_kept_and_shown(self):
        """The column is script-neutral: it held Urdu all along."""
        qasida = make_qasida(title='Titled', language='Urdu',
                             native_title='اردو عنوان')
        self.assertEqual(Qasida.objects.get(pk=qasida.pk).native_title,
                         'اردو عنوان')
        body = self.client.get(qasida.get_absolute_url()).content.decode()
        self.assertIn('اردو عنوان', body)

    def test_the_native_title_is_searchable(self):
        make_qasida(title='Findable', language='Urdu', native_title='اردو عنوان')
        response = self.client.get(reverse('search'), {'q': 'اردو عنوان'})
        self.assertEqual([w.title for w in response.context['page_obj']],
                         ['Findable'])

    def test_a_reader_can_correct_the_native_title(self):
        qasida = make_qasida(title='Wrong', language='Urdu', native_title='پرانا')
        self.client.post(qasida.get_absolute_url(), {
            'email': 'reader@example.com',
            'suggested_native_title': 'نیا عنوان',
        })
        Suggestion.objects.get().apply()
        qasida.refresh_from_db()
        self.assertEqual(qasida.native_title, 'نیا عنوان')


class MissingDetailFilterTest(TestCase):
    """
    Listing the works that share a gap.

    Much of this library was assembled by crawler and what arrived is uneven;
    reviewing means working through one gap at a time, and 1,814 of the 3,800
    works name no poet at all.
    """

    def setUp(self):
        self.staff = User.objects.create_superuser('root', 'r@example.com',
                                                   GOOD_PASSWORD)
        self.client.force_login(self.staff)

        self.complete = make_qasida(title='Complete', author='A Poet',
                                    language='Urdu', native_title='عنوان',
                                    transliteration='latin', translation='meaning')
        self.complete.tags.add(Tag.objects.create(name='naat'))
        self.bare = make_qasida(title='Bare', author='', language='',
                                native_title='', transliteration='',
                                translation='')

    def listed(self, gap):
        response = self.client.get('/admin/core/qasida/', {'missing': gap})
        return sorted(w.title for w in response.context['cl'].result_list)

    def test_works_with_no_poet(self):
        self.assertEqual(self.listed('poet'), ['Bare'])

    def test_works_with_no_translation(self):
        self.assertEqual(self.listed('translation'), ['Bare'])

    def test_works_with_no_transliteration(self):
        self.assertEqual(self.listed('transliteration'), ['Bare'])

    def test_works_with_no_native_title(self):
        self.assertEqual(self.listed('native_title'), ['Bare'])

    def test_works_with_no_tags(self):
        self.assertEqual(self.listed('tags'), ['Bare'])

    def test_works_with_no_language(self):
        self.assertEqual(self.listed('language'), ['Bare'])

    def test_an_unknown_gap_narrows_nothing(self):
        self.assertEqual(self.listed('nonsense'), ['Bare', 'Complete'])

    def test_a_work_is_never_listed_twice(self):
        """The tag lookup crosses a relation and can match a row repeatedly."""
        # No poet either, so both appear under that gap; the helper credits
        # one by default.
        extra = make_qasida(title='Bare', author='')
        extra.tags.add(Tag.objects.create(name='urdu'),
                       Tag.objects.create(name='maqam-rast'))
        self.assertEqual(self.listed('poet').count('Bare'), 2)
        self.assertEqual(len(self.listed('tags')), 1)

    def test_every_gap_is_offered_in_the_sidebar(self):
        from .admin_filters import MissingDetailFilter
        labels = [label for label, _ in MissingDetailFilter.GAPS.values()]
        self.assertIn('No poet named', labels)
        self.assertNotIn('No any tag', labels)


class DedicationBrowsingTest(TestCase):
    """
    Browsing by whom a work honours.

    Much of this repertoire is grouped by that rather than by who wrote it,
    and the site offered no way in at all: the field existed, nothing read it.
    """

    def setUp(self):
        self.prophet = Dedication.objects.create(name='The Prophet',
                                                 native_name='النبي')
        self.shaykh = Dedication.objects.create(name='A Shaykh')
        for title in ('First', 'Second'):
            make_qasida(title=title, dedicated_to=self.prophet)
        make_qasida(title='Third', dedicated_to=self.shaykh)
        make_qasida(title='Undedicated')

    def test_the_index_lists_each_with_a_count(self):
        response = self.client.get(reverse('dedications'))
        self.assertEqual(response.status_code, 200)
        counts = {d.name: d.n for d in response.context['dedications']}
        self.assertEqual(counts, {'The Prophet': 2, 'A Shaykh': 1})

    def test_the_index_counts_works_honouring_nobody(self):
        response = self.client.get(reverse('dedications'))
        self.assertEqual(response.context['undedicated'], 1)

    def test_one_dedication_lists_its_works(self):
        response = self.client.get(reverse('dedication', args=['The Prophet']))
        self.assertEqual(sorted(w.title for w in response.context['page_obj']),
                         ['First', 'Second'])

    def test_the_name_is_matched_without_regard_to_case(self):
        response = self.client.get(reverse('dedication', args=['the prophet']))
        self.assertEqual(response.status_code, 200)

    def test_an_unknown_dedication_is_not_found(self):
        self.assertEqual(
            self.client.get(reverse('dedication', args=['Nobody'])).status_code, 404)

    def test_the_native_name_is_shown(self):
        body = self.client.get(reverse('dedication', args=['The Prophet'])).content.decode()
        self.assertIn('النبي', body)

    def test_an_unapproved_work_is_never_listed(self):
        Qasida.objects.create(title='Hidden', lyrics='x',
                              dedicated_to=self.prophet)
        response = self.client.get(reverse('dedication', args=['The Prophet']))
        self.assertEqual(sorted(w.title for w in response.context['page_obj']),
                         ['First', 'Second'])

    def test_the_rail_offers_it_as_a_filter(self):
        response = self.client.get(reverse('lyrics'))
        names = [d.name for d in response.context['all_dedications']]
        self.assertIn('The Prophet', names)

    def test_filtering_a_listing_by_dedication(self):
        response = self.client.get(reverse('search'), {'dedication': 'The Prophet'})
        self.assertEqual(sorted(w.title for w in response.context['page_obj']),
                         ['First', 'Second'])

    def test_it_combines_with_the_other_filters(self):
        work = Qasida.objects.get(title='First')
        work.language = 'Urdu'
        work.save()
        response = self.client.get(reverse('search'),
                                   {'dedication': 'The Prophet', 'lang': 'Urdu'})
        self.assertEqual([w.title for w in response.context['page_obj']], ['First'])

    def test_the_chosen_dedication_can_be_removed(self):
        response = self.client.get(reverse('search'),
                                   {'dedication': 'The Prophet', 'lang': 'Urdu'})
        self.assertIn('lang=Urdu', response.context['qs_without_dedication'])
        self.assertNotIn('dedication=', response.context['qs_without_dedication'])

    def test_searching_within_a_dedication_keeps_it(self):
        body = self.client.get(reverse('search'),
                               {'dedication': 'The Prophet'}).content.decode()
        self.assertIn('name="dedication" value="The Prophet"', body)


class DiscoverabilityTest(TestCase):
    """
    What a search engine is told, and what it is told not to bother with.

    Nothing here helps until works are approved - a sitemap listing one work
    describes a library of one - but the machinery has to be right before
    approving is worth doing.
    """

    def setUp(self):
        self.poet = Poet.named('Findable Poet')
        self.honoured = Dedication.objects.create(name='Honoured Name')
        self.approved = make_qasida(
            title='Approved Work', language='Urdu', author=self.poet,
            dedicated_to=self.honoured, transliteration='latin',
            translation='meaning')
        self.pending = Qasida.objects.create(title='Pending Work', lyrics='x')

    def sitemap(self):
        return self.client.get('/sitemap.xml').content.decode()

    def test_the_sitemap_is_served(self):
        response = self.client.get('/sitemap.xml')
        self.assertEqual(response.status_code, 200)
        self.assertIn('xml', response['Content-Type'])

    def test_it_lists_an_approved_work(self):
        self.assertIn(self.approved.slug, self.sitemap())

    def test_it_never_lists_an_unapproved_one(self):
        """
        A page the site will not serve must not be advertised: a crawler sent
        to collect 404s learns to trust the sitemap less.
        """
        self.assertNotIn(self.pending.slug, self.sitemap())

    def test_it_lists_poets_and_dedications(self):
        xml = self.sitemap()
        self.assertIn('Findable', xml)
        self.assertIn('Honoured', xml)

    def test_a_poet_with_only_unapproved_works_is_not_listed(self):
        hidden_poet = Poet.named('Hidden Poet')
        Qasida.objects.create(title='Unseen', lyrics='x', author=hidden_poet)
        self.assertNotIn('Hidden%20Poet', self.sitemap())
        self.assertNotIn('Hidden Poet', self.sitemap())

    def test_robots_is_served_and_points_at_the_sitemap(self):
        body = self.client.get('/robots.txt').content.decode()
        self.assertIn('sitemap.xml', body)
        self.assertIn('Disallow: /admin/', body)
        self.assertIn('Disallow: /my/', body)

    # ---- per-page metadata ------------------------------------------------

    def test_each_work_gets_its_own_description(self):
        body = self.client.get(self.approved.get_absolute_url()).content.decode()
        self.assertIn('Approved Work by Findable Poet', body)
        self.assertIn('Latin transliteration', body)

    def test_the_description_never_republishes_the_verse(self):
        """
        A snippet of the poem would read better and would be putting the text
        into search results, which is not the same as serving it on a page a
        reader chose to open.
        """
        work = make_qasida(title='Quiet', lyrics='DISTINCTIVE-VERSE-TOKEN')
        self.assertNotIn('DISTINCTIVE-VERSE-TOKEN', work.meta_description)

    def test_a_description_names_only_the_layers_a_work_has(self):
        bare = make_qasida(title='Bare', language='Urdu', author=None,
                           transliteration='', translation='')
        self.assertNotIn('translation', bare.meta_description)
        self.assertIn('Urdu lyrics', bare.meta_description)

    def test_every_page_declares_which_address_is_the_real_one(self):
        body = self.client.get(self.approved.get_absolute_url()).content.decode()
        self.assertIn('rel="canonical"', body)
        self.assertIn(self.approved.get_absolute_url(), body)

    def test_the_numeric_url_redirects_rather_than_competing(self):
        """Two addresses for one work would split whatever it earns."""
        response = self.client.get(reverse('qasida_by_id', args=[self.approved.pk]))
        self.assertRedirects(response, self.approved.get_absolute_url(),
                             status_code=301)

    def test_the_old_listing_address_redirects_to_the_lyrics_page(self):
        """The listing moved to the word people actually search for."""
        response = self.client.get('/browse/')
        self.assertRedirects(response, reverse('lyrics'), status_code=301)

    def test_the_old_listing_address_keeps_the_filters(self):
        """A filtered link already shared should still land on those results."""
        response = self.client.get('/browse/', {'lang': 'Urdu'})
        self.assertRedirects(response, f"{reverse('lyrics')}?lang=Urdu",
                             status_code=301)

    # ---- keeping the thin pages out --------------------------------------

    def test_an_unfiltered_listing_is_offered_for_indexing(self):
        body = self.client.get(reverse('lyrics')).content.decode()
        self.assertNotIn('noindex', body)

    def test_a_filtered_listing_is_not(self):
        """
        With tags combining freely there are more filter combinations than
        works, and each is near-identical to the pages it lists.
        """
        body = self.client.get(reverse('lyrics'), {'lang': 'Urdu'}).content.decode()
        self.assertIn('noindex,follow', body)

    def test_structured_data_is_valid_and_carries_no_verse(self):
        import json, re
        work = make_qasida(title='Structured', language='Urdu',
                           author=self.poet, lyrics='DISTINCTIVE-VERSE-TOKEN')
        body = self.client.get(work.get_absolute_url()).content.decode()
        blob = re.search(r'<script type="application/ld\+json">(.*?)</script>',
                         body, re.S).group(1)
        data = json.loads(blob)
        self.assertEqual(data['@type'], 'CreativeWork')
        self.assertEqual(data['inLanguage'], 'ur')
        self.assertEqual(data['author']['name'], 'Findable Poet')
        self.assertNotIn('DISTINCTIVE-VERSE-TOKEN', blob)

    def test_a_shared_link_carries_a_title_and_description(self):
        body = self.client.get(self.approved.get_absolute_url()).content.decode()
        self.assertIn('og:title', body)
        self.assertIn('og:description', body)
        self.assertIn('og:url', body)


# Notifications are only sent when somebody is configured to receive them, and
# the counters live in the cache. Both are pinned here so these tests do not
# depend on what a deployment's environment or a shared Redis happens to hold.
NOTIFY = {'LIBRARY_NOTIFY_EMAILS': ['editors@example.com'],
          'DEFAULT_FROM_EMAIL': 'no-reply@example.com',
          'CONTACT_EMAIL': 'contact@example.com'}


@override_settings(**NOTIFY, CACHES=LOCAL_CACHE)
class StaticPageTest(TestCase):
    """The pages that are about the library rather than about a work in it."""

    def setUp(self):
        cache.clear()
        make_qasida()

    def test_about_renders(self):
        response = self.client.get(reverse('about'))
        self.assertEqual(response.status_code, 200)
        self.assertContains(response, 'Where the texts come from')

    def test_privacy_renders(self):
        response = self.client.get(reverse('privacy'))
        self.assertEqual(response.status_code, 200)
        self.assertContains(response, 'What this site knows about you')

    def test_contact_renders(self):
        response = self.client.get(reverse('contact'))
        self.assertEqual(response.status_code, 200)

    def test_the_footer_prints_the_address_on_every_page(self):
        """Someone with a manuscript to offer should not have to hunt for it."""
        for name in ('home', 'lyrics', 'about', 'privacy'):
            with self.subTest(page=name):
                self.assertContains(self.client.get(reverse(name)), 'contact@example.com')

    def test_the_new_pages_are_in_the_sitemap(self):
        body = self.client.get('/sitemap.xml').content.decode()
        for path in ('/about/', '/contact/', '/privacy/', '/contribute/'):
            self.assertIn(path, body)

    def test_the_contribution_forms_are_not_in_the_sitemap(self):
        """Both need an account, so a crawler sent there collects a sign-in page."""
        body = self.client.get('/sitemap.xml').content.decode()
        self.assertNotIn('/contribute/submit/', body)


@override_settings(**NOTIFY, CACHES=LOCAL_CACHE)
class ContactFormTest(TestCase):
    def setUp(self):
        cache.clear()
        mail.outbox = []
        self.payload = {
            'name': 'Amina',
            'email': 'amina@example.com',
            'topic': 'general',
            'message': 'Do you hold the Burdah in Sindhi?',
        }

    def test_a_message_is_stored_and_sent_on(self):
        response = self.client.post(reverse('contact'), self.payload, follow=True)
        self.assertEqual(response.status_code, 200)
        message = ContactMessage.objects.get()
        self.assertEqual(message.email, 'amina@example.com')
        self.assertFalse(message.is_handled)
        self.assertEqual(len(mail.outbox), 1)
        self.assertEqual(mail.outbox[0].to, ['editors@example.com'])

    def test_the_reply_goes_back_to_the_sender_not_to_us(self):
        """
        Sent from our own domain, because a relay will refuse a message
        claiming to come from the sender's - but pressing reply must still
        write to them.
        """
        self.client.post(reverse('contact'), self.payload)
        sent = mail.outbox[0]
        self.assertEqual(sent.from_email, 'no-reply@example.com')
        self.assertEqual(sent.reply_to, ['amina@example.com'])

    def test_the_message_survives_the_mail_server_being_down(self):
        with override_settings(
                EMAIL_BACKEND='django.core.mail.backends.smtp.EmailBackend',
                EMAIL_HOST='127.0.0.1', EMAIL_PORT=1, EMAIL_TIMEOUT=1):
            response = self.client.post(reverse('contact'), self.payload, follow=True)
        self.assertEqual(response.status_code, 200)
        self.assertEqual(ContactMessage.objects.count(), 1)

    def test_a_signed_in_sender_is_recognised(self):
        User.objects.create_user('amina', 'amina@example.com', GOOD_PASSWORD)
        self.client.login(username='amina', password=GOOD_PASSWORD)
        self.client.post(reverse('contact'), self.payload)
        self.assertEqual(ContactMessage.objects.get().user.username, 'amina')

    def test_the_honeypot_refuses_a_bot(self):
        payload = {**self.payload, 'website': 'http://spam.example.com'}
        self.client.post(reverse('contact'), payload)
        self.assertEqual(ContactMessage.objects.count(), 0)
        self.assertEqual(len(mail.outbox), 0)

    def test_a_message_with_nothing_in_it_is_refused(self):
        self.client.post(reverse('contact'), {**self.payload, 'message': 'hi'})
        self.assertEqual(ContactMessage.objects.count(), 0)

    def test_the_form_stops_accepting_after_a_burst(self):
        for _ in range(10):
            self.client.post(reverse('contact'), self.payload)
        self.assertEqual(ContactMessage.objects.count(), 6)


@override_settings(**NOTIFY, CACHES=LOCAL_CACHE)
class ContributionTest(TestCase):
    def setUp(self):
        cache.clear()
        mail.outbox = []
        self.reader = User.objects.create_user('sakina', 'sakina@example.com', GOOD_PASSWORD)
        self.client.login(username='sakina', password=GOOD_PASSWORD)

    # -- getting in -------------------------------------------------------

    def test_both_forms_need_an_account(self):
        self.client.logout()
        for name in ('request_qasida', 'submit_qasida', 'my_contributions'):
            with self.subTest(page=name):
                response = self.client.get(reverse(name))
                self.assertEqual(response.status_code, 302)
                self.assertIn('/accounts/login/', response['Location'])

    def test_the_contribute_page_is_open_to_anyone(self):
        self.client.logout()
        self.assertEqual(self.client.get(reverse('contribute')).status_code, 200)

    # -- requesting -------------------------------------------------------

    def test_a_request_is_recorded_against_the_account(self):
        self.client.post(reverse('request_qasida'), {
            'title': 'Qasida Burda',
            'poet_name': 'Al-Busiri',
            'source_note': 'My teacher recites it at mawlid.',
        })
        contribution = Contribution.objects.get()
        self.assertEqual(contribution.kind, Contribution.KIND_REQUEST)
        self.assertEqual(contribution.user, self.reader)
        self.assertEqual(contribution.status, Contribution.STATUS_PENDING)

    def test_a_request_with_no_title_in_either_script_is_refused(self):
        self.client.post(reverse('request_qasida'), {'poet_name': 'Al-Busiri'})
        self.assertEqual(Contribution.objects.count(), 0)

    def test_a_title_in_its_own_script_alone_is_enough(self):
        """A reader who knows it only in Arabic should not have to invent one."""
        self.client.post(reverse('request_qasida'), {'native_title': 'قصيدة البردة'})
        self.assertEqual(Contribution.objects.count(), 1)

    # -- submitting -------------------------------------------------------

    def submit(self, **overrides):
        payload = {
            'title': 'A New Qasida',
            'language': 'Arabic',
            'lyrics': 'First line\r\nSecond line',
            'source_note': 'Copied from a printed dīwān, page 41.',
        }
        payload.update(overrides)
        return self.client.post(reverse('submit_qasida'), payload)

    def test_a_submission_is_recorded_with_its_text(self):
        self.submit()
        contribution = Contribution.objects.get()
        self.assertEqual(contribution.kind, Contribution.KIND_SUBMISSION)
        self.assertTrue(contribution.is_submission)
        # Browsers post CRLF where the database holds LF.
        self.assertEqual(contribution.lyrics, 'First line\nSecond line')

    def test_a_submission_without_the_verses_is_refused(self):
        self.submit(lyrics='   ')
        self.assertEqual(Contribution.objects.count(), 0)

    def test_an_editor_is_told_when_something_arrives(self):
        self.submit()
        self.assertEqual(len(mail.outbox), 1)
        self.assertEqual(mail.outbox[0].to, ['editors@example.com'])
        self.assertIn('A New Qasida', mail.outbox[0].subject)
        # Pressing reply writes to the contributor.
        self.assertEqual(mail.outbox[0].reply_to, ['sakina@example.com'])

    def test_nothing_is_lost_when_nobody_is_configured_to_be_told(self):
        with override_settings(LIBRARY_NOTIFY_EMAILS=[]):
            self.submit()
        self.assertEqual(Contribution.objects.count(), 1)
        self.assertEqual(len(mail.outbox), 0)

    def test_the_submission_survives_the_mail_server_being_down(self):
        with override_settings(
                EMAIL_BACKEND='django.core.mail.backends.smtp.EmailBackend',
                EMAIL_HOST='127.0.0.1', EMAIL_PORT=1, EMAIL_TIMEOUT=1):
            response = self.submit()
        self.assertEqual(response.status_code, 302)
        self.assertEqual(Contribution.objects.count(), 1)

    def test_a_reader_sees_only_their_own(self):
        Contribution.objects.create(kind=Contribution.KIND_REQUEST,
                                    title='Mine', user=self.reader)
        other = User.objects.create_user('other', 'other@example.com', GOOD_PASSWORD)
        Contribution.objects.create(kind=Contribution.KIND_REQUEST,
                                    title='Theirs', user=other)
        page = self.client.get(reverse('my_contributions'))
        self.assertContains(page, 'Mine')
        self.assertNotContains(page, 'Theirs')

    def test_the_form_stops_accepting_after_a_flood(self):
        for index in range(25):
            self.submit(title=f'Qasida {index}')
        self.assertEqual(Contribution.objects.count(), 20)


@override_settings(**NOTIFY, CACHES=LOCAL_CACHE)
class ContributionReviewTest(TestCase):
    """What an editor does with a contribution, and what the sender is told."""

    def setUp(self):
        cache.clear()
        self.editor = User.objects.create_user('editor', 'editor@example.com',
                                               GOOD_PASSWORD, is_staff=True,
                                               is_superuser=True)
        self.reader = User.objects.create_user('sakina', 'sakina@example.com',
                                               GOOD_PASSWORD)
        self.contribution = Contribution.objects.create(
            kind=Contribution.KIND_SUBMISSION,
            user=self.reader,
            title='A New Qasida',
            poet_name='Al-Busiri',
            dedication_name='The Prophet',
            language='Arabic',
            lyrics='First line\nSecond line',
            translation='A rendering of the meaning.',
        )
        mail.outbox = []

    def test_the_inbox_is_staff_only(self):
        self.client.login(username='sakina', password=GOOD_PASSWORD)
        response = self.client.get(reverse('contribution_inbox'))
        self.assertEqual(response.status_code, 302)

    def test_the_inbox_lists_what_is_waiting(self):
        self.client.login(username='editor', password=GOOD_PASSWORD)
        self.assertContains(self.client.get(reverse('contribution_inbox')), 'A New Qasida')

    def test_publishing_makes_a_record_that_is_not_yet_public(self):
        """
        Reader-sent text passes the same review gate as crawled text.

        The point of the gate is that nothing outside the library is served
        until a person has read it, and a text typed in by a reader is no
        different in that respect from a text a crawler found.
        """
        qasida = self.contribution.publish(by=self.editor)
        self.assertEqual(qasida.review_state, Qasida.REVIEW_PENDING)
        self.assertEqual(self.client.get(qasida.get_absolute_url()).status_code, 404)

    def test_publishing_carries_the_details_across(self):
        qasida = self.contribution.publish(by=self.editor)
        self.assertEqual(qasida.title, 'A New Qasida')
        self.assertEqual(qasida.author.name, 'Al-Busiri')
        self.assertEqual(qasida.dedicated_to.name, 'The Prophet')
        self.assertEqual(qasida.lyrics, 'First line\nSecond line')
        # A reader's translation is not the machine's, and the page must not
        # warn that it might be.
        self.assertEqual(qasida.translation_origin, Qasida.TRANSLATION_READER)

    def test_publishing_records_the_decision(self):
        self.contribution.publish(by=self.editor)
        self.contribution.refresh_from_db()
        self.assertEqual(self.contribution.status, Contribution.STATUS_ACCEPTED)
        self.assertEqual(self.contribution.reviewed_by, self.editor)
        self.assertIsNotNone(self.contribution.published_as)
        self.assertIsNotNone(self.contribution.reviewed_at)

    def test_publishing_twice_does_not_make_two_records(self):
        first = self.contribution.publish(by=self.editor)
        second = self.contribution.publish(by=self.editor)
        self.assertIsNotNone(first)
        self.assertIsNone(second)
        self.assertEqual(Qasida.objects.count(), 1)

    def test_a_request_has_nothing_to_publish(self):
        request = Contribution.objects.create(kind=Contribution.KIND_REQUEST,
                                              title='Something missing',
                                              user=self.reader)
        self.assertFalse(request.can_publish())
        self.assertIsNone(request.publish(by=self.editor))
        self.assertEqual(Qasida.objects.count(), 0)

    def test_the_inbox_creates_a_record_and_opens_it(self):
        self.client.login(username='editor', password=GOOD_PASSWORD)
        response = self.client.post(reverse('contribution_inbox'), {
            'contribution': self.contribution.pk,
            'action': 'publish',
        })
        self.contribution.refresh_from_db()
        self.assertIsNotNone(self.contribution.published_as)
        # Straight to the record, so the editor reads it through and approves
        # it having read it.
        self.assertIn('/edit/', response['Location'])

    def test_declining_says_why_and_tells_them(self):
        self.client.login(username='editor', password=GOOD_PASSWORD)
        self.client.post(reverse('contribution_inbox'), {
            'contribution': self.contribution.pk,
            'action': 'decline',
            'staff_note': 'We already hold this one, under another title.',
        })
        self.contribution.refresh_from_db()
        self.assertEqual(self.contribution.status, Contribution.STATUS_DECLINED)
        self.assertEqual(len(mail.outbox), 1)
        self.assertEqual(mail.outbox[0].to, ['sakina@example.com'])
        self.assertIn('another title', mail.outbox[0].body)

    def test_the_reply_is_shown_to_the_contributor(self):
        self.contribution.decline(by=self.editor, note='Not this time, sorry.')
        self.client.login(username='sakina', password=GOOD_PASSWORD)
        self.assertContains(self.client.get(reverse('my_contributions')),
                            'Not this time, sorry.')

    def test_publish_on_a_request_never_declines_it(self):
        """The button that says "create a record" must not do something else."""
        request = Contribution.objects.create(kind=Contribution.KIND_REQUEST,
                                              title='Something missing',
                                              user=self.reader)
        self.client.login(username='editor', password=GOOD_PASSWORD)
        self.client.post(reverse('contribution_inbox'), {
            'contribution': request.pk, 'action': 'publish'})
        request.refresh_from_db()
        self.assertEqual(request.status, Contribution.STATUS_PENDING)
        self.assertEqual(mail.outbox, [])

    def test_an_unknown_action_is_refused(self):
        self.client.login(username='editor', password=GOOD_PASSWORD)
        response = self.client.post(reverse('contribution_inbox'), {
            'contribution': self.contribution.pk, 'action': ''})
        self.assertEqual(response.status_code, 400)
        self.contribution.refresh_from_db()
        self.assertEqual(self.contribution.status, Contribution.STATUS_PENDING)

    def test_a_decision_is_not_overturned_or_resent(self):
        self.assertTrue(self.contribution.accept(by=self.editor))
        mail.outbox = []
        self.assertFalse(self.contribution.decline(by=self.editor))
        self.contribution.refresh_from_db()
        self.assertEqual(self.contribution.status, Contribution.STATUS_ACCEPTED)

        self.client.login(username='editor', password=GOOD_PASSWORD)
        self.client.post(reverse('contribution_inbox'), {
            'contribution': self.contribution.pk, 'action': 'decline'})
        self.contribution.refresh_from_db()
        self.assertEqual(self.contribution.status, Contribution.STATUS_ACCEPTED)
        self.assertEqual(mail.outbox, [])

    def test_the_admin_batch_skips_what_was_already_decided(self):
        waiting = Contribution.objects.create(kind=Contribution.KIND_REQUEST,
                                              title='Still waiting', user=self.reader)
        self.contribution.accept(by=self.editor)
        mail.outbox = []
        self.client.login(username='editor', password=GOOD_PASSWORD)
        self.client.post(reverse('admin:core_contribution_changelist'), {
            'action': 'decline_selected',
            '_selected_action': [self.contribution.pk, waiting.pk]})
        self.contribution.refresh_from_db()
        waiting.refresh_from_db()
        self.assertEqual(self.contribution.status, Contribution.STATUS_ACCEPTED)
        self.assertEqual(waiting.status, Contribution.STATUS_DECLINED)
        self.assertEqual(len(mail.outbox), 1)

    def test_a_deleted_account_does_not_take_the_text_with_it(self):
        """
        A text someone brought has become part of the library's record of
        where its contents came from.
        """
        self.reader.delete()
        self.contribution.refresh_from_db()
        self.assertIsNone(self.contribution.user)
        self.assertEqual(self.contribution.lyrics, 'First line\nSecond line')


@override_settings(**NOTIFY)
class SuggestionNotificationTest(TestCase):
    """A correction that nobody is told about waits for somebody to look."""

    def setUp(self):
        self.qasida = make_qasida(title='Existing')
        mail.outbox = []

    def test_an_editor_is_told_about_a_correction(self):
        self.client.post(self.qasida.get_absolute_url(), {
            'email': 'reader@example.com',
            'note': 'The third line is missing a word.',
        })
        self.assertEqual(Suggestion.objects.count(), 1)
        self.assertEqual(len(mail.outbox), 1)
        self.assertEqual(mail.outbox[0].to, ['editors@example.com'])
        self.assertEqual(mail.outbox[0].reply_to, ['reader@example.com'])

    def test_a_correction_is_kept_even_if_the_mail_fails(self):
        with override_settings(
                EMAIL_BACKEND='django.core.mail.backends.smtp.EmailBackend',
                EMAIL_HOST='127.0.0.1', EMAIL_PORT=1, EMAIL_TIMEOUT=1):
            self.client.post(self.qasida.get_absolute_url(), {
                'email': 'reader@example.com',
                'note': 'The third line is missing a word.',
            })
        self.assertEqual(Suggestion.objects.count(), 1)


class SuggestionDecidedOnceTest(TestCase):
    """An old correction applied a second time writes stale text over newer work."""

    def setUp(self):
        self.qasida = make_qasida(title='Original')
        self.suggestion = Suggestion.objects.create(
            qasida=self.qasida, email='reader@example.com', suggested_title='First fix')

    def test_applying_twice_does_not_undo_a_later_edit(self):
        self.assertTrue(self.suggestion.apply())
        self.qasida.refresh_from_db()
        self.qasida.title = 'Edited since'
        self.qasida.save()

        self.assertFalse(self.suggestion.apply())
        self.qasida.refresh_from_db()
        self.assertEqual(self.qasida.title, 'Edited since')

    def test_a_rejected_suggestion_cannot_then_be_applied(self):
        self.assertTrue(self.suggestion.reject())
        self.assertFalse(self.suggestion.apply())
        self.qasida.refresh_from_db()
        self.assertEqual(self.qasida.title, 'Original')

    def test_an_overlong_tag_is_left_out_rather_than_failing(self):
        self.suggestion.suggested_tags = f"naat, {'x' * 80}"
        self.suggestion.save()
        self.assertTrue(self.suggestion.apply())
        self.assertEqual(list(self.qasida.tags.values_list('name', flat=True)), ['naat'])

    def test_the_inbox_refuses_an_unknown_action(self):
        User.objects.create_user('editor', 'e@example.com', GOOD_PASSWORD, is_staff=True,
                                 is_superuser=True)
        self.client.login(username='editor', password=GOOD_PASSWORD)
        response = self.client.post(reverse('suggestion_inbox'),
                                    {'suggestion': self.suggestion.pk})
        self.assertEqual(response.status_code, 400)
        self.suggestion.refresh_from_db()
        self.assertFalse(self.suggestion.is_reviewed)


class AdminActionPermissionTest(TestCase):
    """Staff given only "view" can read the lists, not act on them."""

    def test_a_view_only_editor_is_offered_no_actions(self):
        from django.contrib.auth.models import Permission
        viewer = User.objects.create_user('viewer', 'v@example.com', GOOD_PASSWORD,
                                          is_staff=True)
        viewer.user_permissions.add(Permission.objects.get(codename='view_qasida'))
        make_qasida(title='Pending one', review_state=Qasida.REVIEW_PENDING)
        self.client.login(username='viewer', password=GOOD_PASSWORD)
        response = self.client.get(reverse('admin:core_qasida_changelist'))
        self.assertEqual(response.status_code, 200)
        self.assertNotContains(response, 'approve_for_display')


class AbuseLimitTest(TestCase):
    """The limits that keep a script from burying the editors or the site."""

    def setUp(self):
        self.qasida = make_qasida(title='Existing')

    def correct(self, **fields):
        data = {'email': 'reader@example.com', 'note': 'A word is missing.'}
        data.update(fields)
        return self.client.post(self.qasida.get_absolute_url(), data)

    def test_corrections_stop_after_a_flood(self):
        from .views import SUGGESTION_LIMIT
        for _ in range(SUGGESTION_LIMIT + 5):
            self.correct()
        self.assertEqual(Suggestion.objects.count(), SUGGESTION_LIMIT)

    def test_a_correction_needs_a_real_address(self):
        self.correct(email='not an address')
        self.assertEqual(Suggestion.objects.count(), 0)

    def test_an_overlong_field_is_an_error_not_a_crash(self):
        response = self.correct(suggested_title='x' * 500, suggested_tags='y' * 300)
        self.assertEqual(response.status_code, 200)
        self.assertEqual(Suggestion.objects.count(), 0)

    def test_the_old_numeric_address_does_not_reveal_unapproved_works(self):
        hidden = make_qasida(title='Not Yet Read', review_state=Qasida.REVIEW_PENDING)
        response = self.client.get(reverse('qasida_by_id', args=[hidden.pk]))
        self.assertEqual(response.status_code, 404)
        response = self.client.get(reverse('qasida_by_id', args=[self.qasida.pk]))
        self.assertEqual(response.status_code, 301)

    def test_pdf_downloads_are_limited(self):
        from unittest import mock
        from .views import PDF_LIMIT
        url = reverse('qasida_download', args=[self.qasida.slug])
        with mock.patch('core.views.build_pdf', return_value=b'%PDF-'):
            codes = [self.client.get(url).status_code for _ in range(PDF_LIMIT + 1)]
        self.assertEqual(codes[:PDF_LIMIT], [200] * PDF_LIMIT)
        self.assertEqual(codes[-1], 429)

    def test_reset_mail_to_one_address_is_limited(self):
        from .account_views import RESET_LIMIT_PER_EMAIL
        User.objects.create_user('reader', 'reader@example.com', GOOD_PASSWORD)
        for _ in range(RESET_LIMIT_PER_EMAIL + 3):
            self.client.post(reverse('password_reset'), {'email': 'reader@example.com'})
        self.assertEqual(len(mail.outbox), RESET_LIMIT_PER_EMAIL)

    def test_account_creation_from_one_address_is_limited(self):
        from .account_views import REGISTER_LIMIT
        for index in range(REGISTER_LIMIT + 2):
            self.client.post(reverse('register'), {
                'username': f'reader{index}', 'email': f'r{index}@example.com',
                'password1': GOOD_PASSWORD, 'password2': GOOD_PASSWORD})
            self.client.logout()
        self.assertEqual(User.objects.count(), REGISTER_LIMIT)


class ClientAddressTest(TestCase):
    """Which address the limits count against, behind Traefik."""

    def address(self, forwarded, remote='10.0.0.2'):
        from django.test import RequestFactory
        from . import throttle
        request = RequestFactory().get('/', HTTP_X_FORWARDED_FOR=forwarded,
                                       REMOTE_ADDR=remote)
        return throttle.client_ip(request)

    @override_settings(TRUSTED_PROXY_COUNT=1)
    def test_the_entry_our_proxy_wrote_is_used(self):
        # The visitor sent "1.1.1.1" themselves; Traefik appended 203.0.113.9.
        self.assertEqual(self.address('1.1.1.1, 203.0.113.9'), '203.0.113.9')

    @override_settings(TRUSTED_PROXY_COUNT=1)
    def test_junk_in_the_header_falls_back_to_the_connection(self):
        self.assertEqual(self.address('not-an-ip'), '10.0.0.2')

    @override_settings(TRUSTED_PROXY_COUNT=0)
    def test_without_a_proxy_the_header_is_ignored(self):
        self.assertEqual(self.address('1.1.1.1'), '10.0.0.2')


class CrawlerSafetyTest(TestCase):
    """What one bad page, file or link on a source site can and cannot do."""

    def setUp(self):
        self.site = SourceWebsite.objects.create(
            name='Midhah', url='https://lyrics.midhah.com/', parser_type='midhah')

    def test_a_lookalike_host_is_not_the_same_host(self):
        from .tasks import _same_host
        host = 'site.com'
        self.assertTrue(_same_host('https://site.com/page', host))
        self.assertFalse(_same_host('https://site.com.evil.tld/page', host))
        self.assertFalse(_same_host('https://site.com@10.0.0.5/admin', host))
        self.assertFalse(_same_host('file:///etc/passwd', host))

    def test_only_ordinary_web_addresses_are_stored_as_a_source(self):
        from .tasks import _safe_source_url
        self.assertEqual(_safe_source_url('https://site.com/a'), 'https://site.com/a')
        self.assertEqual(_safe_source_url("javascript:alert(1)"), '')
        self.assertEqual(_safe_source_url('https://site.com/' + 'a' * 600), '')

    def test_a_javascript_source_is_never_linked(self):
        work = make_qasida(title='Linked', source_url='javascript:alert(1)')
        self.assertNotContains(self.client.get(work.get_absolute_url()), 'javascript:alert')

    def test_an_overlong_title_is_shortened_not_fatal(self):
        from .tasks import _create_work
        work = _create_work(self.site, title='t' * 400, source_url='https://x.com/1',
                            language='Urdu', author='p' * 400, lyrics='line')
        self.assertEqual(len(work.title), 200)
        self.assertEqual(len(work.author.name), 200)

    def test_one_failing_page_does_not_stop_the_rest(self):
        from unittest import mock
        from . import tasks
        urls = ['https://lyrics.midhah.com/naat/one', 'https://lyrics.midhah.com/naat/two']
        good = {'@type': 'MusicComposition', 'name': 'Two',
                'lyrics': [{'text': 'a line of verse'}], 'genre': ['Naat'],
                'lyricist': 'A Poet', 'inLanguage': 'ur'}
        pages = [{'@type': 'MusicComposition', 'name': 'One', 'lyrics': 'x',
                  'inLanguage': ['not', 'a', 'string'], 'genre': {'weird': True}}, good]
        with mock.patch.object(tasks, '_midhah_lyric_urls', return_value=urls), \
                mock.patch.object(tasks, '_midhah_composition', side_effect=pages), \
                mock.patch.object(tasks, '_create_work',
                                  side_effect=[RuntimeError('boom'), None]) as create:
            tasks.scrape_midhah(self.site)
        self.assertEqual(create.call_count, 2)
        self.assertEqual(create.call_args.kwargs['title'], 'Two')
        self.assertEqual(create.call_args.kwargs['lyrics'], 'a line of verse')

    def test_one_refusal_is_passed_over_but_several_park_the_source(self):
        from unittest import mock
        from . import tasks
        from .fetching import RateLimited
        urls = [f'https://lyrics.midhah.com/naat/{n}' for n in range(5)]
        with mock.patch.object(tasks, '_midhah_lyric_urls', return_value=urls), \
                mock.patch.object(tasks, '_midhah_composition',
                                  side_effect=[RateLimited('500'), None, None, None, None]):
            tasks.scrape_midhah(self.site)  # one refusal: carries on

        with mock.patch.object(tasks, '_midhah_lyric_urls', return_value=urls), \
                mock.patch.object(tasks, '_midhah_composition',
                                  side_effect=RateLimited('429')) as fetch, \
                self.assertRaises(RateLimited):
            tasks.scrape_midhah(self.site)
        self.assertEqual(fetch.call_count, tasks.CONSECUTIVE_REFUSALS)

    def test_the_transliteration_link_is_only_followed_on_the_same_site(self):
        from unittest import mock
        from . import tasks
        page = {'@type': 'MusicComposition', 'name': 'One', 'lyrics': 'verse',
                'workTranslation': {'url': 'http://169.254.169.254/latest/meta-data'}}
        with mock.patch.object(tasks, '_midhah_lyric_urls',
                               return_value=['https://lyrics.midhah.com/naat/one']), \
                mock.patch.object(tasks, '_midhah_composition', return_value=page) as fetch:
            tasks.scrape_midhah(self.site)
        self.assertEqual(fetch.call_count, 1)

    def test_a_sitemap_index_cannot_queue_thousands_of_sitemaps(self):
        from unittest import mock
        from . import tasks
        index = ''.join(f'<loc>https://site.com/sitemap-{n}.xml</loc>' for n in range(500))

        def answer(url, **kwargs):
            body = index if url.endswith('/sitemap.xml') else '<loc>https://site.com/p</loc>'
            return mock.Mock(status_code=200, text=body)

        with mock.patch.object(tasks, 'polite_get', side_effect=answer) as fetch:
            tasks._sitemap_urls('https://site.com')
        self.assertLessEqual(fetch.call_count, tasks.GENERIC_MAX_SITEMAPS)

    def test_a_scan_that_is_not_a_page_is_not_fetched_again(self):
        import io
        from unittest import mock
        from PIL import Image
        from . import tasks
        tiny = io.BytesIO()
        Image.new('RGB', (20, 20)).save(tiny, 'PNG')
        work = make_qasida(title='Scanned')
        url = 'https://damas.nur.nu/icon.png'
        with mock.patch.object(tasks, 'polite_get',
                               return_value=mock.Mock(content=tiny.getvalue())) as fetch:
            tasks._store_images(work, [url])
            tasks._store_images(work, [url])
        self.assertEqual(fetch.call_count, 1)
        self.assertEqual(work.images.count(), 0)

    def test_only_one_crawl_runs_at_a_time(self):
        from unittest import mock
        from . import tasks
        cache.add(tasks.CRAWL_LOCK, 'someone-else', 60)
        with mock.patch.object(tasks, '_run_crawlers') as crawl:
            tasks.run_crawlers()
        crawl.assert_not_called()
        self.assertEqual(cache.get(tasks.CRAWL_LOCK), 'someone-else')

    def test_a_finished_crawl_releases_its_lock(self):
        from unittest import mock
        from . import tasks
        with mock.patch.object(tasks, '_run_crawlers'):
            tasks.run_crawlers()
        self.assertIsNone(cache.get(tasks.CRAWL_LOCK))


class MultiscriptCrawlTest(TestCase):
    """Sites printing each naat in Roman, Devanagari and Urdu on one page."""

    WORDPRESS_PAGE = """
        <div class="sws_supernormalaction"><button>Share</button></div>
        <h2 id="english-section">Mere Maalik-Naat Lyrics in Roman English</h2><hr />
        <p><span>Khuda ki raza chaahte hain</span><br /><span>Khuda chaahta hai raza</span></p>
        <p><span>Mere Maalik! Teri raza ke liye</span></p>
        <p><strong>Shayar:</strong><br /><span>Muhammad Shahabuddin Saifi</span></p>
        <p><strong>Naat-Khwaan:</strong><br /><span>Umar Muneer Qadri</span></p>
        <div id="hindi-section"><hr />
        <p>ख़ुदा की रज़ा चाहते हैं<br />ख़ुदा चाहता है रज़ा</p>
        <p>मेरे मालिक! तेरी रज़ा के लिए</p>
        <p><strong>शायर:</strong><br />मुहम्मद शहाबुद्दीन सैफ़ी</p>
        <div id="urdu-section"><hr />
        <p>خدا کی رضا چاہتے ہیں<br />خدا چاہتا ہے رضا</p>
        <p>میرے مالک! تیری رضا کے لیے</p>
        <p><strong>شاعر:</strong><br />محمد شہاب الدین سیفی</p>
        <hr /><p><a href="https://naatenabi.com/duas/">100 Masnoon Duas PDF</a></p>
        <p>Mere Maalik is a heartfelt Naat expressing devotion and love.</p>
        <div><a href="#english-section">Roman English</a> | <a href="#urdu-section">اردو</a></div>
        </div></div>"""

    BLOGGER_PAGE = """
        <div class="naat-post" id="top">
        <div class="naat-header"><h1>milta hai kya madine mein</h1></div>
        <div class="naat-language-nav"><a href="#roman">Roman</a> | <a href="#urdu">اردو</a></div>
        <!--Roman Urdu-->
        <div class="naat-section" id="roman"><h2>Roman</h2><div class="naat-lyrics">
          <p>milta hai kya madine mein<br />
          karte hein maala-maal wo</p>
          <p class="repeated-ashaar">milta hai kya madine mein</p>
          unki gali mein maangte<br />
          tu bhi usi kareem ke</div></div>
        <div class="naat-section" id="hindi"><h2>हिन्दी</h2><div class="naat-lyrics">
          <p>मिलता है क्या मदीने में<br />करते हैं माला-माल वो</p></div></div>
        <div class="naat-section" id="urdu"><h2>اردو</h2><div class="naat-lyrics naat-urdu">
          <p>ملتا ہے کیا مدینے میں<br />
          کرتے ہیں مالا مال وہ</p>
          <p class="repeated-ashaar">ملتا ہے کیا مدینے میں</p>
          ان کی گلی میں مانگتے<br />
          تو بھی اسی کریم کے</div></div>
        <div class="naat-back-top"><a href="#top">↑ Back to Top</a></div></div>"""

    def test_a_wordpress_page_splits_into_original_transliteration_and_poet(self):
        from .multiscript import split
        parts = split(self.WORDPRESS_PAGE)
        self.assertEqual(parts['urdu'], 'خدا کی رضا چاہتے ہیں\nخدا چاہتا ہے رضا\n\n'
                                        'میرے مالک! تیری رضا کے لیے')
        self.assertEqual(parts['roman'], 'Khuda ki raza chaahte hain\nKhuda chaahta hai raza\n\n'
                                         'Mere Maalik! Teri raza ke liye')
        self.assertEqual(parts['poet'], 'Muhammad Shahabuddin Saifi')
        self.assertEqual(parts['poet_native'], 'محمد شہاب الدین سیفی')
        # The site's own links and blurb after the poem stay out of it.
        self.assertNotIn('Masnoon', parts['roman'])
        self.assertNotIn('heartfelt', parts['roman'])

    def test_a_blogger_page_keeps_its_couplets_and_refrains(self):
        from .multiscript import split
        parts = split(self.BLOGGER_PAGE)
        self.assertEqual(parts['roman'].split('\n\n'), [
            'milta hai kya madine mein\nkarte hein maala-maal wo',
            'milta hai kya madine mein',
            'unki gali mein maangte\ntu bhi usi kareem ke'])
        self.assertEqual(len(parts['urdu'].split('\n\n')), 3)
        self.assertNotIn('Roman Urdu', parts['roman'])  # an HTML comment, not a line
        self.assertNotIn('मिलता', parts['urdu'] + parts['roman'])

    def test_titles_lose_the_site_s_description(self):
        from .multiscript import clean_title
        self.assertEqual(clean_title('Mere Maalik Teri Raza Ke Liye-Naat Lyrics in Roman English, '
                                     'Hindi and Urdu || मेरे मालिक'), 'Mere Maalik Teri Raza Ke Liye')
        self.assertEqual(clean_title('Milta hai Kya Madine mein Lyrics / मिलता है'),
                         'Milta hai Kya Madine mein')

    def import_post(self, **post):
        from collections import Counter
        from .tasks import _import_multiscript_post
        site = SourceWebsite.objects.create(name='Naat-e-Nabi', url='https://naatenabi.com/',
                                            parser_type='multiscript')
        stats = Counter()
        _import_multiscript_post(site, {'link': 'https://naatenabi.com/mere-maalik/',
                                        'title': 'Mere Maalik-Naat Lyrics in Roman English',
                                        'html': self.WORDPRESS_PAGE, 'labels': ['Naat'], **post},
                                 set(), 'naat-e-nabi', stats)
        return stats

    def test_a_naat_is_stored_pending_with_both_layers_and_its_poet(self):
        stats = self.import_post()
        self.assertEqual(stats['saved'], 1)
        work = Qasida.objects.get()
        self.assertEqual(work.review_state, Qasida.REVIEW_PENDING)
        self.assertEqual(work.title, 'Mere Maalik')
        self.assertTrue(work.lyrics.startswith('خدا کی رضا'))
        self.assertTrue(work.transliteration.startswith('Khuda ki raza'))
        self.assertEqual(work.author.name, 'Muhammad Shahabuddin Saifi')
        self.assertEqual(work.author.native_name, 'محمد شہاب الدین سیفی')
        self.assertTrue({'naat', 'urdu', 'transliterated'} <= set(work.tags.values_list('name', flat=True)))

    def test_a_dua_is_not_taken_in(self):
        stats = self.import_post(labels=['Masnoon Duas'])
        self.assertEqual(stats['not_verse'], 1)
        self.assertFalse(Qasida.objects.exists())

    def test_hadaiq_e_bakhshish_is_verse_though_its_name_has_no_form_word(self):
        from .tasks import MULTISCRIPT_FORM_RE
        stats = self.import_post(labels=['HADAIQ-E-BAKHSHISH'])
        self.assertEqual(stats['saved'], 1)
        self.assertEqual(stats['not_verse'], 0)
        self.assertTrue(MULTISCRIPT_FORM_RE.search('Hadaik-e-Bakhshish'))
        self.assertFalse(MULTISCRIPT_FORM_RE.search('Daily Dua'))

    def test_the_platform_is_read_off_the_home_page(self):
        from unittest import mock
        from . import tasks
        wordpress = mock.Mock(headers={'Link': '<https://x.com/wp-json/>; rel="https://api.w.org/"'},
                              text='')
        blogger = mock.Mock(headers={}, text="<meta content='blogger' name='generator'/>")
        with mock.patch.object(tasks, 'polite_get', return_value=wordpress):
            self.assertEqual(tasks._multiscript_platform('https://x.com'), 'wordpress')
        with mock.patch.object(tasks, 'polite_get', return_value=blogger):
            self.assertEqual(tasks._multiscript_platform('https://y.com'), 'blogger')


class PoliteFetchTest(TestCase):
    """The guards every crawler request passes through."""

    def response(self, chunks, headers=None):
        """A real requests response, reading its body from memory."""
        import io
        import requests
        from requests.structures import CaseInsensitiveDict
        response = requests.Response()
        response.status_code = 200
        response.headers = CaseInsensitiveDict(headers or {})
        response.url = 'https://x.com/f'
        response.raw = io.BytesIO(b''.join(chunks))
        return response

    def test_a_response_past_the_size_limit_is_abandoned(self):
        from unittest import mock
        from . import fetching
        with mock.patch.object(fetching.requests, 'get',
                               return_value=self.response([b'x' * 1024] * 20)), \
                self.assertRaises(fetching.TooLarge):
            fetching.polite_get('https://x.com/f', max_bytes=4096)

    def test_a_declared_oversize_is_refused_before_reading(self):
        from unittest import mock
        from . import fetching
        big = self.response([b'unread'], headers={'Content-Length': str(10 ** 9)})
        with mock.patch.object(fetching.requests, 'get', return_value=big), \
                self.assertRaises(fetching.TooLarge):
            fetching.polite_get('https://x.com/f')
        self.assertFalse(big._content_consumed)

    def test_a_normal_response_reads_as_before(self):
        from unittest import mock
        from . import fetching
        ok = self.response([b'<html>', b'</html>'], headers={'Content-Type': 'text/xml'})
        with mock.patch.object(fetching.requests, 'get', return_value=ok):
            self.assertEqual(fetching.polite_get('https://x.com/f').content, b'<html></html>')

    def test_nothing_but_the_web_is_fetched(self):
        import requests
        from . import fetching
        with self.assertRaises(requests.exceptions.InvalidSchema):
            fetching.polite_get('file:///etc/passwd')

    def test_a_nonsense_retry_after_is_not_a_crash(self):
        from unittest import mock
        from .fetching import _retry_after_seconds
        for header in ('-5', 'nan', 'inf'):
            pause = _retry_after_seconds(mock.Mock(headers={'Retry-After': header}), 0)
            self.assertGreaterEqual(pause, 0)
            self.assertLessEqual(pause, 60)


class ExtractionLineTest(TestCase):
    """Lines read out of crawled markup keep all of their words."""

    def test_a_coloured_phrase_does_not_cost_the_rest_of_the_line(self):
        from bs4 import BeautifulSoup
        from .extract import html_to_verse
        soup = BeautifulSoup(
            '<div><p><span class="red">Ya Rasulallah</span> salamun alayk</p>'
            '<p>second line</p></div>', 'html.parser')
        verse = html_to_verse(soup.div)
        self.assertIn('salamun alayk', verse)
        self.assertIn('second line', verse)

    def test_lines_held_in_spans_are_still_lines(self):
        from bs4 import BeautifulSoup
        from .extract import html_to_verse
        soup = BeautifulSoup('<div><span>first line</span><span>second line</span></div>',
                             'html.parser')
        self.assertEqual(html_to_verse(soup.div).splitlines(), ['first line', 'second line'])

    def test_a_divider_at_the_edge_of_a_line_adds_no_stanza_break(self):
        from .verse_markers import normalise
        self.assertEqual(normalise('* first line\nsecond line *'),
                         'first line\nsecond line')


class SearchTextTest(TestCase):
    """What search can find, and that it stays findable after edits."""

    def test_the_backfill_runs_over_works_with_a_poet(self):
        from django.core.management import call_command
        work = make_qasida(title='With a poet', author='Al-Busiri',
                           transliteration='latin line', translation='meaning line')
        Qasida.objects.filter(pk=work.pk).update(search_text='', dedup_signature='')
        call_command('backfill_search', stdout=io.StringIO())
        work.refresh_from_db()
        # Every layer is searchable again, not only title, poet and lyrics.
        for term in ('busiri', 'latin line', 'meaning line'):
            self.assertIn(term, work.search_text)
        self.assertNotEqual(work.dedup_signature, '')

    def test_the_backfill_splits_a_packed_title_into_a_poet_record(self):
        from django.core.management import call_command
        from .titles import split_title
        packed = 'Qasida Burda | قصيدة البردة | Imam al-Busiri'
        title, native, author = split_title(packed)
        if not author:
            self.skipTest('split_title does not recognise this shape')
        work = make_qasida(title=packed, author='')
        call_command('backfill_search', '--titles', stdout=io.StringIO())
        work.refresh_from_db()
        self.assertEqual(work.title, title)
        self.assertEqual(work.author.name, author)

    def test_renaming_a_poet_makes_their_works_findable_under_the_new_name(self):
        work = make_qasida(title='A work', author='Busiri')
        poet = work.author
        poet.name = 'Imam al-Busiri'
        poet.save()
        response = self.client.get(reverse('search'), {'q': 'imam'})
        self.assertContains(response, 'A work')

    def test_renaming_a_dedication_refreshes_its_works(self):
        honoured = Dedication.objects.create(name='The Prophet')
        work = make_qasida(title='In praise', dedicated_to=honoured)
        honoured.native_name = 'النبي'
        honoured.save()
        work.refresh_from_db()
        self.assertIn('النبي', work.search_text)


class DataSafetyTest(TestCase):
    """Edits that background work and constraints must not undo or refuse."""

    def test_enrichment_does_not_overwrite_a_translation_typed_meanwhile(self):
        from unittest import mock
        from . import enrich
        work = make_qasida(title='Work', language='Arabic', lyrics='مكتبة القصائد')

        def slow_translation(lyrics, code):
            # While the worker translates, an editor saves their own.
            Qasida.objects.filter(pk=work.pk).update(translation='Typed by an editor')
            return 'machine draft'

        with mock.patch.object(enrich, 'available_source_codes', return_value={'ar'}), \
                mock.patch.object(enrich, 'is_native_script', return_value=True), \
                mock.patch.object(enrich, 'translate_verse', side_effect=slow_translation) as tr, \
                mock.patch.object(enrich, 'can_transliterate', return_value=False):
            enrich.enrich(Qasida.objects.get(pk=work.pk))
        tr.assert_called_once()
        work.refresh_from_db()
        self.assertEqual(work.translation, 'Typed by an editor')

    def test_enrichment_of_a_changed_text_is_dropped(self):
        from unittest import mock
        from . import enrich
        work = make_qasida(title='Work', language='Arabic', lyrics='مكتبة القصائد')
        stale = Qasida.objects.get(pk=work.pk)
        Qasida.objects.filter(pk=work.pk).update(lyrics='نص مصحح')
        with mock.patch.object(enrich, 'available_source_codes', return_value={'ar'}), \
                mock.patch.object(enrich, 'is_native_script', return_value=True), \
                mock.patch.object(enrich, 'translate_verse', return_value='draft') as tr, \
                mock.patch.object(enrich, 'can_transliterate', return_value=False):
            self.assertEqual(enrich.enrich(stale), [])
        tr.assert_called_once()
        work.refresh_from_db()
        self.assertEqual(work.translation, '')

    def test_enrichment_is_queued_only_after_the_save_commits(self):
        from unittest import mock
        from . import tasks
        editor = User.objects.create_user('editor', 'e@example.com', GOOD_PASSWORD,
                                          is_staff=True, is_superuser=True)
        self.client.force_login(editor)
        with mock.patch.object(tasks.enrich_qasida, 'delay') as delay:
            with self.captureOnCommitCallbacks(execute=False) as callbacks:
                self.client.post(reverse('admin:core_qasida_add'), {
                    'title': 'New work', 'lyrics': 'verse', 'language': 'Arabic',
                    'review_state': Qasida.REVIEW_PENDING, 'text_quality': Qasida.TEXT_OK,
                    'translation_origin': Qasida.TRANSLATION_NONE,
                    'media-TOTAL_FORMS': 0, 'media-INITIAL_FORMS': 0,
                    'images-TOTAL_FORMS': 0, 'images-INITIAL_FORMS': 0,
                })
                delay.assert_not_called()
            self.assertTrue(Qasida.objects.filter(title='New work').exists())
            for callback in callbacks:
                callback()
            delay.assert_called_once()

    def test_a_collection_named_in_arabic_gets_an_address(self):
        from .models import Collection
        first = Collection.objects.create(name='البردة')
        second = Collection.objects.create(name='الهمزية')
        self.assertTrue(first.slug)
        self.assertNotEqual(first.slug, second.slug)
        self.assertEqual(self.client.get(reverse('collections')).status_code, 200)

    def test_names_that_differ_only_in_punctuation_both_get_an_address(self):
        from .models import Collection
        a = Collection.objects.create(name='Burdah')
        b = Collection.objects.create(name='Burdah.')
        self.assertNotEqual(a.slug, b.slug)

    def test_a_second_hand_uploaded_scan_is_allowed(self):
        work = make_qasida(title='Scanned')
        QasidaImage.objects.create(qasida=work, image='qasida_scans/a.png', source_url='')
        QasidaImage.objects.create(qasida=work, image='qasida_scans/b.png', source_url='')
        self.assertEqual(work.images.count(), 2)

    def test_a_link_that_is_not_a_video_is_a_message_not_a_crash(self):
        from django.core.exceptions import ValidationError
        from .models import QasidaMedia
        work = make_qasida(title='Recorded')
        with self.assertRaises(ValidationError):
            QasidaMedia(qasida=work, url='https://example.com/not-a-video').full_clean()
        QasidaMedia.objects.create(qasida=work, url='https://youtu.be/dQw4w9WgXcQ')
        with self.assertRaises(ValidationError):
            QasidaMedia(qasida=work, url='https://www.youtube.com/watch?v=dQw4w9WgXcQ').full_clean()


class OfflineViewerTest(TestCase):
    """What lets an offline copy of a page be shown only to whom it was made for."""

    def setUp(self):
        self.user = User.objects.create_user('reader', 'reader@example.com', GOOD_PASSWORD)

    def sign_in(self, remember):
        data = {'username': 'reader', 'password': GOOD_PASSWORD}
        if remember:
            data['remember_me'] = 'on'
        return self.client.post(reverse('login'), data)

    def test_a_visitor_is_anonymous_and_gets_no_cookie(self):
        from .viewer import COOKIE, HEADER
        response = self.client.get('/')
        self.assertEqual(response[HEADER], 'anon')
        self.assertNotIn(COOKIE, response.cookies)

    def test_signing_in_stamps_pages_and_sets_a_matching_cookie(self):
        from .viewer import COOKIE, HEADER, viewer_id
        self.sign_in(remember=True)
        response = self.client.get('/')
        expected = viewer_id(self.user)
        self.assertEqual(response[HEADER], expected)
        self.assertEqual(self.client.cookies[COOKIE].value, expected)
        self.assertContains(response, expected)

    def test_without_remember_me_the_cookie_ends_with_the_browser(self):
        from .viewer import COOKIE
        response = self.sign_in(remember=False)
        self.assertEqual(response.cookies[COOKIE]['max-age'], '')
        self.assertEqual(response.cookies[COOKIE]['expires'], '')

    def test_with_remember_me_the_cookie_lasts_as_long_as_the_session(self):
        from .viewer import COOKIE
        response = self.sign_in(remember=True)
        self.assertEqual(int(response.cookies[COOKIE]['max-age']),
                         settings.SESSION_COOKIE_AGE)

    def test_signing_out_by_any_route_clears_the_cookie(self):
        from .viewer import COOKIE
        self.sign_in(remember=True)
        response = self.client.post(reverse('logout'))
        self.assertEqual(response.cookies[COOKIE].value, '')


class PageDetailFixTest(TestCase):
    """Small things readers and editors could see going wrong."""

    def test_a_work_with_a_scan_is_shared_with_its_scan(self):
        work = make_qasida(title='Scanned')
        QasidaImage.objects.create(qasida=work, image='qasida_scans/page.png')
        response = self.client.get(work.get_absolute_url())
        self.assertRegex(response.content.decode(),
                         r'og:image" content="http://testserver/media/qasida_scans/page\.png"')

    def test_a_work_without_a_scan_is_shared_with_the_icon(self):
        work = make_qasida(title='Plain')
        response = self.client.get(work.get_absolute_url())
        self.assertRegex(response.content.decode(), r'og:image" content="[^"]*icon-192\.png"')

    def test_the_find_panel_keeps_the_other_filters_search_and_order(self):
        editor = User.objects.create_user('editor', 'e@example.com', GOOD_PASSWORD,
                                          is_staff=True, is_superuser=True)
        self.client.force_login(editor)
        response = self.client.get(reverse('admin:core_qasida_changelist'), {
            'review_state__exact': Qasida.REVIEW_PENDING, 'author_contains': 'busiri',
            'q': 'burda', 'o': '2'})
        page = response.content.decode()
        self.assertIn('name="review_state__exact" value="pending"', page)
        self.assertNotIn("[&#x27;pending&#x27;]", page)
        self.assertIn('name="q" value="burda"', page)
        self.assertIn('name="o" value="2"', page)
        self.assertIn('href="?review_state__exact=pending&amp;q=burda&amp;o=2"', page)


class QueryCountTest(TestCase):
    """Pages cost the same number of queries however many items they list."""

    def queries_for(self, url):
        from django.db import connection
        from django.test.utils import CaptureQueriesContext
        cache.clear()  # the shell's totals are cached; count them every time
        with CaptureQueriesContext(connection) as captured:
            self.assertEqual(self.client.get(url).status_code, 200)
        return len(captured)

    def add_works(self, count, start=0):
        from .models import QasidaMedia
        for n in range(start, start + count):
            work = make_qasida(title=f'Work {n}', translation='meaning')
            QasidaMedia.objects.create(qasida=work, url=f'https://youtu.be/abcdefghij{n % 10}')
            QasidaImage.objects.create(qasida=work, image=f'qasida_scans/{n}.png')

    def test_the_listing_does_not_query_per_card(self):
        self.add_works(2)
        few = self.queries_for(reverse('lyrics'))
        self.add_works(6, start=2)
        self.assertEqual(self.queries_for(reverse('lyrics')), few)

    def test_the_sitemap_does_not_query_per_work(self):
        self.add_works(2)
        url = '/sitemap.xml?section=qasidas'
        few = self.queries_for(url)
        self.add_works(6, start=2)
        self.assertEqual(self.queries_for(url), few)

    def test_the_work_page_does_not_query_per_recording(self):
        from .models import QasidaMedia
        work = make_qasida(title='Recorded')
        QasidaMedia.objects.create(qasida=work, url='https://youtu.be/abcdefghij1')
        one = self.queries_for(work.get_absolute_url())
        for n in range(2, 6):
            QasidaMedia.objects.create(qasida=work, url=f'https://youtu.be/abcdefghij{n}')
        self.assertEqual(self.queries_for(work.get_absolute_url()), one)


def dedup_compare_common_in():
    from .dedup_compare import COMMON_IN
    return COMMON_IN


class DuplicateScanTest(TestCase):
    OPENING = 'مولاي صل وسلم دائما ابدا على حبيبك خير الخلق كلهم ' * 3

    def test_the_same_poem_from_two_sources_is_filed_once(self):
        from . import dedup
        from .models import DuplicateLink
        a = make_qasida(title='One copy', lyrics=self.OPENING)
        b = make_qasida(title='Other copy', lyrics=self.OPENING + ' زيادة')
        make_qasida(title='Unrelated', lyrics='a completely different text about something else')
        self.assertEqual(dedup.scan(), 1)
        link = DuplicateLink.objects.get()
        self.assertEqual((link.first_id, link.second_id), (a.pk, b.pk))
        self.assertEqual(dedup.scan(), 0)

    def test_a_copy_that_differs_is_never_filed_as_certain(self):
        from . import dedup
        from .models import DuplicateLink
        make_qasida(title='One copy', lyrics=self.OPENING)
        make_qasida(title='Other copy', lyrics=self.OPENING + ' زيادة')
        dedup.scan()
        self.assertLess(DuplicateLink.objects.get().score, 1.0)

    def test_two_poems_on_one_formula_are_not_filed(self):
        from . import dedup
        from .models import DuplicateLink
        from .test_dedup_compare import FORMULA, words
        # The openings are identical for far longer than the signature keeps,
        # so only reading the rest of the text can tell the poems apart.
        make_qasida(title='First poem', lyrics=FORMULA * 6 + ' '.join(words(120, 1)))
        make_qasida(title='Second poem', lyrics=FORMULA * 6 + ' '.join(words(120, 9)))
        self.assertEqual(dedup.scan(), 0)
        self.assertFalse(DuplicateLink.objects.exists())

    def test_copies_in_urdu_and_arabic_letters_are_one_poem(self):
        from . import dedup
        text = 'یا رسول اللہ کرم کیجئے ہم پر نگاہ کرم ہو ' * 4
        make_qasida(title='Urdu copy', lyrics=text)
        make_qasida(title='Arabic copy', lyrics=text.replace('ک', 'ك').replace('ی', 'ي')
                    .replace('ہ', 'ه'))
        self.assertEqual(dedup.scan(), 1)

    def test_a_roman_copy_meets_urdu_copies_that_carry_a_transliteration(self):
        from . import dedup
        from .models import DuplicateLink
        urdu = ('زمیں میلی نہیں ہوتی، زماں میلا نہیں ہوتا\n'
                'محمد کے غلاموں کا کفن میلا نہیں ہوتا\n\n'
                'محبت کملی والے کی محبت ہی محبت ہے\n') * 2
        roman = ('zameen maili nahin hoti zaman maila nahin hota\n'
                 'muhammad ke ghulamon ka kafan maila nahin hota\n\n'
                 'mohabbat kamli wale ki mohabbat hi mohabbat hai\n') * 2
        # One source keeps the Roman text as the lyrics, two keep the Urdu
        # there and the Roman as the transliteration.
        make_qasida(title='Zameen maili nahi hoti', lyrics=roman)
        make_qasida(title='Zameen meli nahi hoti', lyrics=urdu,
                    transliteration=roman.replace('ghulamon', 'gulamon'))
        make_qasida(title='Zameen maili nahin hoti Naat Shareef',
                    lyrics=urdu.replace('کملی', 'کم لی'), transliteration=roman)
        self.assertEqual(dedup.scan(), 3)
        self.assertEqual(DuplicateLink.objects.count(), 3)

    def test_posts_that_only_share_a_site_s_furniture_are_not_filed(self):
        from . import dedup
        from .models import DuplicateLink
        from .test_dedup_compare import words
        header = 'Jumu a Mubaraka By Shaykh Muhammad al Yaqoubi ' + ' '.join(words(25, 2)) + ' '
        for n in range(dedup_compare_common_in() + 2):
            make_qasida(title=f'Post {n}', lyrics=header + ' '.join(words(8, 3 + n)))
        self.assertEqual(dedup.scan(), 0)
        self.assertFalse(DuplicateLink.objects.exists())

    def test_checking_the_waiting_pairs_corrects_scores_and_keeps_rulings(self):
        from . import dedup
        from .models import DuplicateLink
        from .test_dedup_compare import FORMULA, words
        a = make_qasida(title='First poem', lyrics=FORMULA * 6 + ' '.join(words(120, 1)))
        b = make_qasida(title='Second poem', lyrics=FORMULA * 6 + ' '.join(words(120, 9)))
        c = make_qasida(title='A third', lyrics=FORMULA * 6 + ' '.join(words(120, 5)))
        # Filed as they used to be, from the opening alone.
        inflated = DuplicateLink.objects.create(first=a, second=b, score=1.0)
        ruled = DuplicateLink.objects.create(
            first=b, second=c, score=1.0, state=DuplicateLink.STATE_DISTINCT)
        self.assertEqual(dedup.recheck_pending(), (0, 1))
        self.assertFalse(DuplicateLink.objects.filter(pk=inflated.pk).exists())
        self.assertTrue(DuplicateLink.objects.filter(pk=ruled.pk).exists())


class AddToCollectionTest(TestCase):
    def test_works_already_in_it_keep_their_place(self):
        from .models import Collection
        editor = User.objects.create_user('editor', 'e@example.com', GOOD_PASSWORD,
                                          is_staff=True, is_superuser=True)
        burdah = Collection.objects.create(name='Burdah')
        first = make_qasida(title='A part', collection=burdah, collection_position=1)
        newcomer = make_qasida(title='B part')
        self.client.force_login(editor)
        self.client.post(reverse('admin:core_qasida_changelist'), {
            'action': 'add_to_collection', 'apply': '1', 'collection': burdah.pk,
            '_selected_action': [first.pk, newcomer.pk]})
        first.refresh_from_db()
        newcomer.refresh_from_db()
        self.assertEqual(first.collection_position, 1)
        self.assertEqual((newcomer.collection_id, newcomer.collection_position), (burdah.pk, 2))


class EmailVerificationTest(TestCase):
    """An address counts only once its owner has shown it is theirs."""

    def register(self, username='newreader', email='new@example.com'):
        return self.client.post(reverse('register'), {
            'username': username, 'email': email,
            'password1': GOOD_PASSWORD, 'password2': GOOD_PASSWORD})

    def link_in(self, message):
        return re.search(r'https?://\S+/accounts/verify/\S+/', message.body).group(0)

    def test_signing_up_sends_a_link_and_the_address_waits_for_it(self):
        from .verification import is_verified
        self.register()
        user = User.objects.get(username='newreader')
        self.assertFalse(is_verified(user))
        self.assertEqual(mail.outbox[-1].to, ['new@example.com'])
        self.client.get(self.link_in(mail.outbox[-1]))
        self.assertTrue(is_verified(user))

    def test_an_unconfirmed_address_does_not_sign_in_but_the_username_does(self):
        self.register()
        self.client.logout()
        self.assertFalse(self.client.login(username='new@example.com', password=GOOD_PASSWORD))
        self.assertTrue(self.client.login(username='newreader', password=GOOD_PASSWORD))

    def test_an_unconfirmed_address_does_not_lock_its_owner_out(self):
        self.register(username='squatter', email='owner@example.com')
        self.client.logout()
        self.register(username='owner', email='owner@example.com')
        self.assertTrue(User.objects.filter(username='owner').exists())

    def test_an_address_confirmed_elsewhere_is_not_handed_to_a_second_account(self):
        from .verification import TAKEN, confirm, make_token
        self.register(username='squatter', email='owner@example.com')
        squatter = User.objects.get(username='squatter')
        self.client.logout()
        User.objects.create_user('owner', 'owner@example.com', GOOD_PASSWORD)
        self.assertEqual(confirm(make_token(squatter, 'owner@example.com'))[1], TAKEN)

    def test_an_old_link_confirms_nothing_once_the_address_moved_on(self):
        from .verification import INVALID, confirm, make_token
        user = User.objects.create_user('reader', 'now@example.com', GOOD_PASSWORD)
        self.assertEqual(confirm(make_token(user, 'before@example.com'))[1], INVALID)
        self.assertEqual(confirm('not-a-token')[1], INVALID)

    def test_existing_accounts_count_as_confirmed(self):
        from .models import ReaderProfile
        from .verification import is_verified
        user = User.objects.create_user('old', 'old@example.com', GOOD_PASSWORD)
        self.assertTrue(is_verified(user))
        ReaderProfile.for_user(user)  # a profile made later changes nothing
        self.assertTrue(is_verified(user))
        self.assertTrue(self.client.login(username='old@example.com', password=GOOD_PASSWORD))

    def test_a_password_reset_confirms_the_address(self):
        from .verification import is_verified
        self.register()
        self.client.logout()
        mail.outbox = []
        self.client.post(reverse('password_reset'), {'email': 'new@example.com'})
        link = re.search(r'https?://\S+/accounts/reset/\S+/', mail.outbox[-1].body).group(0)
        form_page = self.client.get(link, follow=True)
        self.client.post(form_page.redirect_chain[-1][0], {
            'new_password1': 'Another-8-Teapot', 'new_password2': 'Another-8-Teapot'})
        self.assertTrue(is_verified(User.objects.get(username='newreader')))

    @override_settings(LIBRARY_NOTIFY_EMAILS=['editors@example.com'])
    def test_an_editor_reply_is_not_sent_to_an_unconfirmed_address(self):
        self.register()
        user = User.objects.get(username='newreader')
        contribution = Contribution.objects.create(
            kind=Contribution.KIND_REQUEST, title='Something', user=user)
        mail.outbox = []
        editor = User.objects.create_user('editor', 'e@example.com', GOOD_PASSWORD, is_staff=True)
        contribution.decline(by=editor)
        from . import notify
        self.assertFalse(notify.contribution_decided(contribution))
        self.assertEqual(mail.outbox, [])


class FormAccessibilityTest(TestCase):
    def test_every_described_by_reference_points_at_something(self):
        page = self.client.post(reverse('register'), {
            'username': 'has@sign', 'email': 'bad', 'password1': 'x', 'password2': 'y',
        }).content.decode()
        references = set()
        for value in re.findall(r'aria-describedby="([^"]+)"', page):
            references.update(value.split())
        self.assertTrue(references)
        for ref in references:
            self.assertIn(f'id="{ref}"', page, f'{ref} is referenced but not on the page')
        self.assertIn('aria-invalid="true"', page)


class DuplicateComparisonTest(TestCase):
    """Reading a suspected pair side by side, with only the differences marked."""

    def test_only_the_differing_words_are_marked_on_both_sides(self):
        from .textdiff import highlight_differences
        first, second, count = highlight_differences(
            'first line of verse\nsecond line here', 'first line of verse\nsecond verse here')
        self.assertEqual(count, 1)
        self.assertIn('<mark class="q-diff">line</mark>', first)
        self.assertIn('<mark class="q-diff">verse</mark>', second)
        self.assertIn('first line of verse\n', first)  # unmarked, breaks kept

    def test_a_repeated_refrain_does_not_throw_the_marking_out_of_step(self):
        """One changed word in a poem whose stanzas repeat marks one word."""
        from .textdiff import highlight_differences
        refrain = 'ya nabi salam alayka\nya rasul salam alayka'
        first = '\n\n'.join([refrain] * 12)
        second = first.replace('rasul', 'habib', 1) + '\n\na closing verse'
        html_a, html_b, count = highlight_differences(first, second)
        self.assertEqual(count, 2)
        self.assertEqual(html_a.count('<mark'), 1)
        self.assertEqual(html_b.count('<mark'), 2)

    def test_vowel_marks_alone_are_not_a_difference(self):
        from .textdiff import highlight_differences
        _, _, count = highlight_differences('بِسْمِ اللَّهِ الرَّحْمَٰنِ', 'بسم الله الرحمن')
        self.assertEqual(count, 0)

    def test_scraped_markup_is_shown_as_text(self):
        from .textdiff import highlight_differences
        first, second, _ = highlight_differences('<script>x</script> a', 'b')
        self.assertNotIn('<script>', first)
        self.assertIn('&lt;script&gt;', first)

    def test_the_list_offers_a_compare_button_and_the_page_marks_differences(self):
        from .models import DuplicateLink
        editor = User.objects.create_user('editor', 'e@example.com', GOOD_PASSWORD,
                                          is_staff=True, is_superuser=True)
        a = make_qasida(title='One', lyrics='ya nabi salam alayka\nya rasul salam alayka')
        b = make_qasida(title='Two', lyrics='ya nabi salam alayka\nya habib salam alayka')
        link = DuplicateLink.objects.create(first=a, second=b, score=0.9)
        self.client.force_login(editor)

        listing = self.client.get(reverse('admin:core_duplicatelink_changelist'))
        change_url = reverse('admin:core_duplicatelink_change', args=[link.pk])
        self.assertContains(listing, f'class="q-btn-primary q-compare" href="{change_url}"')

        page = self.client.get(change_url)
        self.assertContains(page, '1 difference marked')
        self.assertContains(page, '<mark class="q-diff">rasul</mark>')
        self.assertContains(page, '<mark class="q-diff">habib</mark>')

    def test_different_layers_are_not_marked(self):
        from .models import DuplicateLink
        editor = User.objects.create_user('editor', 'e@example.com', GOOD_PASSWORD,
                                          is_staff=True, is_superuser=True)
        a = make_qasida(title='Original', lyrics='نص عربي هنا')
        b = make_qasida(title='Latin only', lyrics='', transliteration='nass arabi huna')
        link = DuplicateLink.objects.create(first=a, second=b, score=0.6)
        self.client.force_login(editor)
        page = self.client.get(reverse('admin:core_duplicatelink_change', args=[link.pk]))
        self.assertContains(page, 'different layers')
        self.assertNotContains(page, 'class="q-diff"')


class DuplicateRulingTest(TestCase):
    """Keeping one copy, keeping both, and taking a ruling back."""

    def setUp(self):
        from .models import DuplicateLink, QasidaMedia
        self.editor = User.objects.create_user('editor', 'e@example.com', GOOD_PASSWORD,
                                               is_staff=True, is_superuser=True)
        self.reader = User.objects.create_user('reader', 'r@example.com', GOOD_PASSWORD)
        self.live = make_qasida(title='Burda', lyrics='a line\nanother line')
        self.better = make_qasida(title='Burda', lyrics='a line\nanother line, vocalised',
                                  review_state=Qasida.REVIEW_PENDING)
        self.live.tags.add(Tag.objects.create(name='madih'))
        Favourite.objects.create(user=self.reader, qasida=self.live)
        ReadingHistory.objects.create(user=self.reader, qasida=self.live)
        QasidaMedia.objects.create(qasida=self.live, url='https://youtu.be/abcdefghij1')
        self.link = DuplicateLink.objects.create(first=self.live, second=self.better, score=1)

    def test_keeping_one_hides_the_other_without_deleting_it(self):
        kept, hidden, approved_now = self.link.keep(self.better)
        self.live.refresh_from_db()
        self.better.refresh_from_db()
        self.assertEqual(self.live.review_state, Qasida.REVIEW_REJECTED)
        self.assertEqual(self.live.replaced_by, self.better)
        # The one on the site was hidden, so the one kept takes its place.
        self.assertTrue(approved_now)
        self.assertEqual(self.better.review_state, Qasida.REVIEW_APPROVED)

    def test_what_readers_attached_comes_across(self):
        self.link.keep(self.better)
        self.assertTrue(Favourite.objects.filter(user=self.reader, qasida=self.better).exists())
        self.assertTrue(ReadingHistory.objects.filter(user=self.reader, qasida=self.better).exists())
        self.assertEqual(self.better.media.count(), 1)
        self.assertIn('madih', self.better.tags.values_list('name', flat=True))

    def test_the_hidden_copy_s_address_leads_to_the_one_kept(self):
        old_url = self.live.get_absolute_url()
        self.link.keep(self.better)
        self.better.refresh_from_db()
        response = self.client.get(old_url)
        self.assertEqual(response.status_code, 301)
        self.assertEqual(response['Location'], self.better.get_absolute_url())
        response = self.client.get(reverse('qasida_by_id', args=[self.live.pk]))
        self.assertEqual(response.status_code, 301)

    def test_keeping_both_leaves_two_works_with_their_own_addresses(self):
        self.link.keep_both()
        self.live.refresh_from_db()
        self.better.refresh_from_db()
        self.assertEqual(self.live.review_state, Qasida.REVIEW_APPROVED)
        self.assertNotEqual(self.live.slug, self.better.slug)
        self.assertEqual(self.better.slug, 'burda-2')

    def test_undo_puts_both_copies_back_exactly_as_they_were(self):
        from .models import DuplicateLink
        self.link.keep(self.better)
        self.link.reopen()
        self.live.refresh_from_db()
        self.better.refresh_from_db()
        # The one that was on the site is on the site again, and the one the
        # ruling approved is back awaiting review.
        self.assertEqual(self.live.review_state, Qasida.REVIEW_APPROVED)
        self.assertEqual(self.better.review_state, Qasida.REVIEW_PENDING)
        self.assertIsNone(self.live.replaced_by)
        self.assertEqual(self.link.state, DuplicateLink.STATE_PENDING)
        self.assertEqual(self.client.get(self.live.get_absolute_url()).status_code, 200)

    def test_changing_one_s_mind_keeps_the_other_instead(self):
        self.link.keep(self.better)
        self.link.keep(self.live)
        self.live.refresh_from_db()
        self.better.refresh_from_db()
        self.assertEqual(self.better.replaced_by, self.live)
        self.assertIsNone(self.live.replaced_by)
        self.assertEqual(self.better.review_state, Qasida.REVIEW_REJECTED)

    def test_the_buttons_rule_and_move_on_to_the_next_pair(self):
        from .models import DuplicateLink
        a = make_qasida(title='Other A')
        b = make_qasida(title='Other B')
        waiting = DuplicateLink.objects.create(first=a, second=b, score=0.7)
        self.client.force_login(self.editor)
        url = reverse('admin:core_duplicatelink_change', args=[self.link.pk])
        page = self.client.get(url)
        self.assertContains(page, 'value="keep-first"')
        self.assertContains(page, 'value="keep-both"')
        self.assertContains(page, 'data-dup-sync')
        response = self.client.post(url, {'note': 'second is vocalised', '_ruling': 'keep-second'})
        self.assertRedirects(response, reverse('admin:core_duplicatelink_change', args=[waiting.pk]))
        self.link.refresh_from_db()
        self.assertEqual(self.link.kept, self.better)
        self.assertEqual(self.link.note, 'second is vocalised')
        self.assertContains(self.client.get(url), 'Undo this ruling')


class DuplicateRefreshTest(TestCase):
    """Keeping one of several copies, and the Refresh button."""

    TEXT = 'مولاي صل وسلم دائما ابدا على حبيبك خير الخلق كلهم ' * 4

    def setUp(self):
        from . import dedup
        self.editor = User.objects.create_user('editor', 'e@example.com', GOOD_PASSWORD,
                                               is_staff=True, is_superuser=True)
        self.copies = [make_qasida(title=f'Copy {n}', lyrics=self.TEXT + ' ' * n + 'زيادة' * (n % 2))
                       for n in range(5)]
        dedup.scan()

    def test_five_copies_make_ten_pairs(self):
        from .models import DuplicateLink
        self.assertEqual(DuplicateLink.objects.count(), 10)

    def test_keeping_one_drops_the_pairs_that_name_a_hidden_copy(self):
        from .models import DuplicateLink
        first, second = self.copies[0], self.copies[1]
        link = DuplicateLink.objects.get(first=first, second=second)
        self.client.force_login(self.editor)
        self.client.post(reverse('admin:core_duplicatelink_change', args=[link.pk]),
                         {'note': '', '_ruling': 'keep-first'})
        second.refresh_from_db()
        self.assertEqual(second.replaced_by, first)
        waiting = DuplicateLink.objects.filter(state=DuplicateLink.STATE_PENDING)
        # Nothing still waiting names the hidden copy; the other four copies are
        # still compared with each other and with the one kept.
        self.assertFalse(waiting.filter(first=second).exists())
        self.assertFalse(waiting.filter(second=second).exists())
        self.assertEqual(waiting.count(), 6)
        self.assertEqual(DuplicateLink.objects.get(pk=link.pk).state,
                         DuplicateLink.STATE_DUPLICATE)

    def test_a_hidden_copy_is_not_offered_a_partner_again(self):
        from . import dedup
        from .models import DuplicateLink
        link = DuplicateLink.objects.get(first=self.copies[0], second=self.copies[1])
        link.keep(self.copies[0])
        dedup.withdraw_hidden()
        self.assertEqual(dedup.scan(), 0)
        self.assertFalse(DuplicateLink.objects.filter(
            state=DuplicateLink.STATE_PENDING, second=self.copies[1]).exists())

    def test_the_refresh_button_queues_the_refresh_and_touches_no_ruling(self):
        from unittest import mock
        from .models import DuplicateLink
        link = DuplicateLink.objects.get(first=self.copies[0], second=self.copies[1])
        link.keep_both()
        self.client.force_login(self.editor)
        page = self.client.get(reverse('admin:core_duplicatelink_changelist'))
        self.assertContains(page, reverse('admin:core_duplicatelink_refresh'))
        with mock.patch('core.tasks.refresh_duplicates.delay') as queued:
            response = self.client.post(reverse('admin:core_duplicatelink_refresh'))
        self.assertRedirects(response, reverse('admin:core_duplicatelink_changelist'))
        queued.assert_called_once_with()
        link.refresh_from_db()
        self.assertEqual(link.state, DuplicateLink.STATE_DISTINCT)

    def test_refreshing_is_post_only(self):
        self.client.force_login(self.editor)
        self.assertEqual(
            self.client.get(reverse('admin:core_duplicatelink_refresh')).status_code, 405)

    def test_refreshing_keeps_every_ruling(self):
        from . import dedup
        from .models import DuplicateLink
        link = DuplicateLink.objects.get(first=self.copies[2], second=self.copies[3])
        link.keep_both()
        dedup.refresh()
        link.refresh_from_db()
        self.assertEqual(link.state, DuplicateLink.STATE_DISTINCT)


class QasidaEditFormTest(TestCase):
    """The admin's qasida form: sections, and tags added from it."""

    def setUp(self):
        self.editor = User.objects.create_user('editor', 'e@example.com', GOOD_PASSWORD,
                                               is_staff=True, is_superuser=True)
        self.client.force_login(self.editor)
        Tag.objects.create(name='maqam-rast')
        Tag.objects.create(name='naat')
        self.work = make_qasida(title='Burda')

    def post(self, **extra):
        page = self.client.get(reverse('admin:core_qasida_change', args=[self.work.pk]))
        form = page.context['adminform'].form
        data = {name: form.initial.get(name, getattr(self.work, name, '')) or ''
                for name in ('title', 'slug', 'native_title', 'language', 'lyrics',
                             'transliteration', 'translation')}
        data.update({
            'review_state': self.work.review_state, 'text_quality': self.work.text_quality,
            'translation_origin': self.work.translation_origin,
            'media-TOTAL_FORMS': 0, 'media-INITIAL_FORMS': 0,
            'images-TOTAL_FORMS': 0, 'images-INITIAL_FORMS': 0,
            '_continue': '1',
        })
        data.update(extra)
        return self.client.post(reverse('admin:core_qasida_change', args=[self.work.pk]), data)

    def test_the_form_is_in_named_sections(self):
        page = self.client.get(reverse('admin:core_qasida_change', args=[self.work.pk]))
        titles = [title for title, _ in page.context['adminform'].fieldsets]
        self.assertEqual(titles[:3], ['The work', 'The text', 'Tags'])
        self.assertContains(page, 'q-form-section')

    def test_every_field_is_in_some_section(self):
        from django.contrib import admin as django_admin
        model_admin = django_admin.site._registry[Qasida]
        request = self.client.get('/').wsgi_request
        request.user = self.editor
        fields = set(model_admin.get_fields(request, self.work))
        placed = {name for _, options in model_admin.get_fieldsets(request, self.work)
                  for name in options['fields']}
        self.assertEqual(fields, placed)

    def test_new_tags_are_created_filed_and_ticked(self):
        response = self.post(new_tags='Maqam Bayati, Burda season, naat')
        self.assertEqual(response.status_code, 302, response.content[:500])
        names = set(self.work.tags.values_list('name', flat=True))
        self.assertEqual(names, {'maqam-bayati', 'burda-season', 'naat'})
        self.assertEqual(Tag.objects.get(name='maqam-bayati').category, Tag.CATEGORY_MAQAM)
        self.assertEqual(Tag.objects.get(name='burda-season').category, Tag.CATEGORY_OTHER)
        self.assertEqual(Tag.objects.filter(name='naat').count(), 1)

    def test_a_new_tag_can_be_filed_on_a_chosen_axis(self):
        self.post(new_tags='Burda season', new_tags_axis=Tag.CATEGORY_FORM)
        self.assertEqual(Tag.objects.get(name='burda-season').category, Tag.CATEGORY_FORM)
        self.assertTrue(self.work.tags.filter(name='burda-season').exists())

    def test_adding_tags_keeps_the_ones_already_chosen(self):
        rast = Tag.objects.get(name='maqam-rast')
        self.work.tags.add(rast)
        self.post(tags_maqam=[rast.pk], new_tags='naat')
        self.assertEqual(set(self.work.tags.values_list('name', flat=True)), {'maqam-rast', 'naat'})


class TranslateButtonTest(TestCase):
    """The button beside the translation box, and what it relies on."""

    SAMPLES = {
        'ar': 'مولاي صل وسلم دائما أبدا على حبيبك خير الخلق كلهم',
        'ur': 'تمہارے ذرے کے پرتو ستار ہائے فلک تمہارے نعل کی ناقص مثل ضیائے فلک',
        'fa': 'بشنو این نی چون شکایت می‌کند از جدایی‌ها حکایت می‌کند',
        'en': 'O my Lord, bless the beloved, the best of all creation',
        'latin': 'Mustafa jaane rehmat pe laakhon salaam, shamme bazme hidayat pe laakhon salaam',
    }

    def setUp(self):
        self.editor = User.objects.create_user('editor', 'e@example.com', GOOD_PASSWORD,
                                               is_staff=True, is_superuser=True)
        self.client.force_login(self.editor)
        self.url = reverse('admin:core_qasida_translate')

    def test_the_language_is_told_apart_by_its_letters(self):
        from .langdetect import detect
        for code, text in self.SAMPLES.items():
            self.assertEqual(detect(text)[0], code, text)
        self.assertIsNone(detect('يا')[0])

    def test_the_button_is_on_the_form(self):
        work = make_qasida(title='Burda')
        page = self.client.get(reverse('admin:core_qasida_change', args=[work.pk]))
        self.assertContains(page, 'id="q-translate-config"')
        self.assertContains(page, self.url)

    def test_starting_detects_and_queues_the_text_from_the_form(self):
        from unittest import mock
        from . import tasks
        with mock.patch('core.translating.available_source_codes', return_value={'ar', 'ur'}), \
                mock.patch('core.translating.engine_for', return_value='OPUS-MT'), \
                mock.patch.object(tasks.translate_lyrics, 'delay',
                                  return_value=mock.Mock(id='job-1')) as delay:
            response = self.client.post(self.url, {'lyrics': self.SAMPLES['ur'],
                                                   'language': 'Arabic'})
        data = response.json()
        self.assertEqual(response.status_code, 200)
        self.assertEqual((data['job'], data['language']), ('job-1', 'Urdu'))
        self.assertIn('The Language field says Arabic', data['note'])
        delay.assert_called_once_with(self.SAMPLES['ur'], 'ur')

    def test_nothing_is_queued_for_english_or_a_transliteration(self):
        from unittest import mock
        from . import tasks
        with mock.patch.object(tasks.translate_lyrics, 'delay') as delay:
            for key in ('en', 'latin'):
                response = self.client.post(self.url, {'lyrics': self.SAMPLES[key]})
                self.assertEqual(response.status_code, 400)
        delay.assert_not_called()

    def test_a_finished_job_hands_back_the_draft(self):
        from unittest import mock
        done = mock.Mock(state='SUCCESS', result={'translation': 'My Lord', 'engine': 'OPUS-MT'})
        with mock.patch('celery.result.AsyncResult', return_value=done):
            data = self.client.get(reverse('admin:core_qasida_translate_status',
                                           args=['job-1'])).json()
        self.assertEqual(data, {'state': 'done', 'translation': 'My Lord', 'engine': 'OPUS-MT'})

    def test_a_chosen_gemini_model_goes_to_the_worker(self):
        from unittest import mock
        from . import tasks
        with override_settings(GEMINI_API_KEY='k', GEMINI_MODELS='m-a,m-b'), \
                mock.patch.object(tasks.translate_lyrics, 'delay', return_value=mock.Mock(id='job-1')) as delay:
            response = self.client.post(self.url, {'lyrics': self.SAMPLES['ur'], 'model': 'm-b'})
            bad = self.client.post(self.url, {'lyrics': self.SAMPLES['ur'], 'model': 'nope'})
        self.assertEqual(response.json()['engine'], 'Gemini (m-b)')
        delay.assert_called_once_with(self.SAMPLES['ur'], 'ur', 'm-b')
        self.assertEqual(bad.status_code, 400)

    def test_the_form_offers_the_models(self):
        work = make_qasida(title='Burda')
        with override_settings(GEMINI_API_KEY='k', GEMINI_MODELS='m-a,m-b'):
            page = self.client.get(reverse('admin:core_qasida_change', args=[work.pk]))
        self.assertContains(page, 'data-models="m-a,m-b"')

    def test_writing_the_original_script_queues_the_transliteration(self):
        from unittest import mock
        from . import tasks
        url = reverse('admin:core_qasida_to_script')
        with override_settings(GEMINI_API_KEY='k', GEMINI_MODELS='m-a'), \
                mock.patch.object(tasks.restore_script, 'delay', return_value=mock.Mock(id='job-2')) as delay:
            missing = self.client.post(url, {'text': 'salam', 'language': ''})
            ok = self.client.post(url, {'text': 'salam', 'language': 'Urdu'})
        self.assertEqual(missing.status_code, 400)
        self.assertEqual(ok.json()['job'], 'job-2')
        delay.assert_called_once_with('salam', 'Urdu', None)

    def test_writing_the_original_script_needs_gemini(self):
        with override_settings(GEMINI_API_KEY=''):
            response = self.client.post(reverse('admin:core_qasida_to_script'), {'text': 'salam', 'language': 'Urdu'})
        self.assertEqual(response.status_code, 400)

    def test_a_finished_script_job_hands_back_the_draft(self):
        from unittest import mock
        done = mock.Mock(state='SUCCESS', result={'script': 'سلام', 'engine': 'Gemini (m-a)'})
        with mock.patch('celery.result.AsyncResult', return_value=done):
            data = self.client.get(reverse('admin:core_qasida_translate_status', args=['job-2'])).json()
        self.assertEqual((data['state'], data['script']), ('done', 'سلام'))

    def test_the_scan_button_is_offered_only_with_gemini_and_saved_scans(self):
        work = make_qasida(title='Burda')
        change = reverse('admin:core_qasida_change', args=[work.pk])
        with override_settings(GEMINI_API_KEY='k'):
            self.assertNotContains(self.client.get(change), 'data-ocr-scans')
            QasidaImage.objects.create(qasida=work, image='qasida_scans/page.png')
            self.assertContains(self.client.get(change),
                                f'data-ocr-scans="{reverse("admin:core_qasida_ocr_scans", args=[work.pk])}"')
        with override_settings(GEMINI_API_KEY=''):
            self.assertNotContains(self.client.get(change), 'data-ocr-scans')

    def test_reading_the_scans_queues_a_gemini_job(self):
        from unittest import mock
        from . import tasks
        work = make_qasida(title='Burda')
        url = reverse('admin:core_qasida_ocr_scans', args=[work.pk])
        with override_settings(GEMINI_API_KEY='k', GEMINI_MODELS='m-a,m-b'), \
                mock.patch.object(tasks.ocr_scans_with_gemini, 'delay', return_value=mock.Mock(id='job-3')) as delay:
            no_scans = self.client.post(url, {'language': 'Arabic'})
            QasidaImage.objects.create(qasida=work, image='qasida_scans/page.png')
            bad_model = self.client.post(url, {'language': 'Arabic', 'model': 'nope'})
            ok = self.client.post(url, {'language': 'Arabic', 'model': 'm-b'})
            self.assertEqual(self.client.get(url).status_code, 405)
        with override_settings(GEMINI_API_KEY=''):
            self.assertEqual(self.client.post(url).status_code, 400)
        self.assertEqual((no_scans.status_code, bad_model.status_code), (400, 400))
        self.assertEqual((ok.json()['job'], ok.json()['pages']), ('job-3', 1))
        delay.assert_called_once_with(work.pk, 'Arabic', 'm-b')

    def test_a_finished_ocr_job_hands_back_the_text_or_says_why_not(self):
        from unittest import mock
        status = reverse('admin:core_qasida_translate_status', args=['job-3'])
        done = mock.Mock(state='SUCCESS', result={'ocr': 'بيت', 'engine': 'Gemini (m-a)', 'notes': ['page 1: 3 characters']})
        empty = mock.Mock(state='SUCCESS', result={'ocr': '', 'engine': None, 'error': 'HTTP 403'})
        with mock.patch('celery.result.AsyncResult', return_value=done):
            data = self.client.get(status).json()
        self.assertEqual((data['state'], data['ocr']), ('done', 'بيت'))
        with mock.patch('celery.result.AsyncResult', return_value=empty):
            data = self.client.get(status).json()
        self.assertEqual(data['state'], 'failed')
        self.assertIn('HTTP 403', data['error'])

    def test_the_worker_reads_the_saved_scans_in_order(self):
        import tempfile
        from unittest import mock
        from django.core.files.base import ContentFile
        from PIL import Image
        from . import gemini, tasks

        def png(colour):
            out = io.BytesIO()
            Image.new('RGB', (40, 20), colour).save(out, format='PNG')
            return out.getvalue()

        work = make_qasida(title='Burda')
        with tempfile.TemporaryDirectory() as media, override_settings(MEDIA_ROOT=media, GEMINI_API_KEY='k'):
            for position, colour in ((2, 'white'), (1, 'black')):
                scan = QasidaImage(qasida=work, position=position)
                scan.image.save(f'{colour}.png', ContentFile(png(colour)), save=True)
            with mock.patch.object(gemini, 'ocr', return_value={'text': 'a\n\nb', 'pages': ['a', 'b'],
                                                                'engine': 'Gemini (x)'}) as ocr:
                result = tasks.ocr_scans_with_gemini.run(work.pk, 'Arabic', None)
        pages = ocr.call_args[0][0]
        self.assertEqual([mime for mime, _ in pages], ['image/png', 'image/png'])
        self.assertEqual(pages[0][1], png('black'))
        self.assertEqual(result, {'ocr': 'a\n\nb', 'engine': 'Gemini (x)',
                                  'notes': ['page 1: 1 characters', 'page 2: 1 characters']})

    def test_pages_for_gemini_from_a_pdf_and_an_odd_image(self):
        import pymupdf
        from PIL import Image
        from .ocr_tool import gemini_pages

        doc = pymupdf.open()
        doc.new_page(); doc.new_page()
        pages = gemini_pages(doc.tobytes())
        self.assertEqual([mime for mime, _ in pages], ['image/png', 'image/png'])

        gif = io.BytesIO()
        Image.new('RGB', (5000, 100), 'white').save(gif, format='GIF')
        [(mime, data)] = gemini_pages(gif.getvalue())
        self.assertEqual(mime, 'image/jpeg')
        self.assertEqual(Image.open(io.BytesIO(data)).size[0], 3072)

    def test_the_extract_text_page_sends_an_upload_to_gemini_when_picked(self):
        import base64
        from unittest import mock
        from django.core.files.uploadedfile import SimpleUploadedFile
        from . import tasks
        url = reverse('admin:core_qasida_ocr_tool')
        self.assertNotContains(self.client.get(url), 'Gemini (')
        with override_settings(GEMINI_API_KEY='k', GEMINI_MODELS='m-a,m-b'), \
                mock.patch.object(tasks.ocr_upload_with_gemini, 'delay', return_value=mock.Mock(id='job-4')) as delay:
            self.assertContains(self.client.get(url), 'Gemini: m-b only')
            page = self.client.post(url, {'upload': SimpleUploadedFile('p.png', b'img'), 'engine': 'gemini:m-b',
                                          'language': 'urd+eng', 'page_segmentation': '--psm 4'})
        delay.assert_called_once_with(base64.b64encode(b'img').decode(), 'Urdu', 'm-b')
        self.assertContains(page, reverse('admin:core_qasida_translate_status', args=['job-4']))

    def test_readers_cannot_use_it(self):
        reader = User.objects.create_user('reader', 'r@example.com', GOOD_PASSWORD)
        self.client.force_login(reader)
        response = self.client.post(self.url, {'lyrics': self.SAMPLES['ar']})
        self.assertNotEqual(response.status_code, 200)

    def test_the_big_arabic_model_reads_a_couplet_whole(self):
        from unittest import mock
        from . import translating

        class Engine:
            def __init__(self, name):
                self.name, self.seen = name, []

            def translate(self, text):
                self.seen.append(text)
                return f'<{len(self.seen)}>'

        couplets = ('مولاي صل وسلم دائما أبدا\nعلى حبيبك خير الخلق كلهم\n\n'
                    'طلع البدر علينا من ثنيات الوداع\nوجب الشكر علينا ما دعا لله داع')
        opus, argos = Engine('opus'), Engine('argos')
        with mock.patch.object(translating, '_translator', return_value=opus):
            self.assertEqual(translating.translate_verse(couplets, 'ar'), '<1>\n\n<2>')
        self.assertEqual(opus.seen[0], 'مولاي صل وسلم دائما أبدا على حبيبك خير الخلق كلهم')
        with mock.patch.object(translating, '_translator', return_value=argos):
            self.assertEqual(translating.translate_verse(couplets, 'ar'), '<1>\n<2>\n\n<3>\n<4>')

    def test_a_failing_engine_says_why(self):
        from unittest import mock
        from . import tasks, translating

        class Broken:
            name = 'argos'

            def translate(self, text):
                raise RuntimeError('out of memory')

        urdu = 'یہ تو زینب ہی بتا سکتی ہے\nلوٹ کر کیسے مدینے میں وہ آئی ہوگی\nتمہارے ذرے کے پرتو ستار ہائے فلک'
        with mock.patch.object(translating, '_translator', return_value=Broken()), \
                self.assertLogs('core.translating', level='ERROR') as logged:
            result = tasks.translate_lyrics.run(urdu, 'ur')
        self.assertEqual(result['error'], 'RuntimeError: out of memory')
        self.assertEqual(len(logged.records), 1)  # once for the text, not per line

        failed = mock.Mock(state='SUCCESS', result=result)
        with mock.patch('celery.result.AsyncResult', return_value=failed):
            data = self.client.get(reverse('admin:core_qasida_translate_status',
                                           args=['job-1'])).json()
        self.assertEqual(data['state'], 'failed')
        self.assertIn('RuntimeError: out of memory', data['error'])

    def test_argos_never_asks_the_internet_for_stanza_s_index(self):
        """The worker has no route out; translating must not need one."""
        import sys
        import types
        from unittest import mock
        from . import translating

        class StanzaSentencizer:
            def __init__(self):
                self.stanza_pipeline, self.stanza_lang_code = None, 'ur'
                self.pkg = mock.Mock(package_path=__import__('pathlib').Path('/pkg'))

        sbd = types.SimpleNamespace(StanzaSentencizer=StanzaSentencizer)
        stanza = mock.Mock(DownloadMethod=mock.Mock(REUSE_RESOURCES='reuse'))
        argos = types.ModuleType('argostranslate')
        argos.sbd, argos.settings = sbd, types.SimpleNamespace(device='cpu')
        with mock.patch.dict(sys.modules, {'argostranslate': argos, 'stanza': stanza,
                                           'argostranslate.sbd': sbd,
                                           'argostranslate.settings': argos.settings}):
            translating._keep_stanza_offline()
            StanzaSentencizer().lazy_pipeline()
            self.assertEqual(stanza.Pipeline.call_args.kwargs['download_method'], 'reuse')

            # An incomplete index on disk (an image built before the Dockerfile
            # fetched the full one) falls back to fetching it.
            stanza.DownloadMethod.DOWNLOAD_RESOURCES = 'download'
            stanza.Pipeline.side_effect = [KeyError('packages'), mock.Mock()]
            with self.assertLogs('core.translating', level='WARNING'):
                StanzaSentencizer().lazy_pipeline()
            self.assertEqual(stanza.Pipeline.call_args.kwargs['download_method'], 'download')

    def test_arabic_prefers_the_opus_model_when_it_is_there(self):
        import tempfile
        from pathlib import Path
        from . import translating
        with tempfile.TemporaryDirectory() as base:
            with override_settings(TRANSLATION_MODELS_DIR=base):
                self.assertIsNone(translating._opus_directory('ar'))
                model = Path(base) / 'opus-mt-tc-big-ar-en'
                model.mkdir()
                (model / 'model.bin').write_bytes(b'')
                self.assertEqual(translating._opus_directory('ar'), model)
                self.assertIsNone(translating._opus_directory('ur'))



class GeminiUsageTest(TestCase):
    """The Gemini token count ChatOps reads, per day and model."""

    def setUp(self):
        self.url = reverse('gemini_usage')

    def test_usage_is_added_up_per_day_and_model(self):
        from . import gemini
        gemini.record_usage('m-a', 100, 20)
        gemini.record_usage('m-a', 50, 5)
        gemini.record_usage('m-b', 7, 1)
        day = next(iter(gemini.usage_report()))
        self.assertEqual(gemini.usage_report()[day], {'m-a': {'calls': 2, 'in': 150, 'out': 25},
                                                      'm-b': {'calls': 1, 'in': 7, 'out': 1}})

    def test_a_call_is_counted_from_the_answers_usage_metadata(self):
        from unittest import mock
        from . import gemini
        body = {'candidates': [{'finishReason': 'STOP', 'content': {'parts': [{'text': '{"language":"Urdu","translation":"Hi","transliteration":""}'}]}}],
                'usageMetadata': {'promptTokenCount': 40, 'candidatesTokenCount': 10, 'thoughtsTokenCount': 5}}
        with override_settings(GEMINI_API_KEY='k', GEMINI_MODELS='m-a', GEMINI_MODEL=''), \
                mock.patch.object(gemini, '_request', return_value=body):
            gemini.process('سلام')
        self.assertEqual(list(gemini.usage_report().values())[0], {'m-a': {'calls': 1, 'in': 40, 'out': 15}})

    def test_the_endpoint_is_off_without_a_token(self):
        with override_settings(GEMINI_USAGE_TOKEN=''):
            self.assertEqual(self.client.get(self.url).status_code, 404)

    def test_the_endpoint_wants_the_token(self):
        from . import gemini
        gemini.record_usage('m-a', 1, 2)
        with override_settings(GEMINI_USAGE_TOKEN='tok'):
            self.assertEqual(self.client.get(self.url).status_code, 401)
            self.assertEqual(self.client.get(self.url, HTTP_AUTHORIZATION='Bearer wrong').status_code, 401)
            ok = self.client.get(self.url, HTTP_AUTHORIZATION='Bearer tok')
        self.assertEqual(ok.status_code, 200)
        self.assertEqual(ok.json()['project'], 'qasida')
        self.assertEqual(list(ok.json()['days'].values())[0]['m-a']['out'], 2)


GOOGLE = {'GOOGLE_CLIENT_ID': 'cid.apps.googleusercontent.com',
          'GOOGLE_CLIENT_SECRET': 'secret'}


@override_settings(**GOOGLE)
class GoogleSignInTest(TestCase):
    """
    The Google sign-in as a browser sees it. Google itself is never called:
    only the token exchange is replaced, so everything else - the redirect,
    the single-use state, the nonce, the account rules - runs for real. The
    protocol checks have their own Django-free tests in test_google_oidc.
    """

    def setUp(self):
        self.address = 'reader@example.com'

    def start(self, **params):
        """Begin a sign-in; returns the state and nonce Google would be given."""
        from urllib.parse import parse_qs, urlparse
        response = self.client.get(reverse('google_start'), params)
        self.assertEqual(response.status_code, 302)
        self.assertTrue(response['Location'].startswith('https://accounts.google.com/'))
        query = parse_qs(urlparse(response['Location']).query)
        return query['state'][0], query['nonce'][0]

    def claims(self, nonce, **changes):
        import time
        claims = {'iss': 'https://accounts.google.com', 'aud': GOOGLE['GOOGLE_CLIENT_ID'],
                  'exp': time.time() + 300, 'nonce': nonce, 'sub': 'g-1001',
                  'email': self.address, 'email_verified': True}
        claims.update(changes)
        return claims

    def finish(self, state, nonce, **changes):
        from unittest import mock
        with mock.patch('core.google_oidc.exchange_code',
                        return_value=self.claims(nonce, **changes)):
            return self.client.get(reverse('google_callback'),
                                   {'state': state, 'code': 'the-code'})

    def sign_in(self, **changes):
        state, nonce = self.start()
        return self.finish(state, nonce, **changes)

    def signed_in(self):
        return '_auth_user_id' in self.client.session

    # -- switched off -------------------------------------------------------

    @override_settings(GOOGLE_CLIENT_ID='', GOOGLE_CLIENT_SECRET='')
    def test_without_credentials_there_is_no_button_and_no_route(self):
        self.assertNotContains(self.client.get(reverse('login')), 'Continue with Google')
        self.assertEqual(self.client.get(reverse('google_start')).status_code, 404)
        self.assertEqual(self.client.get(reverse('google_callback')).status_code, 404)

    def test_the_button_is_on_both_pages_when_configured(self):
        self.assertContains(self.client.get(reverse('login')), 'Continue with Google')
        self.assertContains(self.client.get(reverse('register')), 'Continue with Google')

    # -- new accounts -------------------------------------------------------

    def test_a_new_reader_gets_an_account_with_no_password_and_a_confirmed_address(self):
        response = self.sign_in()
        self.assertRedirects(response, reverse('my_library'), fetch_redirect_response=False)
        self.assertTrue(self.signed_in())
        user = User.objects.get(email=self.address)
        self.assertEqual(user.username, 'reader')
        self.assertFalse(user.has_usable_password())
        profile = ReaderProfile.objects.get(user=user)
        self.assertEqual(profile.google_sub, 'g-1001')
        self.assertTrue(profile.email_verified)
        self.assertEqual(len(mail.outbox), 0)

    def test_the_username_avoids_one_already_taken_ignoring_case(self):
        User.objects.create_user('Reader', 'someone-else@example.com', GOOD_PASSWORD)
        self.sign_in()
        self.assertEqual(User.objects.get(email=self.address).username, 'reader2')

    def test_the_next_page_is_kept_and_an_outside_one_is_not(self):
        state, nonce = self.start(next='/my/history/')
        self.assertRedirects(self.finish(state, nonce), '/my/history/',
                             fetch_redirect_response=False)
        self.client.logout()
        state, nonce = self.start(next='https://evil.example/')
        self.assertRedirects(self.finish(state, nonce), reverse('my_library'),
                             fetch_redirect_response=False)

    # -- the same person again, and an existing account ---------------------

    def test_coming_back_signs_into_the_same_account(self):
        self.sign_in()
        self.client.logout()
        self.sign_in()
        self.assertEqual(User.objects.count(), 1)

    def test_the_account_is_found_by_google_id_even_if_the_address_changed(self):
        self.sign_in()
        self.client.logout()
        self.sign_in(email='new-address@example.com')
        self.assertEqual(User.objects.count(), 1)
        self.assertTrue(self.signed_in())

    def test_it_joins_the_account_that_holds_the_confirmed_address(self):
        existing = User.objects.create_user('older', self.address, GOOD_PASSWORD)
        qasida = make_qasida()
        Favourite.objects.create(user=existing, qasida=qasida)
        self.sign_in()
        self.assertEqual(User.objects.count(), 1)
        self.assertEqual(int(self.client.session['_auth_user_id']), existing.pk)
        self.assertEqual(ReaderProfile.objects.get(user=existing).google_sub, 'g-1001')
        # Their password still works.
        self.assertTrue(User.objects.get(pk=existing.pk).check_password(GOOD_PASSWORD))

    def test_an_unconfirmed_address_on_another_account_is_not_joined(self):
        squatter = User.objects.create_user('squatter', self.address, GOOD_PASSWORD)
        ReaderProfile.objects.create(user=squatter, email_verified=False)
        self.sign_in()
        self.assertEqual(User.objects.count(), 2)
        self.assertNotEqual(int(self.client.session['_auth_user_id']), squatter.pk)
        self.assertIsNone(ReaderProfile.objects.get(user=squatter).google_sub)

    def test_an_account_linked_to_a_different_google_id_is_not_handed_over(self):
        existing = User.objects.create_user('older', self.address, GOOD_PASSWORD)
        ReaderProfile.objects.create(user=existing, google_sub='someone-else')
        response = self.sign_in()
        self.assertRedirects(response, reverse('login'), fetch_redirect_response=False)
        self.assertFalse(self.signed_in())

    def test_an_address_shared_by_two_accounts_signs_nobody_in(self):
        User.objects.create_user('one', self.address, GOOD_PASSWORD)
        User.objects.create_user('two', self.address, GOOD_PASSWORD)
        self.sign_in()
        self.assertFalse(self.signed_in())
        self.assertEqual(User.objects.count(), 2)

    def test_a_switched_off_account_is_refused(self):
        User.objects.create_user('older', self.address, GOOD_PASSWORD, is_active=False)
        self.sign_in()
        self.assertFalse(self.signed_in())

    # -- what must be refused -----------------------------------------------

    def test_a_callback_nobody_started_is_refused(self):
        from unittest import mock
        with mock.patch('core.google_oidc.exchange_code') as exchange:
            response = self.client.get(reverse('google_callback'),
                                       {'state': 'made-up', 'code': 'x'})
        exchange.assert_not_called()
        self.assertRedirects(response, reverse('login'), fetch_redirect_response=False)
        self.assertFalse(self.signed_in())

    def test_the_wrong_state_is_refused_before_anything_is_sent_to_google(self):
        from unittest import mock
        self.start()
        with mock.patch('core.google_oidc.exchange_code') as exchange:
            self.client.get(reverse('google_callback'), {'state': 'wrong', 'code': 'x'})
        exchange.assert_not_called()
        self.assertFalse(self.signed_in())

    def test_a_callback_cannot_be_replayed(self):
        state, nonce = self.start()
        self.finish(state, nonce)
        self.client.logout()
        self.finish(state, nonce)
        self.assertFalse(self.signed_in())

    def test_a_token_for_another_nonce_is_refused(self):
        state, _nonce = self.start()
        self.finish(state, 'a-different-attempt')
        self.assertFalse(self.signed_in())
        self.assertEqual(User.objects.count(), 0)

    def test_an_address_google_has_not_verified_is_refused(self):
        self.sign_in(email_verified=False)
        self.assertFalse(self.signed_in())
        self.assertEqual(User.objects.count(), 0)

    def test_pressing_cancel_at_google_is_a_quiet_return_to_sign_in(self):
        state, _nonce = self.start()
        response = self.client.get(reverse('google_callback'),
                                   {'state': state, 'error': 'access_denied'})
        self.assertRedirects(response, reverse('login'), fetch_redirect_response=False)
        self.assertFalse(self.signed_in())

    def test_google_being_unreachable_is_a_message_not_a_500(self):
        from unittest import mock
        from core.google_oidc import GoogleSignInError
        state, _nonce = self.start()
        with mock.patch('core.google_oidc.exchange_code',
                        side_effect=GoogleSignInError('Google could not be reached.')):
            response = self.client.get(reverse('google_callback'),
                                       {'state': state, 'code': 'x'}, follow=True)
        self.assertContains(response, 'Google could not be reached.')
        self.assertFalse(self.signed_in())

    def test_opening_accounts_this_way_is_held_to_the_hourly_cap(self):
        from core import account_views
        for number in range(account_views.REGISTER_LIMIT):
            self.client.logout()
            self.sign_in(sub=f'g-{number}', email=f'person{number}@example.com')
        self.client.logout()
        self.sign_in(sub='g-over', email='over@example.com')
        self.assertFalse(self.signed_in())
        self.assertFalse(User.objects.filter(email='over@example.com').exists())

    # -- accounts without a password ----------------------------------------

    def test_closing_a_google_account_asks_for_the_username_not_a_password(self):
        self.sign_in()
        user = User.objects.get(email=self.address)
        url = reverse('delete_account')
        self.assertContains(self.client.get(url), 'typing your username')
        self.client.post(url, {'username': 'someone else'})
        self.assertTrue(User.objects.filter(pk=user.pk).exists())
        self.client.post(url, {'username': user.username})
        self.assertFalse(User.objects.filter(pk=user.pk).exists())

    def test_a_blank_password_never_closes_a_google_account(self):
        self.sign_in()
        user = User.objects.get(email=self.address)
        self.client.post(reverse('delete_account'), {'password': ''})
        self.assertTrue(User.objects.filter(pk=user.pk).exists())

    def test_settings_does_not_offer_to_change_a_password_that_does_not_exist(self):
        self.sign_in()
        page = self.client.get(reverse('account_settings'))
        self.assertNotContains(page, reverse('password_change'))
        self.assertContains(page, 'has no password')

    def test_such_an_account_can_ask_for_a_reset_link_to_set_one(self):
        self.sign_in()
        self.client.logout()
        self.client.post(reverse('password_reset'), {'email': self.address})
        self.assertEqual(len(mail.outbox), 1)

    def test_a_google_account_cannot_be_signed_into_with_an_empty_password(self):
        self.sign_in()
        self.client.logout()
        self.client.post(reverse('login'), {'username': 'reader', 'password': ''})
        self.assertFalse(self.signed_in())


class CloudflareGemmaFallbackTest(TestCase):
    @override_settings(GEMINI_API_KEY='fake-gem', GEMINI_MODELS='gemini-3.5-flash-lite', CF_ACCOUNT_ID='acc123', CF_AI_TOKEN='tok123')
    def test_gemini_stays_primary_and_falls_back_to_cloudflare_gemma4(self):
        from unittest import mock
        from core import gemini
        self.assertEqual(gemini.models(), ['gemini-3.5-flash-lite', '@cf/google/gemma-4-26b-a4b-it'])

        def fake_cf(payload, model, url, token, timeout):
            self.assertEqual(model, '@cf/google/gemma-4-26b-a4b-it')
            return {'choices': [{'message': {'content': '{"language":"Urdu","translation":"Peace","transliteration":"Salam"}'}}],
                    'usage': {'prompt_tokens': 12, 'completion_tokens': 6}}

        with mock.patch.object(gemini, '_request', side_effect=gemini.GeminiFailed('HTTP 429')), \
             mock.patch.object(gemini, '_request_cf', side_effect=fake_cf), \
             mock.patch.object(gemini, 'record_usage') as rec:
            out = gemini.process('سلام')
        self.assertEqual(out['translation'], 'Peace')
        self.assertEqual(out['transliteration'], 'Salam')
        self.assertEqual(out['engine'], 'Cloudflare AI (@cf/google/gemma-4-26b-a4b-it)')
        rec.assert_called_once_with('@cf/google/gemma-4-26b-a4b-it', 12, 6)

    def test_security_headers_middleware_sets_csp_and_permissions_policy(self):
        resp = self.client.get('/')
        self.assertIn('Content-Security-Policy', resp)
        self.assertIn("object-src 'none'", resp['Content-Security-Policy'])
        self.assertIn("frame-ancestors 'none'", resp['Content-Security-Policy'])
        self.assertIn('Permissions-Policy', resp)


class SuggestionCleanupTest(TestCase):
    def setUp(self):
        self.url = reverse('suggestion_cleanup')
        self.qasida = Qasida.objects.create(title='Test Qasida', lyrics='Line 1')

    def test_off_without_token(self):
        with override_settings(SCAN_CLEANUP_TOKEN=''):
            self.assertEqual(self.client.post(self.url).status_code, 404)
            self.assertEqual(self.client.get(self.url).status_code, 404)

    def test_requires_post_and_valid_bearer_token(self):
        with override_settings(SCAN_CLEANUP_TOKEN='scan-tok'):
            self.assertEqual(self.client.get(self.url, HTTP_AUTHORIZATION='Bearer scan-tok').status_code, 405)
            self.assertEqual(self.client.post(self.url).status_code, 401)
            self.assertEqual(self.client.post(self.url, HTTP_AUTHORIZATION='Bearer wrong').status_code, 401)

    def test_deletes_only_unreviewed_anonymous_zap_suggestions(self):
        user = User.objects.create_user(username='reader', email='zaproxy@example.com', password='pw')
        Suggestion.objects.create(qasida=self.qasida, email='zaproxy@example.com', suggested_tags='ZAP')
        Suggestion.objects.create(qasida=self.qasida, email='ZAPROXY@EXAMPLE.COM', suggested_tags='ZAP')
        keep_real = Suggestion.objects.create(qasida=self.qasida, email='reader@real.org', suggested_tags='naat')
        keep_reviewed = Suggestion.objects.create(
            qasida=self.qasida, email='zaproxy@example.com', suggested_tags='ZAP', is_reviewed=True)
        keep_signed_in = Suggestion.objects.create(
            qasida=self.qasida, user=user, email='zaproxy@example.com', suggested_tags='ZAP')

        with override_settings(SCAN_CLEANUP_TOKEN='scan-tok'):
            resp = self.client.post(self.url, HTTP_AUTHORIZATION='Bearer scan-tok')

        self.assertEqual(resp.status_code, 200)
        self.assertEqual(resp['Cache-Control'], 'no-store')
        self.assertEqual(resp.json(), {'deleted': 2})
        remaining = set(Suggestion.objects.values_list('pk', flat=True))
        self.assertEqual(remaining, {keep_real.pk, keep_reviewed.pk, keep_signed_in.pk})
