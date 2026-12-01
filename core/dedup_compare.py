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

# Words per shingle. Three is long enough that the stock devotional phrases
# every poem uses do not match on their own, short enough that one variant
# spelling costs only three shingles.
SHINGLE = 3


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


def shingles(words):
    """The set of runs of SHINGLE consecutive words (all of them, if fewer)."""
    if len(words) <= SHINGLE:
        return {tuple(words)} if words else set()
    return {tuple(words[i:i + SHINGLE]) for i in range(len(words) - SHINGLE + 1)}


def body_similarity(first, second):
    """
    How alike two whole texts are, 0 to 1, or None if either is empty.

    Overlap of word-shingles over their union, so an extra stanza lowers the
    figure a little and a different poem behind the same opening lowers it a
    lot. A figure of exactly 1 is only given to texts that read identically
    once folded: a near miss is never rounded up to look certain.
    """
    first_words = fold(first).split()
    second_words = fold(second).split()
    if not first_words or not second_words:
        return None
    if first_words == second_words:
        return 1.0
    a, b = shingles(first_words), shingles(second_words)
    score = len(a & b) / len(a | b)
    # Floor to whole percent, and never 100: the review screen shows percent.
    return min(math.floor(score * 100) / 100, 0.99)


def compare_works(first, second):
    """
    Similarity of two works, taken from the text both of them have.

    The original script is compared with the original script and a
    transliteration with a transliteration; a work with only one cannot be
    compared with the other's different alphabet. Returns None when they share
    no kind of text, leaving the caller to fall back on the openings.
    """
    for field in ('lyrics', 'transliteration'):
        score = body_similarity(getattr(first, field), getattr(second, field))
        if score is not None:
            return score
    return None
