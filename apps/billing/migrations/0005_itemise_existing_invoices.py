"""Give every invoice made before itemised bills its lines, keeping its total unchanged."""

from decimal import ROUND_HALF_UP, Decimal

from django.db import migrations
from django.utils import timezone

CENT = Decimal("0.01")
SERVICE_FEE = Decimal("45.00")
TAX_RATE = Decimal("0.12")


def money(value):
    return Decimal(value or 0).quantize(CENT, rounding=ROUND_HALF_UP)


def itemise(apps, schema_editor):
    Invoice = apps.get_model("billing", "Invoice")
    InvoiceLine = apps.get_model("billing", "InvoiceLine")
    RoomReservation = apps.get_model("reservations", "RoomReservation")

    for invoice in Invoice.objects.select_related("reservation").filter(lines__isnull=True):
        resv = invoice.reservation
        arrival = timezone.localdate(resv.check_in)
        nights = max(1, (timezone.localdate(resv.check_out) - arrival).days)
        lines, subtotal = [], Decimal("0")
        for link in RoomReservation.objects.filter(resv=resv).select_related("room__room_type"):
            room = link.room
            rate = money(room.price_per_night or (room.room_type.price_per_night if room.room_type_id else 0))
            subtotal += rate * nights
            lines.append(InvoiceLine(
                invoice=invoice, kind="room", description=f"Room {room.room_number} · {nights} night{'s' if nights != 1 else ''}",
                quantity=nights, unit_price=rate, amount=money(rate * nights), service_date=arrival, nights=nights,
            ))
        if lines:
            tax = money((subtotal + SERVICE_FEE) * TAX_RATE)
            lines.append(InvoiceLine(invoice=invoice, kind="service_fee", description="Booking service fee",
                                     quantity=1, unit_price=SERVICE_FEE, amount=SERVICE_FEE, service_date=arrival))
            lines.append(InvoiceLine(invoice=invoice, kind="tax", description="VAT (12%)",
                                     quantity=1, unit_price=tax, amount=tax, service_date=arrival))
        difference = money(invoice.total_amount) - sum((line.amount for line in lines), Decimal("0"))
        if difference:
            lines.append(InvoiceLine(invoice=invoice, kind="adjustment", description="Balance carried from the original bill",
                                     quantity=1, unit_price=difference, amount=difference, service_date=arrival))
        InvoiceLine.objects.bulk_create(lines)


class Migration(migrations.Migration):

    dependencies = [
        ("billing", "0004_payment_note_payment_recorded_by_expense_invoiceline"),
        ("reservations", "0003_earlydeparture_roommove"),
        ("rooms", "0004_reserved_rooms_use_date_availability"),
    ]

    operations = [migrations.RunPython(itemise, migrations.RunPython.noop)]
