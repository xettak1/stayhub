import json
import smtplib
from unittest.mock import Mock, patch

from django.core import mail
from django.core.files.uploadedfile import SimpleUploadedFile
from django.test import Client, TestCase, override_settings
from django.urls import reverse
from django.utils import timezone

from apps.accounts.models import Staff
from apps.guests.models import Guest
from apps.hotels.models import Hotel
from apps.reservations.models import Reservation
from apps.rooms.models import Room, RoomType


@override_settings(EMAIL_BACKEND="django.core.mail.backends.locmem.EmailBackend")
class PublicJourneyTests(TestCase):
    def setUp(self):
        hotel = Hotel.objects.create(
            hotel_name="Test Hotel",
            hotel_email="hello@testhotel.example",
            hotel_address="1 Test Street",
            hotel_phone="+10000000000",
        )
        room_type = RoomType.objects.create(
            type_name="Test Suite", price_per_night="250.00", description="A test suite"
        )
        self.room = Room.objects.create(
            hotel=hotel, room_type=room_type, room_number="101", floor=1
        )

    def test_all_public_pages_render(self):
        for name in (
            "splash", "splash_page", "signin", "create_account",
            "guest_home", "explore_stays", "hotel_details", "design_system",
        ):
            response = self.client.get(reverse(name))
            self.assertEqual(response.status_code, 200, name)

    def test_booking_page_sends_visitors_to_sign_in_and_back(self):
        response = self.client.get(reverse("booking") + "?hotel=3")
        self.assertRedirects(response, reverse("signin") + "?next=%2Fbooking%2F%3Fhotel%3D3", fetch_redirect_response=False)

    def test_home_uses_the_signed_in_users_name(self):
        user = Staff.objects.create_user(
            username="member@example.com", email="member@example.com", password="SafePass123",
            staff_name="Morgan Member", first_name="Morgan", role="guest",
        )
        self.client.force_login(user)
        response = self.client.get(reverse("guest_home"))
        self.assertContains(response, "Morgan")
        self.assertNotContains(response, ">Alex<")

    def test_authenticated_users_are_redirected_from_registration(self):
        user = Staff.objects.create_user(
            username="already@example.com", email="already@example.com", password="SafePass123",
            staff_name="Already Registered", role="guest",
        )
        self.client.force_login(user)
        response = self.client.get(reverse("create_account"))
        self.assertRedirects(response, reverse("guest_home"))

    def test_explore_search_value_is_preserved(self):
        response = self.client.get(reverse("explore_stays"), {"q": "Accra"})
        self.assertEqual(response.status_code, 200)
        self.assertContains(response, 'value="Accra"')

    def test_staff_can_sign_in_with_email(self):
        Staff.objects.create_user(
            username="manager@example.com", email="manager@example.com", password="SafePass123",
            staff_name="Manager User", role="manager",
        )
        response = self.client.post(
            reverse("api_login"),
            data=json.dumps({"email": "manager@example.com", "password": "SafePass123", "staff_login": True}),
            content_type="application/json",
        )
        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.json()["redirect_url"], "/manager/")

    def test_login_challenges_when_two_factor_enabled(self):
        Staff.objects.create_user(
            username="secure@example.com", email="secure@example.com", password="SafePass123",
            staff_name="Secure Manager", role="manager", two_factor_enabled=True,
        )
        response = self.client.post(
            reverse("api_login"),
            data=json.dumps({"email": "secure@example.com", "password": "SafePass123", "staff_login": True}),
            content_type="application/json",
        )
        self.assertEqual(response.status_code, 202)
        self.assertTrue(response.json()["verification_method_required"])
        self.assertEqual(response.json()["redirect_url"], "/verification-method/")
        # Not logged in yet until the code is verified
        self.assertFalse("_auth_user_id" in self.client.session)

    def test_guest_cannot_use_staff_login(self):
        Staff.objects.create_user(
            username="guest-staff@example.com", email="guest-staff@example.com", password="SafePass123",
            staff_name="Guest User", role="guest",
        )
        response = self.client.post(
            reverse("api_login"),
            data=json.dumps({"email": "guest-staff@example.com", "password": "SafePass123", "staff_login": True}),
            content_type="application/json",
        )
        self.assertEqual(response.status_code, 403)

    def test_profile_updates_name_and_picture(self):
        user = Staff.objects.create_user(
            username="profile@example.com", email="profile@example.com", password="SafePass123",
            staff_name="Profile User", role="guest",
        )
        self.client.force_login(user)
        response = self.client.post(
            reverse("profile"),
            {"full_name": "Updated User", "email": "profile@example.com", "staff_phone": "+233201234567", "profile_picture": SimpleUploadedFile("avatar.png", b"fake-image", content_type="image/png")},
        )
        self.assertRedirects(response, reverse("profile"))
        user.refresh_from_db()
        self.assertEqual(user.staff_name, "Updated User")
        self.assertTrue(user.profile_picture.name.startswith("profile_pictures/"))

    def test_profile_updates_phone_number(self):
        user = Staff.objects.create_user(
            username="phone@example.com", email="phone@example.com", password="SafePass123",
            staff_name="Phone User", role="guest",
        )
        self.client.force_login(user)
        response = self.client.post(
            reverse("profile"),
            {"full_name": "Phone User", "email": "phone@example.com", "staff_phone": "+233201234567"},
        )
        self.assertRedirects(response, reverse("profile"))
        user.refresh_from_db()
        self.assertEqual(user.staff_phone, "+233201234567")

    def test_profile_toggles_two_factor(self):
        user = Staff.objects.create_user(
            username="2fa@example.com", email="2fa@example.com", password="SafePass123",
            staff_name="2FA User", role="guest",
        )
        self.client.force_login(user)
        # Enable
        response = self.client.post(
            reverse("profile"),
            {"full_name": "2FA User", "email": "2fa@example.com", "staff_phone": "+233201234567", "two_factor_enabled": "1"},
        )
        self.assertRedirects(response, reverse("profile"))
        user.refresh_from_db()
        self.assertTrue(user.two_factor_enabled)
        # Disable
        self.client.post(
            reverse("profile"),
            {"full_name": "2FA User", "email": "2fa@example.com", "staff_phone": "+233201234567"},
        )
        user.refresh_from_db()
        self.assertFalse(user.two_factor_enabled)
        # Toggle is shown on the page
        self.client.post(
            reverse("profile"),
            {"full_name": "2FA User", "email": "2fa@example.com", "staff_phone": "+233201234567", "two_factor_enabled": "1"},
        )
        page = self.client.get(reverse("profile")).content.decode()
        self.assertIn("two_factor_enabled", page)
        self.assertIn("checked", page)

    def test_registration_and_login(self):
        registration = self.client.post(
            reverse("api_register"),
            data=json.dumps({"full_name": "Test User", "email": "user@example.com", "phone": "+233201234567", "password": "SafePass123"}),
            content_type="application/json",
        )
        self.assertEqual(registration.status_code, 201)
        # Public sign-ups live in the guest table and sign straight in.
        self.assertTrue(Guest.objects.filter(guest_email="user@example.com").exists())
        self.assertFalse(Staff.objects.filter(email="user@example.com").exists())
        guest_login = self.client.post(
            reverse("api_login"),
            data=json.dumps({"email": "user@example.com", "password": "SafePass123"}),
            content_type="application/json",
        )
        self.assertEqual(guest_login.status_code, 200)
        self.assertEqual(guest_login.json()["redirect_url"], "/home/")
        self.client.logout()

        # Accounts with two-factor enabled are challenged before a session starts.
        Staff.objects.create_user(
            username="2fa-login@example.com", email="2fa-login@example.com", password="SafePass123",
            staff_name="Two Factor", staff_phone="+233201234567", role="guest", two_factor_enabled=True,
        )
        with patch("frontend.views.secrets.randbelow", return_value=123456), patch("frontend.views._send_verification_sms") as send_sms:
            login = self.client.post(
                reverse("api_login"),
                data=json.dumps({"email": "2fa-login@example.com", "password": "SafePass123"}),
                content_type="application/json",
            )
        self.assertEqual(login.status_code, 202)
        self.assertTrue(login.json()["verification_method_required"])
        self.assertEqual(len(mail.outbox), 0)

        with patch("frontend.views.secrets.randbelow", return_value=123456), patch("frontend.views._send_verification_sms") as send_sms:
            method = self.client.post(reverse("verification_method"), {"verification_channel": "sms"})
        self.assertRedirects(method, reverse("verification"))
        send_sms.assert_called_once()

        verification = self.client.post(
            reverse("api_two_factor_verify"),
            data=json.dumps({"code": "123456"}),
            content_type="application/json",
        )
        self.assertEqual(verification.status_code, 200)
        self.assertEqual(verification.json()["redirect_url"], "/home/")

    @override_settings(DEBUG=False)
    def test_smtp_auth_failure_does_not_bypass_two_factor(self):
        Staff.objects.create_user(
            username="smtp@example.com", email="smtp@example.com", password="SafePass123",
            staff_name="SMTP User", role="guest", two_factor_enabled=True,
        )
        with patch(
            "django.core.mail.send_mail",
            side_effect=smtplib.SMTPAuthenticationError(535, b"authentication failed"),
        ):
            response = self.client.post(
                reverse("api_login"),
                data=json.dumps({"email": "smtp@example.com", "password": "SafePass123"}),
                content_type="application/json",
            )
        self.assertEqual(response.status_code, 202)
        with patch("django.core.mail.send_mail", side_effect=smtplib.SMTPAuthenticationError(535, b"authentication failed")):
            method = self.client.post(reverse("verification_method"), {"verification_channel": "email"})
        self.assertEqual(method.status_code, 200)
        self.assertContains(method, "could not send")

    def test_password_reset_sends_an_email(self):
        self.client.post(
            reverse("api_register"),
            data=json.dumps({"full_name": "Reset User", "email": "reset@example.com", "password": "SafePass123", "phone": "+233201234567"}),
            content_type="application/json",
        )
        response = self.client.post(reverse("password_reset"), {"email": "reset@example.com"})
        self.assertEqual(response.status_code, 200)
        self.assertTrue(response.context["sent"])
        self.assertEqual(len(mail.outbox), 1)
        self.assertEqual(mail.outbox[0].to, ["reset@example.com"])

    @override_settings(
        GOOGLE_OAUTH_CLIENT_ID="test-client.apps.googleusercontent.com",
        GOOGLE_OAUTH_CLIENT_SECRET="test-secret",
        GOOGLE_OAUTH_REDIRECT_URI="http://testserver/api/auth/google/callback/",
    )
    def test_google_oauth_redirect_and_callback(self):
        start = self.client.get(reverse("google_login"))
        self.assertEqual(start.status_code, 302)
        self.assertIn("accounts.google.com", start["Location"])
        state = self.client.session["google_oauth_state"]
        # Pre-create the Google user with 2FA enabled so the callback challenges them
        Staff.objects.create_user(
            username="google@example.com", email="google@example.com",
            password="SafePass123", staff_name="Google User", role="guest", two_factor_enabled=True,
        )
        token_response = Mock()
        token_response.status_code = 200
        token_response.json.return_value = {"id_token": "test-id-token"}
        with patch("frontend.views.requests.post", return_value=token_response), patch(
            "frontend.views.jwt.decode",
            return_value={
                "aud": "test-client.apps.googleusercontent.com",
                "iss": "https://accounts.google.com", "email_verified": True,
                "email": "google@example.com", "name": "Google User", "given_name": "Google",
            },
        ):
            callback = self.client.get(reverse("google_callback"), {"state": state, "code": "test-code"})
        self.assertRedirects(callback, reverse("verification_method"))
        self.assertTrue(Staff.objects.filter(email="google@example.com").exists())
        self.assertEqual(len(mail.outbox), 0)

    @override_settings(
        GOOGLE_OAUTH_CLIENT_ID="test-client.apps.googleusercontent.com",
        GOOGLE_OAUTH_CLIENT_SECRET="test-secret",
        GOOGLE_OAUTH_REDIRECT_URI="http://testserver/api/auth/google/callback/",
    )
    def test_google_oauth_new_user_logs_in_directly_without_2fa(self):
        start = self.client.get(reverse("google_login"))
        state = self.client.session["google_oauth_state"]
        token_response = Mock()
        token_response.status_code = 200
        token_response.json.return_value = {"id_token": "test-id-token"}
        with patch("frontend.views.requests.post", return_value=token_response), patch(
            "frontend.views.jwt.decode",
            return_value={
                "aud": "test-client.apps.googleusercontent.com",
                "iss": "https://accounts.google.com", "email_verified": True,
                "email": "fresh-google@example.com", "name": "Fresh Google", "given_name": "Fresh",
            },
        ):
            callback = self.client.get(reverse("google_callback"), {"state": state, "code": "test-code"})
        self.assertRedirects(callback, reverse("guest_home"))
        self.assertFalse(
            Staff.objects.get(email="fresh-google@example.com").two_factor_enabled
        )

    def test_verification_page_renders(self):
        user = Staff.objects.create_user(
            username="verify@example.com", email="verify@example.com", password="SafePass123",
            staff_name="Verify User", role="guest",
        )
        session = self.client.session
        session["pending_login_user_id"] = user.id
        session["pending_login_channel"] = "sms"
        session.save()
        response = self.client.get(reverse("verification"))
        self.assertEqual(response.status_code, 200)
        self.assertContains(response, "Current method: SMS")

    def test_booking_reserves_available_room(self):
        options = self.client.get(reverse("booking_options"))
        self.assertEqual(options.status_code, 200)
        self.assertEqual(options.json()["results"][0]["id"], self.room.id)

        response = self.client.post(
            reverse("create_booking"),
            data=json.dumps({
                "guest_name": "Booking Guest", "guest_email": "guest@example.com",
                "guest_phone": "+10000000001", "id_number": "P1234567",
                "nationality": "Testland", "room_id": self.room.id,
                "check_in": "2027-06-01T14:00:00Z", "check_out": "2027-06-04T11:00:00Z",
            }),
            content_type="application/json",
        )
        self.assertEqual(response.status_code, 201)
        self.room.refresh_from_db()
        # A future booking does not change the room's current status.
        self.assertEqual(self.room.status, Room.RoomStatus.AVAILABLE)
        self.assertEqual(Reservation.objects.count(), 1)

        def book(check_in, check_out):
            return self.client.post(
                reverse("create_booking"),
                data=json.dumps({
                    "guest_name": "Booking Guest", "guest_email": "guest@example.com", "guest_phone": "+233201234567",
                    "id_number": "P1234567", "nationality": "Testland", "room_id": self.room.id,
                    "check_in": check_in, "check_out": check_out,
                }),
                content_type="application/json",
            )

        # Overlapping dates are refused...
        self.assertEqual(book("2027-06-03T14:00:00Z", "2027-06-05T11:00:00Z").status_code, 409)
        # ...but the same room is still bookable for other dates.
        self.assertEqual(book("2027-06-10T14:00:00Z", "2027-06-11T11:00:00Z").status_code, 201)


