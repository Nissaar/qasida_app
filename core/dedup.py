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

import time

from django.contrib.postgres.search import TrigramSimilarity
from django.db import connection, transaction
from django.db.models import Q
from django.db.models.functions import Greatest

from .dedup_compare import (Frequency, compare_works, fold, latin_part,
                            opening_similarity)

# How much of the opening to keep. Long enough that two poems sharing a
# formulaic first line are still told apart, short enough that a source
# carrying extra closing stanzas matches one that stops earlier.
SIGNATURE_LENGTH = 240

# Below this, two whole texts are merely drawing on the same devotional
# vocabulary, which nearly everything here does. Chosen on 42 real pairs read
# by eye, with page furniture set aside and a minimum of shared text required
# (see dedup_compare): every genuine copy scored 0.2 or more, and sampled
# copies below 0.2 were still genuine, so it sits a little lower. Copies
# differing mostly in Roman spelling are the ones near it. Related poems that
# quote the same couplets can pass too, for an editor to rule on.
FUZZY_THRESHOLD = 0.15

# When two works share no alphabet to read in full, the openings alone have to
# be this alike.
OPENING_ONLY_THRESHOLD = 0.55

# How alike two openings must be for the pair to be read in full. The opening
# only nominates and the whole text decides, so this is not the threshold; but
# lower than 0.4 the trigram index reads many times as much for every work.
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


# The library's text frequencies take about half a minute to build, so one pass
# builds them once, and a ruling made in the admin reuses a recent table.
FREQUENCY_MAX_AGE = 3600
_frequency_cache = (0.0, None)


def library_frequency(fresh=False):
    """
    How common each run of text is across the works on offer.

    Rebuilt for every whole-library pass; a ruling's quick refresh reuses a
    table up to an hour old, since what is common to many works does not move
    from one ruling to the next.
    """
    global _frequency_cache
    from .models import Qasida

    built_at, table = _frequency_cache
    if fresh or table is None or time.monotonic() - built_at > FREQUENCY_MAX_AGE:
        works = (Qasida.objects.exclude(replaced_by__isnull=False)
                 .exclude(review_state=Qasida.REVIEW_REJECTED)
                 .only('lyrics', 'transliteration'))
        table = Frequency.of(works.iterator())
        _frequency_cache = (time.monotonic(), table)
    return table


def build_roman_signature(*texts):
    """
    The opening of the work's Roman-script text, wherever it is kept.

    Some sources store the Roman text as the lyrics and others as the
    transliteration, and a field can hold a Latin heading above an Arabic poem,
    so the Latin words of every text are looked at and the fullest taken.
    Empty for a work with no Roman text. It nominates candidates alongside the
    main signature: a Roman copy and an Urdu one share no letters, but the Urdu
    one's transliteration reads like the Roman copy.
    """
    return latin_part(*texts)[:SIGNATURE_LENGTH]


def candidates_for(qasida, threshold=FUZZY_THRESHOLD, above_pk=None, frequency=None):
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

    if frequency is None:
        frequency = library_frequency()
    loose = CANDIDATE_THRESHOLD
    roman = getattr(qasida, 'dedup_roman', '')

    with transaction.atomic():
        # `%` matches at pg_trgm's own threshold, set for this transaction
        # only so nothing else on the connection is affected.
        with connection.cursor() as cursor:
            cursor.execute(
                f'SET LOCAL pg_trgm.similarity_threshold = {float(loose):.4f}')
        # Nominated by either opening: the work's own against other works' own,
        # or its Roman one against theirs (so a Roman copy meets an Urdu copy
        # that carries a transliteration). Each is a lookup of its own, because
        # the two joined by OR make the planner read every row instead of using
        # the trigram indexes, and the scan then grew with the square of the
        # library.
        nominated = set(Qasida.objects
                        .filter(dedup_signature__trigram_similar=signature)
                        .values_list('pk', flat=True))
        if roman:
            nominated.update(Qasida.objects
                             .filter(dedup_roman__trigram_similar=roman)
                             .values_list('pk', flat=True))
    nominated.discard(qasida.pk)
    if not nominated:
        return []

    similarity = TrigramSimilarity('dedup_signature', signature)
    if roman:
        similarity = Greatest(similarity, TrigramSimilarity('dedup_roman', roman))
    others = (Qasida.objects
              .filter(pk__in=nominated)
              .exclude(dedup_signature='')
              .exclude(replaced_by__isnull=False)
              .exclude(review_state=Qasida.REVIEW_REJECTED)
              .annotate(score=similarity)
              .filter(score__gte=loose)
              .only('pk', 'dedup_signature', 'lyrics', 'transliteration')
              .order_by('-score'))
    if above_pk is not None:
        others = others.filter(pk__gt=above_pk)
    rows = list(others[:CANDIDATE_LIMIT])

    found = []
    for other in rows:
        score = compare_works(qasida, other, frequency)
        if score is None:
            # No kind of text in common to read in full (one holds only the
            # original, the other only a transliteration), so the openings are
            # all there is. They cannot prove the texts identical, and are a
            # weaker witness than the whole text, so they must be closer.
            score = min(round(other.score, 2), 0.99)
            if score < max(threshold, OPENING_ONLY_THRESHOLD):
                continue
        if score < threshold:
            continue
        found.append((other, score,
                      DuplicateLink.MATCH_OPENING if other.dedup_signature == signature
                      else DuplicateLink.MATCH_FUZZY))
    found.sort(key=lambda item: -item[1])
    return found


