"""Cancelling paid bookings (48-hour rule), automatic Paystack refunds, and staying on after leaving early."""

import json
from datetime import timedelta
from unittest.mock import patch

from django.test import Client, override_settings
from django.urls import reverse
from django.utils import timezone

from apps.billing import ledger, refunds
from apps.billing.models import Invoice, Payment
from apps.reservations.booking import BookingError, availability, changes, lifecycle
from apps.reservations.booking import payments as booking_payments
from apps.reservations.booking.dates import Stay
from apps.reservations.models import EarlyDeparture

from .tests_stay import D, S, StayBase, day

PAYSTACK_ON = override_settings(PAYSTACK_AUTO_REFUND=True, PAYSTACK_SECRET_KEY="sk_test_x")


class Base(StayBase):
    def paid_online(self, room, start, end, status=S.CONFIRMED, reference="inv-ref-1"):
        resv = self.book(room, start, end, status, paid=False)
        booking_payments.apply_payment(resv.invoice.pk, resv.invoice.total_amount, Payment.PaymentMethod.PAYSTACK,
                                       reference=reference)
        resv.refresh_from_db()
        return resv

    def guest_cancel(self, resv):
        from django.contrib.auth.hashers import make_password

        from apps.guests.models import Guest

        Guest.objects.filter(pk=self.guest.pk).update(password=make_password("Passw0rd!x"))
        client = Client()
        client.login(username="ama@x.test", password="Passw0rd!x")
        return client.post(reverse("api_guest_cancel_booking"), data=json.dumps({"reservation_id": resv.pk}),
                           content_type="application/json")


class CancellationPolicyTests(Base):
    def test_free_until_48_hours_before_check_in(self):
        accountant = self.staff("accountant")
        resv = self.book(self.r101, day(3), day(5))  # paid in cash, 3 days away
        terms = lifecycle.cancellation_terms(resv)
        self.assertTrue(terms.allowed and terms.free)
        self.assertEqual((terms.keep, terms.refund), (0, D("274.40")))

        response = self.guest_cancel(resv)
        self.assertEqual(response.status_code, 200, response.content)
        self.assertIn("refund you GH₵274.40", response.json()["detail"])
        resv.refresh_from_db()
        self.assertEqual((resv.status, resv.cancelled_by), (S.CANCELLED, "guest"))
        self.assertEqual(resv.invoice.status, Invoice.InvoiceStatus.VOID)
        self.assertEqual(ledger.credit_due(resv.invoice), D("274.40"))
        self.assertIn("Accounts must refund", accountant.notifications.get().message)
        self.assertTrue(availability.is_free(self.r101, Stay(day(3), day(5))))

    def test_inside_48_hours_the_first_night_is_kept(self):
        resv = self.book(self.r101, day(1), day(3))  # tomorrow: inside 48 hours
        terms = lifecycle.cancellation_terms(resv)
        self.assertFalse(terms.free)
        self.assertEqual((terms.keep, terms.refund), (D("112.00"), D("162.40")))  # 100 + VAT kept
        self.assertEqual(self.guest_cancel(resv).status_code, 200)
        resv.refresh_from_db()
        self.assertEqual(resv.invoice.total_amount, D("112.00"))
        self.assertEqual(ledger.credit_due(resv.invoice), D("162.40"))

    def test_unpaid_is_free_and_check_in_time_passed_is_refused(self):
        unpaid = self.book(self.r101, day(1), day(3), S.PENDING, paid=False)
        terms = lifecycle.cancellation_terms(unpaid)
        self.assertTrue(terms.free)
        self.assertEqual(terms.refund, 0)
        late = self.book(self.r102, day(0, hour=0), day(2))
        self.assertFalse(lifecycle.cancellation_terms(late).allowed)
        self.assertEqual(self.guest_cancel(late).status_code, 409)

    def test_desk_can_waive_the_late_charge(self):
        desk = self.staff("receptionist")
        resv = self.book(self.r101, day(1), day(3))
        response = self.post(desk, "staff_cancel_reservation", {"reservation_id": resv.pk, "waive_fee": True})
        self.assertEqual(response.status_code, 200, response.content)
        resv.refresh_from_db()
        self.assertEqual(ledger.credit_due(resv.invoice), D("274.40"))
        kept = self.book(self.r102, day(1), day(3))
        self.post(desk, "staff_cancel_reservation", {"reservation_id": kept.pk})
        kept.refresh_from_db()
        self.assertEqual(ledger.credit_due(kept.invoice), D("162.40"))

    def test_booking_page_shows_the_policy_to_guest_and_desk(self):
        from django.contrib.auth.hashers import make_password

        from apps.guests.models import Guest

        late = self.book(self.r101, day(1), day(3))
        Guest.objects.filter(pk=self.guest.pk).update(password=make_password("Passw0rd!x"))
        guest = Client()
        guest.login(username="ama@x.test", password="Passw0rd!x")
        page = guest.get(reverse("reservation_detail", args=[late.pk]))
        self.assertContains(page, 'id="btn-guest-cancel"')
        self.assertContains(page, "the first night (GH₵112.00) is kept")
        desk = Client()
        desk.force_login(self.staff("receptionist"))
        page = desk.get(reverse("reservation_detail", args=[late.pk]))
        self.assertContains(page, 'id="cancel-waive"')
        self.assertContains(page, "refunds GH₵162.40")

    def test_no_show_keeps_the_bill(self):
        resv = self.book(self.r101, day(0, hour=0), day(2))
        lifecycle.cancel(resv, no_show=True)
        resv.refresh_from_db()
        self.assertEqual(ledger.credit_due(resv.invoice), 0)


