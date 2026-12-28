"""EventLink: tři úrovně viditelnosti (interní / pro účastníky / veřejný).

Stávající odkazy si zachovají význam: is_public=True → public,
is_public=False → internal. `is_public` zůstává jako odvozený sloupec.
"""
from django.db import migrations, models


def forwards(apps, schema_editor):
    EventLink = apps.get_model("events", "EventLink")
    EventLink.objects.filter(is_public=True).update(visibility="public")
    EventLink.objects.filter(is_public=False).update(visibility="internal")


def backwards(apps, schema_editor):
    # Zpět do dvou úrovní: „pro účastníky" nesmí zveřejnit → interní.
    EventLink = apps.get_model("events", "EventLink")
    EventLink.objects.filter(visibility="public").update(is_public=True)
    EventLink.objects.exclude(visibility="public").update(is_public=False)


class Migration(migrations.Migration):

    dependencies = [
        ("events", "0044_eventfeedback_reference_fields"),
    ]

    operations = [
        migrations.AddField(
            model_name="eventlink",
            name="visibility",
            field=models.CharField(
                choices=[
                    ("internal", "Interní"),
                    ("participants", "Pro účastníky"),
                    ("public", "Veřejný"),
                ],
                db_index=True,
                default="internal",
                max_length=20,
            ),
        ),
        migrations.AlterField(
            model_name="eventlink",
            name="is_public",
            field=models.BooleanField(
                db_index=True,
                default=False,
                help_text="Odvozeno z visibility (== public). Nezapisovat přímo.",
            ),
        ),
        migrations.RunPython(forwards, backwards),
    ]
