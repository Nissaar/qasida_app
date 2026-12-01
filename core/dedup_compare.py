"""
Comparing two works' text, without touching the database.

`dedup` finds candidates cheaply from the opening of each work; this module
decides, from the whole text, whether a candidate really is the same poem.
Opening alone cannot tell: this repertoire is full of formulaic openings, so
two different poems can share their first 240 characters exactly, and a
trigram score over that opening then reads 100% for pairs that are nothing
alike further down.

The folding here is stricter than the search folding in `search.normalize`,
which it builds on. Search folds only what a reader would not type; matching
two sites' copies also has to forgive what sites do differently - Urdu and
Persian letter forms, Latin accents on a transliteration, verse numbers.
"""

import math
import re
import unicodedata
from array import array

from .search import normalize

# Urdu/Persian letter forms folded to the Arabic letter an Arabic-script copy
# of the same line would use.
SCRIPT_FOLDING = str.maketrans({
    'ک': 'ك',   # keheh
    'ی': 'ي', 'ے': 'ي', 'ۓ': 'ي', 'ې': 'ي',
    'ہ': 'ه', 'ھ': 'ه', 'ۃ': 'ه', 'ە': 'ه', 'ۂ': 'ه',
    'ں': 'ن',
    'ڈ': 'د', 'ٹ': 'ت', 'ڑ': 'ر',
})

DIGITS_RE = re.compile(r'\d+')
WHITESPACE_RE = re.compile(r'\s+')

def fold(text):
    """`text` reduced to the form two copies of one poem agree on."""
    text = normalize(text)
    if not text:
        return ''
    # Accents on a Latin transliteration (Yā Rasūl / Ya Rasul).
    text = ''.join(ch for ch in unicodedata.normalize('NFKD', text)
                   if not unicodedata.combining(ch))
    text = text.translate(SCRIPT_FOLDING)
    # Verse and stanza numbers differ from one site to the next.
    text = DIGITS_RE.sub(' ', text)
    return WHITESPACE_RE.sub(' ', text).strip()


# Characters per gram. Compared with spaces removed: two sites split Urdu
# compounds differently (کم لی / کملی), and a space that moves must not change
# the score.
GRAM = 6

# A copy holding at least this share of the longer one's text is read as a
# whole copy; a shorter one counts for proportionally less, so a fragment that
# merely sits inside a very long page does not read as the same work.
FULL_SHARE = 0.3

# A run of text found in this many works or more is furniture, not the poem:
# a blog's "Jumu'a Mubaraka / By Shaykh ..." header, a site's footer, a
# devotional formula everyone quotes. It says nothing about whether two works
# are the same poem, and left in it makes unrelated short posts from one site
# read as copies of each other. Higher than the number of copies one poem has.
COMMON_IN = 25

# Counters are kept in a fixed table indexed by a hash of the gram, which holds
# the whole library in a few megabytes.
BUCKETS = 1 << 22
MASK = BUCKETS - 1

ARABIC_RE = re.compile(r'[؀-ۿݐ-ݿ]')
LATIN_RE = re.compile(r'[a-z]')


def script_of(text):
    """'arabic' or 'latin' by which letters dominate a text, or None if neither."""
    folded = fold(text)
    arabic = len(ARABIC_RE.findall(folded))
    latin = len(LATIN_RE.findall(folded))
    if not arabic and not latin:
        return None
    return 'arabic' if arabic >= latin else 'latin'


def grams(folded):
    """The set of runs of GRAM characters in already-folded text, spaces removed."""
    squeezed = folded.replace(' ', '')
    if len(squeezed) <= GRAM:
        return {hash(squeezed) & MASK} if squeezed else set()
    return {hash(squeezed[i:i + GRAM]) & MASK for i in range(len(squeezed) - GRAM + 1)}


def texts_by_script(work):
    """The work's folded texts, one per alphabet, whichever field holds them."""
    found = {}
    for field in ('lyrics', 'transliteration'):
        text = getattr(work, field) or ''
        script = script_of(text)
        if script and script not in found:
            found[script] = fold(text)
    return found


class Frequency:
    """
    How many works each run of text occurs in, across the library.

    Built once per pass and handed to the comparison, so that what is common
    to dozens of works can be set aside. In memory only: the hash behind it is
    not stable between processes, and does not need to be.
    """

    def __init__(self):
        self.counts = array('H', [0]) * BUCKETS

    @classmethod
    def of(cls, works):
        frequency = cls()
        for work in works:
            seen = set()
            for folded in texts_by_script(work).values():
                seen |= grams(folded)
            for gram in seen:
                if frequency.counts[gram] < 65535:
                    frequency.counts[gram] += 1
        return frequency

    def common(self, gram):
        return self.counts[gram] >= COMMON_IN


def body_similarity(first, second, frequency=None):
    """
    How alike two whole texts are, 0 to 1, or None if either is empty.

    How much of the shorter text the longer one holds, so a fuller copy of a
    poem still reads as the same poem, and a different poem behind the same
    opening reads as low. A copy holding under FULL_SHARE of the longer text
    counts for proportionally less. With a `frequency`, runs of text common to
    many works are left out of the comparison. A figure of exactly 1 is only
    given to texts that read identically once folded: a near miss is never
    rounded up to look certain.
    """
    first_folded, second_folded = fold(first), fold(second)
    if not first_folded or not second_folded:
        return None
    return _similarity(first_folded, second_folded, frequency)


def _similarity(first_folded, second_folded, frequency):
    if first_folded.split() == second_folded.split():
        return 1.0
    a, b = grams(first_folded), grams(second_folded)
    share = min(len(a), len(b)) / max(len(a), len(b))
    if frequency is not None:
        a = {gram for gram in a if not frequency.common(gram)}
        b = {gram for gram in b if not frequency.common(gram)}
        if not a or not b:
            return 0.0
    held = len(a & b) / min(len(a), len(b))
    score = held * min(1.0, share / FULL_SHARE)
    # Floor to whole percent, and never 100: the review screen shows percent.
    return min(math.floor(score * 100) / 100, 0.99)


def compare_works(first, second, frequency=None):
    """
    Similarity of two works, from the texts they hold in the same script.

    Each work's original and transliteration are compared with the other's
    that are written in the same alphabet, whichever field a source put them
    in: some sites store a Roman text as the lyrics, which must still meet
    another copy's transliteration. The best pairing counts. Returns None when
    they share no alphabet, leaving the caller to fall back on the openings.
    """
    first_texts, second_texts = texts_by_script(first), texts_by_script(second)
    scores = [_similarity(first_texts[script], second_texts[script], frequency)
              for script in first_texts.keys() & second_texts.keys()]
    return max(scores) if scores else None
