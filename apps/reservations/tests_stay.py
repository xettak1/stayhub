"""Room moves, early departure, room service, complaints, bills, refunds and the income statement."""

import json
from datetime import timedelta
from decimal import Decimal

from django.test import Client, TestCase, override_settings
from django.urls import reverse
from django.utils import timezone

from apps.accounts.models import Staff
from apps.billing import ledger, reports
from apps.billing.models import Expense, Invoice, InvoiceLine, Payment
from apps.feedback import complaints
from apps.feedback.models import Complaint
from apps.guests.models import Guest
from apps.hotels.models import Hotel
from apps.reservations.booking import BookingError, changes, lifecycle
from apps.reservations.booking import payments as booking_payments
from apps.reservations.booking.dates import Stay
from apps.reservations.models import EarlyDeparture, Reservation, RoomMove, RoomReservation
from apps.rooms.models import Maintenance, Room, RoomType
from apps.services import orders
from apps.services.models import Service, ServiceRequest

S = Reservation.ReservationStatus
D = Decimal


def day(offset, hour=14):
    base = timezone.localtime().replace(hour=hour, minute=0, second=0, microsecond=0)
    return base + timedelta(days=offset)


class StayBase(TestCase):
    def setUp(self):
        self.hotel = Hotel.objects.create(hotel_name="A", hotel_email="a@h.test", hotel_address="x", hotel_phone="1")
        self.other_hotel = Hotel.objects.create(hotel_name="B", hotel_email="b@h.test", hotel_address="y", hotel_phone="2")
        self.std = RoomType.objects.create(hotel=self.hotel, type_name="Std", price_per_night="100.00")
        self.suite = RoomType.objects.create(hotel=self.hotel, type_name="Suite", price_per_night="300.00")
        self.r101 = Room.objects.create(hotel=self.hotel, room_type=self.std, room_number="101", housekeeping_status="CLEAN")
        self.r102 = Room.objects.create(hotel=self.hotel, room_type=self.std, room_number="102", housekeeping_status="CLEAN")
        self.r301 = Room.objects.create(hotel=self.hotel, room_type=self.suite, room_number="301", housekeeping_status="INSPECTED")
        self.guest = Guest.objects.create(guest_name="Ama", guest_email="ama@x.test", id_number="P1")

    def book(self, room, start, end, status=S.CONFIRMED, paid=True):
        resv = Reservation.objects.create(guest=self.guest, hotel=room.hotel, check_in=start, check_out=end, status=S.PENDING)
        RoomReservation.objects.create(resv=resv, room=room)
        invoice = Invoice.objects.create(hotel=room.hotel, reservation=resv, total_amount=0)
        ledger.open_folio(invoice, [room], Stay.of(resv))
        if paid:
            booking_payments.apply_payment(invoice.pk, invoice.total_amount, Payment.PaymentMethod.CASH)
        Reservation.objects.filter(pk=resv.pk).update(status=status)
        resv.refresh_from_db()
        if status == S.CHECKED_IN:
            resv.actual_check_in = timezone.now()
            resv.save(update_fields=["actual_check_in"])
            Room.objects.filter(pk=room.pk).update(status=Room.RoomStatus.OCCUPIED, reservation=resv)
        return resv

    def staff(self, role, hotel=None):
        email = f"{role}@{(hotel or self.hotel).pk}.test"
        return Staff.objects.create_user(username=email, email=email, password="Passw0rd!x",
                                         staff_name=role.title(), role=role, hotel=hotel or self.hotel)

    def post(self, user, name, payload):
        client = Client()
        client.force_login(user)
        return client.post(reverse(name), data=json.dumps(payload), content_type="application/json")


