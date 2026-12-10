import hashlib
import hmac
import json
from decimal import Decimal
from datetime import datetime, timezone
from unittest.mock import Mock, patch

from django.test import Client, TestCase, override_settings
from django.urls import reverse

from apps.guests.models import Guest
from apps.accounts.models import Staff
from apps.hotels.models import Hotel
from apps.reservations.models import Reservation
from apps.rooms.models import Room, RoomType

from .models import Invoice, Payment

# Create your tests here.


class PaystackBillingTests(TestCase):
	def setUp(self):
		hotel = Hotel.objects.create(
			hotel_name="Paystack Hotel",
			hotel_email="paystack@example.com",
			hotel_address="1 Billing Street",
			hotel_phone="+233200000000",
		)
		room_type = RoomType.objects.create(
			type_name="Suite",
			price_per_night=Decimal("200.00"),
			description="A suite",
		)
		room = Room.objects.create(hotel=hotel, room_type=room_type, room_number="201", floor=2)
		guest = Guest.objects.create(
			guest_name="Paystack Guest",
			guest_phone="+233201234567",
			guest_email="paystack-guest@example.com",
			id_number="P1234567",
			nationality="Ghanaian",
		)
		reservation = Reservation.objects.create(
			guest=guest,
			check_in=datetime(2027, 6, 1, 14, 0, tzinfo=timezone.utc),
			check_out=datetime(2027, 6, 4, 11, 0, tzinfo=timezone.utc),
			status=Reservation.ReservationStatus.CONFIRMED,
		)
		self.invoice = Invoice.objects.create(hotel=hotel, reservation=reservation, total_amount=Decimal("500.00"))
		self.room = room
		self.hotel = hotel
		guest.set_password("GuestPass123")
		guest.save()
		self.client.post(
			reverse("api_login"),
			data=json.dumps({"email": guest.guest_email, "password": "GuestPass123"}),
			content_type="application/json",
		)

	def checkout(self, client=None):
		return (client or self.client).post(
			reverse("paystack_checkout"),
			data=json.dumps({"invoice_id": self.invoice.id}),
			content_type="application/json",
		)

	def staff_client(self, role, hotel):
		email = f"{role}-{hotel.pk}@stayhub.local"
		user = Staff.objects.create_user(username=email, email=email, password="Passw0rd!x",
										 staff_name=role.title(), role=role, hotel=hotel)
		client = Client()
		client.force_login(user)
		return client

	def test_checkout_needs_sign_in(self):
		self.assertEqual(self.checkout(Client()).status_code, 401)

	@override_settings(PAYSTACK_SECRET_KEY="test-secret")
	def test_other_guest_cannot_start_checkout(self):
		other = Guest.objects.create(guest_name="Other", guest_phone="+233209999999",
									 guest_email="other-guest@stayhub.local", nationality="Ghanaian")
		other.set_password("OtherPass123")
		other.save()
		client = Client()
		client.post(reverse("api_login"), data=json.dumps({"email": other.guest_email, "password": "OtherPass123"}),
					content_type="application/json")
		with patch("apps.billing.views.requests.post") as mock_post:
			self.assertEqual(self.checkout(client).status_code, 404)
		mock_post.assert_not_called()

	@override_settings(PAYSTACK_SECRET_KEY="test-secret")
	def test_staff_checkout_is_limited_to_their_hotel_and_duties(self):
		other_hotel = Hotel.objects.create(hotel_name="Elsewhere", hotel_email="else@example.com",
										   hotel_address="2 Road", hotel_phone="+233200000009")
		ok = Mock(ok=True)
		ok.json.return_value = {"status": True, "data": {"authorization_url": "https://x", "reference": "r"}}
		with patch("apps.billing.views.requests.post", return_value=ok):
			self.assertEqual(self.checkout(self.staff_client("receptionist", self.hotel)).status_code, 201)
			self.assertEqual(self.checkout(self.staff_client("receptionist", other_hotel)).status_code, 404)
			self.assertEqual(self.checkout(self.staff_client("housekeeping", self.hotel)).status_code, 404)

	@override_settings(PAYSTACK_SECRET_KEY="test-secret", PAYSTACK_RETURN_URL="http://testserver/booking/")
	def test_paystack_checkout_initializes(self):
		mock_response = Mock()
		mock_response.ok = True
		mock_response.json.return_value = {
			"status": True,
			"data": {
				"authorization_url": "https://paystack.example/checkout",
				"reference": "ref-123",
			},
		}

		with patch("apps.billing.views.requests.post", return_value=mock_response) as mock_post:
			response = self.client.post(
				reverse("paystack_checkout"),
				data=json.dumps({"invoice_id": self.invoice.id}),
				content_type="application/json",
			)

		self.assertEqual(response.status_code, 201)
		self.assertEqual(response.json()["reference"], "ref-123")
		self.assertEqual(response.json()["authorization_url"], "https://paystack.example/checkout")
		# The standard checkout stays on the booking callback, uses GHS, and does
		# not force a payment channel (card / mobile money choice is left to Paystack).
		sent_payload = mock_post.call_args.kwargs["json"]
		self.assertEqual(sent_payload["currency"], "GHS")
		self.assertNotIn("channels", sent_payload)
		self.assertIn("/booking/", sent_payload["callback_url"])

	@override_settings(PAYSTACK_SECRET_KEY="test-secret", BASE_URL="https://www.stayhub.eantow-dev.me", PAYSTACK_FALLBACK_EMAIL="")
	def test_reserved_guest_email_is_replaced_for_paystack(self):
		guest = self.invoice.reservation.guest
		guest.guest_email = "demo.guest@stayhub.test"
		guest.save()
		mock_response = Mock(ok=True)
		mock_response.json.return_value = {"status": True, "data": {"authorization_url": "https://x", "reference": "r"}}
		with patch("apps.billing.views.requests.post", return_value=mock_response) as mock_post:
			response = self.client.post(
				reverse("paystack_checkout"),
				data=json.dumps({"invoice_id": self.invoice.id}),
				content_type="application/json",
			)
		self.assertEqual(response.status_code, 201)
		self.assertEqual(mock_post.call_args.kwargs["json"]["email"], "payments@stayhub.eantow-dev.me")

	@override_settings(PAYSTACK_SECRET_KEY="test-secret")
	def test_paystack_refusal_is_not_reported_as_a_connection_problem(self):
		mock_response = Mock(ok=False, status_code=400, text='{"message":"Invalid Email Address Passed"}')
		with patch("apps.billing.views.requests.post", return_value=mock_response):
			response = self.client.post(
				reverse("paystack_checkout"),
				data=json.dumps({"invoice_id": self.invoice.id}),
				content_type="application/json",
			)
		self.assertEqual(response.status_code, 502)
		self.assertNotIn("internet connection", response.json()["detail"])

	@override_settings(PAYSTACK_SECRET_KEY="test-secret")
	def test_paystack_webhook_records_successful_payment(self):
		payload = {
			"event": "charge.success",
			"data": {
				"reference": "ref-456",
				"amount": 50000,
				"metadata": {"invoice_id": self.invoice.id},
			},
		}
		body = json.dumps(payload).encode("utf-8")
		signature = hmac.new(b"test-secret", msg=body, digestmod=hashlib.sha512).hexdigest()

		response = self.client.post(
			reverse("paystack_webhook"),
			data=body,
			content_type="application/json",
			**{"HTTP_X_PAYSTACK_SIGNATURE": signature},
		)

		self.assertEqual(response.status_code, 200)
		payment = Payment.objects.get(provider_reference="ref-456")
		self.assertEqual(payment.method, Payment.PaymentMethod.PAYSTACK)
		self.assertEqual(payment.status, Payment.PaymentStatus.SUCCESS)
		self.invoice.refresh_from_db()
		self.assertEqual(self.invoice.status, Invoice.InvoiceStatus.PAID)

	def _paystack_verify_response(self, reference, amount_pesewas):
		mock_response = Mock()
		mock_response.ok = True
		mock_response.json.return_value = {
			"status": True,
			"data": {
				"status": "success",
				"reference": reference,
				"amount": amount_pesewas,
				"paid_at": "2027-06-01T00:00:00.000Z",
			},
		}
		return mock_response

	@override_settings(PAYSTACK_SECRET_KEY="test-secret")
	def test_paystack_verify_records_full_payment_and_confirms_reservation(self):
		self.invoice.reservation.status = Reservation.ReservationStatus.PENDING
		self.invoice.reservation.save(update_fields=["status"])
		reference = f"inv-{self.invoice.id}-{self.invoice.reservation_id}"

		with patch("apps.billing.views.requests.get", return_value=self._paystack_verify_response(reference, 50000)):
			response = self.client.get(reverse("paystack_verify", args=[reference]))

		self.assertEqual(response.status_code, 200)
		self.assertEqual(response.json()["status"], "success")
		payment = Payment.objects.get(provider_reference=reference)
		self.assertEqual(payment.amount, Decimal("500.00"))
		self.assertEqual(payment.method, Payment.PaymentMethod.PAYSTACK)
		self.invoice.refresh_from_db()
		self.assertEqual(self.invoice.status, Invoice.InvoiceStatus.PAID)
		self.invoice.reservation.refresh_from_db()
		self.assertEqual(self.invoice.reservation.status, Reservation.ReservationStatus.CONFIRMED)

	@override_settings(PAYSTACK_SECRET_KEY="test-secret")
	def test_verify_accepts_real_checkout_references_and_points_to_bookings(self):
		# Checkout references carry a random suffix: inv-<invoice>-<reservation>-<hex>.
		self.invoice.reservation.status = Reservation.ReservationStatus.PENDING
		self.invoice.reservation.save(update_fields=["status"])
		reference = f"inv-{self.invoice.id}-{self.invoice.reservation_id}-7f288cc2"
		with patch("apps.billing.views.requests.get", return_value=self._paystack_verify_response(reference, 50000)):
			response = self.client.get(reverse("paystack_verify", args=[reference]))
		self.assertEqual(response.status_code, 200)
		body = response.json()
		self.assertEqual(body["reservation_id"], self.invoice.reservation_id)
		self.assertEqual(body["invoice_id"], self.invoice.id)
		self.assertEqual(body["redirect_url"], f"{reverse('my_bookings')}?paid={self.invoice.reservation_id}")
		self.invoice.reservation.refresh_from_db()
		self.assertEqual(self.invoice.reservation.status, Reservation.ReservationStatus.CONFIRMED)

		bookings = self.client.get(body["redirect_url"])
		self.assertContains(bookings, "Payment received")
		self.assertContains(bookings, self.invoice.reservation.reference)

	@override_settings(PAYSTACK_SECRET_KEY="test-secret")
	def test_verify_sends_desk_staff_to_the_reservations_list(self):
		reference = f"inv-{self.invoice.id}-{self.invoice.reservation_id}-abcd1234"
		client = self.staff_client("receptionist", self.hotel)
		with patch("apps.billing.views.requests.get", return_value=self._paystack_verify_response(reference, 50000)):
			response = client.get(reverse("paystack_verify", args=[reference]))
		self.assertEqual(response.status_code, 200)
		self.assertTrue(response.json()["redirect_url"].startswith(reverse("staff_reservations") + "?paid="))

	@override_settings(PAYSTACK_SECRET_KEY="test-secret")
	def test_paystack_verify_records_balance_due_after_partial_payment(self):
		# The guest already paid GH₵200 by cash, so the Paystack charge is only
		# for the GH₵300 balance. The callback must record it even though the
		# charged amount is below the invoice total.
		Payment.objects.create(
			invoice=self.invoice,
			hotel=self.invoice.hotel,
			amount=Decimal("200.00"),
			method=Payment.PaymentMethod.CASH,
			status=Payment.PaymentStatus.SUCCESS,
		)
		self.invoice.reservation.status = Reservation.ReservationStatus.PENDING
		self.invoice.reservation.save(update_fields=["status"])
		reference = f"inv-{self.invoice.id}-{self.invoice.reservation_id}"

		with patch("apps.billing.views.requests.get", return_value=self._paystack_verify_response(reference, 30000)):
			response = self.client.get(reverse("paystack_verify", args=[reference]))

		self.assertEqual(response.status_code, 200)
		self.assertEqual(response.json()["status"], "success")
		self.invoice.refresh_from_db()
		self.assertEqual(self.invoice.status, Invoice.InvoiceStatus.PAID)
		self.assertEqual(Payment.objects.filter(invoice=self.invoice).count(), 2)
		self.invoice.reservation.refresh_from_db()
		self.assertEqual(self.invoice.reservation.status, Reservation.ReservationStatus.CONFIRMED)

	@override_settings(PAYSTACK_SECRET_KEY="test-secret")
	def test_paystack_verify_is_idempotent_after_webhook(self):
		# Webhook already recorded the charge and marked the invoice paid; the
		# browser callback must not create a duplicate payment.
		reference = f"inv-{self.invoice.id}-{self.invoice.reservation_id}"
		Payment.objects.create(
			invoice=self.invoice,
			hotel=self.invoice.hotel,
			amount=Decimal("500.00"),
			method=Payment.PaymentMethod.PAYSTACK,
			status=Payment.PaymentStatus.SUCCESS,
			provider_reference=reference,
		)
		self.invoice.status = Invoice.InvoiceStatus.PAID
		self.invoice.save(update_fields=["status"])

		with patch("apps.billing.views.requests.get", return_value=self._paystack_verify_response(reference, 50000)):
			response = self.client.get(reverse("paystack_verify", args=[reference]))

		self.assertEqual(response.status_code, 200)
		self.assertEqual(Payment.objects.filter(provider_reference=reference).count(), 1)
