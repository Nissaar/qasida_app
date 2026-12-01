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
# read as copies of each other. Above the number of copies one poem usually
# has (a poem copied more often than this matches only where texts are
# identical).
COMMON_IN = 10

# Distinct runs two texts must share, once furniture is set aside, before the
# fraction they share counts for anything. A handful of coincidences is not
# evidence however short the texts are: on the pairs checked, unrelated posts
# shared 0-6 runs and genuine copies at least 13.
MIN_SHARED = 10

# Identical text counts as an identical copy only if it is long enough to be a
# poem: two posts whose Latin text is the same heading are not copies.
IDENTICAL_MIN = 100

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


def split_scripts(folded):
    """
    Folded text divided into its Arabic-script words and its Latin words.

    A field often holds both: a blog's English heading above an Arabic poem,
    a title in Latin letters above the Urdu. Each alphabet is then compared
    with the same alphabet of the other work, instead of the whole field being
    called one script or the other.
    """
    arabic, latin = [], []
    for word in folded.split():
        a, l = len(ARABIC_RE.findall(word)), len(LATIN_RE.findall(word))
        if a and a >= l:
            arabic.append(word)
        elif l:
            latin.append(word)
    return ' '.join(arabic), ' '.join(latin)


# Fewer letters than this in an alphabet is a label, not a text to compare.
MIN_LETTERS = 12


def texts_by_script(work):
    """
    The work's folded text in each alphabet, from whichever field holds most of it.

    Some sources keep the Roman text as the lyrics and others as the
    transliteration, so no field is assumed to be one alphabet.
    """
    found = {}
    for field in ('lyrics', 'transliteration'):
        folded = fold(getattr(work, field) or '')
        if not folded:
            continue
        for script, part in zip(('arabic', 'latin'), split_scripts(folded)):
            if len(part.replace(' ', '')) >= MIN_LETTERS and len(part) > len(found.get(script, '')):
                found[script] = part
    return found


def latin_part(*texts):
    """The Latin-script words of the field that holds the most of them."""
    best = ''
    for text in texts:
        part = split_scripts(fold(text))[1]
        if len(part) > len(best):
            best = part
    return best if len(best.replace(' ', '')) >= MIN_LETTERS else ''


def _trigrams(text):
    found = set()
    for word in text.split():
        padded = f'  {word} '
        found.update(padded[i:i + 3] for i in range(len(padded) - 2))
    return found


def opening_similarity(first, second):
    """Trigram similarity of two folded openings, as the database measures it."""
    a, b = _trigrams(first), _trigrams(second)
    return len(a & b) / len(a | b) if a and b else 0.0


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
    identical = first_folded.split() == second_folded.split()
    a, b = grams(first_folded), grams(second_folded)
    if identical and (frequency is None or len(a) >= IDENTICAL_MIN):
        return 1.0
    share = min(len(a), len(b)) / max(len(a), len(b))
    if frequency is not None:
        a = {gram for gram in a if not frequency.common(gram)}
        b = {gram for gram in b if not frequency.common(gram)}
        if not a or not b:
            return 0.0
    shared = len(a & b)
    if shared < MIN_SHARED:
        return 0.0
    if identical:
        return 1.0
    held = shared / min(len(a), len(b))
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