class BillTests(StayBase):
    def test_new_booking_bill_is_itemised_and_matches_the_quote(self):
        resv = self.book(self.r101, day(1), day(3), paid=False)
        invoice = resv.invoice
        kinds = list(invoice.lines.values_list("kind", flat=True))
        self.assertEqual(kinds, ["room", "service_fee", "tax"])
        # 2 nights × 100 + 45 fee = 245; VAT 12% = 29.40
        self.assertEqual(invoice.total_amount, D("274.40"))

    def test_refund_is_a_negative_payment_and_cannot_exceed_the_credit(self):
        resv = self.book(self.r101, day(1), day(3))
        invoice = resv.invoice
        ledger.add_line(invoice, InvoiceLine.Kind.ADJUSTMENT, "Goodwill credit", D("-50"))
        self.assertEqual(ledger.credit_due(invoice), D("50.00"))
        with self.assertRaises(BookingError):
            booking_payments.record_refund(invoice, "60", Payment.PaymentMethod.CASH)
        refund = booking_payments.record_refund(invoice, "50", Payment.PaymentMethod.CASH, note="Goodwill")
        self.assertTrue(refund.is_refund)
        self.assertTrue(refund.receipt_number.startswith("RF-"))
        self.assertEqual(ledger.credit_due(invoice), 0)
        invoice.refresh_from_db()
        self.assertEqual(invoice.status, Invoice.InvoiceStatus.PAID)


class RoomMoveTests(StayBase):
    def test_hotel_move_to_a_dearer_room_costs_the_guest_nothing(self):
        resv = self.book(self.r101, day(0, 1), day(3), S.CHECKED_IN)
        total = resv.invoice.total_amount
        move = changes.move_room(resv, self.r101, self.r301, RoomMove.Reason.HOTEL, "AC broken")
        resv.invoice.refresh_from_db()
        self.assertEqual(resv.invoice.total_amount, total)
        self.assertEqual(move.rate_difference, 0)
        self.r101.refresh_from_db(); self.r301.refresh_from_db()
        self.assertEqual(self.r101.status, Room.RoomStatus.AVAILABLE)
        self.assertEqual(self.r101.housekeeping_status, Room.HousekeepingStatus.DIRTY)
        self.assertEqual(self.r301.status, Room.RoomStatus.OCCUPIED)
        self.assertEqual(list(resv.room_reservations.values_list("room_id", flat=True)), [self.r301.pk])

    def test_guest_requested_upgrade_charges_the_difference_for_nights_left(self):
        resv = self.book(self.r101, day(0, 1), day(3), S.CHECKED_IN)
        total = resv.invoice.total_amount
        changes.move_room(resv, self.r101, self.r301, RoomMove.Reason.GUEST)
        resv.invoice.refresh_from_db()
        # 3 nights left × 200 more = 600 + 12% VAT = 672
        self.assertEqual(resv.invoice.total_amount - total, D("672.00"))
        self.assertEqual(resv.invoice.status, Invoice.InvoiceStatus.PARTIAL)

    def test_hotel_downgrade_is_credited(self):
        resv = self.book(self.r301, day(2), day(4))
        total = resv.invoice.total_amount
        changes.move_room(resv, self.r301, self.r101, RoomMove.Reason.HOTEL)
        resv.invoice.refresh_from_db()
        self.assertEqual(total - resv.invoice.total_amount, D("448.00"))  # 2 × 200 + VAT
        self.assertEqual(ledger.credit_due(resv.invoice), D("448.00"))

    def test_cannot_move_into_a_room_that_is_taken_or_not_ready(self):
        resv = self.book(self.r101, day(0, 1), day(3), S.CHECKED_IN)
        other = Guest.objects.create(guest_name="Kojo", guest_email="k@x.test", id_number="P2")
        clash = Reservation.objects.create(guest=other, hotel=self.hotel, check_in=day(1), check_out=day(2), status=S.CONFIRMED)
        RoomReservation.objects.create(resv=clash, room=self.r102)
        with self.assertRaises(BookingError):
            changes.move_room(resv, self.r101, self.r102, RoomMove.Reason.HOTEL)
        Room.objects.filter(pk=self.r301.pk).update(housekeeping_status=Room.HousekeepingStatus.DIRTY)
        with self.assertRaises(BookingError):
            changes.move_room(resv, self.r101, self.r301, RoomMove.Reason.HOTEL)

    def test_receptionist_and_manager_can_move_but_not_accountant_or_other_hotel(self):
        resv = self.book(self.r101, day(2), day(4))
        payload = {"reservation_id": resv.pk, "from_room_id": self.r101.pk, "to_room_id": self.r102.pk, "reason": "hotel"}
        self.assertEqual(self.post(self.staff("accountant"), "staff_move_room", payload).status_code, 403)
        self.assertEqual(self.post(self.staff("receptionist", self.other_hotel), "staff_move_room", payload).status_code, 403)
        response = self.post(self.staff("manager"), "staff_move_room", payload)
        self.assertEqual(response.status_code, 200, response.content)
        payload.update(from_room_id=self.r102.pk, to_room_id=self.r101.pk)
        self.assertEqual(self.post(self.staff("receptionist"), "staff_move_room", payload).status_code, 200)


