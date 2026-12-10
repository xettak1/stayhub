from pathlib import Path

from django.conf import settings
from django.core.management.base import BaseCommand

from apps.common.images import make_variants

FOLDERS = ("frontend/static/frontend/img", "frontend/static/frontend/rooms")


class Command(BaseCommand):
    help = "Make small WebP copies (640px and 1280px wide) of the site's photos, for slow connections."

    def add_arguments(self, parser):
        parser.add_argument("--overwrite", action="store_true", help="Remake copies that already exist.")

    def handle(self, *args, overwrite=False, **options):
        before = after = 0
        for folder in FOLDERS:
            for source in sorted(Path(settings.BASE_DIR, folder).glob("*")):
                if source.suffix.lower() not in (".jpg", ".jpeg", ".png") :
                    continue
                written = make_variants(source, overwrite=overwrite)
                small = source.with_name(f"{source.stem}-640.webp")
                before += source.stat().st_size
                after += small.stat().st_size if small.exists() else source.stat().st_size
                for path in written:
                    self.stdout.write(f"  {path.relative_to(settings.BASE_DIR)} ({path.stat().st_size // 1024} KB)")
        self.stdout.write(self.style.SUCCESS(
            f"Phone-size photos: {after // 1024} KB in total instead of {before // 1024} KB."))
