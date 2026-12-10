"""
Giving money back through Paystack.

Money that came in through Paystack goes back the same way: Paystack's refund
API returns it to the card or mobile-money wallet that paid. Each refund is
stored as a negative Paystack payment, so the bill balances straight away and
the guest gets a receipt. Paystack takes a few days to settle a refund; if one
fails (the ``refund.failed`` webhook), that payment is marked failed, the
amount shows up again under "refunds owed" and accounts are told.

Cash, card-machine and bank payments can't be sent back automatically. What
the Paystack part doesn't cover stays on the accountant's refunds list.
"""

import logging
import secrets
from decimal import Decimal

import requests
from django.conf import settings
from django.db import transaction

from apps.common.roles import staff_or_none as _staff

from . import ledger
from .models import Invoice, Payment

logger = logging.getLogger(__name__)
P = Payment.PaymentMethod
OK = Payment.PaymentStatus.SUCCESS
API = "https://api.paystack.co/refund"


class RefundError(Exception):
    pass


def enabled():
    return bool(settings.PAYSTACK_SECRET_KEY and getattr(settings, "PAYSTACK_AUTO_REFUND", False))


def refundable(invoice):
    """[(payment, amount still refundable)] for the invoice's Paystack payments, newest first."""
    refunded = {}
    for refund in invoice.payments.filter(method=P.PAYSTACK, amount__lt=0).exclude(status=Payment.PaymentStatus.FAILED):
        reference = (refund.provider_response or {}).get("transaction")
        if reference:
            refunded[reference] = refunded.get(reference, Decimal("0")) + (-refund.amount)
    out = []
    charges = invoice.payments.filter(method=P.PAYSTACK, status=OK, amount__gt=0).exclude(provider_reference=None)
    for payment in charges.order_by("-payment_date", "-pk"):
        left = ledger.money(payment.amount - refunded.get(payment.provider_reference, Decimal("0")))
        if left > 0:
            out.append((payment, left))
    return out


def paystack_share(invoice):
    """How much of what the hotel owes back can go back through Paystack."""
    return min(ledger.credit_due(invoice), sum((left for _, left in refundable(invoice)), Decimal("0")))


def _call_paystack(reference, amount, note):
    try:
        response = requests.post(
            API,
            json={"transaction": reference, "amount": int(amount * 100), "merchant_note": note[:200]},
            headers={"Authorization": f"Bearer {settings.PAYSTACK_SECRET_KEY}"},
            timeout=20,
        )
        body = response.json()
    except (requests.RequestException, ValueError) as exc:
        raise RefundError(f"Paystack could not be reached ({exc.__class__.__name__}).") from exc
    if response.status_code >= 300 or not body.get("status"):
        raise RefundError(body.get("message") or f"Paystack refused the refund (HTTP {response.status_code}).")
    return body.get("data") or {}


def auto_refund(invoice, note="Refund", actor=None, limit=None, raise_errors=False):
    """Send what the hotel owes the guest back through Paystack. Returns the amount sent.

    ``limit`` caps the amount (the accountant's refund form). With ``raise_errors``
    a Paystack failure raises RefundError; otherwise accounts are told and the
    amount stays on the refunds list.
    """
    if not enabled():
        if raise_errors:
            raise RefundError("Automatic Paystack refunds are not set up (PAYSTACK_SECRET_KEY).")
        return Decimal("0")
    invoice = Invoice.objects.select_related("reservation__guest", "hotel").get(pk=invoice.pk)
    owed = ledger.credit_due(invoice)
    if limit is not None:
        owed = min(owed, ledger.money(limit))
    sent, payments = Decimal("0"), []
    for charge, left in refundable(invoice):
        if owed <= 0:
            break
        amount = min(owed, left)
        try:
            data = _call_paystack(charge.provider_reference, amount, note)
        except RefundError as exc:
            logger.warning("Paystack refund of %s on invoice %s failed: %s", amount, invoice.pk, exc)
            if raise_errors and not sent:
                raise
            _tell_accounts(invoice, f"Paystack could not refund GH₵{amount:,.2f} on invoice {invoice.number}: {exc} "
                                    "Refund the guest another way.")
            break
        payments.append(Payment.objects.create(
            invoice=invoice, hotel=invoice.hotel, amount=-amount, method=P.PAYSTACK, status=OK,
            provider_reference=f"refund-{data.get('id') or secrets.token_hex(6)}",
            provider_response={"transaction": charge.provider_reference, "refund": data},
            recorded_by=_staff(actor), note=(note or "Refund")[:255],
        ))
        owed -= amount
        sent += amount
    if sent:
        ledger.recompute(invoice)
        _tell_guest(invoice, sent, payments[-1])
    return sent


def refund_event(event, data):
    """Paystack's refund.processed / refund.failed webhook."""
    refund_id = data.get("id")
    transaction_data = data.get("transaction")
    reference = data.get("transaction_reference") or (
        transaction_data.get("reference") if isinstance(transaction_data, dict) else None)
    payment = None
    if refund_id:
        payment = Payment.objects.filter(provider_reference=f"refund-{refund_id}").first()
    if payment is None and reference:
        amount = Decimal(str(data.get("amount") or 0)) / 100
        payment = (Payment.objects.filter(method=P.PAYSTACK, amount=-amount, status=OK,
                                          provider_response__transaction=reference).order_by("-pk").first())
    if payment is None:
        return None
    response = dict(payment.provider_response or {})
    response["refund"] = {**(response.get("refund") or {}), **data}
    payment.provider_response = response
    fields = ["provider_response"]
    if event == "refund.failed" and payment.status != Payment.PaymentStatus.FAILED:
        payment.status = Payment.PaymentStatus.FAILED
        fields.append("status")
    with transaction.atomic():
        payment.save(update_fields=fields)
        if "status" in fields:
            ledger.recompute(payment.invoice)
            _tell_accounts(payment.invoice, f"A Paystack refund of GH₵{-payment.amount:,.2f} on invoice "
                                            f"#{payment.invoice_id} failed. It is back on the refunds list.")
    return payment


def _tell_accounts(invoice, message):
    from apps.notifications.alerts import notify_hotel

    hotel_id = invoice.hotel_id or (invoice.reservation.hotel_id if invoice.reservation_id else None)
    if hotel_id:
        notify_hotel(hotel_id, message, roles=("accountant", "manager"))


def _tell_guest(invoice, amount, payment):
    from django.urls import reverse

    from apps.notifications.alerts import notify_guest

    reservation = invoice.reservation
    notify_guest(reservation.guest if reservation else None,
                 f"GH₵{amount:,.2f} is on its way back to the card or mobile money you paid with "
                 "(Paystack usually takes 3 to 10 working days). Tap for the receipt.",
                 link=reverse("receipt", args=[payment.pk]))
