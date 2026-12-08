"""Rooms are no longer flagged RESERVED when booked.

Availability for a stay is now decided by overlapping reservations
(apps/rooms/availability.py), so a booking weeks away must not mark the
room unavailable today. Rooms left RESERVED by the old flow go back to
AVAILABLE; their reservations still block the booked dates.
"""

from django.db import migrations


def release_reserved_flags(apps, schema_editor):
    Room = apps.get_model("rooms", "Room")
    Room.objects.filter(status="RESERVED").update(status="AVAILABLE", reservation=None)


class Migration(migrations.Migration):

    dependencies = [
        ("rooms", "0003_room_image"),
        ("reservations", "0002_reservation_hotel"),
    ]

    operations = [
        migrations.RunPython(release_reserved_flags, migrations.RunPython.noop),
    ]