@override_settings(EARLY_DEPARTURE_FEE_NIGHTS=1)
class EarlyDepartureTests(StayBase):
    def setUp(self):
        super().setUp()
        # Arrived yesterday, booked 5 nights (leaves in 4 days).
        self.resv = self.book(self.r101, day(-1), day(4, 11), S.CHECKED_IN)
        self.total = self.resv.invoice.total_amount

    def test_quote_credits_unused_nights_and_charges_one_night_fee(self):
        quote = changes.quote_early_departure(self.resv, timezone.localdate() + timedelta(days=1))
        self.assertEqual(quote.unused_nights, 3)           # 5 booked, 2 used
        self.assertEqual(quote.nights_credit, D("336.00"))  # 3 × 100 + VAT
        self.assertEqual(quote.fee, D("112.00"))            # 1 × 100 + VAT
        self.assertEqual(quote.refund, D("224.00"))

    def test_approval_shortens_the_stay_and_leaves_a_refund(self):
        leave = timezone.localdate() + timedelta(days=1)
        request_obj = changes.request_early_departure(self.resv, leave, "family emergency")
        with self.assertRaises(BookingError):
            changes.request_early_departure(self.resv, leave)  # one open request at a time
        changes.approve_early_departure(request_obj, waive_fee=False)
        self.resv.refresh_from_db()
        self.assertEqual(Stay.of(self.resv).departure_date, leave)
        self.assertEqual(self.resv.invoice.total_amount, self.total - D("224.00"))
        self.assertEqual(ledger.credit_due(self.resv.invoice), D("224.00"))
        request_obj.refresh_from_db()
        self.assertEqual(request_obj.status, EarlyDeparture.Status.APPROVED)

    def test_waived_fee_and_decline_needs_a_reason(self):
        leave = timezone.localdate() + timedelta(days=2)
        request_obj = changes.request_early_departure(self.resv, leave)
        with self.assertRaises(BookingError):
            changes.decline_early_departure(request_obj, "")
        _, quote = changes.approve_early_departure(request_obj, waive_fee=True)
        self.assertEqual(quote.fee, 0)
        self.assertEqual(quote.refund, D("224.00"))  # 2 nights × 100 + VAT

    def test_rejects_dates_outside_the_stay_and_guests_not_in_house(self):
        with self.assertRaises(BookingError):
            changes.quote_early_departure(self.resv, timezone.localdate() + timedelta(days=4))
        with self.assertRaises(BookingError):
            changes.quote_early_departure(self.resv, timezone.localdate() - timedelta(days=1))
        upcoming = self.book(self.r102, day(5), day(7))
        with self.assertRaises(BookingError):
            changes.quote_early_departure(upcoming, timezone.localdate() + timedelta(days=5))

    def test_freed_nights_become_bookable(self):
        from apps.reservations.booking import availability

        later = Stay(day(2), day(3))
        self.assertFalse(availability.is_free(self.r101, later))
        request_obj = changes.request_early_departure(self.resv, timezone.localdate() + timedelta(days=1))
        changes.approve_early_departure(request_obj)
        self.assertFalse(availability.is_free(self.r101, later))  # held until 09:00 in case they change their mind
        EarlyDeparture.objects.filter(pk=request_obj.pk).update(retake_until=timezone.now() - timedelta(minutes=1))
        self.assertTrue(availability.is_free(self.r101, later))