@override_settings(EMAIL_BACKEND="django.core.mail.backends.locmem.EmailBackend")
class BookingJourneyTests(TestCase):
    """The guest booking journey: confirmation screen, my bookings tab, details."""

    def setUp(self):
        self.hotel = Hotel.objects.create(
            hotel_name="Journey Hotel", hotel_email="journey@test.example",
            hotel_address="1 Journey St", hotel_phone="+233200000099",
        )
        self.room_type = RoomType.objects.create(
            type_name="Journey Suite", price_per_night="220.00"
        )
        self.room = Room.objects.create(
            hotel=self.hotel, room_type=self.room_type, room_number="301", floor=3
        )
        self.guest_email = "journey-guest@example.com"

    def _book(self, guest_email=None):
        response = self.client.post(
            reverse("create_booking"),
            data=json.dumps({
                "guest_name": "Journey Guest",
                "guest_email": guest_email or self.guest_email,
                "guest_phone": "+233201234567",
                "id_number": "GHA-123456789-0",
                "nationality": "Ghana",
                "room_id": self.room.id,
                "check_in": "2027-08-01T14:00:00Z",
                "check_out": "2027-08-04T11:00:00Z",
            }),
            content_type="application/json",
        )
        self.assertEqual(response.status_code, 201)
        return Reservation.objects.get()

    def _guest_user(self, email, name="Journey Guest"):
        return Staff.objects.create_user(
            username=email, email=email, password="SafePass123",
            staff_name=name, role="guest",
        )

    def test_reservation_confirmed_shows_real_reservation_id(self):
        reservation = self._book()
        response = self.client.get(
            reverse("reservation_confirmed"), {"reservation_id": reservation.id}
        )
        self.assertEqual(response.status_code, 200)
        body = response.content.decode()
        self.assertIn(reservation.reference, body)
        self.assertIn("Journey Hotel", body)
        self.assertIn("Room 301", body)

    def test_my_bookings_requires_login(self):
        response = self.client.get(reverse("my_bookings"))
        self.assertEqual(response.status_code, 302)

    def test_my_bookings_lists_only_own_reservations(self):
        reservation = self._book()
        reservation_badge = f">{reservation.reference}<"
        self.client.force_login(self._guest_user(self.guest_email))
        response = self.client.get(reverse("my_bookings"))
        self.assertEqual(response.status_code, 200)
        body = response.content.decode()
        self.assertIn(reservation_badge, body)
        self.assertIn("Journey Hotel", body)
        self.assertNotIn("No bookings yet", body)

        # A different account does not see this reservation.
        self.client.force_login(self._guest_user("someone-else@example.com", "Someone Else"))
        response = self.client.get(reverse("my_bookings"))
        body = response.content.decode()
        self.assertNotIn(reservation_badge, body)
        self.assertNotIn("Journey Hotel", body)
        self.assertIn("No bookings yet", body)

    def test_reservation_detail_owner_and_staff_can_view(self):
        reservation = self._book()
        url = reverse("reservation_detail", args=[reservation.id])

        # Anonymous is denied.
        denied = self.client.get(url)
        self.assertContains(denied, "Access Denied", status_code=403)

        # Owner sees the full details.
        self.client.force_login(self._guest_user(self.guest_email))
        response = self.client.get(url)
        self.assertEqual(response.status_code, 200)
        body = response.content.decode()
        self.assertIn(reservation.reference, body)
        self.assertIn("Journey Hotel", body)

        # A different guest is denied.
        self.client.force_login(self._guest_user("someone-else@example.com", "Someone Else"))
        denied = self.client.get(url)
        self.assertContains(denied, "Access Denied", status_code=403)

        # A manager at the same hotel can view.
        manager = Staff.objects.create_user(
            username="journey-manager@example.com", email="journey-manager@example.com",
            password="SafePass123", staff_name="Journey Manager", role="manager",
            hotel=self.hotel,
        )
        self.client.force_login(manager)
        response = self.client.get(url)
        self.assertEqual(response.status_code, 200)
        self.assertContains(response, reservation.reference)

    def test_staff_reservations_list_renders_for_manager(self):
        reservation = self._book()
        manager = Staff.objects.create_user(
            username="journey-manager@example.com", email="journey-manager@example.com",
            password="SafePass123", staff_name="Journey Manager", role="manager",
            hotel=self.hotel,
        )
        self.client.force_login(manager)
        response = self.client.get(reverse("staff_reservations"))
        self.assertEqual(response.status_code, 200)
        body = response.content.decode()
        self.assertIn(reservation.reference, body)
        self.assertIn("Journey Guest", body)

    def test_references_are_readable_and_searchable(self):
        import re

        from apps.reservations.models import normalise_reference

        reservation = self._book()
        self.assertRegex(reservation.reference, r"^SH-[2-9A-HJKMNP-TV-Z]{4}-[2-9A-HJKMNP-TV-Z]{4}$")
        other = Reservation.objects.get()
        other.pk, other.reference = None, ""
        other.save()
        self.assertNotEqual(reservation.reference, other.reference)
        typed = re.sub(r"[-]", " ", reservation.reference.lower())
        self.assertEqual(normalise_reference(typed), reservation.reference)

        manager = Staff.objects.create_user(
            username="journey-manager@example.com", email="journey-manager@example.com",
            password="SafePass123", staff_name="Journey Manager", role="manager",
            hotel=self.hotel,
        )
        self.client.force_login(manager)
        found = self.client.get(reverse("staff_reservations"), {"q": typed})
        self.assertContains(found, reservation.reference)
        self.assertNotContains(found, other.reference)
        missing = self.client.get(reverse("staff_reservations"), {"q": "SH-2222-2222"})
        self.assertNotContains(missing, reservation.reference)

        paid = self.client.get(reverse("staff_reservations"), {"paid": reservation.pk})
        self.assertEqual(paid.context["paid_reservation"], reservation)
        junk = self.client.get(reverse("staff_reservations"), {"paid": "abc"})
        self.assertIsNone(junk.context["paid_reservation"])

