"""Comparing two works' text. Needs no database."""

import unittest
from types import SimpleNamespace

from core.dedup_compare import (COMMON_IN, Frequency, MIN_SHARED, latin_part, split_scripts, body_similarity, compare_works, fold,
                                script_of)

FORMULA = 'يا نبي سلام عليك يا رسول سلام عليك يا حبيب سلام عليك '


LETTERS = 'ابتثجحخدذرزسشصضطظعغفقكلمنهوي'


def words(count, salt=0):
    """`count` distinct made-up words; digits would be folded away."""
    return [LETTERS[(n + salt) % 28] + LETTERS[(n // 28 + salt) % 28]
            + LETTERS[(n * 7 + salt) % 28] + LETTERS[(n // 5 + n + salt) % 28] for n in range(count)]


def work(lyrics='', transliteration=''):
    return SimpleNamespace(lyrics=lyrics, transliteration=transliteration)


class FoldTest(unittest.TestCase):
    def test_urdu_and_arabic_letter_forms_meet(self):
        self.assertEqual(fold('یا رسول اللہ کرم'), fold('يا رسول الله كرم'))

    def test_latin_accents_and_verse_numbers_do_not_separate_copies(self):
        self.assertEqual(fold('1. Yā Rasūl Allāh, anta shafī‘unā'),
                         fold('Ya Rasul Allah anta shafi unā 2'))

    def test_arabic_indic_digits_are_dropped_like_ordinary_ones(self):
        self.assertEqual(fold('١ يا نبي سلام عليك'), fold('1 يا نبي سلام عليك'))

    def test_vowel_marks_do_not_matter(self):
        self.assertEqual(fold('مَوْلَايَ صَلِّ وَسَلِّمْ'), fold('مولاي صل وسلم'))


class BodySimilarityTest(unittest.TestCase):
    POEM = ' '.join(words(120))

    def test_identical_text_is_exactly_one(self):
        self.assertEqual(body_similarity(self.POEM, self.POEM), 1.0)
        self.assertEqual(body_similarity('یا رسول اللہ', 'يا رسول الله'), 1.0)

    def test_the_same_opening_over_different_poems_is_low(self):
        a = FORMULA * 3 + ' ' + ' '.join(words(120, 1))
        b = FORMULA * 3 + ' ' + ' '.join(words(120, 9))
        self.assertLess(body_similarity(a, b), 0.2)

    def test_a_fuller_copy_still_reads_as_the_same_poem(self):
        fuller = self.POEM + ' ' + ' '.join(words(15, 13))
        score = body_similarity(self.POEM, fuller)
        self.assertGreater(score, 0.8)
        self.assertLess(score, 1.0)

    def test_a_near_miss_is_never_rounded_up_to_certain(self):
        words = self.POEM.split()
        words[10] = 'مختلف'
        score = body_similarity(self.POEM, ' '.join(words))
        self.assertLess(score, 1.0)
        self.assertEqual(score, int(score * 100) / 100)  # whole percent
        self.assertLessEqual(score, 0.99)

    def test_nothing_to_compare(self):
        self.assertIsNone(body_similarity('', self.POEM))
        self.assertIsNone(body_similarity('123 ...', self.POEM))


class CompareWorksTest(unittest.TestCase):
    def test_original_is_read_against_original(self):
        a = work(lyrics='يا نبي سلام عليك يا رسول سلام عليك', transliteration='aaa bbb ccc ddd')
        b = work(lyrics='يا نبي سلام عليك يا رسول سلام عليك', transliteration='zzz yyy xxx www')
        self.assertEqual(compare_works(a, b), 1.0)

    def test_transliteration_is_used_when_one_has_no_original(self):
        a = work(transliteration='ya nabi salam alayka ya rasul salam alayka')
        b = work(lyrics='يا نبي', transliteration='Ya Nabi Salam Alayka ya Rasul salam alayka')
        self.assertEqual(compare_works(a, b), 1.0)

    def test_different_alphabets_have_nothing_to_compare(self):
        self.assertIsNone(compare_works(work(lyrics='يا نبي سلام عليك'),
                                        work(transliteration='ya nabi salam alayka')))


class ScriptAndSpacingTest(unittest.TestCase):
    URDU = 'زمیں میلی نہیں ہوتی، زماں میلا نہیں ہوتا\nمحمد کے غلاموں کا کفن میلا نہیں ہوتا\n\nمحبت کملی والے کی محبت ہی محبت ہے'
    ROMAN = 'zameen maili nahin hoti zaman maila nahin hota\nmuhammad ke ghulamon ka kafan maila nahin hota'

    def test_scripts_are_told_apart(self):
        self.assertEqual(script_of(self.URDU), 'arabic')
        self.assertEqual(script_of(self.ROMAN), 'latin')
        self.assertIsNone(script_of('١٢٣ ...'))

    def test_a_space_that_moves_does_not_change_the_score(self):
        self.assertGreater(body_similarity(self.URDU, self.URDU.replace('کملی', 'کم لی')), 0.9)

    def test_a_roman_text_stored_as_lyrics_meets_another_copy_s_transliteration(self):
        roman_only = work(lyrics=self.ROMAN)
        urdu_with_roman = work(lyrics=self.URDU, transliteration=self.ROMAN.replace('ghulamon', 'gulamon'))
        self.assertGreater(compare_works(roman_only, urdu_with_roman), 0.5)

    def test_a_shorter_copy_of_the_same_poem_still_scores_well(self):
        full = self.URDU + '\n' + ' '.join(words(30, 3))
        self.assertGreater(body_similarity(self.URDU, full), 0.5)

    def test_a_fragment_inside_a_very_long_page_does_not_read_as_a_copy(self):
        page = ' '.join(words(400, 5)) + ' ' + self.URDU + ' ' + ' '.join(words(400, 11))
        self.assertLess(body_similarity(self.URDU, page), 0.3)


class FrequencyTest(unittest.TestCase):
    """Page furniture shared by many works says nothing about two being one poem."""

    HEADER = ' '.join(words(30, 2))

    def library(self):
        # One site whose every post opens on the same furniture.
        return [work(lyrics=self.HEADER + ' ' + ' '.join(words(15, salt)))
                for salt in range(3, 3 + COMMON_IN + 1)]

    def test_unrelated_posts_sharing_furniture_look_alike_without_the_library(self):
        a, b = self.library()[:2]
        self.assertGreater(compare_works(a, b), 0.3)

    def test_the_furniture_is_set_aside_once_the_library_is_known(self):
        library = self.library()
        a, b = library[:2]
        self.assertLess(compare_works(a, b, Frequency.of(library)), 0.1)

    def test_a_few_copies_of_one_poem_are_not_mistaken_for_furniture(self):
        poem = ' '.join(words(60, 7))
        copies = [work(lyrics=poem + ' ' + ' '.join(words(4, 50 + n))) for n in range(5)]
        score = compare_works(copies[0], copies[1], Frequency.of(copies + self.library()))
        self.assertGreater(score, 0.7)

    def test_a_poem_made_only_of_furniture_still_matches_itself_exactly(self):
        library = self.library()
        twin = work(lyrics=library[0].lyrics)
        self.assertEqual(compare_works(library[0], twin, Frequency.of(library)), 1.0)


class MixedScriptTest(unittest.TestCase):
    """A field holding a Latin heading above an Arabic poem is both alphabets."""

    POEM = ' '.join(words(40, 9))

    def test_a_field_is_divided_by_alphabet(self):
        arabic, latin = split_scripts(fold('Praising the Best of mankind by the Shaykh\n' + self.POEM))
        self.assertIn('praising', latin)
        self.assertNotIn('praising', arabic)
        self.assertEqual(arabic, fold(self.POEM))

    def test_the_poem_meets_its_copy_whatever_the_heading_says(self):
        with_heading = work(lyrics='My Spiritual Journey, a poem written for the Shaykh in 2017\n' + self.POEM)
        plain = work(lyrics=self.POEM)
        self.assertGreater(compare_works(with_heading, plain), 0.9)

    def test_the_roman_opening_ignores_a_heading_over_an_arabic_poem(self):
        self.assertEqual(latin_part('Heading in Latin letters only\n' + self.POEM, ''),
                         'heading in latin letters only')
        self.assertEqual(latin_part(self.POEM), '')

    def test_a_few_coincidental_runs_are_not_evidence(self):
        shared = ' '.join(words(3, 1))
        a = work(lyrics=shared + ' ' + ' '.join(words(30, 5)))
        b = work(lyrics=shared + ' ' + ' '.join(words(30, 17)))
        self.assertLess(len(fold(shared).replace(' ', '')), MIN_SHARED + 6)
        self.assertEqual(compare_works(a, b), 0.0)


class IdenticalFragmentTest(unittest.TestCase):
    def test_posts_whose_text_is_the_same_heading_are_not_copies(self):
        heading = 'Jumu a Mubaraka By Shaykh Muhammad al Yaqoubi'
        library = [work(lyrics=heading + ' ' + ' '.join(words(8, 3 + n))) for n in range(COMMON_IN + 2)]
        score = compare_works(library[0], library[1], Frequency.of(library))
        self.assertEqual(score, 0.0)

    def test_a_whole_poem_held_twice_is_an_identical_copy(self):
        poem = ' '.join(words(60, 4))
        self.assertEqual(compare_works(work(lyrics=poem), work(lyrics=poem), Frequency.of([work(lyrics=poem)])), 1.0)