class RoomServiceAndComplaintTests(StayBase):
    def setUp(self):
        super().setUp()
        self.resv = self.book(self.r101, day(0, 1), day(2), S.CHECKED_IN)
        self.service = Service.objects.create(hotel=self.hotel, service_name="Club sandwich", price="50.00", category="Food")

    def test_order_is_charged_to_the_room_and_blocks_checkout_until_paid(self):
        total = self.resv.invoice.total_amount
        order = orders.place_order(self.resv, self.service, 2, "no onions")
        self.resv.invoice.refresh_from_db()
        self.assertEqual(self.resv.invoice.total_amount - total, D("112.00"))  # 2 × 50 + VAT
        with self.assertRaises(BookingError):
            lifecycle.check_out(self.resv)
        orders.cancel_by_guest(order)
        self.resv.invoice.refresh_from_db()
        self.assertEqual(self.resv.invoice.total_amount, total)
        order.refresh_from_db()
        self.assertEqual(order.status, ServiceRequest.RequestStatus.CANCELLED)

    def test_only_in_house_guests_can_order_or_complain(self):
        upcoming = self.book(self.r102, day(5), day(7))
        with self.assertRaises(BookingError):
            orders.place_order(upcoming, self.service)
        with self.assertRaises(BookingError):
            complaints.file_complaint(upcoming, "noise", "Very loud music next door")

    def test_complaint_flow_notifies_staff_and_can_open_a_repair(self):
        desk = self.staff("receptionist")
        complaint = complaints.file_complaint(self.resv, "broken", "The AC is not cooling at all", urgent=True)
        self.assertEqual(complaint.room, self.r101)
        self.assertTrue(desk.notifications.filter(message__icontains="Complaint").exists())
        complaints.respond(complaint, Complaint.Status.OPEN, "Technician on the way", desk, send_to_maintenance=True)
        complaint.refresh_from_db()
        self.assertEqual(complaint.status, Complaint.Status.IN_PROGRESS)
        self.assertTrue(Maintenance.objects.filter(room=self.r101, status="OPEN").exists())
        unanswered = complaints.file_complaint(self.resv, "noise", "Generator is very loud")
        with self.assertRaises(BookingError):
            complaints.respond(unanswered, Complaint.Status.RESOLVED, "", desk)  # resolving needs a reply
        complaints.respond(complaint, Complaint.Status.RESOLVED, "AC replaced.", desk)
        complaint.refresh_from_db()
        self.assertEqual(complaint.status, Complaint.Status.RESOLVED)
        self.assertIsNotNone(complaint.resolved_at)

    def test_reply_notifies_guest_and_repair_alerts_housekeeping(self):
        desk, keeper = self.staff("receptionist"), self.staff("housekeeping")
        complaint = complaints.file_complaint(self.resv, "broken", "The AC is not cooling at all")
        self.assertFalse(keeper.notifications.exists())  # a complaint alone goes to the desk, not housekeeping
        complaints.respond(complaint, Complaint.Status.IN_PROGRESS, "A technician is on the way", desk)
        note = self.guest.notifications.get()
        self.assertIn("A technician is on the way", note.message)
        self.assertEqual(note.link, reverse("guest_stay") + "#complaints")
        self.assertFalse(keeper.notifications.exists())  # a reply without "send to maintenance" opens no task

        complaints.respond(complaint, Complaint.Status.IN_PROGRESS, "", desk, send_to_maintenance=True)
        task = keeper.notifications.get()
        self.assertIn("Repair needed in room 101", task.message)
        self.assertEqual(task.notification_type, "repair_task")
        self.assertEqual(self.guest.notifications.count(), 2)

    def test_order_updates_and_refunds_notify_the_guest(self):
        desk = self.staff("receptionist")
        order = orders.place_order(self.resv, self.service, 1)
        orders.set_status(order, ServiceRequest.RequestStatus.COMPLETED, desk)
        self.assertIn("delivered", self.guest.notifications.get().message)
        ledger.add_line(self.resv.invoice, InvoiceLine.Kind.ADJUSTMENT, "Goodwill", D("-100"))  # the order added 56
        refund = booking_payments.record_refund(self.resv.invoice, "20", Payment.PaymentMethod.CASH, desk)
        latest = self.guest.notifications.order_by("-pk").first()
        self.assertIn("refunded you GH₵20.00", latest.message)
        self.assertEqual(latest.link, reverse("receipt", args=[refund.pk]))

    def test_staff_endpoints_respect_duty_and_hotel(self):
        complaint = complaints.file_complaint(self.resv, "noise", "Loud generator outside")
        payload = {"id": complaint.pk, "status": "in_progress", "response": "Looking into it"}
        self.assertEqual(self.post(self.staff("accountant"), "staff_complaint_respond", payload).status_code, 403)
        self.assertEqual(self.post(self.staff("manager", self.other_hotel), "staff_complaint_respond", payload).status_code, 403)
        self.assertEqual(self.post(self.staff("manager"), "staff_complaint_respond", payload).status_code, 200)


