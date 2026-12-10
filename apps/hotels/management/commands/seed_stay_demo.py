"""
Demo data for the in-stay and finance features (safe to re-run).

    python manage.py seed_stay_demo                 # menus + 6 months of expenses
    python manage.py seed_stay_demo --checkin-demo-guest

* A room-service menu for every hotel that has none.
* Monthly running costs per hotel for the last six months (electricity,
  water, wages, supplies...), tagged DEMO-… so re-running never duplicates.
* With --checkin-demo-guest: the shared demo guest (ensure_demo_guest) is
  booked into a free, clean room at the first hotel for three nights from
  today, paid in cash and checked in, so the guest stay page has a stay.
"""

from datetime import timedelta
from decimal import Decimal

from django.core.management.base import BaseCommand
from django.db import transaction
from django.utils import timezone

from apps.billing import ledger, reports
from apps.billing.models import Expense, Invoice, Payment
from apps.guests.models import Guest
from apps.hotels.models import Hotel
from apps.reservations.booking import availability, payments
from apps.reservations.booking.dates import Stay, parse_moment
from apps.reservations.models import Reservation, RoomReservation
from apps.rooms.models import Room
from apps.services.models import Service

MENU = [
    ("Food", "Continental breakfast in room", "85.00"),
    ("Food", "Jollof rice & grilled chicken", "120.00"),
    ("Food", "Club sandwich & fries", "95.00"),
    ("Food", "Fresh fruit platter", "60.00"),
    ("Drinks", "Bottled water (1.5 L)", "15.00"),
    ("Drinks", "Fresh pineapple juice", "35.00"),
    ("Drinks", "Bottle of house wine", "280.00"),
    ("Laundry", "Laundry — shirt or blouse", "25.00"),
    ("Laundry", "Laundry — suit (dry clean)", "90.00"),
    ("Transport", "Airport transfer", "250.00"),
    ("Comfort", "Extra towels & toiletries", "0.00"),
]

# (category, vendor, base monthly amount, description)
# Sized for the small demo hotels (a handful of rooms and bookings).
COSTS = [
    ("electricity", "ECG", "1450", "Electricity — prepaid units"),
    ("water", "Ghana Water Ltd", "320", "Water bill"),
    ("gas_fuel", "GOIL", "380", "Generator diesel"),
    ("internet", "Vodafone Business", "450", "Fibre internet & phones"),
    ("salaries", "Payroll", "4800", "Staff salaries & wages"),
    ("food_beverage", "Makola suppliers", "900", "Kitchen & bar supplies"),
    ("housekeeping", "CleanPro Ghana", "350", "Laundry & cleaning supplies"),
    ("maintenance", "Various", "400", "Repairs & maintenance"),
    ("marketing", "Booking partners", "250", "Commissions & adverts"),
    ("bank_fees", "Paystack / bank", "60", "Payment processing fees"),
]
# A gentle seasonal swing so the charts aren't flat.
SWING = [Decimal(x) for x in ("0.92", "1.00", "1.06", "0.97", "1.10", "1.04")]


class Command(BaseCommand):
    help = "Room-service menus, six months of expenses and (optionally) a checked-in demo guest."

    def add_arguments(self, parser):
        parser.add_argument("--checkin-demo-guest", action="store_true")

    def handle(self, *args, checkin_demo_guest=False, **options):
        hotels = list(Hotel.objects.order_by("pk"))
        for hotel in hotels:
            if not Service.objects.filter(hotel=hotel).exists():
                Service.objects.bulk_create([Service(hotel=hotel, category=c, service_name=n, price=p) for c, n, p in MENU])
                self.stdout.write(f"Menu added for {hotel.hotel_name}")
            self._expenses(hotel)
        if checkin_demo_guest and hotels:
            self._check_in_demo_guest(hotels[0])
        self.stdout.write(self.style.SUCCESS("Done."))

    def _expenses(self, hotel):
        today = timezone.localdate()
        scale = Decimal("0.6") + Decimal(hotel.pk % 4) / 10  # smaller and bigger hotels
        made = 0
        for i in range(6):
            month = reports.add_months(reports.month_start(today), -i)
            for category, vendor, base, description in COSTS:
                reference = f"DEMO-{month:%Y-%m}-{category}"
                amount = ledger.money(Decimal(base) * scale * SWING[(month.month + hotel.pk) % len(SWING)])
                bill_day = min(month + timedelta(days=4 + (len(category) % 20)), today)
                _, created = Expense.objects.update_or_create(
                    hotel=hotel, reference=reference,
                    defaults={"category": category, "vendor": vendor, "amount": amount, "expense_date": bill_day,
                              "description": f"{description}, {month:%B %Y}"},
                )
                made += created
        if made:
            self.stdout.write(f"{made} expenses added for {hotel.hotel_name}")

    @transaction.atomic
    def _check_in_demo_guest(self, hotel):
        guest = Guest.objects.filter(guest_email__iexact="demo.guest@stayhub.test").first()
        if guest is None:
            self.stderr.write("Run `manage.py ensure_demo_guest` first.")
            return
        if Reservation.objects.filter(guest=guest, status=Reservation.ReservationStatus.CHECKED_IN).exists():
            self.stdout.write("Demo guest is already checked in.")
            return
        today = timezone.localdate()
        stay = Stay(parse_moment(f"{today}T14:00"), parse_moment(f"{today + timedelta(days=3)}T11:00"))
        room = (availability.free_rooms(Room.objects.filter(hotel=hotel), stay)
                .filter(housekeeping_status__in=(Room.HousekeepingStatus.CLEAN, Room.HousekeepingStatus.INSPECTED))
                .exclude(status=Room.RoomStatus.OCCUPIED).order_by("-price_per_night").first())
        if room is None:
            self.stderr.write(f"No free, clean room at {hotel.hotel_name} for the demo guest.")
            return
        resv = Reservation.objects.create(guest=guest, hotel=hotel, check_in=stay.check_in, check_out=stay.check_out,
                                          status=Reservation.ReservationStatus.PENDING)
        RoomReservation.objects.create(resv=resv, room=room)
        invoice = Invoice.objects.create(hotel=hotel, reservation=resv, total_amount=0)
        ledger.open_folio(invoice, [room], stay)
        payments.apply_payment(invoice.pk, invoice.total_amount, Payment.PaymentMethod.CASH, note="Demo stay")
        resv.refresh_from_db()
        resv.status = Reservation.ReservationStatus.CHECKED_IN
        resv.actual_check_in = timezone.now()
        resv.save(update_fields=["status", "actual_check_in"])
        room.status, room.reservation = Room.RoomStatus.OCCUPIED, resv
        room.housekeeping_status = Room.HousekeepingStatus.OUT_OF_SERVICE
        room.save(update_fields=["status", "reservation", "housekeeping_status"])
        self.stdout.write(f"Demo guest checked in to room {room.room_number} at {hotel.hotel_name} (reservation {resv.reference}).")
