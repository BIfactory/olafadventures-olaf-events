"""Event: volitelný typ akce (C8).

Pouze přidává sloupec s výchozí prázdnou hodnotou („Neurčeno“);
stávající akce se nekategorizují. Vratná (RemoveField).
"""
from django.db import migrations, models


class Migration(migrations.Migration):
    dependencies = [
        ("events", "0045_eventlink_visibility"),
    ]

    operations = [
        migrations.AddField(
            model_name="event",
            name="event_type",
            field=models.CharField(
                blank=True,
                choices=[
                    ("trip", "Výlet / túra"),
                    ("training", "Společný trénink / výběh"),
                    ("trek", "Vícedenní trek / expedice"),
                    ("camp", "Pobyt / kemp"),
                    ("course", "Kurz / workshop"),
                    ("race", "Závod"),
                    ("other", "Jiné"),
                ],
                default="",
                help_text="Typ akce; prázdné = Neurčeno.",
                max_length=20,
            ),
        ),
    ]