@override_settings(EMAIL_BACKEND="django.core.mail.backends.locmem.EmailBackend")
class WalkinBookingTests(TestCase):
    """Staff walk-in booking: page access and mobile-money-only Paystack checkout."""

    def setUp(self):
        self.hotel = Hotel.objects.create(
            hotel_name="Walkin Hotel", hotel_email="walkin@test.example",
            hotel_address="1 Walkin St", hotel_phone="+233200000077",
        )
        self.room_type = RoomType.objects.create(
            hotel=self.hotel, type_name="Walkin Suite", price_per_night="200.00"
        )
        self.room = Room.objects.create(
            hotel=self.hotel, room_type=self.room_type, room_number="401", floor=4
        )
        self.receptionist = Staff.objects.create_user(
            username="walkin-reception@test.example", email="walkin-reception@test.example",
            password="ReceptionPass123", staff_name="Walkin Receptionist",
            role="receptionist", hotel=self.hotel,
        )

    def test_walkin_page_requires_staff_role(self):
        # Anonymous is redirected to the staff login.
        anon = self.client.get(reverse("walkin_booking"))
        self.assertEqual(anon.status_code, 302)

        # A guest user is denied.
        guest = Staff.objects.create_user(
            username="walkin-guest@example.com", email="walkin-guest@example.com",
            password="SafePass123", staff_name="Walkin Guest", role="guest",
        )
        self.client.force_login(guest)
        denied = self.client.get(reverse("walkin_booking"))
        # Guests are sent back to their own home rather than shown staff pages.
        self.assertRedirects(denied, reverse("guest_home"), fetch_redirect_response=False)

        # A receptionist sees the walk-in client structure.
        self.client.force_login(self.receptionist)
        response = self.client.get(reverse("walkin_booking"))
        self.assertEqual(response.status_code, 200)
        body = response.content.decode()
        self.assertIn("Client Details", body)
        self.assertIn("National ID Number", body)
        self.assertIn("Mobile Money Payment", body)

    def test_booking_options_filter_by_hotel(self):
        other_hotel = Hotel.objects.create(
            hotel_name="Other Hotel", hotel_email="other@test.example",
            hotel_address="2 Other St", hotel_phone="+233200000078",
        )
        other_room = Room.objects.create(
            hotel=other_hotel, room_number="501", floor=5
        )

        # With no hotel param, all available rooms are returned (backwards compatible).
        all_rooms = self.client.get(reverse("booking_options")).json()["results"]
        self.assertTrue(any(r["id"] == self.room.id for r in all_rooms))
        self.assertTrue(any(r["id"] == other_room.id for r in all_rooms))

        # With a hotel param, only that hotel's rooms are returned (walk-in scoping).
        scoped = self.client.get(reverse("booking_options"), {"hotel": self.hotel.id}).json()["results"]
        self.assertTrue(any(r["id"] == self.room.id for r in scoped))
        self.assertFalse(any(r["id"] == other_room.id for r in scoped))

    @override_settings(PAYSTACK_SECRET_KEY="sk_test_dummy")
    def test_mobile_money_checkout_payload(self):
        self.client.force_login(self.receptionist)
        booking = self.client.post(
            reverse("create_booking"),
            data=json.dumps({
                "guest_name": "Walkin Client", "guest_email": "walkin-client@example.com",
                "guest_phone": "+233241234567", "id_number": "GHA-987654321-0",
                "nationality": "Ghana", "room_id": self.room.id,
                "check_in": "2027-09-01T14:00:00Z", "check_out": "2027-09-03T11:00:00Z",
            }),
            content_type="application/json",
        )
        self.assertEqual(booking.status_code, 201)
        invoice_id = booking.json()["invoice"]["id"]

        token_response = Mock()
        token_response.status_code = 200
        token_response.json.return_value = {
            "status": True,
            "data": {"authorization_url": "https://paystack.example/momo", "reference": "inv-1-1"},
        }
        with patch("apps.billing.views.requests.post", return_value=token_response) as mock_post:
            response = self.client.post(
                reverse("paystack_checkout"),
                data=json.dumps({
                    "invoice_id": invoice_id,
                    "payment_method": "mobile_money",
                    "mobile_money_phone": "+233241234567",
                    "mobile_money_provider": "mtn",
                    "callback_url_name": "walkin_booking",
                }),
                content_type="application/json",
            )
        self.assertEqual(response.status_code, 201)
        self.assertEqual(response.json()["authorization_url"], "https://paystack.example/momo")
        sent_payload = mock_post.call_args.kwargs["json"]
        self.assertEqual(sent_payload["currency"], "GHS")
        self.assertEqual(sent_payload["channels"], ["mobile_money"])
        self.assertEqual(sent_payload["mobile_money"], {"phone": "0241234567", "provider": "mtn"})
        self.assertIn("/staff/walkin/", sent_payload["callback_url"])

        # An invalid provider is rejected before reaching Paystack.
        bad = self.client.post(
            reverse("paystack_checkout"),
            data=json.dumps({
                "invoice_id": invoice_id, "payment_method": "mobile_money",
                "mobile_money_phone": "+233241234567", "mobile_money_provider": "visa",
            }),
            content_type="application/json",
        )
        self.assertEqual(bad.status_code, 400)