def record_duplicates(qasida, threshold=FUZZY_THRESHOLD, above_pk=None, frequency=None):
    """
    Link this work to anything that looks like the same poem.

    Returns the number of new links. A pair already ruled on is left alone:
    re-running the scan must not reopen a question an editor has answered.
    """
    from .models import DuplicateLink

    created_count = 0
    for other, score, matched_on in candidates_for(qasida, threshold, above_pk, frequency):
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


def _out_of_play():
    """Pairs with a copy that is no longer on offer: hidden by a ruling, or rejected."""
    from .models import Qasida

    return (Q(first__replaced_by__isnull=False) | Q(second__replaced_by__isnull=False)
            | Q(first__review_state=Qasida.REVIEW_REJECTED)
            | Q(second__review_state=Qasida.REVIEW_REJECTED))


def withdraw_hidden():
    """
    Drop waiting pairs that involve a copy which is hidden or rejected.

    Once an editor keeps one of five copies, the other four are hidden, and
    every waiting pair that still names one of them is a question about
    something that no longer exists. Pairs already ruled on are history and
    stay. Returns how many were withdrawn.
    """
    from .models import DuplicateLink

    stale = DuplicateLink.objects.filter(
        state=DuplicateLink.STATE_PENDING).filter(_out_of_play())
    count = stale.count()
    stale.delete()
    return count


def _rescore(links, threshold, frequency):
    """Read each waiting pair in full. Returns (rescored, withdrawn)."""
    rescored = withdrawn = 0
    for link in links:
        score = compare_works(link.first, link.second, frequency)
        required = threshold
        if score is None:
            # Nothing in common to read in full, so the openings are all there
            # is - held to the same stricter bar as when a pair is found.
            score = min(round(opening_similarity(link.first.dedup_signature,
                                                 link.second.dedup_signature), 2), 0.99)
            required = max(threshold, OPENING_ONLY_THRESHOLD)
        if score < required:
            link.delete()
            withdrawn += 1
        elif score != link.score:
            link.score = score
            link.save(update_fields=['score'])
            rescored += 1
    return rescored, withdrawn


def recheck_pending(threshold=FUZZY_THRESHOLD, frequency=None):
    """
    Read every pair still waiting on a ruling in full, and correct the queue.

    Pairs filed before the whole text was compared carry a score taken from
    the opening alone, so a pair of different poems on one formula reads 100%.
    Each waiting pair is scored again; one that no longer looks like a
    duplicate is withdrawn, since nobody has ruled on it and a later scan
    files it again if the text ever says otherwise. So is one naming a copy
    that has since been hidden. A pair an editor has ruled on is never
    touched. Returns (rescored, withdrawn).
    """
    from .models import DuplicateLink

    if frequency is None:
        frequency = library_frequency(fresh=True)
    withdrawn = withdraw_hidden()
    waiting = (DuplicateLink.objects.filter(state=DuplicateLink.STATE_PENDING)
               .select_related('first', 'second'))
    rescored, dropped = _rescore(waiting.iterator(), threshold, frequency)
    return rescored, withdrawn + dropped


def refresh_work(work, threshold=FUZZY_THRESHOLD):
    """
    Bring one work's pairs up to date with what exists now.

    Used right after a ruling: the copies it hid are no longer in play, so
    pairs naming them go, this work's remaining pairs are read again, and it
    is compared with everything still on offer, which may turn up a copy that
    was only ever similar to the one just hidden. Cheap enough to run while
    the editor waits. Returns (rescored, withdrawn, filed).
    """
    from .models import DuplicateLink

    withdrawn = withdraw_hidden()
    mine = (DuplicateLink.objects.filter(state=DuplicateLink.STATE_PENDING)
            .filter(Q(first=work) | Q(second=work)).select_related('first', 'second'))
    frequency = library_frequency()
    rescored, dropped = _rescore(list(mine), threshold, frequency)
    filed = record_duplicates(work, threshold, frequency=frequency)
    return rescored, withdrawn + dropped, filed


def refresh(threshold=FUZZY_THRESHOLD):
    """
    The whole library again: the waiting queue corrected, then a fresh scan.

    Only what exists is compared (hidden and rejected copies are left out),
    and no ruling is touched. Returns (rescored, withdrawn, filed).
    """
    frequency = library_frequency(fresh=True)
    rescored, withdrawn = recheck_pending(threshold, frequency)
    return rescored, withdrawn, scan(threshold=threshold, frequency=frequency)


def scan(queryset=None, threshold=FUZZY_THRESHOLD, frequency=None):
    """Look for duplicates across a set of works. Returns links created."""
    from .models import Qasida

    # Across the whole library each pair is looked up from its lower id only;
    # over a subset, a partner outside it may have the lower id, so every
    # direction is kept.
    whole_library = queryset is None
    if whole_library:
        queryset = Qasida.objects.all()
    # A copy an editor has hidden, or rejected, is not offered a partner.
    queryset = (queryset.exclude(replaced_by__isnull=False)
                .exclude(review_state=Qasida.REVIEW_REJECTED))
    if frequency is None:
        frequency = library_frequency(fresh=True)
    created_count = 0
    works = queryset.exclude(dedup_signature='').only(
        'pk', 'dedup_signature', 'dedup_roman', 'lyrics', 'transliteration')
    for qasida in works.iterator():
        created_count += record_duplicates(
            qasida, threshold, above_pk=qasida.pk if whole_library else None,
            frequency=frequency)
    return created_count