class GuestPagesTests(StayBase):
    def guest_client(self):
        from django.contrib.auth.hashers import make_password

        Guest.objects.filter(pk=self.guest.pk).update(password=make_password("Passw0rd!x"))
        client = Client()
        self.assertTrue(client.login(username="ama@x.test", password="Passw0rd!x"))
        return client

    def test_checked_in_guest_sees_their_room_and_can_order(self):
        resv = self.book(self.r101, day(0, 1), day(2), S.CHECKED_IN)
        Service.objects.create(hotel=self.hotel, service_name="Laundry", price="30.00")
        client = self.guest_client()
        home = client.get(reverse("guest_home"))
        self.assertContains(home, "Room 101")
        page = client.get(reverse("guest_stay"))
        self.assertContains(page, "Laundry")
        service = Service.objects.get(service_name="Laundry")
        response = client.post(reverse("api_stay_order"), data=json.dumps({"reservation_id": resv.pk, "service_id": service.pk, "quantity": 1}),
                               content_type="application/json")
        self.assertEqual(response.status_code, 200, response.content)

    def test_bell_shows_unread_count_and_list_is_private(self):
        from apps.notifications.alerts import notify_guest

        resv = self.book(self.r101, day(0, 1), day(2), S.CHECKED_IN)
        note = notify_guest(self.guest, "The hotel replied about your noise problem.", link=reverse("guest_stay") + "#complaints")
        other = Guest.objects.create(guest_name="Kofi", guest_email="kofi@x.test", id_number="P2")
        notify_guest(other, "Not for Ama")
        client = self.guest_client()
        stay = client.get(reverse("guest_stay"))
        self.assertContains(stay, "Notifications, 1 unread")
        listing = client.get(reverse("notifications"))
        self.assertContains(listing, "The hotel replied about your noise problem.")
        self.assertNotContains(listing, "Not for Ama")
        note.refresh_from_db()
        self.assertTrue(note.is_read)
        self.assertNotContains(client.get(reverse("guest_stay")), "Notifications, 1 unread")
        opened = client.get(reverse("notification_open", args=[note.pk]))
        self.assertRedirects(opened, reverse("guest_stay") + "#complaints", fetch_redirect_response=False)
        foreign = other.notifications.get()
        self.assertEqual(client.get(reverse("notification_open", args=[foreign.pk])).status_code, 404)
        # Staff get their own list on the same page
        desk = self.staff("receptionist")
        staff_client = Client()
        staff_client.force_login(desk)
        self.assertEqual(staff_client.get(reverse("notifications")).status_code, 200)
        self.assertEqual(resv.status, S.CHECKED_IN)

    def test_receipt_and_bill_are_private(self):
        resv = self.book(self.r101, day(1), day(2))
        payment = resv.invoice.payments.first()
        client = self.guest_client()
        self.assertContains(client.get(reverse("receipt", args=[payment.pk])), payment.receipt_number)
        self.assertContains(client.get(reverse("invoice_folio", args=[resv.invoice.pk])), "Booking service fee")
        stranger = Client()
        stranger.force_login(self.staff("receptionist", self.other_hotel))
        self.assertEqual(stranger.get(reverse("receipt", args=[payment.pk])).status_code, 403)

    def test_guest_cancels_unpaid_booking_and_the_desk_is_told(self):
        desk, manager, accountant = self.staff("receptionist"), self.staff("manager"), self.staff("accountant")
        pending = self.book(self.r101, day(3), day(5), S.PENDING, paid=False)
        started = self.book(self.r102, day(-1), day(2), S.CHECKED_IN)
        client = self.guest_client()
        self.assertContains(client.get(reverse("reservation_detail", args=[pending.pk])), 'id="btn-guest-cancel"')
        self.assertNotContains(client.get(reverse("reservation_detail", args=[started.pk])), 'id="btn-guest-cancel"')

        cancel = lambda r: client.post(reverse("api_guest_cancel_booking"), data=json.dumps({"reservation_id": r.pk}),
                                       content_type="application/json")
        self.assertEqual(cancel(started).status_code, 409)  # a stay under way can't be cancelled

        response = cancel(pending)
        self.assertEqual(response.status_code, 200, response.content)
        pending.refresh_from_db()
        self.assertEqual((pending.status, pending.cancelled_by), (S.CANCELLED, "guest"))
        self.assertIsNotNone(pending.cancelled_at)
        for staff in (desk, manager):
            note = staff.notifications.get()
            self.assertIn(f"cancelled booking {pending.reference}", note.message)
            self.assertEqual(note.link, reverse("reservation_detail", args=[pending.pk]))
        self.assertFalse(accountant.notifications.exists())
        staff_client = Client()
        staff_client.force_login(desk)
        self.assertContains(staff_client.get(reverse("reservation_detail", args=[pending.pk])), "cancelled by the guest")

        # Someone else's booking, and staff, can't use the guest endpoint
        other = Guest.objects.create(guest_name="Kofi", guest_email="kofi@x.test", id_number="P2")
        theirs = Reservation.objects.create(guest=other, hotel=self.hotel, check_in=day(8), check_out=day(9))
        self.assertEqual(cancel(theirs).status_code, 404)
        desk_try = staff_client.post(reverse("api_guest_cancel_booking"), data=json.dumps({"reservation_id": theirs.pk}),
                                     content_type="application/json")
        self.assertEqual(desk_try.status_code, 403)


