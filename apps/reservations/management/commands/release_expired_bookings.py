from django.core.management.base import BaseCommand

from apps.reservations.booking.availability import hold_minutes
from apps.reservations.booking.lifecycle import expire_unpaid_holds


class Command(BaseCommand):
    help = "Cancel pending reservations that were never paid within BOOKING_HOLD_MINUTES and void their invoices."

    def handle(self, *args, **options):
        count = expire_unpaid_holds()
        self.stdout.write(self.style.SUCCESS(
            f"Cancelled {count} unpaid reservation(s) older than {hold_minutes()} minutes."
        ))