class AdminManagementCrudTests(TestCase):
    """CRUD endpoints for the admin management page (rooms, staff, hotels)."""

    def setUp(self):
        self.hotel = Hotel.objects.create(
            hotel_name="CRUD Hotel", hotel_email="crud@test.example",
            hotel_address="1 Test St", hotel_phone="+233200000000",
        )
        self.other_hotel = Hotel.objects.create(
            hotel_name="Other Hotel", hotel_email="other@test.example",
            hotel_address="2 Test St", hotel_phone="+233200000001",
        )
        self.room_type = RoomType.objects.create(hotel=self.hotel, type_name="Suite", price_per_night="300.00")
        self.admin = Staff.objects.create_user(
            username="crudadmin@test.example", email="crudadmin@test.example",
            password="AdminPass123", staff_name="CRUD Admin", role="admin",
        )
        self.manager = Staff.objects.create_user(
            username="crudmanager@test.example", email="crudmanager@test.example",
            password="ManagerPass123", staff_name="CRUD Manager", role="manager", hotel=self.hotel,
        )

    def _post(self, url, payload, user=None):
        client = Client()
        if user:
            client.force_login(user)
        return client.post(url, data=json.dumps(payload), content_type="application/json")

    def test_room_create_update_delete(self):
        create = self._post("/admin-api/rooms/save/", {
            "room_number": "101", "floor": 1, "price_per_night": "250.00",
            "status": "AVAILABLE", "housekeeping_status": "DIRTY",
            "hotel_id": self.hotel.id, "room_type_id": self.room_type.id,
        }, user=self.admin)
        self.assertEqual(create.status_code, 200)
        room = Room.objects.get(room_number="101")
        self.assertEqual(room.price_per_night, 250)

        duplicate = self._post("/admin-api/rooms/save/", {
            "room_number": "101", "hotel_id": self.hotel.id,
        }, user=self.admin)
        self.assertEqual(duplicate.status_code, 409)

        update = self._post("/admin-api/rooms/save/", {
            "id": room.id, "room_number": "102", "floor": 2, "price_per_night": "275.00",
            "status": "MAINTENANCE", "housekeeping_status": "CLEAN", "hotel_id": self.hotel.id,
        }, user=self.admin)
        self.assertEqual(update.status_code, 200)
        room.refresh_from_db()
        self.assertEqual(room.room_number, "102")
        self.assertEqual(room.status, "MAINTENANCE")

        delete = self._post("/admin-api/rooms/delete/", {"id": room.id}, user=self.admin)
        self.assertEqual(delete.status_code, 200)
        self.assertFalse(Room.objects.filter(pk=room.id).exists())

    def test_manager_is_scoped_to_own_hotel(self):
        response = self._post("/admin-api/rooms/save/", {
            "room_number": "103", "price_per_night": "100", "hotel_id": self.other_hotel.id,
        }, user=self.manager)
        self.assertEqual(response.status_code, 200)
        room = Room.objects.get(room_number="103")
        self.assertEqual(room.hotel_id, self.hotel.id)

    def test_staff_create_edit_delete_and_protections(self):
        create = self._post("/admin-api/staff/save/", {
            "staff_name": "New Staff", "email": "newstaff@test.example",
            "staff_phone": "+233241234567", "role": "housekeeping",
            "hotel_id": self.hotel.id, "password": "NewStaffPass123",
        }, user=self.admin)
        self.assertEqual(create.status_code, 200)
        staff = Staff.objects.get(email="newstaff@test.example")

        edit = self._post("/admin-api/staff/save/", {
            "id": staff.id, "staff_name": "Renamed Staff", "email": "newstaff@test.example",
            "role": "accountant", "hotel_id": self.hotel.id,
        }, user=self.admin)
        self.assertEqual(edit.status_code, 200)
        staff.refresh_from_db()
        self.assertEqual(staff.role, "accountant")

        delete = self._post("/admin-api/staff/delete/", {"id": staff.id}, user=self.admin)
        self.assertEqual(delete.status_code, 200)
        self.assertFalse(Staff.objects.filter(pk=staff.id).exists())

        # Cannot delete your own account or admin accounts
        self.assertEqual(self._post("/admin-api/staff/delete/", {"id": self.admin.id}, user=self.admin).status_code, 400)
        other_admin = Staff.objects.create_user(
            username="crudadmin2@test.example", email="crudadmin2@test.example",
            password="AdminPass123", staff_name="CRUD Admin 2", role="admin",
        )
        self.assertEqual(self._post("/admin-api/staff/delete/", {"id": other_admin.id}, user=self.admin).status_code, 403)

    def test_hotel_create_admin_only(self):
        create = self._post("/admin-api/hotels/save/", {
            "hotel_name": "New Resort", "hotel_email": "resort@test.example",
            "hotel_phone": "+233200000002", "hotel_address": "3 Beach Rd", "category": "RESORT",
        }, user=self.admin)
        self.assertEqual(create.status_code, 200)
        self.assertTrue(Hotel.objects.filter(hotel_email="resort@test.example").exists())

        denied = self._post("/admin-api/hotels/save/", {
            "hotel_name": "Nope", "hotel_email": "nope@test.example",
            "hotel_phone": "+233200000003", "hotel_address": "4 St", "category": "HOTEL",
        }, user=self.manager)
        self.assertEqual(denied.status_code, 403)

    def test_anonymous_is_blocked(self):
        response = self._post("/admin-api/rooms/save/", {"room_number": "1"}, user=None)
        self.assertIn(response.status_code, (302, 403))

    def test_admin_management_page_renders(self):
        client = Client()
        client.force_login(self.admin)
        response = client.get(reverse("admin_management"))
        self.assertEqual(response.status_code, 200)