class LabourerTests(StayBase):
    def test_labourer_signs_in_to_repairs_not_the_guest_side(self):
        Staff.objects.create_user(username="lab@a.test", email="lab@a.test", password="Passw0rd!x",
                                  staff_name="Kwame", role="labourer", hotel=self.hotel)
        client = Client()
        login = client.post(reverse("api_login"), content_type="application/json",
                            data=json.dumps({"email": "lab@a.test", "password": "Passw0rd!x", "staff_login": True}))
        self.assertEqual(login.json()["redirect_url"], reverse("housekeeping_dashboard"))
        page = client.get(reverse("housekeeping_dashboard"))
        self.assertContains(page, "Maintenance tasks")
        self.assertNotContains(page, "To clean")
        self.assertRedirects(client.get(reverse("guest_home")), reverse("housekeeping_dashboard"),
                             fetch_redirect_response=False)
        # Repairs yes, cleaning status no
        self.assertEqual(client.post(reverse("staff_housekeeping_update"), content_type="application/json",
                                     data=json.dumps({"room_id": self.r101.pk, "status": "CLEAN"})).status_code, 403)
        report = client.post(reverse("staff_maintenance_report"), content_type="application/json",
                             data=json.dumps({"room_id": self.r101.pk, "issue": "Loose door handle"}))
        self.assertIn(report.status_code, (200, 201), report.content)

    def test_labourer_is_alerted_to_repairs_from_complaints(self):
        labourer = self.staff("labourer")
        resv = self.book(self.r101, day(0, 1), day(2), S.CHECKED_IN)
        complaint = complaints.file_complaint(resv, "broken", "Wardrobe door fell off")
        complaints.respond(complaint, Complaint.Status.IN_PROGRESS, "Sending someone", self.staff("receptionist"),
                           send_to_maintenance=True)
        self.assertIn("Repair needed in room 101", labourer.notifications.get().message)

    def test_housekeeping_gives_out_the_job_and_fixing_it_resolves_the_complaint(self):
        keeper, desk = self.staff("housekeeping"), self.staff("receptionist")
        plumber = Staff.objects.create_user(username="plumber@a.test", email="plumber@a.test", password="Passw0rd!x",
                                            staff_name="Plumber Yaw", role="labourer", hotel=self.hotel)
        other = Staff.objects.create_user(username="sparky@a.test", email="sparky@a.test", password="Passw0rd!x",
                                          staff_name="Electrician Esi", role="labourer", hotel=self.hotel)
        resv = self.book(self.r101, day(0, 1), day(2), S.CHECKED_IN)
        complaint = complaints.file_complaint(resv, "broken", "Shower has no hot water")
        complaints.respond(complaint, Complaint.Status.IN_PROGRESS, "Sending a plumber", desk, send_to_maintenance=True)
        complaint.refresh_from_db()
        task = complaint.maintenance

        def call(user, name, payload):
            client = Client()
            client.force_login(user)
            return client.post(reverse(name), data=json.dumps(payload), content_type="application/json")

        # Workers can't give out jobs, or work on jobs that aren't theirs
        self.assertEqual(call(plumber, "staff_maintenance_assign", {"task_id": task.pk, "worker_id": plumber.pk}).status_code, 403)
        self.assertEqual(call(plumber, "staff_maintenance_update", {"task_id": task.pk, "status": "IN_PROGRESS"}).status_code, 403)

        response = call(keeper, "staff_maintenance_assign", {"task_id": task.pk, "worker_id": plumber.pk})
        self.assertEqual(response.status_code, 200, response.content)
        self.assertIn("New job: room 101", plumber.notifications.order_by("-pk").first().message)
        self.assertEqual(call(other, "staff_maintenance_update", {"task_id": task.pk, "status": "IN_PROGRESS"}).status_code, 403)

        # The plumber sees only their job
        plumber_client = Client()
        plumber_client.force_login(plumber)
        board = plumber_client.get(reverse("housekeeping_dashboard"))
        self.assertContains(board, "My jobs")
        self.assertContains(board, "Shower has no hot water")
        other_client = Client()
        other_client.force_login(other)
        self.assertNotContains(other_client.get(reverse("housekeeping_dashboard")), "Shower has no hot water")

        self.assertEqual(call(plumber, "staff_maintenance_update", {"task_id": task.pk, "status": "IN_PROGRESS"}).status_code, 200)
        self.assertEqual(call(plumber, "staff_maintenance_update", {"task_id": task.pk, "status": "RESOLVED"}).status_code, 200)

        complaint.refresh_from_db()
        self.assertEqual(complaint.status, Complaint.Status.RESOLVED)
        self.assertIsNotNone(complaint.resolved_at)
        self.assertIn("The repair is done", self.guest.notifications.order_by("-pk").first().message)
        self.assertIn("finished the repair in room 101", keeper.notifications.order_by("-pk").first().message)
        self.assertIn("complaint is resolved", desk.notifications.order_by("-pk").first().message)
        # Only a manager signs it off
        self.assertEqual(call(plumber, "staff_maintenance_update", {"task_id": task.pk, "status": "CLOSED"}).status_code, 403)
        self.assertEqual(call(self.staff("manager"), "staff_maintenance_update", {"task_id": task.pk, "status": "CLOSED"}).status_code, 200)


