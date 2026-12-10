import hashlib
import hmac
import json
import logging
from decimal import Decimal
from urllib.parse import quote, urlencode, urlparse

import requests
from django.conf import settings
from django.http import HttpResponse, JsonResponse
from django.urls import reverse
from django.views.decorators.csrf import csrf_exempt
from django.views.decorators.http import require_http_methods
from django_filters.rest_framework import DjangoFilterBackend
from rest_framework.viewsets import ModelViewSet

from rest_framework.exceptions import ValidationError

from apps.common import roles
from apps.common.mixins import BranchScopedQuerysetMixin, is_global_user
from apps.common.permissions import HasDuty
from apps.reservations.booking import BookingError
from apps.reservations.models import Reservation
from .models import Invoice, Payment
from apps.reservations.booking import payments as booking_payments
from .serializers import InvoiceSerializer, PaymentSerializer


logger = logging.getLogger(__name__)


def _local_ghana_phone(value):
	"""Convert +233241234567 / 241234567 to Paystack's local format 0241234567."""
	phone = (value or "").strip()
	if phone.startswith("+"):
		phone = phone[1:]
	if phone.startswith("233"):
		phone = phone[3:]
	if phone and not phone.startswith("0"):
		phone = f"0{phone}"
	return phone


MOBILE_MONEY_PROVIDERS = {"mtn": "MTN Mobile Money", "vodafone": "Vodafone Cash", "atl": "AirtelTigo Money"}


# Domains that can never receive mail, so Paystack refuses them.
RESERVED_EMAIL_SUFFIXES = (".test", ".example", ".invalid", ".localhost", ".local")
RESERVED_EMAIL_DOMAINS = ("example.com", "example.net", "example.org")


def _is_reserved_email(email):
	domain = (email or "").rsplit("@", 1)[-1].strip().lower()
	return domain.endswith(RESERVED_EMAIL_SUFFIXES) or domain in RESERVED_EMAIL_DOMAINS


def _paystack_email(guest_email, request):
	"""The email to send Paystack: the guest's own unless its domain is reserved."""
	if not _is_reserved_email(guest_email):
		return guest_email
	if settings.PAYSTACK_FALLBACK_EMAIL:
		return settings.PAYSTACK_FALLBACK_EMAIL
	for host in (urlparse(settings.BASE_URL).hostname, request.get_host().split(":")[0]):
		host = (host or "").lower().removeprefix("www.")
		if "." in host and not _is_reserved_email(f"x@{host}"):
			return f"payments@{host}"
	return guest_email


class PaystackRejected(ValueError):
	"""Paystack answered, but refused the request."""


def _initialize_paystack_transaction(invoice, request, callback_url_name="booking", channels=None, mobile_money=None):
	if not settings.PAYSTACK_SECRET_KEY:
		raise ValueError("PAYSTACK_SECRET_KEY is not configured")

	guest = invoice.reservation.guest
	amount_kobo = int(Decimal(invoice.balance_due) * 100)
	payload = {
		"email": _paystack_email(guest.guest_email, request),
		"amount": str(amount_kobo),
		"currency": "GHS",
		"reference": booking_payments.new_reference(invoice),
		# Build this from the incoming request so localhost, ngrok, staging,
		# and the eventual production domain all return to the correct host.
		"callback_url": request.build_absolute_uri(reverse(callback_url_name)),
		"metadata": {
			"invoice_id": invoice.id,
			"reservation_id": invoice.reservation_id,
			"guest_name": guest.guest_name,
			"guest_phone": guest.guest_phone,
		},
	}
	if channels:
		payload["channels"] = channels
	if mobile_money:
		payload["mobile_money"] = mobile_money
	response = requests.post(
		"https://api.paystack.co/transaction/initialize",
		json=payload,
		headers={
			"Authorization": f"Bearer {settings.PAYSTACK_SECRET_KEY}",
		},
		timeout=20,
	)
	if not response.ok:
		raise PaystackRejected(
			f"Paystack API returned {response.status_code}: {response.text}"
		)
	data = response.json()
	if not data.get("status"):
		raise PaystackRejected(data.get("message") or "Paystack initialization failed")
	return data["data"]


