"""Tests for date-based availability and the room / front-desk rules."""

import json
from datetime import timedelta
from decimal import Decimal

from django.test import Client, TestCase, override_settings
from django.urls import reverse
from django.utils import timezone
from rest_framework.test import APIClient

from apps.accounts.models import Staff
from apps.billing.models import Invoice
from apps.guests.models import Guest
from apps.hotels.models import Hotel
from apps.reservations import operations as front_desk
from apps.reservations.models import Reservation, RoomReservation
from apps.rooms.availability import bookable_rooms, booked_room_ids, room_is_free
from apps.rooms.models import Maintenance, Room, RoomType

S = Reservation.ReservationStatus


def day(offset, hour=14):
    base = timezone.now().replace(hour=hour, minute=0, second=0, microsecond=0)
    return base + timedelta(days=offset)


class RoomTestBase(TestCase):
    def setUp(self):
        self.hotel = Hotel.objects.create(hotel_name="A", hotel_email="a@h.test", hotel_address="x", hotel_phone="1")
        self.other_hotel = Hotel.objects.create(hotel_name="B", hotel_email="b@h.test", hotel_address="y", hotel_phone="2")
        self.room_type = RoomType.objects.create(hotel=self.hotel, type_name="Std", price_per_night="100.00")
        self.room = Room.objects.create(hotel=self.hotel, room_type=self.room_type, room_number="101",
                                        housekeeping_status="CLEAN")
        self.other_room = Room.objects.create(hotel=self.other_hotel, room_number="901", housekeeping_status="CLEAN")
        self.guest = Guest.objects.create(guest_name="G", guest_email="g@x.test", id_number="P1")

    def reserve(self, room, start, end, status=S.CONFIRMED, booked_minutes_ago=0):
        resv = Reservation.objects.create(guest=self.guest, hotel=room.hotel, check_in=start, check_out=end, status=status)
        if booked_minutes_ago:
            Reservation.objects.filter(pk=resv.pk).update(booking_date=timezone.now() - timedelta(minutes=booked_minutes_ago))
            resv.refresh_from_db()
        RoomReservation.objects.create(resv=resv, room=room)
        return resv

    def staff(self, role, hotel=None, email=None):
        email = email or f"{role}@{(hotel or self.hotel).pk}.test"
        return Staff.objects.create_user(username=email, email=email, password="Passw0rd!x",
                                         staff_name=role.title(), role=role, hotel=hotel or self.hotel)

    def post(self, user, url, payload):
        client = Client()
        client.force_login(user)
        return client.post(url, data=json.dumps(payload), content_type="application/json")


class AvailabilityTests(RoomTestBase):
    def test_confirmed_and_checked_in_bookings_block_overlapping_dates(self):
        self.reserve(self.room, day(10), day(12), S.CONFIRMED)
        self.assertFalse(room_is_free(self.room, day(11), day(13)))
        self.assertTrue(room_is_free(self.room, day(20), day(21)))

    def test_back_to_back_stays_do_not_overlap(self):
        self.reserve(self.room, day(10), day(12, hour=11), S.CONFIRMED)
        self.assertTrue(room_is_free(self.room, day(12, hour=14), day(14)))

    def test_cancelled_and_no_show_release_the_room(self):
        self.reserve(self.room, day(10), day(12), S.CANCELLED)
        self.reserve(self.room, day(10), day(12), S.NO_SHOW)
        self.assertTrue(room_is_free(self.room, day(10), day(12)))

    @override_settings(BOOKING_HOLD_MINUTES=30)
    def test_unpaid_pending_holds_expire(self):
        fresh = self.reserve(self.room, day(10), day(12), S.PENDING)
        self.assertFalse(room_is_free(self.room, day(10), day(12)))
        Reservation.objects.filter(pk=fresh.pk).update(booking_date=timezone.now() - timedelta(minutes=31))
        self.assertTrue(room_is_free(self.room, day(10), day(12)))

    @override_settings(BOOKING_HOLD_MINUTES=30)
    def test_part_paid_pending_keeps_blocking(self):
        resv = self.reserve(self.room, day(10), day(12), S.PENDING, booked_minutes_ago=120)
        Invoice.objects.create(reservation=resv, hotel=self.hotel, total_amount=200, status=Invoice.InvoiceStatus.PARTIAL)
        self.assertFalse(room_is_free(self.room, day(10), day(12)))

    def test_overstaying_checked_in_guest_still_blocks(self):
        self.reserve(self.room, day(-3), day(-1), S.CHECKED_IN)  # planned check-out has passed
        self.assertIn(self.room.pk, booked_room_ids(day(0), day(1)))

    def test_maintenance_rooms_are_never_bookable(self):
        self.room.status = Room.RoomStatus.MAINTENANCE
        self.room.save()
        self.assertNotIn(self.room, bookable_rooms(Room.objects.all(), day(1), day(2)))


