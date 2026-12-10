"""
Changing a stay after it was booked: moving rooms and leaving early.

Moving a guest (front desk or manager)
  * Before arrival: the booking's room is swapped for another one that is
    free for the whole stay.
  * During the stay: the new room must be free for the nights left and
    ready (clean or inspected). The old room is released and marked dirty;
    the new one becomes occupied.
  * Price: a move the *hotel* makes never costs the guest more, and a
    cheaper room is credited. A move the *guest* asks for is charged (or
    credited) the rate difference for the nights still to come. VAT follows.

Leaving early (guest asks, front desk decides)
  * The guest names a new departure date: today or later, before the booked
    check-out. The front desk approves or declines it.
  * On approval the unused nights come off the bill and an early-departure
    fee of EARLY_DEPARTURE_FEE_NIGHTS nights (default 1) at the room rate is
    charged, never more than the nights given back. The desk may waive it.
  * If the guest had paid more than the new total, the difference goes back
    through Paystack straight away when they paid online (billing.refunds);
    anything else is left for accounts (ledger.credit_due).

Changing their mind (staying on after all)
  * The room stays held until EARLY_DEPARTURE_RETAKE_UNTIL (09:00) on the new
    departure day. Until then the guest can take nights back, up to the
    original check-out, if the room is still free.
  * The nights are charged again at the room rate plus VAT. The early-departure
    fee stays, but the front desk or manager can waive it for a genuine reason.
"""

from dataclasses import dataclass
from datetime import datetime, time
from decimal import Decimal

from django.conf import settings
from django.db import transaction
from django.utils import timezone

from apps.billing import ledger
from apps.billing.models import Invoice, InvoiceLine
from apps.common.roles import staff_or_none as _staff
from apps.reservations.models import EarlyDeparture, Reservation, RoomMove, RoomReservation
from apps.rooms.models import Room, sync_room_maintenance_status

from . import availability, pricing
from .dates import Stay
from .errors import BookingError

S = Reservation.ReservationStatus
K = InvoiceLine.Kind
READY = (Room.HousekeepingStatus.CLEAN, Room.HousekeepingStatus.INSPECTED)
MOVABLE = (S.PENDING, S.CONFIRMED, S.CHECKED_IN)


def _invoice(reservation):
    invoice = Invoice.objects.filter(reservation=reservation).first()
    if invoice is not None:
        ledger.ensure_lines(invoice)
    return invoice


# ── Moving rooms ────────────────────────────────────────────────

def nights_left(reservation, today=None):
    """Nights the move affects: the whole stay before arrival, the rest of it after."""
    stay = Stay.of(reservation)
    if reservation.status != S.CHECKED_IN:
        return stay.nights, stay.arrival_date
    start = ledger.first_night_from(stay, today)
    return ledger.nights_between(start, stay.departure_date), start


def rooms_to_move_to(reservation):
    """Rooms at the hotel free for the rest of this stay (ready ones, if the guest is in)."""
    stay = Stay.of(reservation)
    if reservation.status == S.CHECKED_IN:
        stay = Stay(max(stay.check_in, timezone.now()), max(stay.check_out, timezone.now()))
    rooms = availability.free_rooms(
        Room.objects.select_related("room_type").filter(hotel_id=reservation.hotel_id), stay, exclude=reservation,
    ).exclude(room_reservations__resv=reservation)
    if reservation.status == S.CHECKED_IN:
        rooms = rooms.filter(housekeeping_status__in=READY).exclude(status=Room.RoomStatus.OCCUPIED)
    return rooms.order_by("room_number")


def move_charge(reservation, from_room, to_room, reason):
    """(nights, per-night difference charged) for a move; difference may be negative."""
    nights, start = nights_left(reservation)
    difference = ledger.money(pricing.nightly_rate(to_room)) - ledger.money(pricing.nightly_rate(from_room))
    if reason == RoomMove.Reason.HOTEL:
        difference = min(difference, Decimal("0"))  # the hotel's move never costs the guest more
    return nights, start, difference