class StaffDashboardOperationsTests(TestCase):
    """Dashboard operations: check-in/out, housekeeping, maintenance, assign room, CSV export."""

    def setUp(self):
        self.hotel = Hotel.objects.create(
            hotel_name="Ops Hotel", hotel_email="ops@test.example",
            hotel_address="1 Ops St", hotel_phone="+233200000010",
        )
        self.room = Room.objects.create(
            hotel=self.hotel, room_number="201", floor=2, status="AVAILABLE",
            housekeeping_status="DIRTY", price_per_night="180.00",
        )
        self.guest = self._make_guest("ops-guest@example.com", "Ops Guest")
        self.receptionist = Staff.objects.create_user(
            username="reception@test.example", email="reception@test.example",
            password="ReceptionPass123", staff_name="Ops Receptionist", role="receptionist",
            hotel=self.hotel,
        )
        self.housekeeper = Staff.objects.create_user(
            username="hk@test.example", email="hk@test.example",
            password="HousekeepingPass123", staff_name="Ops Housekeeper", role="housekeeping",
            hotel=self.hotel,
        )
        self.accountant = Staff.objects.create_user(
            username="acc@test.example", email="acc@test.example",
            password="AccountantPass123", staff_name="Ops Accountant", role="accountant",
            hotel=self.hotel,
        )

    def _make_guest(self, email, name):
        from apps.guests.models import Guest

        return Guest.objects.create(
            guest_email=email, guest_name=name, guest_phone="+233241111111",
            id_number="GHA-123456789-0", nationality="Ghana",
        )

    def _make_reservation(self, status="Pending"):
        return Reservation.objects.create(
            guest=self.guest, hotel=self.hotel, status=status,
            # An hour ago, but never before midnight: the desk lists today's arrivals,
            # so a run just after midnight must not push check-in to yesterday.
            check_in=max(
                timezone.now() - timezone.timedelta(hours=1),
                timezone.localtime().replace(hour=0, minute=0, second=0, microsecond=0),
            ),
            check_out=timezone.now() + timezone.timedelta(days=1),
        )

    def _post(self, url, payload, user):
        client = Client()
        client.force_login(user)
        return client.post(url, data=json.dumps(payload), content_type="application/json")

    def test_dashboard_pages_render_for_their_roles(self):
        checks = [
            (self.receptionist, "/receptionist/"),
            (self.housekeeper, "/housekeeping/"),
            (self.accountant, "/accountant/"),
        ]
        for user, url in checks:
            client = Client()
            client.force_login(user)
            self.assertEqual(client.get(url).status_code, 200, url)

        # Each dashboard shows its own role's work
        def body(user, url):
            client = Client()
            client.force_login(user)
            return client.get(url).content.decode()

        reservation = self._make_reservation(status="Confirmed")
        reception_body = body(self.receptionist, "/receptionist/")
        self.assertIn("Today at the desk", reception_body)
        self.assertIn("Ops Guest", reception_body)

        hk_body = body(self.housekeeper, "/housekeeping/")
        self.assertIn("Needs cleaning", hk_body)
        self.assertIn("Room 201", hk_body)  # dirty room from setUp
        self.assertIn("Report an issue", hk_body)

        from apps.billing.models import Invoice
        Invoice.objects.create(hotel=self.hotel, reservation=reservation, total_amount="100.00")
        acc_body = body(self.accountant, "/accountant/")
        self.assertIn("Waiting to be paid", acc_body)
        self.assertIn("Record payment", acc_body)
        self.assertIn("Export CSV", acc_body)

    def test_back_links_return_each_role_to_its_own_dashboard(self):
        manager = Staff.objects.create_user(
            username="back-manager@test.example", email="back-manager@test.example",
            password="ManagerPass123", staff_name="Back Manager", role="manager", hotel=self.hotel,
        )
        homes = {manager: "/manager/", self.receptionist: "/receptionist/",
                 self.accountant: "/accountant/", self.housekeeper: "/housekeeping/"}
        for user, home in homes.items():
            client = Client()
            client.force_login(user)
            body = client.get("/staff-profile/").content.decode()
            self.assertIn(f'href="{home}" aria-label="Back to Dashboard"', body, user.role)
            others = set(homes.values()) - {home}
            for other in others:
                self.assertNotIn(f'href="{other}" aria-label="Back to Dashboard"', body, user.role)

    def test_each_role_reaches_only_its_own_pages_and_actions(self):
        manager = Staff.objects.create_user(
            username="matrix-manager@test.example", email="matrix-manager@test.example",
            password="ManagerPass123", staff_name="Matrix Manager", role="manager", hotel=self.hotel,
        )
        pages = ["/admin-dashboard/", "/manager/", "/receptionist/", "/accountant/", "/housekeeping/",
                 "/staff/walkin/", "/admin-management/"]
        allowed = {
            manager: {"/manager/", "/accountant/", "/housekeeping/", "/admin-management/"},
            self.receptionist: {"/receptionist/", "/staff/walkin/"},
            self.accountant: {"/accountant/"},
            self.housekeeper: {"/housekeeping/"},
        }
        for user, ok in allowed.items():
            client = Client()
            client.force_login(user)
            for url in pages:
                expected = 200 if url in ok else 403
                self.assertEqual(client.get(url).status_code, expected, f"{user.role} {url}")

        # Actions outside a role's duties are refused
        self.assertEqual(self._post("/staff-api/checkin/", {"reservation_id": 1}, manager).status_code, 403)
        self.assertEqual(self._post("/staff-api/payments/record/", {"invoice_id": 1}, manager).status_code, 403)
        self.assertEqual(self._post("/staff-api/payments/record/", {"invoice_id": 1}, self.receptionist).status_code, 403)
        self.assertEqual(self._post("/staff-api/housekeeping/update/", {"room_id": self.room.id, "status": "CLEAN"},
                                    self.receptionist).status_code, 403)
        self.assertEqual(self._post("/staff-api/maintenance/report/", {"room_id": self.room.id, "issue": "Leaking tap"},
                                    self.accountant).status_code, 403)

        # Housekeeping can report an issue; only a manager can close (sign off) it
        report = self._post("/staff-api/maintenance/report/", {"room_id": self.room.id, "issue": "Leaking tap"},
                            self.housekeeper)
        self.assertEqual(report.status_code, 201)
        from apps.rooms.models import Maintenance
        task = Maintenance.objects.get(room=self.room)
        self.assertEqual(self._post("/staff-api/maintenance/update/", {"task_id": task.id, "status": "CLOSED"},
                                    self.housekeeper).status_code, 403)
        self.assertEqual(self._post("/staff-api/maintenance/update/", {"task_id": task.id, "status": "CLOSED"},
                                    manager).status_code, 200)

    def test_sidebar_renders_and_manager_admin_can_view_finance_and_housekeeping(self):
        admin = Staff.objects.create_user(
            username="opsadmin@test.example", email="opsadmin@test.example",
            password="AdminPass123", staff_name="Ops Admin", role="admin", hotel=self.hotel,
        )
        manager = Staff.objects.create_user(
            username="opsmanager@test.example", email="opsmanager@test.example",
            password="ManagerPass123", staff_name="Ops Manager", role="manager", hotel=self.hotel,
        )
        checks = [
            (self.receptionist, "/receptionist/"),
            (self.accountant, "/accountant/"),
            (self.housekeeper, "/housekeeping/"),
            (admin, "/manager/"),
            (admin, "/accountant/"),
            (admin, "/housekeeping/"),
            (admin, "/admin-management/"),
            (manager, "/accountant/"),
            (manager, "/housekeeping/"),
        ]
        for user, url in checks:
            client = Client()
            client.force_login(user)
            response = client.get(url)
            self.assertEqual(response.status_code, 200, url)
            self.assertIn("sidebar hide-mobile", response.content.decode(), url)

    def test_assign_checkin_checkout_lifecycle(self):
        reservation = self._make_reservation(status="Confirmed")

        # No room yet -> check-in is rejected
        denied = self._post("/staff-api/checkin/", {"reservation_id": reservation.id}, self.receptionist)
        self.assertEqual(denied.status_code, 409)

        # Assign the room (free for these dates; its current status is unchanged)
        assign = self._post("/staff-api/assign-room/", {
            "reservation_id": reservation.id, "room_id": self.room.id,
        }, self.receptionist)
        self.assertEqual(assign.status_code, 200)
        self.room.refresh_from_db()
        self.assertEqual(self.room.status, "AVAILABLE")

        # The room is still dirty from setUp -> not ready for check-in
        dirty = self._post("/staff-api/checkin/", {"reservation_id": reservation.id}, self.receptionist)
        self.assertEqual(dirty.status_code, 409)
        self.assertIn("not ready", dirty.json()["detail"])
        self.room.housekeeping_status = "CLEAN"
        self.room.save(update_fields=["housekeeping_status"])

        # Check in
        checkin = self._post("/staff-api/checkin/", {"reservation_id": reservation.id}, self.receptionist)
        self.assertEqual(checkin.status_code, 200)
        reservation.refresh_from_db()
        self.room.refresh_from_db()
        self.assertEqual(reservation.status, "Checked_In")
        self.assertEqual(self.room.status, "OCCUPIED")

        # Double check-in rejected
        again = self._post("/staff-api/checkin/", {"reservation_id": reservation.id}, self.receptionist)
        self.assertEqual(again.status_code, 409)

        # Check out -> room available + dirty for housekeeping
        checkout = self._post("/staff-api/checkout/", {"reservation_id": reservation.id}, self.receptionist)
        self.assertEqual(checkout.status_code, 200)
        reservation.refresh_from_db()
        self.room.refresh_from_db()
        self.assertEqual(reservation.status, "Checked_Out")
        self.assertEqual(self.room.status, "AVAILABLE")
        self.assertEqual(self.room.housekeeping_status, "DIRTY")

    def test_housekeeping_and_maintenance_updates(self):
        from apps.rooms.models import Maintenance

        # Mark room clean
        clean = self._post("/staff-api/housekeeping/update/", {
            "room_id": self.room.id, "status": "CLEAN",
        }, self.housekeeper)
        self.assertEqual(clean.status_code, 200)
        self.room.refresh_from_db()
        self.assertEqual(self.room.housekeeping_status, "CLEAN")

        # Advance a maintenance task
        task = Maintenance.objects.create(room=self.room, issue="Broken AC", status="OPEN")
        start = self._post("/staff-api/maintenance/update/", {
            "task_id": task.id, "status": "IN_PROGRESS",
        }, self.housekeeper)
        self.assertEqual(start.status_code, 200)
        resolve = self._post("/staff-api/maintenance/update/", {
            "task_id": task.id, "status": "RESOLVED",
        }, self.housekeeper)
        self.assertEqual(resolve.status_code, 200)
        task.refresh_from_db()
        self.assertEqual(task.status, "RESOLVED")

    def test_role_guards_and_no_hotel_message(self):
        # Housekeeper cannot check in
        denied = self._post("/staff-api/checkin/", {"reservation_id": 1}, self.housekeeper)
        self.assertEqual(denied.status_code, 403)

        # Receptionist without a hotel gets a clear message
        unassigned = Staff.objects.create_user(
            username="unassigned@test.example", email="unassigned@test.example",
            password="UnassignedPass123", staff_name="No Hotel", role="receptionist",
        )
        response = self._post("/staff-api/checkin/", {"reservation_id": 1}, unassigned)
        self.assertEqual(response.status_code, 400)
        self.assertIn("not assigned to a hotel", response.json()["detail"])

        # Anonymous is blocked
        anon = Client().post("/staff-api/checkin/", data=json.dumps({"reservation_id": 1}), content_type="application/json")
        self.assertEqual(anon.status_code, 403)

    def test_accountant_export_csv(self):
        client = Client()
        client.force_login(self.accountant)
        response = client.get("/staff-api/export/csv/")
        self.assertEqual(response.status_code, 200)
        self.assertEqual(response["Content-Type"], "text/csv; charset=utf-8")
        self.assertIn("Invoice #", response.content.decode())

        # Unassigned accountant is blocked from exporting everything
        unassigned = Staff.objects.create_user(
            username="acc-unassigned@test.example", email="acc-unassigned@test.example",
            password="AccountantPass123", staff_name="No Hotel Acc", role="accountant",
        )
        client = Client()
        client.force_login(unassigned)
        denied = client.get("/staff-api/export/csv/")
        self.assertEqual(denied.status_code, 400)
        self.assertIn("not assigned to a hotel", denied.json()["detail"])

    def test_guest_search_finds_guests_and_requires_role(self):
        client = Client()
        client.force_login(self.receptionist)
        response = client.get("/staff-api/guests/search/", {"q": "ops-guest"})
        self.assertEqual(response.status_code, 200)
        results = response.json()["results"]
        self.assertEqual(len(results), 1)
        self.assertEqual(results[0]["guest_email"], "ops-guest@example.com")
        self.assertEqual(results[0]["guest_name"], "Ops Guest")

        # Empty query returns no results
        empty = client.get("/staff-api/guests/search/")
        self.assertEqual(empty.json()["results"], [])

        # Housekeepers are not allowed to search guests
        denied = Client()
        denied.force_login(self.housekeeper)
        blocked = denied.get("/staff-api/guests/search/", {"q": "ops"})
        self.assertEqual(blocked.status_code, 403)

    def test_record_payment_updates_invoice_status(self):
        from apps.billing.models import Invoice, Payment

        reservation = self._make_reservation()
        invoice = Invoice.objects.create(hotel=self.hotel, reservation=reservation, total_amount="100.00")

        # Partial payment -> invoice becomes partial
        partial = self._post("/staff-api/payments/record/", {
            "invoice_id": invoice.id, "amount": "40.00", "method": "Cash",
        }, self.accountant)
        self.assertEqual(partial.status_code, 200)
        invoice.refresh_from_db()
        self.assertEqual(invoice.status, "partial")
        self.assertEqual(Payment.objects.filter(invoice=invoice).count(), 1)

        # Overpayment is rejected
        overpay = self._post("/staff-api/payments/record/", {
            "invoice_id": invoice.id, "amount": "1000.00", "method": "Cash",
        }, self.accountant)
        self.assertEqual(overpay.status_code, 400)

        # Remaining balance -> invoice becomes paid
        full = self._post("/staff-api/payments/record/", {
            "invoice_id": invoice.id, "amount": "60.00", "method": "Mobile_Money",
        }, self.accountant)
        self.assertEqual(full.status_code, 200)
        invoice.refresh_from_db()
        self.assertEqual(invoice.status, "paid")

        # Already-paid invoices reject further payments with a clear message
        already_paid = self._post("/staff-api/payments/record/", {
            "invoice_id": invoice.id, "amount": "10.00", "method": "Cash",
        }, self.accountant)
        self.assertEqual(already_paid.status_code, 409)
        self.assertIn("already fully paid", already_paid.json()["detail"])

        # Bad method / bad amount are rejected
        bad_method = self._post("/staff-api/payments/record/", {
            "invoice_id": invoice.id, "amount": "10.00", "method": "Bitcoin",
        }, self.accountant)
        self.assertEqual(bad_method.status_code, 400)
        bad_amount = self._post("/staff-api/payments/record/", {
            "invoice_id": invoice.id, "amount": "0", "method": "Cash",
        }, self.accountant)
        self.assertEqual(bad_amount.status_code, 400)

        # Receptionists cannot record payments
        denied = self._post("/staff-api/payments/record/", {
            "invoice_id": invoice.id, "amount": "10.00", "method": "Cash",
        }, self.receptionist)
        self.assertEqual(denied.status_code, 403)