@PAYSTACK_ON
class PaystackRefundTests(Base):
    def test_cancelling_an_online_payment_refunds_through_paystack(self):
        resv = self.paid_online(self.r101, day(3), day(5))
        with patch.object(refunds, "_call_paystack", return_value={"id": 991, "status": "pending"}) as call:
            response = self.guest_cancel(resv)
        self.assertEqual(response.status_code, 200, response.content)
        self.assertIn("on its way back", response.json()["detail"])
        call.assert_called_once()
        self.assertEqual(call.call_args.args[:2], ("inv-ref-1", D("274.40")))
        resv.refresh_from_db()
        refund = resv.invoice.payments.get(amount__lt=0)
        self.assertEqual((refund.method, refund.provider_reference), (Payment.PaymentMethod.PAYSTACK, "refund-991"))
        self.assertEqual(ledger.credit_due(resv.invoice), 0)
        self.assertTrue(self.guest.notifications.filter(message__contains="on its way back").exists())

        # Paystack later reports it failed: the money is owed again and accounts are told.
        accountant = self.staff("accountant")
        refunds.refund_event("refund.failed", {"id": 991, "transaction_reference": "inv-ref-1", "amount": 27440})
        refund.refresh_from_db()
        self.assertEqual(refund.status, Payment.PaymentStatus.FAILED)
        self.assertEqual(ledger.credit_due(resv.invoice), D("274.40"))
        self.assertIn("failed", accountant.notifications.get().message)

    def test_paystack_error_leaves_it_for_accounts(self):
        accountant = self.staff("accountant")
        resv = self.paid_online(self.r101, day(3), day(5))
        with patch.object(refunds, "_call_paystack", side_effect=refunds.RefundError("Insufficient balance")):
            self.guest_cancel(resv)
        resv.refresh_from_db()
        self.assertEqual(ledger.credit_due(resv.invoice), D("274.40"))
        self.assertTrue(accountant.notifications.filter(message__contains="Insufficient balance").exists())

    def test_cash_is_never_sent_to_paystack_and_refunds_are_capped(self):
        resv = self.book(self.r101, day(3), day(5))  # cash
        with patch.object(refunds, "_call_paystack") as call:
            self.guest_cancel(resv)
        call.assert_not_called()
        online = self.paid_online(self.r102, day(3), day(5), reference="inv-ref-2")
        lifecycle.cancel(online)
        with patch.object(refunds, "_call_paystack", return_value={"id": 5}):
            with self.assertRaises(BookingError):
                booking_payments.record_refund(online.invoice, "500", Payment.PaymentMethod.PAYSTACK)
            booking_payments.record_refund(online.invoice, "100", Payment.PaymentMethod.PAYSTACK, note="part")
        self.assertEqual(ledger.credit_due(online.invoice), D("174.40"))
        self.assertEqual(refunds.paystack_share(online.invoice), D("174.40"))

    def test_early_departure_overpayment_goes_back_automatically(self):
        resv = self.paid_online(self.r101, day(-1), day(4, 11), S.CHECKED_IN)
        request_obj = changes.request_early_departure(resv, timezone.localdate() + timedelta(days=1))
        with patch.object(refunds, "_call_paystack", return_value={"id": 7}):
            _, quote = changes.approve_early_departure(request_obj)
        self.assertEqual(quote.sent_to_paystack, D("224.00"))
        self.assertEqual(ledger.credit_due(resv.invoice), 0)