class BookingEndpointTests(RoomTestBase):
    def book(self, check_in, check_out, room=None):
        return Client().post(reverse("create_booking"), data=json.dumps({
            "guest_name": "New Guest", "guest_email": "new@x.test", "guest_phone": "+233200000000",
            "id_number": "P99", "nationality": "Testland", "room_id": (room or self.room).id,
            "check_in": check_in, "check_out": check_out,
        }), content_type="application/json")

    def test_options_filter_by_dates_using_real_status_values(self):
        self.reserve(self.room, day(5), day(7), S.CONFIRMED)
        busy = Client().get(reverse("booking_options"), {
            "hotel": self.hotel.id, "check_in": day(6).date().isoformat(), "check_out": day(8).date().isoformat(),
        }).json()
        self.assertNotIn(self.room.id, [r["id"] for r in busy["results"]])
        free = Client().get(reverse("booking_options"), {
            "hotel": self.hotel.id, "check_in": day(20).date().isoformat(), "check_out": day(21).date().isoformat(),
        }).json()
        self.assertIn(self.room.id, [r["id"] for r in free["results"]])

    def test_options_list_rooms_occupied_today_for_future_dates(self):
        self.room.status = Room.RoomStatus.OCCUPIED
        self.room.save()
        self.reserve(self.room, day(-1), day(1), S.CHECKED_IN)
        future = Client().get(reverse("booking_options"), {
            "check_in": day(30).date().isoformat(), "check_out": day(31).date().isoformat(),
        }).json()
        self.assertIn(self.room.id, [r["id"] for r in future["results"]])

    def test_booking_in_the_past_is_rejected(self):
        self.assertEqual(self.book(day(-3).isoformat(), day(-1).isoformat()).status_code, 400)

    def test_date_only_values_are_accepted(self):
        response = self.book(day(3).date().isoformat(), day(5).date().isoformat())
        self.assertEqual(response.status_code, 201)
        self.assertEqual(Decimal(response.json()["invoice"]["total_amount"]), Decimal("274.40"))  # (2*100+45)*1.12

    def test_overlap_is_rejected(self):
        self.reserve(self.room, day(3), day(6), S.CONFIRMED)
        self.assertEqual(self.book(day(4).isoformat(), day(5).isoformat()).status_code, 409)


class FrontDeskTests(RoomTestBase):
    def test_pending_reservation_cannot_check_in(self):
        resv = self.reserve(self.room, day(0, hour=0), day(2), S.PENDING)
        with self.assertRaisesMessage(front_desk.OperationError, "pending payment"):
            front_desk.check_in(resv)

    def test_check_in_marks_every_room_occupied(self):
        second = Room.objects.create(hotel=self.hotel, room_number="102", housekeeping_status="INSPECTED")
        resv = self.reserve(self.room, day(0, hour=0), day(2), S.CONFIRMED)
        RoomReservation.objects.create(resv=resv, room=second)
        front_desk.check_in(resv)
        self.assertEqual(set(Room.objects.filter(reservation=resv).values_list("status", flat=True)), {"OCCUPIED"})

    def test_cannot_check_in_before_arrival_date(self):
        resv = self.reserve(self.room, day(3), day(5), S.CONFIRMED)
        with self.assertRaisesMessage(front_desk.OperationError, "Check-in opens"):
            front_desk.check_in(resv)

    def test_check_out_requires_settled_invoice(self):
        resv = self.reserve(self.room, day(0, hour=0), day(2), S.CONFIRMED)
        Invoice.objects.create(reservation=resv, hotel=self.hotel, total_amount=200)
        front_desk.check_in(resv)
        with self.assertRaisesMessage(front_desk.OperationError, "outstanding"):
            front_desk.check_out(resv)

    def test_cancel_voids_unpaid_invoice_and_frees_dates(self):
        resv = self.reserve(self.room, day(3), day(5), S.PENDING)
        invoice = Invoice.objects.create(reservation=resv, hotel=self.hotel, total_amount=200)
        receptionist = self.staff("receptionist")
        response = self.post(receptionist, reverse("staff_cancel_reservation"), {"reservation_id": resv.id})
        self.assertEqual(response.status_code, 200)
        invoice.refresh_from_db()
        self.assertEqual(invoice.status, Invoice.InvoiceStatus.VOID)
        self.assertTrue(room_is_free(self.room, day(3), day(5)))

    def test_assign_refuses_room_booked_for_same_dates(self):
        self.reserve(self.room, day(3), day(5), S.CONFIRMED)
        other = Reservation.objects.create(guest=self.guest, hotel=self.hotel, check_in=day(4), check_out=day(6), status=S.CONFIRMED)
        with self.assertRaisesMessage(front_desk.OperationError, "already booked"):
            front_desk.assign_room(other, self.room)

    def test_recorded_full_payment_confirms_reservation(self):
        resv = self.reserve(self.room, day(3), day(5), S.PENDING)
        invoice = Invoice.objects.create(reservation=resv, hotel=self.hotel, total_amount=200)
        accountant = self.staff("accountant")
        response = self.post(accountant, reverse("staff_record_payment"), {"invoice_id": invoice.id, "amount": "200", "method": "Cash"})
        self.assertEqual(response.status_code, 200)
        resv.refresh_from_db()
        self.assertEqual(resv.status, S.CONFIRMED)

    def test_manager_cannot_operate_on_another_hotel(self):
        resv = self.reserve(self.other_room, day(0, hour=0), day(2), S.CONFIRMED)
        manager = self.staff("manager")
        response = self.post(manager, reverse("staff_checkin"), {"reservation_id": resv.id})
        self.assertEqual(response.status_code, 403)


