import os
import re

from django.conf import settings
from django.core.management.base import BaseCommand

from apps.rooms.models import Room


IMAGE_EXTENSIONS = (".jpg", ".jpeg", ".png", ".webp", ".svg")
ROOM_ID_PATTERNS = (re.compile(r"photo_(\d+)_"), re.compile(r"room_(\d+)"))


class Command(BaseCommand):
    help = (
        "Set Room.image from files in frontend/static/frontend/rooms/. "
        "File names must contain the room id, e.g. photo_12_front.jpg or room_12.png. "
        "Rooms that already have an image are skipped unless --overwrite is given."
    )

    def add_arguments(self, parser):
        parser.add_argument("--overwrite", action="store_true", help="Replace images already set on rooms.")

    def handle(self, *args, overwrite=False, **options):
        static_dir = os.path.join(settings.BASE_DIR, "frontend", "static", "frontend", "rooms")
        if not os.path.isdir(static_dir):
            self.stderr.write(f"Rooms static directory not found: {static_dir}")
            return

        updated = skipped = 0
        for fname in sorted(os.listdir(static_dir)):
            if fname.startswith(".") or not fname.lower().endswith(IMAGE_EXTENSIONS):
                continue
            match = next((m for m in (p.match(fname) for p in ROOM_ID_PATTERNS) if m), None)
            if match is None:
                self.stdout.write(f"Skipping file without room id in name: {fname}")
                skipped += 1
                continue

            room = Room.objects.filter(pk=int(match.group(1))).first()
            if room is None:
                self.stdout.write(f"No room with id={match.group(1)} for {fname}; skipping")
                skipped += 1
                continue
            if room.image and not overwrite:
                self.stdout.write(f"Room {room.pk} already has an image; skipping {fname}")
                skipped += 1
                continue

            room.image = f"frontend/rooms/{fname}"
            room.save(update_fields=["image"])
            self.stdout.write(f"Room {room.pk} ({room.room_number}) image set to {fname}")
            updated += 1

        self.stdout.write(self.style.SUCCESS(f"Done. Updated: {updated}, Skipped: {skipped}"))
