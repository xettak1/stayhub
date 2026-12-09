from django.core.management.base import BaseCommand

from apps.rooms.models import Room

R = "frontend/rooms/"
I = "frontend/img/"

# Sample photos (already in frontend/static) grouped by the room type they suit.
PHOTOS_BY_TYPE = {
    "standard room": [R + "photo_9_2026-08-05_07-00-29.jpg", R + "photo_10_2026-08-05_07-00-29.jpg",
                      R + "photo_12_2026-08-05_07-00-29.jpg", R + "photo_2_2026-08-05_07-00-29.jpg"],
    "deluxe room": [R + "photo_1_2026-08-05_07-00-29.jpg", R + "photo_11_2026-08-05_07-00-29.jpg",
                    R + "photo_8_2026-08-05_07-00-29.jpg", I + "0958f6955f4703f8ee177b4f3d3be348.jpg"],
    "ocean view suite": [I + "1749e21bb3d356f3e4f48c61995c6e08.jpg", I + "6bb1290260fb0c9e18be06ade37bf273.jpg"],
    "executive suite": [R + "photo_3_2026-08-05_07-00-29.jpg", I + "444178f5be487edacbe9534e2c02eb51.jpg"],
    "mansion suite": [R + "photo_4_2026-08-05_07-00-29.jpg", I + "444178f5be487edacbe9534e2c02eb51.jpg"],
    "penthouse suite": [R + "photo_7_2026-08-05_07-00-29.jpg", R + "photo_4_2026-08-05_07-00-29.jpg"],
    "beach villa": [R + "photo_5_2026-08-05_07-00-29.jpg", I + "6bb1290260fb0c9e18be06ade37bf273.jpg"],
    "garden cabin": [R + "photo_6_2026-08-05_07-00-29.jpg", R + "photo_5_2026-08-05_07-00-29.jpg"],
}
ALL_PHOTOS = sorted({p for photos in PHOTOS_BY_TYPE.values() for p in photos})


class Command(BaseCommand):
    help = (
        "Give every room a sample photo that suits its room type, rotating through "
        "the photos so rooms of the same type differ. Rooms that already have an "
        "image are skipped unless --overwrite is given."
    )

    def add_arguments(self, parser):
        parser.add_argument("--overwrite", action="store_true", help="Replace images already set on rooms.")

    def handle(self, *args, overwrite=False, **options):
        updated = skipped = 0
        seen_per_type = {}
        for room in Room.objects.select_related("room_type").order_by("hotel_id", "room_number"):
            type_name = (room.room_type.type_name if room.room_type else "").strip().lower()
            photos = PHOTOS_BY_TYPE.get(type_name, ALL_PHOTOS)
            index = seen_per_type.get(type_name, 0)
            seen_per_type[type_name] = index + 1
            if room.image and not overwrite:
                skipped += 1
                continue
            room.image = photos[index % len(photos)]
            room.save(update_fields=["image"])
            updated += 1
        self.stdout.write(self.style.SUCCESS(f"Done. Updated: {updated}, Skipped (already had an image): {skipped}"))