class MaintenanceSyncTests(RoomTestBase):
    def test_open_task_blocks_room_and_resolving_releases_it(self):
        task = Maintenance.objects.create(room=self.room, issue="Leak")
        self.room.refresh_from_db()
        self.assertEqual(self.room.status, Room.RoomStatus.MAINTENANCE)
        self.assertEqual(task.hotel_id, self.hotel.id)
        task.status = Maintenance.MaintenanceStatus.RESOLVED
        task.save()
        self.room.refresh_from_db()
        self.assertEqual(self.room.status, Room.RoomStatus.AVAILABLE)

    def test_occupied_room_is_flagged_after_checkout(self):
        resv = self.reserve(self.room, day(0, hour=0), day(2), S.CONFIRMED)
        front_desk.check_in(resv)
        Maintenance.objects.create(room=self.room, issue="Broken lamp")
        self.room.refresh_from_db()
        self.assertEqual(self.room.status, Room.RoomStatus.OCCUPIED)  # guest not displaced
        front_desk.check_out(resv)
        self.room.refresh_from_db()
        self.assertEqual(self.room.status, Room.RoomStatus.MAINTENANCE)


class MobileAndApiSecurityTests(RoomTestBase):
    def test_mobile_checkin_requires_login(self):
        resv = self.reserve(self.room, day(0, hour=0), day(2), S.CONFIRMED)
        response = Client().post(reverse("mobile_checkin"), data=json.dumps({"reservation_id": resv.id}),
                                 content_type="application/json")
        self.assertEqual(response.status_code, 401)
        self.room.refresh_from_db()
        self.assertEqual(self.room.status, Room.RoomStatus.AVAILABLE)

    def test_guest_account_cannot_change_housekeeping(self):
        guest_user = Staff.objects.create_user(username="gu@x.test", email="gu@x.test", password="Passw0rd!x",
                                               staff_name="Guest User", role="guest")
        client = Client()
        client.force_login(guest_user)
        response = client.post(reverse("mobile_housekeeping_update"), {"room_id": self.room.id, "status": "DIRTY"})
        self.assertEqual(response.status_code, 403)

    def test_inspected_status_is_kept(self):
        hk = self.staff("housekeeping")
        client = Client()
        client.force_login(hk)
        client.post(reverse("mobile_housekeeping_update"), {"room_id": self.room.id, "status": "INSPECTED"})
        self.room.refresh_from_db()
        self.assertEqual(self.room.housekeeping_status, "INSPECTED")

    def test_api_room_writes_are_manager_only_and_pinned_to_own_hotel(self):
        housekeeper = self.staff("housekeeping")
        client = APIClient()
        client.force_authenticate(housekeeper)
        denied = client.post("/api/rooms/rooms/", {"room_number": "555", "hotel": self.other_hotel.id})
        self.assertEqual(denied.status_code, 403)

        manager = self.staff("manager")
        client = APIClient()
        client.force_authenticate(manager)
        created = client.post("/api/rooms/rooms/", {"room_number": "556", "hotel": self.other_hotel.id})
        self.assertEqual(created.status_code, 201, created.content)
        self.assertEqual(Room.objects.get(room_number="556").hotel_id, self.hotel.id)

    def test_api_room_reservation_respects_availability(self):
        self.reserve(self.room, day(3), day(5), S.CONFIRMED)
        other = Reservation.objects.create(guest=self.guest, hotel=self.hotel, check_in=day(4), check_out=day(6), status=S.CONFIRMED)
        client = APIClient()
        client.force_authenticate(self.staff("receptionist"))
        response = client.post("/api/reservations/room-reservations/", {"resv": other.id, "room": self.room.id})
        self.assertEqual(response.status_code, 400)
        self.assertIn("already booked", response.content.decode())