@require_http_methods(["GET"])
def verify_paystack_payment(request, reference):
    """Verify a Paystack payment by reference."""
    if not settings.PAYSTACK_SECRET_KEY:
        return JsonResponse({"detail": "Online payment isn't available right now. Please try again later."}, status=503)
    
    try:
        response = requests.get(
            f"https://api.paystack.co/transaction/verify/{quote(reference, safe='')}",
            headers={
                "Authorization": f"Bearer {settings.PAYSTACK_SECRET_KEY}",
            },
            timeout=20,
        )
        if not response.ok:
            logger.warning("Paystack verify returned %s for %s", response.status_code, reference)
            return JsonResponse({"detail": "We couldn't confirm the payment with Paystack yet. Please refresh this page in a moment."}, status=502)
        
        data = response.json()
        if not data.get("status"):
            return JsonResponse({"detail": "Paystack couldn't confirm this payment. If you were charged, contact the hotel with your reference."}, status=400)
        
        payment_data = data.get("data", {})
        status = payment_data.get("status")
        paid_at = payment_data.get("paid_at")

        # Paystack reports the amount in the smallest currency unit
        # (pesewas for GHS), so divide by 100. Defensively default to 0 so a
        # malformed payload can never crash the callback page.
        try:
            amount = Decimal(str(payment_data.get("amount", 0))) / Decimal("100")
        except (TypeError, ValueError, ArithmeticError):
            amount = Decimal("0")

        # Complete the matching invoice/reservation only after Paystack has
        # verified a successful transaction. References are generated as
        # inv-{invoice_id}-{reservation_id} during checkout initialization.
        #
        # The checkout is initialized for invoice.balance_due (not
        # total_amount), so a successful charge may settle the whole invoice OR
        # just the remaining balance after earlier partial payments. Record
        # whatever was charged and recompute the invoice status from the total
        # amount paid, exactly like the webhook does.
        payment_recorded = False
        booking_confirmed = False
        room_conflict = False
        invoice_id, reservation_id = booking_payments.parse_reference(reference)
        if status == "success" and amount > 0:
            if invoice_id and Invoice.objects.filter(pk=invoice_id, reservation_id=reservation_id).exists():
                outcome = booking_payments.apply_payment(
                    invoice_id, amount, Payment.PaymentMethod.PAYSTACK,
                    reference=reference, provider_response=data,
                )
                if outcome is not None:
                    payment_recorded = True
                    booking_confirmed = outcome.confirmed
                    room_conflict = outcome.conflict

        if status == "success" and not payment_recorded:
            return JsonResponse({"detail": "We couldn't match this payment to a booking. Please contact the hotel with your payment reference."}, status=400)
        
        return JsonResponse({
            "detail": "Payment verified.",
            "reference": reference,
            "status": status,
            "amount": str(amount),
            "paid_at": paid_at,
            "gateway_response": payment_data.get("gateway_response"),
            "booking_confirmed": booking_confirmed,
            "room_conflict": room_conflict,
            "invoice_id": invoice_id,
            "reservation_id": reservation_id,
            "redirect_url": _after_payment_url(request.user, reservation_id, room_conflict),
        })
    except requests.RequestException as exc:
        logger.warning("Paystack verify failed for %s: %s", reference, exc)
        return JsonResponse({"detail": "We couldn't reach Paystack to confirm the payment. Please refresh this page in a moment."}, status=503)


def _after_payment_url(user, reservation_id, room_conflict=False):
	"""Where the browser goes once Paystack confirms: the payer's bookings list."""
	name = "staff_reservations" if roles.is_staff_member(user) else "my_bookings"
	params = {"paid": reservation_id or ""}
	if room_conflict:
		params["conflict"] = 1
	return f"{reverse(name)}?{urlencode(params)}"


def _can_pay_invoice(user, invoice):
	"""The booking's own guest, or front-desk / billing staff at its hotel (admins anywhere)."""
	if roles.is_staff_member(user):
		if not (roles.can(user, roles.FRONT_DESK) or roles.can(user, roles.BILLING)):
			return False
		return is_global_user(user) or invoice.hotel_id == user.hotel_id
	guest = invoice.reservation.guest if invoice.reservation else None
	email = (getattr(user, "email", "") or "").lower()
	return bool(guest and email and email == (guest.guest_email or "").lower())


