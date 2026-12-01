"""A second opening for duplicate matching: the Roman-script one.

Additive. Matching nominated candidates from one opening per work, in whichever
script came first, so a copy whose Roman text sits in the lyrics field never
met copies holding the same poem in Urdu with a transliteration. The new column
holds the Roman opening, wherever a work keeps it. It starts blank and is filled
by `find_duplicates --rebuild-signatures`; nothing stored is altered.
"""

import django.contrib.postgres.indexes
from django.db import migrations, models


class Migration(migrations.Migration):

    dependencies = [
        ('core', '0031_deletedsource'),
    ]

    operations = [
        migrations.AddField(
            model_name='qasida',
            name='dedup_roman',
            field=models.TextField(blank=True, editable=False),
        ),
        migrations.AddIndex(
            model_name='qasida',
            index=django.contrib.postgres.indexes.GinIndex(
                fields=['dedup_roman'], name='qasida_dedup_roman_trgm',
                opclasses=['gin_trgm_ops']),
        ),
    ]
