"""Managers and admins run their people and rooms: pay, suspensions, dismissals, exports and prices."""

import json
from decimal import Decimal

from django.test import Client, TestCase
from django.urls import reverse

from apps.accounts.models import PayChange, Staff
from apps.hotels.models import Hotel
from apps.rooms.models import Maintenance, Room, RoomType


class HRTests(TestCase):
    def setUp(self):
        self.hotel = Hotel.objects.create(hotel_name="A", hotel_email="a@h.test", hotel_address="x", hotel_phone="1")
        self.other = Hotel.objects.create(hotel_name="B", hotel_email="b@h.test", hotel_address="y", hotel_phone="2")
        self.manager = self.person("manager")
        self.desk = self.person("receptionist")
        self.keeper = self.person("housekeeping")
        self.plumber = self.person("labourer")
        self.other_manager = self.person("manager", name="m2")
        self.far_desk = self.person("receptionist", hotel=self.other)
        self.admin = Staff.objects.create_user(username="boss@x.test", email="boss@x.test", password="Passw0rd!x",
                                               staff_name="Boss", role="admin")

    def person(self, role, hotel=None, name=None):
        email = f"{name or role}@{(hotel or self.hotel).pk}.test"
        return Staff.objects.create_user(username=email, email=email, password="Passw0rd!x",
                                         staff_name=(name or role).title(), role=role, hotel=hotel or self.hotel)

    def call(self, user, name, payload):
        client = Client()
        client.force_login(user)
        return client.post(reverse(name), data=json.dumps(payload), content_type="application/json")

    def save_payload(self, staff, **changes):
        payload = {"id": staff.pk, "staff_name": staff.staff_name, "email": staff.email, "role": staff.role,
                   "hotel_id": staff.hotel_id}
        payload.update(changes)
        return payload

    def test_page_data_is_real_json_so_edit_buttons_work(self):
        RoomType.objects.create(hotel=self.hotel, type_name="Std", price_per_night="100")
        client = Client()
        client.force_login(self.manager)
        body = client.get(reverse("admin_management")).content.decode()
        for name in ("rooms-data", "staff-data", "hotels-data", "types-data"):
            start = body.index(f'id="{name}" type="application/json">') + len(f'id="{name}" type="application/json">')
            self.assertIsInstance(json.loads(body[start:body.index("</script>", start)]), list, name)

    def test_manager_raises_pay_and_it_is_recorded(self):
        response = self.call(self.manager, "admin_staff_save", self.save_payload(self.desk, monthly_salary="2500",
                                                                                  pay_reason="Annual raise"))
        self.assertEqual(response.status_code, 200, response.content)
        self.desk.refresh_from_db()
        self.assertEqual(self.desk.monthly_salary, Decimal("2500.00"))
        change = PayChange.objects.get(staff=self.desk)
        self.assertEqual((change.old_amount, change.new_amount, change.reason, change.changed_by),
                         (Decimal("0"), Decimal("2500.00"), "Annual raise", self.manager))
        self.assertIn("monthly pay is now GH₵2,500.00", self.desk.notifications.get().message)

    def test_who_can_manage_whom(self):
        pay = {"monthly_salary": "9999"}
        # not yourself, not another manager, not another hotel
        self.assertEqual(self.call(self.manager, "admin_staff_save", self.save_payload(self.manager, **pay)).status_code, 403)
        self.assertEqual(self.call(self.manager, "admin_staff_save", self.save_payload(self.other_manager, **pay)).status_code, 403)
        self.assertEqual(self.call(self.manager, "admin_staff_save", self.save_payload(self.far_desk, **pay)).status_code, 403)
        self.assertEqual(self.call(self.manager, "admin_staff_status", {"id": self.other_manager.pk, "action": "dismiss",
                                                                        "reason": "x" * 5}).status_code, 403)
        self.assertEqual(self.call(self.desk, "admin_staff_status", {"id": self.plumber.pk, "action": "suspend",
                                                                     "reason": "late"}).status_code, 403)
        # an admin can manage a manager
        response = self.call(self.admin, "admin_staff_save", self.save_payload(self.manager, monthly_salary="8000"))
        self.assertEqual(response.status_code, 200, response.content)
        # a manager can't appoint managers
        self.assertEqual(self.call(self.manager, "admin_staff_save", self.save_payload(self.desk, role="manager")).status_code, 403)

    def test_suspend_blocks_sign_in_until_reinstated(self):
        self.assertEqual(self.call(self.manager, "admin_staff_status", {"id": self.desk.pk, "action": "suspend"}).status_code, 400)
        response = self.call(self.manager, "admin_staff_status", {"id": self.desk.pk, "action": "suspend", "reason": "Inquiry"})
        self.assertEqual(response.status_code, 200, response.content)
        login = Client().post(reverse("api_login"), content_type="application/json",
                              data=json.dumps({"email": self.desk.email, "password": "Passw0rd!x", "staff_login": True}))
        self.assertEqual(login.status_code, 403)
        self.assertIn("suspended", login.json()["detail"])
        self.call(self.manager, "admin_staff_status", {"id": self.desk.pk, "action": "reinstate"})
        login = Client().post(reverse("api_login"), content_type="application/json",
                              data=json.dumps({"email": self.desk.email, "password": "Passw0rd!x", "staff_login": True}))
        self.assertEqual(login.status_code, 200, login.content)

    def test_dismissal_keeps_the_record_and_hands_jobs_back(self):
        room_type = RoomType.objects.create(hotel=self.hotel, type_name="Std", price_per_night="100")
        room = Room.objects.create(hotel=self.hotel, room_type=room_type, room_number="101")
        job = Maintenance.objects.create(room=room, hotel=self.hotel, issue="Leaking tap", assigned_to=self.plumber)
        response = self.call(self.manager, "admin_staff_status", {"id": self.plumber.pk, "action": "dismiss",
                                                                  "reason": "Contract ended"})
        self.assertEqual(response.status_code, 200, response.content)
        self.plumber.refresh_from_db()
        self.assertEqual((self.plumber.employment_status, self.plumber.is_active), ("dismissed", False))
        job.refresh_from_db()
        self.assertIsNone(job.assigned_to)
        self.assertIn("need someone else", self.keeper.notifications.get().message)

    def test_export_is_scoped_to_the_managers_hotel(self):
        client = Client()
        client.force_login(self.manager)
        csv_text = client.get(reverse("admin_staff_export")).content.decode()
        self.assertIn(self.desk.email, csv_text)
        self.assertNotIn(self.far_desk.email, csv_text)
        self.assertIn("Monthly payroll", csv_text)
        self.assertIn(Client().get(reverse("admin_staff_export")).status_code, (302, 403))

    def test_manager_reprices_a_room_type_and_its_rooms(self):
        room_type = RoomType.objects.create(hotel=self.hotel, type_name="Std", price_per_night="100")
        room = Room.objects.create(hotel=self.hotel, room_type=room_type, room_number="101", price_per_night="100")
        foreign = RoomType.objects.create(hotel=self.other, type_name="X", price_per_night="50")
        response = self.call(self.manager, "admin_room_type_save", {"id": room_type.pk, "type_name": "Standard",
                                                                    "price_per_night": "180", "apply_to_rooms": True})
        self.assertEqual(response.status_code, 200, response.content)
        room.refresh_from_db()
        self.assertEqual(room.price_per_night, Decimal("180.00"))
        self.assertEqual(self.call(self.manager, "admin_room_type_save", {"id": foreign.pk, "type_name": "X",
                                                                          "price_per_night": "1"}).status_code, 403)
        # and edits a single room (price, out of service)
        response = self.call(self.manager, "admin_room_save", {"id": room.pk, "room_number": "101", "price_per_night": "200",
                                                               "status": "MAINTENANCE", "housekeeping_status": "OUT_OF_SERVICE",
                                                               "room_type_id": room_type.pk})
        self.assertEqual(response.status_code, 200, response.content)
        room.refresh_from_db()
        self.assertEqual((room.price_per_night, room.status), (Decimal("200.00"), "MAINTENANCE"))
