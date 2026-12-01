"""
Recognising the same work arriving from more than one source.

This library is assembled from several sites that each publish their own copy
of a shared repertoire, so the same poem arrives repeatedly: under a different
title, with the poet's name spelled another way, a stanza longer or shorter,
and sometimes in a different script.

Nothing is ever merged automatically. A second copy is often the better one -
fuller, vocalised, carrying a transliteration or a translation someone spent
real time on - so which to keep, and whether they are the same poem at all, is
an editorial judgement. This module only records the suspicion; a person rules
on it.

Two stages:

* candidates, found cheaply from one bounded slice of the opening. In this
  repertoire the matla identifies the poem, while titles are frequently the
  source site's own invention and vary freely between sites. Trigram
  similarity over the opening is deliberately loose here, so a copy that
  drops a word, romanises a line differently or opens with the refrain is
  still looked at.
* verification, from the whole text (see `dedup_compare`). The opening alone
  cannot separate two copies of one poem from two poems that happen to open
  on the same formula, which this repertoire does constantly, so the score
  filed - and the 100% a reviewer reads - is how alike the whole texts are.
"""

from django.contrib.postgres.search import TrigramSimilarity
from django.db import connection, transaction

from .dedup_compare import compare_works, fold

# How much of the opening to keep. Long enough that two poems sharing a
# formulaic first line are still told apart, short enough that a source
# carrying extra closing stanzas matches one that stops earlier.
SIGNATURE_LENGTH = 240

# Below this, two whole texts are merely drawing on the same devotional
# vocabulary, which nearly everything here does.
FUZZY_THRESHOLD = 0.5

# How alike two openings must be for the pair to be read in full. Looser than
# the threshold on purpose: the opening only nominates, the whole text decides.
CANDIDATE_THRESHOLD = 0.4

# Most pairs read in full for one work, closest openings first. A work whose
# opening is a stock formula can resemble hundreds of others.
CANDIDATE_LIMIT = 50


def build_signature(*texts):
    """
    A comparable form of a work's opening, from the first text that has one.

    `fold` forgives the variation that separates two sites' copies of one
    line: the diacritics Arabic is stored with but rarely typed with, Urdu and
    Persian letter forms, Latin accents, verse numbers, punctuation, spacing.
    """
    for text in texts:
        folded = fold(text)
        if folded:
            return folded[:SIGNATURE_LENGTH]
    return ''


def candidates_for(qasida, threshold=FUZZY_THRESHOLD, above_pk=None):
    """
    Works that read like the same poem as this one, closest first.

    Yields (other, score, matched_on). The score is how alike the whole texts
    are, not the openings: the opening nominates candidates and the text
    decides. With `above_pk`, only works with a higher id are considered, so a
    full scan meets each pair once.

    The nomination is the `%` operator, which the trigram index on the
    signature can answer. Filtering on the similarity score itself, as this
    used to, cannot use the index: every work was compared with every other,
    and the nightly scan grew with the square of the library.
    """
    from .models import DuplicateLink, Qasida

    signature = qasida.dedup_signature
    if not signature:
        return []

    loose = min(threshold, CANDIDATE_THRESHOLD)
    others = (Qasida.objects
              .exclude(pk=qasida.pk)
              .exclude(dedup_signature='')
              .filter(dedup_signature__trigram_similar=signature)
              .annotate(score=TrigramSimilarity('dedup_signature', signature))
              .filter(score__gte=loose)
              .only('pk', 'dedup_signature', 'lyrics', 'transliteration')
              .order_by('-score'))
    if above_pk is not None:
        others = others.filter(pk__gt=above_pk)
    others = others[:CANDIDATE_LIMIT]

    with transaction.atomic():
        # `%` matches at pg_trgm's own threshold, set for this transaction
        # only so nothing else on the connection is affected.
        with connection.cursor() as cursor:
            cursor.execute(
                f'SET LOCAL pg_trgm.similarity_threshold = {float(loose):.4f}')
        rows = list(others)

    found = []
    for other in rows:
        score = compare_works(qasida, other)
        if score is None:
            # No kind of text in common to read in full (one holds only the
            # original, the other only a transliteration), so the openings are
            # all there is. They cannot prove the texts identical.
            score = min(round(other.score, 2), 0.99)
        if score < threshold:
            continue
        found.append((other, score,
                      DuplicateLink.MATCH_OPENING if other.dedup_signature == signature
                      else DuplicateLink.MATCH_FUZZY))
    found.sort(key=lambda item: -item[1])
    return found


def record_duplicates(qasida, threshold=FUZZY_THRESHOLD, above_pk=None):
    """
    Link this work to anything that looks like the same poem.

    Returns the number of new links. A pair already ruled on is left alone:
    re-running the scan must not reopen a question an editor has answered.
    """
    from .models import DuplicateLink

    created_count = 0
    for other, score, matched_on in candidates_for(qasida, threshold, above_pk):
        first, second = sorted((qasida, other), key=lambda work: work.pk)
        link, created = DuplicateLink.objects.get_or_create(
            first=first, second=second,
            defaults={'score': score, 'matched_on': matched_on},
        )
        if created:
            created_count += 1
        elif link.state == DuplicateLink.STATE_PENDING and link.score != score:
            link.score = score
            link.matched_on = matched_on
            link.save(update_fields=['score', 'matched_on'])
    return created_count


def recheck_pending(threshold=FUZZY_THRESHOLD):
    """
    Read every pair still waiting on a ruling in full, and correct the queue.

    Pairs filed before the whole text was compared carry a score taken from
    the opening alone, so a pair of different poems on one formula reads 100%.
    Each waiting pair is scored again; one that no longer looks like a
    duplicate is withdrawn, since nobody has ruled on it and a later scan
    files it again if the text ever says otherwise. A pair an editor has
    ruled on is never touched. Returns (rescored, withdrawn).
    """
    from .models import DuplicateLink

    rescored = withdrawn = 0
    waiting = (DuplicateLink.objects.filter(state=DuplicateLink.STATE_PENDING)
               .select_related('first', 'second'))
    for link in waiting.iterator():
        score = compare_works(link.first, link.second)
        if score is None:
            continue
        if score < threshold:
            link.delete()
            withdrawn += 1
        elif score != link.score:
            link.score = score
            link.save(update_fields=['score'])
            rescored += 1
    return rescored, withdrawn


def scan(queryset=None, threshold=FUZZY_THRESHOLD):
    """Look for duplicates across a set of works. Returns links created."""
    from .models import Qasida

    # Across the whole library each pair is looked up from its lower id only;
    # over a subset, a partner outside it may have the lower id, so every
    # direction is kept.
    whole_library = queryset is None
    if whole_library:
        queryset = Qasida.objects.all()
    created_count = 0
    works = queryset.exclude(dedup_signature='').only(
        'pk', 'dedup_signature', 'lyrics', 'transliteration')
    for qasida in works.iterator():
        created_count += record_duplicates(
            qasida, threshold, above_pk=qasida.pk if whole_library else None)
    return created_count
