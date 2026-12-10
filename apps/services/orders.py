"""
Room service during a stay.

A checked-in guest orders from their hotel's service menu. The order is
charged straight to their bill (plus VAT), the way hotels "charge it to the
room", and is settled with everything else before check-out. The front desk
moves the order along (in progress → delivered). Cancelling an order that
was not delivered credits the charge back.
"""

from django.db import transaction
from django.utils import timezone

from apps.billing import ledger
from apps.billing.models import Invoice, InvoiceLine
from apps.common.roles import staff_or_none
from apps.notifications.alerts import notify_hotel
from apps.reservations.booking.errors import BookingError
from apps.reservations.models import Reservation

from .models import Service, ServiceRequest

R = ServiceRequest.RequestStatus
NEXT_STATUSES = {
    R.PENDING: (R.IN_PROGRESS, R.COMPLETED, R.CANCELLED),
    R.IN_PROGRESS: (R.COMPLETED, R.CANCELLED),
}
MAX_QUANTITY = 20


def menu(hotel_id):
    return Service.objects.filter(hotel_id=hotel_id).order_by("category", "service_name")


def place_order(reservation, service, quantity=1, note=""):
    if reservation.status != Reservation.ReservationStatus.CHECKED_IN:
        raise BookingError("Room service is available once you have checked in.")
    if service.hotel_id != reservation.hotel_id:
        raise BookingError("That item is not on this hotel's menu.", 400)
    try:
        quantity = int(quantity)
    except (TypeError, ValueError):
        raise BookingError("Choose how many you want.", 400)
    if not 1 <= quantity <= MAX_QUANTITY:
        raise BookingError(f"You can order between 1 and {MAX_QUANTITY} at a time.", 400)
    invoice = Invoice.objects.filter(reservation=reservation).first()
    if invoice is None:
        raise BookingError("This stay has no bill to charge. Please call the front desk.")
    ledger.ensure_lines(invoice)
    with transaction.atomic():
        line = ledger.add_line(
            invoice, InvoiceLine.Kind.ROOM_SERVICE, f"{service.service_name} × {quantity}", service.price,
            quantity=quantity, taxable=True,
        )
        order = ServiceRequest.objects.create(
            service=service, resv=reservation, quantity=quantity, note=(note or "").strip()[:255], charge=line,
        )
    rooms = ", ".join(link.room.room_number for link in reservation.room_reservations.select_related("room"))
    notify_hotel(reservation.hotel_id, f"Room service: {service.service_name} × {quantity} for room {rooms or '?'}"
                                       f" ({reservation.guest.guest_name}).")
    return order


def set_status(order, status, actor=None):
    """Front desk moves an order along; cancelling credits the charge."""
    allowed = NEXT_STATUSES.get(order.status, ())
    if status not in allowed:
        raise BookingError(f"This order is {order.get_status_display().lower()} and can't become {R(status).label.lower() if status in R.values else status}.", 400)
    with transaction.atomic():
        if status == R.CANCELLED:
            _credit(order, actor)
        order.status = status
        if staff_or_none(actor):
            order.staff = actor
        order.save(update_fields=["status", "staff"])
        if staff_or_none(actor):  # the guest cancelling their own order needs no message
            _tell_guest(order)
    return order


ORDER_MESSAGES = {
    R.IN_PROGRESS: "Your {item} is being prepared.",
    R.COMPLETED: "Your {item} has been delivered. Enjoy!",
    R.CANCELLED: "The hotel cancelled your {item}; it has been taken off your bill.",
}


def _tell_guest(order):
    from django.urls import reverse

    from apps.notifications.alerts import notify_guest

    text = ORDER_MESSAGES.get(order.status)
    if text:
        item = f"{order.service.service_name} × {order.quantity}" if order.quantity > 1 else order.service.service_name
        notify_guest(order.resv.guest, text.format(item=item), link=reverse("guest_stay") + "#room-service")


def cancel_by_guest(order):
    if order.status != R.PENDING:
        raise BookingError("The kitchen has already started on this order. Please call the front desk.")
    return set_status(order, R.CANCELLED)


def _credit(order, actor):
    invoice = Invoice.objects.filter(reservation_id=order.resv_id).first()
    if invoice is None or order.charge is None:
        return
    ledger.add_line(
        invoice, InvoiceLine.Kind.ROOM_SERVICE, f"Cancelled: {order.service.service_name} × {order.quantity}",
        -order.charge.unit_price, quantity=order.quantity, service_date=timezone.localdate(), taxable=True, actor=actor,
    )