class LiveUpdateTests(StayBase):
    guest_client = GuestPagesTests.guest_client

    def live(self, client, since=None):
        url = reverse("api_live") + (f"?since={since}" if since is not None else "")
        response = client.get(url)
        self.assertEqual(response.status_code, 200, response.content)
        return response.json()

    def test_guest_gets_new_notifications_and_a_changed_fingerprint(self):
        resv = self.book(self.r101, day(0, 1), day(2), S.CHECKED_IN)
        service = Service.objects.create(hotel=self.hotel, service_name="Water", price="10.00")
        client = self.guest_client()
        first = self.live(client)
        self.assertEqual((first["unread"], first["notes"]), (0, []))

        order = orders.place_order(resv, service)
        orders.set_status(order, ServiceRequest.RequestStatus.COMPLETED, self.staff("receptionist"))
        second = self.live(client, first["latest_id"])
        self.assertEqual(second["unread"], 1)
        self.assertEqual(len(second["notes"]), 1)
        self.assertIn("delivered", second["notes"][0]["message"])
        self.assertNotEqual(second["sig"], first["sig"])
        third = self.live(client, second["latest_id"])
        self.assertEqual((third["notes"], third["sig"]), ([], second["sig"]))  # nothing new, nothing changed

    def test_staff_fingerprint_follows_their_duties_and_hotel(self):
        accountant, keeper = self.staff("accountant"), self.staff("housekeeping")
        clients = {}
        for user in (accountant, keeper):
            clients[user.role] = Client()
            clients[user.role].force_login(user)
        before = {role: self.live(c)["sig"] for role, c in clients.items()}
        Room.objects.filter(pk=self.r102.pk).update(housekeeping_status="DIRTY")
        after = {role: self.live(c)["sig"] for role, c in clients.items()}
        self.assertNotEqual(after["housekeeping"], before["housekeeping"])
        self.assertEqual(after["accountant"], before["accountant"])  # rooms are not the accountant's work
        Room.objects.create(hotel=self.other_hotel, room_type=RoomType.objects.create(
            hotel=self.other_hotel, type_name="X", price_per_night="1"), room_number="9")
        self.assertEqual(self.live(clients["housekeeping"])["sig"], after["housekeeping"])  # other hotel ignored

    def test_signed_out_and_pages(self):
        self.assertEqual(Client().get(reverse("api_live")).status_code, 401)
        self.book(self.r101, day(0, 1), day(2), S.CHECKED_IN)
        page = self.guest_client().get(reverse("guest_stay"))
        self.assertContains(page, 'data-live="refresh"')
        self.assertContains(page, reverse("api_live"))
        self.assertNotContains(Client().get(reverse("signin")), reverse("api_live"))