def move_room(reservation, from_room, to_room, reason, note="", actor=None):
    """Move a booking from one of its rooms to another. Returns the RoomMove."""
    if reason not in RoomMove.Reason.values:
        raise BookingError("Say whether the hotel or the guest wanted this move.", 400)
    if reservation.status not in MOVABLE:
        raise BookingError(f"This reservation is {reservation.get_status_display()}; only upcoming or in-house stays can change rooms.")
    if to_room.hotel_id != reservation.hotel_id:
        raise BookingError("The new room must be at the same hotel.", 400)
    if to_room.pk == from_room.pk:
        raise BookingError("Choose a different room.", 400)
    in_house = reservation.status == S.CHECKED_IN

    with transaction.atomic():
        link = RoomReservation.objects.select_for_update(of=("self",)).filter(resv=reservation, room=from_room).first()
        if link is None:
            raise BookingError(f"Room {from_room.room_number} is not on this reservation.", 400)
        to_room = Room.objects.select_for_update(of=("self",)).get(pk=to_room.pk)
        if to_room.status == Room.RoomStatus.MAINTENANCE:
            raise BookingError(f"Room {to_room.room_number} is under maintenance.")
        if not rooms_to_move_to(reservation).filter(pk=to_room.pk).exists():
            if in_house and to_room.housekeeping_status not in READY:
                raise BookingError(f"Room {to_room.room_number} is not ready yet (housekeeping: {to_room.get_housekeeping_status_display()}).")
            raise BookingError(f"Room {to_room.room_number} is not free for the rest of this stay.")

        nights, start, difference = move_charge(reservation, from_room, to_room, reason)
        link.room = to_room
        link.save(update_fields=["room"])

        if in_house:
            from_room = Room.objects.select_for_update(of=("self",)).get(pk=from_room.pk)
            if from_room.reservation_id in (None, reservation.pk):
                from_room.status = Room.RoomStatus.AVAILABLE
                from_room.reservation = None
                from_room.housekeeping_status = Room.HousekeepingStatus.DIRTY
                from_room.save(update_fields=["status", "reservation", "housekeeping_status"])
                sync_room_maintenance_status(from_room.pk)
            to_room.status = Room.RoomStatus.OCCUPIED
            to_room.reservation = reservation
            to_room.housekeeping_status = Room.HousekeepingStatus.OUT_OF_SERVICE
            to_room.save(update_fields=["status", "reservation", "housekeeping_status"])

        invoice = _invoice(reservation)
        if invoice is not None and difference and nights:
            sign = "+" if difference > 0 else "−"
            ledger.add_line(
                invoice, K.ROOM_CHANGE,
                f"Room change {from_room.room_number} → {to_room.room_number} · {nights} night{'s' if nights != 1 else ''} × {sign}GH₵{abs(difference):,.2f}",
                difference, quantity=nights, service_date=start, nights=nights, taxable=True, actor=actor,
            )
        move = RoomMove.objects.create(
            resv=reservation, from_room=from_room, to_room=to_room, reason=reason, note=(note or "")[:255],
            nights_affected=nights, rate_difference=difference if nights else 0, moved_by=_staff(actor),
        )
        bill = ""
        if difference and nights:
            bill = (f" Your bill went up by GH₵{difference * nights:,.2f}." if difference > 0
                    else f" GH₵{-difference * nights:,.2f} was taken off your bill.")
        _tell_guest(reservation, f"You've been moved from room {from_room.room_number} to room "
                                 f"{to_room.room_number}.{bill}", "guest_stay" if in_house else "my_bookings")
        return move


def _tell_guest(reservation, message, page="guest_stay", anchor=""):
    from django.urls import reverse

    from apps.notifications.alerts import notify_guest

    notify_guest(reservation.guest, message, link=reverse(page) + anchor)


# ── Leaving early ───────────────────────────────────────────────

def fee_nights():
    return int(getattr(settings, "EARLY_DEPARTURE_FEE_NIGHTS", 1))


@dataclass
class EarlyDepartureQuote:
    new_departure: object
    unused_nights: int
    nightly_rate: Decimal
    nights_credit: Decimal      # room + VAT taken off
    fee: Decimal                # fee + VAT added (0 when waived)
    new_total: Decimal
    paid: Decimal
    sent_to_paystack: Decimal = Decimal("0")

    @property
    def refund(self):
        return max(Decimal("0"), self.paid - self.new_total)

    @property
    def to_pay(self):
        return max(Decimal("0"), self.new_total - self.paid)


def _rooms(reservation):
    return [link.room for link in reservation.room_reservations.select_related("room__room_type")]


