"""Comparing two works' text. Needs no database."""

import unittest
from types import SimpleNamespace

from core.dedup_compare import body_similarity, compare_works, fold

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