class IncomeStatementTests(StayBase):
    def test_accrual_counts_only_nights_stayed_and_excludes_vat(self):
        # Arrived 2 days ago, leaves in 2 days: 4 nights at 100, 2 already stayed.
        self.book(self.r101, day(-2), day(2, 11), S.CHECKED_IN)
        Expense.objects.create(hotel=self.hotel, category="electricity", description="ECG", amount="80.00",
                               expense_date=timezone.localdate())
        today = timezone.localdate()
        s = reports.income_statement(today - timedelta(days=10), today + timedelta(days=10), [self.hotel.pk])
        self.assertEqual(s.revenue["rooms"], D("300.00"))  # 3 nights earned (two past + tonight)
        self.assertEqual(s.revenue["fees"], D("45.00"))
        self.assertEqual(s.total_utilities, D("80.00"))
        self.assertEqual(s.net_income, D("265.00"))
        self.assertGreater(s.vat_collected, 0)
        self.assertEqual(s.deposits, D("100.00"))           # one future night

    def test_pending_and_cancelled_bookings_are_not_revenue(self):
        self.book(self.r101, day(-3), day(-1), S.CANCELLED)
        self.book(self.r102, day(-3), day(-1), S.PENDING, paid=False)
        today = timezone.localdate()
        s = reports.income_statement(today - timedelta(days=10), today, [self.hotel.pk])
        self.assertEqual(s.total_revenue, 0)

    def test_pages_and_expense_api(self):
        accountant = self.staff("accountant")
        client = Client()
        client.force_login(accountant)
        self.assertEqual(client.get(reverse("income_statement")).status_code, 200)
        self.assertEqual(client.get(reverse("income_statement") + "?format=csv").status_code, 200)
        self.assertEqual(client.get(reverse("expenses")).status_code, 200)
        self.assertEqual(client.get(reverse("accountant_dashboard")).status_code, 200)
        ok = self.post(accountant, "expense_save", {"category": "water", "amount": "120", "expense_date": str(timezone.localdate())})
        self.assertEqual(ok.status_code, 200, ok.content)
        self.assertEqual(Expense.objects.get().hotel, self.hotel)
        bad = self.post(self.staff("receptionist"), "expense_save", {"category": "water", "amount": "1", "expense_date": "2026-01-01"})
        self.assertEqual(bad.status_code, 403)