def quote_early_departure(reservation, new_departure, waive_fee=False):
    """What leaving on ``new_departure`` would do to the bill. Raises BookingError."""
    if reservation.status != S.CHECKED_IN:
        raise BookingError("Only guests who are checked in can arrange to leave early. "
                           "To change an upcoming stay, contact the hotel.")
    stay = Stay.of(reservation)
    today = timezone.localdate()
    if new_departure < today:
        raise BookingError("The new departure date can't be in the past.", 400)
    if new_departure >= stay.departure_date:
        raise BookingError(f"Your stay already ends on {stay.departure_date:%a %d %b}. Pick an earlier date.", 400)
    used = max(1, (new_departure - stay.arrival_date).days)
    unused = stay.nights - used
    if unused <= 0:
        raise BookingError("Your first night is always charged, so there are no nights to give back.", 400)

    rate = sum((ledger.money(pricing.nightly_rate(room)) for room in _rooms(reservation)), Decimal("0"))
    credit = ledger.money(rate * unused)
    credit_with_tax = credit + ledger.tax_on(credit)
    fee = Decimal("0") if waive_fee else ledger.money(rate * min(fee_nights(), unused))
    fee_with_tax = fee + ledger.tax_on(fee) if fee else Decimal("0")
    invoice = _invoice(reservation)
    total = ledger.money(invoice.total_amount) if invoice else Decimal("0")
    paid = ledger.amount_paid(invoice) if invoice else Decimal("0")
    return EarlyDepartureQuote(
        new_departure=new_departure, unused_nights=unused, nightly_rate=rate, nights_credit=credit_with_tax,
        fee=fee_with_tax, new_total=total - credit_with_tax + fee_with_tax, paid=paid,
    )


def request_early_departure(reservation, new_departure, reason=""):
    """The guest tells the hotel they'll leave early; the front desk decides."""
    quote = quote_early_departure(reservation, new_departure)
    if reservation.early_departures.filter(status=EarlyDeparture.Status.REQUESTED).exists():
        raise BookingError("You already asked to leave early. The front desk will reply shortly; "
                           "withdraw that request first to choose another date.")
    return EarlyDeparture.objects.create(
        resv=reservation, original_check_out=reservation.check_out, new_departure=new_departure,
        reason=(reason or "")[:255], unused_nights=quote.unused_nights,
    )


def approve_early_departure(request_obj, waive_fee=False, note="", actor=None):
    """Shorten the stay and settle the bill: credit unused nights, add the fee."""
    if request_obj.status != EarlyDeparture.Status.REQUESTED:
        raise BookingError("This request was already handled.")
    reservation = request_obj.resv
    with transaction.atomic():
        reservation = Reservation.objects.select_for_update(of=("self",)).get(pk=reservation.pk)
        quote = quote_early_departure(reservation, request_obj.new_departure, waive_fee=waive_fee)
        invoice = _invoice(reservation)
        day = quote.new_departure
        if invoice is not None:
            nights = quote.unused_nights
            ledger.add_line(
                invoice, K.ROOM, f"Unused nights · left early on {day:%d %b} ({nights} night{'s' if nights != 1 else ''})",
                -quote.nightly_rate, quantity=nights, service_date=day, nights=nights, taxable=True,
                actor=actor, refresh=False,
            )
            if quote.fee:
                fee_n = min(fee_nights(), nights)
                ledger.add_line(
                    invoice, K.EARLY_DEPARTURE_FEE,
                    f"Early departure fee ({fee_n} night{'s' if fee_n != 1 else ''} at the room rate)",
                    quote.nightly_rate, quantity=fee_n, service_date=day, taxable=True, actor=actor, refresh=False,
                )
            ledger.recompute(invoice)
        original_time = timezone.localtime(reservation.check_out).time()
        reservation.check_out = timezone.make_aware(datetime.combine(day, original_time), timezone.get_current_timezone())
        reservation.save(update_fields=["check_out"])

        request_obj.status = EarlyDeparture.Status.APPROVED
        request_obj.unused_nights = quote.unused_nights
        request_obj.nights_credit = quote.nights_credit
        request_obj.fee_charged = quote.fee
        request_obj.fee_waived = waive_fee
        request_obj.staff_note = (note or "")[:255]
        request_obj.handled_by = _staff(actor)
        request_obj.decided_at = timezone.now()
        request_obj.retake_until = retake_deadline(day)
        request_obj.save()
        fee = f" An early departure fee of GH₵{quote.fee:,.2f} applies." if quote.fee else ""
        change_mind = ""
        if request_obj.retake_until > timezone.now():
            change_mind = (f" Changed your mind? Your room is kept for you until "
                           f"{timezone.localtime(request_obj.retake_until):%H:%M on %a %d %b}.")
        _tell_guest(reservation, f"Your early departure on {day:%a %d %b} is approved; your bill has been updated.{fee}"
                                 + (f" “{request_obj.staff_note}”" if request_obj.staff_note else "") + change_mind,
                    anchor="#leave-early")
    if invoice is not None and quote.refund:
        from apps.billing import refunds

        quote.sent_to_paystack = refunds.auto_refund(invoice, f"Left early on {day:%d %b}", actor=actor)
    return request_obj, quote