@require_http_methods(["POST"])
def create_paystack_checkout(request):
	try:
		payload = json.loads(request.body.decode("utf-8")) if request.body else {}
	except json.JSONDecodeError:
		return JsonResponse({"detail": "We couldn't read that request. Please refresh the page and try again."}, status=400)

	invoice_id = payload.get("invoice_id")
	if not invoice_id:
		return JsonResponse({"detail": "We couldn't find the invoice for this booking. Please go back and try again."}, status=400)

	# Walk-in bookings pay by mobile money only — the staff member collects
	# the client's number and provider, then the client confirms the charge.
	callback_url_name = payload.get("callback_url_name") or "booking"
	if callback_url_name not in ("booking", "walkin_booking"):
		callback_url_name = "booking"
	payment_method = (payload.get("payment_method") or "").lower()
	channels = None
	mobile_money = None
	if payment_method == "mobile_money":
		channels = ["mobile_money"]
		provider = (payload.get("mobile_money_provider") or "").strip().lower()
		phone = _local_ghana_phone(payload.get("mobile_money_phone"))
		# Ghana mobile money requires a 10-digit local number (e.g. 0241234567).
		import re
		if not re.fullmatch(r"0\d{9}", phone) or provider not in MOBILE_MONEY_PROVIDERS:
			return JsonResponse({
				"detail": "Mobile money requires a valid Ghana phone number (e.g. 024 123 4567) and a provider (MTN, Vodafone, or AirtelTigo).",
			}, status=400)
		mobile_money = {"phone": phone, "provider": provider}

	if not request.user.is_authenticated:
		return JsonResponse({"detail": "Please sign in to pay for this booking."}, status=401)
	invoice = Invoice.objects.select_related("reservation", "reservation__guest").filter(pk=invoice_id).first()
	# Someone else's invoice reads as missing, so invoice numbers can't be probed.
	if invoice is None or not _can_pay_invoice(request.user, invoice):
		return JsonResponse({"detail": "We couldn't find the invoice for this booking. Please go back and try again."}, status=404)
	blocker = booking_payments.checkout_blocker(invoice)
	if blocker:
		return JsonResponse({"detail": blocker}, status=409)


	try:
		data = _initialize_paystack_transaction(
			invoice, request,
			callback_url_name=callback_url_name,
			channels=channels,
			mobile_money=mobile_money,
		)
	except PaystackRejected:
		logger.exception("Paystack refused the payment for invoice %s", invoice.id)
		return JsonResponse({
			"detail": "The payment provider couldn't start this payment. Please try again, or contact the hotel if it keeps happening.",
		}, status=502)
	except (ValueError, requests.RequestException, OSError):
		logger.exception("Unable to initialize Paystack payment for invoice %s", invoice.id)
		error_message = "Payment gateway is currently unavailable. Please check your internet connection and try again."
		return JsonResponse({"detail": error_message}, status=503)

	return JsonResponse({
		"detail": "Paystack checkout initialized.",
		"authorization_url": data.get("authorization_url"),
		"reference": data.get("reference"),
	}, status=201)


@csrf_exempt
@require_http_methods(["POST"])
def paystack_webhook(request):
	signature = request.headers.get("x-paystack-signature", "")
	if not settings.PAYSTACK_SECRET_KEY:
		return HttpResponse(status=503)
	expected = hmac.new(
		settings.PAYSTACK_SECRET_KEY.encode("utf-8"),
		msg=request.body,
		digestmod=hashlib.sha512,
	).hexdigest()
	if not hmac.compare_digest(signature, expected):
		return HttpResponse(status=401)

	try:
		payload = json.loads(request.body.decode("utf-8"))
	except json.JSONDecodeError:
		return HttpResponse(status=400)

	event = payload.get("event")
	data = payload.get("data", {})
	if event in ("refund.processed", "refund.failed", "refund.pending", "refund.processing") and isinstance(data, dict):
		from . import refunds

		refunds.refund_event(event, data)
		return HttpResponse(status=200)
	reference = data.get("reference")
	if event != "charge.success" or not reference:
		return HttpResponse(status=200)

	metadata = data.get("metadata") if isinstance(data.get("metadata"), dict) else {}
	# Fall back to the reference when metadata is missing.
	invoice_id = metadata.get("invoice_id") or booking_payments.parse_reference(reference)[0]
	amount = Decimal(str(data.get("amount", 0))) / Decimal("100")
	if invoice_id and amount > 0:
		booking_payments.apply_payment(
			invoice_id, amount, Payment.PaymentMethod.PAYSTACK,
			reference=reference, provider_response=data,
		)

	return HttpResponse(status=200)


class InvoiceViewSet(BranchScopedQuerysetMixin, ModelViewSet):
	"""Invoices are created with bookings and settled by payments: read-only here."""

	queryset = Invoice.objects.select_related("reservation", "reservation__guest").all()
	serializer_class = InvoiceSerializer
	permission_classes = [HasDuty]
	read_duties = (roles.VIEW_FINANCE, roles.FRONT_DESK)
	write_duties = ()
	http_method_names = ["get", "head", "options"]
	filter_backends = [DjangoFilterBackend]
	filterset_fields = ["reservation", "status", "issue_date", "total_amount"]


class PaymentViewSet(BranchScopedQuerysetMixin, ModelViewSet):
	"""Payments can be listed and recorded (through the booking rules), never edited."""

	queryset = Payment.objects.select_related("invoice", "invoice__reservation", "invoice__reservation__guest").all()
	serializer_class = PaymentSerializer
	permission_classes = [HasDuty]
	read_duties = (roles.VIEW_FINANCE,)
	write_duties = (roles.BILLING,)
	http_method_names = ["get", "post", "head", "options"]
	filter_backends = [DjangoFilterBackend]
	filterset_fields = ["invoice", "method", "payment_date", "amount"]

	def perform_create(self, serializer):
		invoice = serializer.validated_data["invoice"]
		user = self.request.user
		if not is_global_user(user) and invoice.hotel_id != user.hotel_id:
			raise ValidationError({"invoice": "You can only record payments at your hotel."})
		try:
			booking_payments.record_desk_payment(
				invoice, serializer.validated_data["amount"], serializer.validated_data["method"],
			)
		except BookingError as exc:
			raise ValidationError({"detail": exc.message})
		serializer.instance = invoice.payments.order_by("-pk").first()
