from django.db import migrations, models


class Migration(migrations.Migration):

    dependencies = [
        ('core', '0032_dedup_roman'),
    ]

    operations = [
        migrations.AddField(
            model_name='readerprofile',
            name='google_sub',
            field=models.CharField(
                blank=True, default=None, editable=False, max_length=64, null=True,
                unique=True,
                help_text="Google's id for the person who signs in to this account with Google."),
        ),
    ]