def decline_early_departure(request_obj, note="", actor=None):
    if request_obj.status != EarlyDeparture.Status.REQUESTED:
        raise BookingError("This request was already handled.")
    if not (note or "").strip():
        raise BookingError("Tell the guest why, so they know what to do next.", 400)
    request_obj.status = EarlyDeparture.Status.DECLINED
    request_obj.staff_note = note.strip()[:255]
    request_obj.handled_by = _staff(actor)
    request_obj.decided_at = timezone.now()
    request_obj.save()
    _tell_guest(request_obj.resv, f"Your request to leave early wasn't approved. “{request_obj.staff_note}”",
                anchor="#leave-early")
    return request_obj


def withdraw_early_departure(request_obj):
    if request_obj.status != EarlyDeparture.Status.REQUESTED:
        raise BookingError("The front desk already answered this request.")
    request_obj.status = EarlyDeparture.Status.WITHDRAWN
    request_obj.decided_at = timezone.now()
    request_obj.save(update_fields=["status", "decided_at"])
    return request_obj


# ── Changing their mind ─────────────────────────────────────────

def retake_deadline(departure_day):
    """When the held room is let go: EARLY_DEPARTURE_RETAKE_UNTIL on the departure day."""
    hour, _, minute = str(getattr(settings, "EARLY_DEPARTURE_RETAKE_UNTIL", "09:00")).partition(":")
    until = time(int(hour or 9), int(minute or 0))
    return timezone.make_aware(datetime.combine(departure_day, until), timezone.get_current_timezone())


def open_retake(reservation, now=None):
    """The approved early departure the guest can still take back, or None."""
    if reservation.status != S.CHECKED_IN:
        return None
    request_obj = reservation.early_departures.filter(status=EarlyDeparture.Status.APPROVED).order_by("-decided_at").first()
    if request_obj is None or request_obj.retake_until is None or (now or timezone.now()) > request_obj.retake_until:
        return None
    if timezone.localdate(reservation.check_out) != request_obj.new_departure:
        return None  # the stay changed again since
    return request_obj


@dataclass
class RetakeQuote:
    departure: object
    nights: int
    nightly_rate: Decimal
    charge: Decimal             # room + VAT added back
    new_total: Decimal
    paid: Decimal

    @property
    def to_pay(self):
        return max(Decimal("0"), self.new_total - self.paid)


def quote_retake(request_obj, departure):
    """What staying on until ``departure`` would cost. Raises BookingError."""
    reservation = request_obj.resv
    still_open = open_retake(reservation)
    if still_open is None or still_open.pk != request_obj.pk:
        raise BookingError("The time to change your mind has passed, so the room may already be someone else's. "
                           "Ask the front desk whether you can stay on.")
    current = timezone.localdate(reservation.check_out)
    original = timezone.localdate(request_obj.original_check_out)
    if departure is None or departure <= current:
        raise BookingError(f"Pick a day after {current:%a %d %b}.", 400)
    if departure > original:
        raise BookingError(f"You can stay until your original check-out, {original:%a %d %b}. "
                           "For longer, ask the front desk.", 400)
    nights = (departure - current).days
    stay = Stay(reservation.check_out, reservation.check_out + (departure - current))
    for room in _rooms(reservation):
        if not availability.is_free(room, stay, exclude=reservation):
            raise BookingError(f"Sorry, room {room.room_number} has been booked by someone else for those nights.")
    rate = sum((ledger.money(pricing.nightly_rate(room)) for room in _rooms(reservation)), Decimal("0"))
    charge = ledger.money(rate * nights)
    charge += ledger.tax_on(charge)
    invoice = _invoice(reservation)
    total = ledger.money(invoice.total_amount) if invoice else Decimal("0")
    paid = ledger.amount_paid(invoice) if invoice else Decimal("0")
    return RetakeQuote(departure=departure, nights=nights, nightly_rate=rate, charge=charge,
                       new_total=total + charge, paid=paid)


