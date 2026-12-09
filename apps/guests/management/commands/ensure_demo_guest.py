"""Create (or reset) the shared demo guest account shown on the sign-in page."""

from django.conf import settings
from django.core.management.base import BaseCommand

from apps.guests.models import Guest


class Command(BaseCommand):
    help = "Create or reset the demo guest account (DEMO_GUEST_EMAIL / DEMO_GUEST_PASSWORD)."

    def handle(self, *args, **options):
        email = settings.DEMO_GUEST_EMAIL
        guest, created = Guest.objects.get_or_create(
            guest_email=email,
            defaults={"guest_name": "Demo Guest", "guest_phone": "+233200000000", "nationality": "Ghana"},
        )
        guest.guest_name = guest.guest_name or "Demo Guest"
        guest.is_active = True
        guest.set_password(settings.DEMO_GUEST_PASSWORD)
        guest.save()
        verb = "Created" if created else "Reset"
        self.stdout.write(self.style.SUCCESS(f"{verb} demo guest {email}"))
        if not settings.DEMO_GUEST_ENABLED:
            self.stdout.write("DEMO_GUEST_ENABLED is off, so the sign-in page will not show it.")
