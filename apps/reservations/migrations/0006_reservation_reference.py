"""Give every reservation a booking reference (SH-XXXX-XXXX) and make it required and unique."""

import secrets

from django.db import migrations, models

ALPHABET = "23456789ABCDEFGHJKMNPQRSTVWXYZ"


def fill_references(apps, schema_editor):
    Reservation = apps.get_model("reservations", "Reservation")
    used = set(Reservation.objects.exclude(reference=None).exclude(reference="").values_list("reference", flat=True))
    pending = []
    for reservation in Reservation.objects.filter(models.Q(reference=None) | models.Q(reference="")).only("pk"):
        while True:
            code = "".join(secrets.choice(ALPHABET) for _ in range(8))
            reference = f"SH-{code[:4]}-{code[4:]}"
            if reference not in used:
                used.add(reference)
                break
        reservation.reference = reference
        pending.append(reservation)
    Reservation.objects.bulk_update(pending, ["reference"], batch_size=500)


class Migration(migrations.Migration):

    dependencies = [
        ("reservations", "0005_early_departure_retake"),
    ]

    operations = [
        migrations.AddField(
            model_name="reservation",
            name="reference",
            field=models.CharField(max_length=12, null=True, editable=False),
        ),
        migrations.RunPython(fill_references, migrations.RunPython.noop),
        migrations.AlterField(
            model_name="reservation",
            name="reference",
            field=models.CharField(max_length=12, unique=True, editable=False),
        ),
    ]