class StayOnAfterAllTests(Base):
    def setUp(self):
        super().setUp()
        self.resv = self.book(self.r101, day(-1), day(4, 11), S.CHECKED_IN)  # 5 nights
        self.full_total = self.resv.invoice.total_amount
        self.leave = timezone.localdate() + timedelta(days=1)
        self.request_obj = changes.request_early_departure(self.resv, self.leave, "meeting cancelled")
        changes.approve_early_departure(self.request_obj)
        self.request_obj.refresh_from_db()
        self.resv.refresh_from_db()

    def test_room_is_held_until_9am_on_the_departure_day(self):
        until = timezone.localtime(self.request_obj.retake_until)
        self.assertEqual((until.date(), until.hour, until.minute), (self.leave, 9, 0))
        later = Stay(day(2), day(3))
        self.assertFalse(availability.is_free(self.r101, later))  # held for the guest
        EarlyDeparture.objects.filter(pk=self.request_obj.pk).update(retake_until=timezone.now() - timedelta(minutes=1))
        self.assertTrue(availability.is_free(self.r101, later))   # window closed: free for others
        self.assertIsNone(changes.open_retake(self.resv))

    def test_guest_stays_on_pays_again_and_desk_can_waive_the_fee(self):
        desk = self.staff("receptionist")
        original = timezone.localdate(self.request_obj.original_check_out)
        quote = changes.quote_retake(self.request_obj, original)
        self.assertEqual((quote.nights, quote.charge), (3, D("336.00")))  # 3 × 100 + VAT

        from django.contrib.auth.hashers import make_password

        from apps.guests.models import Guest

        Guest.objects.filter(pk=self.guest.pk).update(password=make_password("Passw0rd!x"))
        client = Client()
        client.login(username="ama@x.test", password="Passw0rd!x")
        self.assertContains(client.get(reverse("guest_stay")), 'id="retake-box"')
        response = client.post(reverse("api_stay_departure"), content_type="application/json", data=json.dumps(
            {"reservation_id": self.resv.pk, "retake": True, "date": original.isoformat(), "reason": "flight moved"}))
        self.assertEqual(response.status_code, 200, response.content)
        self.resv.refresh_from_db()
        self.request_obj.refresh_from_db()
        self.assertEqual(Stay.of(self.resv).departure_date, original)
        self.assertEqual(self.request_obj.status, EarlyDeparture.Status.RETAKEN)
        self.assertEqual(self.resv.invoice.total_amount, self.full_total + D("112.00"))  # fee still on the bill
        self.assertIn("flight moved", desk.notifications.latest("pk").message)

        response = self.post(desk, "staff_departure_decide", {"id": self.request_obj.pk, "decision": "waive_retake_fee"})
        self.assertEqual(response.status_code, 200, response.content)
        self.resv.refresh_from_db()
        self.assertEqual(self.resv.invoice.total_amount, self.full_total)
        self.assertEqual(self.resv.invoice.balance_due, 0)
        with self.assertRaises(BookingError):
            changes.waive_retake_fee(EarlyDeparture.objects.get(pk=self.request_obj.pk))

    def test_limits(self):
        with self.assertRaises(BookingError):
            changes.quote_retake(self.request_obj, self.leave)  # must be after the current departure
        with self.assertRaises(BookingError):
            changes.quote_retake(self.request_obj, self.leave + timedelta(days=10))  # past the original
        EarlyDeparture.objects.filter(pk=self.request_obj.pk).update(retake_until=timezone.now() - timedelta(minutes=1))
        self.request_obj.refresh_from_db()
        with self.assertRaises(BookingError):
            changes.quote_retake(self.request_obj, self.leave + timedelta(days=1))


class MailBackendTests(StayBase):
    def test_backend_loads_and_explains_a_wrong_brevo_key(self):
        from smtplib import SMTPException

        from django.core.mail import EmailMessage, get_connection

        with override_settings(EMAIL_BACKEND="frontend.email_backend.BrevoEmailBackend", BREVO_API_KEY="xsmtpsib-abc"):
            connection = get_connection()
            with self.assertRaisesMessage(SMTPException, "xkeysib-"):
                connection.send_messages([EmailMessage("s", "b", "a@x.test", ["b@x.test"])])