def retake(request_obj, departure, reason=""):
    """The guest stays on after all: nights back on the bill, check-out moved out again."""
    from django.urls import reverse

    from apps.notifications.alerts import notify_hotel

    with transaction.atomic():
        reservation = Reservation.objects.select_for_update(of=("self",)).get(pk=request_obj.resv_id)
        request_obj = EarlyDeparture.objects.select_for_update(of=("self",)).get(pk=request_obj.pk)
        request_obj.resv = reservation
        quote = quote_retake(request_obj, departure)
        current = timezone.localdate(reservation.check_out)
        invoice = _invoice(reservation)
        if invoice is not None:
            ledger.add_line(
                invoice, K.ROOM, f"Stayed on after all · {quote.nights} night{'s' if quote.nights != 1 else ''} "
                                 f"from {current:%d %b}",
                quote.nightly_rate, quantity=quote.nights, service_date=current, nights=quote.nights, taxable=True,
            )
        reservation.check_out = reservation.check_out + (departure - current)
        reservation.save(update_fields=["check_out"])
        request_obj.status = EarlyDeparture.Status.RETAKEN
        request_obj.retaken_at = timezone.now()
        request_obj.retake_departure = departure
        request_obj.retake_nights = quote.nights
        request_obj.retake_charge = quote.charge
        request_obj.retake_reason = (reason or "").strip()[:255]
        request_obj.save()
    rooms = ", ".join(room.room_number for room in _rooms(reservation))
    why = f" Reason: “{request_obj.retake_reason}”." if request_obj.retake_reason else ""
    fee = (f" They paid an early-departure fee of GH₵{request_obj.fee_charged:,.2f}; you can waive it if the reason is genuine."
           if request_obj.fee_charged and not request_obj.fee_waived else "")
    notify_hotel(reservation.hotel_id,
                 f"{reservation.guest.guest_name} (room {rooms}) changed their mind and is staying until "
                 f"{departure:%a %d %b}. GH₵{quote.charge:,.2f} was added to the bill.{why}{fee}",
                 link=reverse("staff_guest_requests") + "?tab=departures")
    _tell_guest(reservation, f"You're staying until {departure:%a %d %b}. GH₵{quote.charge:,.2f} was added to your bill"
                             + (f"; GH₵{quote.to_pay:,.2f} is left to pay." if quote.to_pay else "."),
                anchor="#leave-early")
    return request_obj, quote


def waive_retake_fee(request_obj, note="", actor=None):
    """The guest stayed on after all and gave a genuine reason: give the early-departure fee back."""
    if request_obj.status != EarlyDeparture.Status.RETAKEN:
        raise BookingError("Only a guest who stayed on after all can have the fee waived here.")
    if request_obj.fee_waived or not request_obj.fee_charged:
        raise BookingError("There is no early-departure fee to waive.")
    reservation = request_obj.resv
    with transaction.atomic():
        request_obj = EarlyDeparture.objects.select_for_update(of=("self",)).get(pk=request_obj.pk)
        if request_obj.fee_waived:
            raise BookingError("The fee was already waived.")
        invoice = _invoice(reservation)
        fee_lines = invoice.lines.filter(kind=K.EARLY_DEPARTURE_FEE) if invoice else None
        if invoice is not None and fee_lines.exists():
            fee = ledger.money(sum((line.amount for line in fee_lines), Decimal("0")))
            if fee > 0:
                ledger.add_line(invoice, K.EARLY_DEPARTURE_FEE, "Early departure fee waived (stayed on after all)",
                                -fee, service_date=timezone.localdate(), taxable=True, actor=actor)
        request_obj.fee_waived = True
        request_obj.retake_fee_waived_by = _staff(actor)
        if note:
            request_obj.staff_note = note.strip()[:255]
        request_obj.save(update_fields=["fee_waived", "retake_fee_waived_by", "staff_note"])
    _tell_guest(reservation, f"Good news: the early-departure fee of GH₵{request_obj.fee_charged:,.2f} was waived."
                             + (f" “{request_obj.staff_note}”" if note else ""), anchor="#leave-early")
    if invoice is not None and ledger.credit_due(invoice) > 0:
        from apps.billing import refunds

        refunds.auto_refund(invoice, "Early departure fee waived", actor=actor)
    return request_obj
