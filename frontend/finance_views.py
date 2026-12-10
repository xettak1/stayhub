"""
Finance pages: income statement, expenses, refunds, receipts and bills.

    /accountant/income-statement/   accrual income statement + cash summary (print / CSV)
    /accountant/expenses/           electricity, water, wages... recorded per hotel
    /receipts/<payment>/            printable receipt for a payment or refund
    /invoices/<invoice>/            the itemised bill (folio)

Receipts and bills are open to the guest who owns the booking and to staff of
that hotel who work with reservations or money.
"""

import csv
from datetime import date
from decimal import Decimal, InvalidOperation

from django.http import HttpResponse, JsonResponse
from django.shortcuts import render
from django.utils import timezone
from django.views.decorators.csrf import ensure_csrf_cookie
from django.views.decorators.http import require_http_methods

from apps.billing import ledger, reports
from apps.billing.models import Expense, Invoice, Payment
from apps.common import roles
from apps.common.mixins import is_global_user
from apps.hotels.models import Hotel
from apps.reservations.booking import BookingError, payments as booking_payments

from .views import _duty_required, _payload_json


def hotel_filter(request):
    """(hotel_ids or None for every hotel, chosen Hotel or None, hotels to choose from)."""
    user = request.user
    if is_global_user(user):
        hotels = Hotel.objects.order_by("hotel_name")
        chosen = hotels.filter(pk=request.GET.get("hotel") or 0).first()
        return ([chosen.pk] if chosen else None), chosen, hotels
    return [user.hotel_id] if user.hotel_id else [], user.hotel, []


# ── Income statement ─────────────────────────────────────────────

@_duty_required(roles.VIEW_FINANCE)
def income_statement(request):
    key, start, end = reports.resolve_period(request.GET.get("period", "this_month"),
                                             request.GET.get("start", ""), request.GET.get("end", ""))
    hotel_ids, hotel, hotels = hotel_filter(request)
    statement = reports.income_statement(start, end, hotel_ids)
    if request.GET.get("format") == "csv":
        return _statement_csv(statement, hotel)
    return render(request, "frontend/income_statement.html", {
        "active": "statement",
        "s": statement,
        "period": key,
        "periods": reports.PERIODS.items(),
        "hotel": hotel,
        "hotels": hotels,
        "generated": timezone.now(),
        "series": reports.monthly_series(12, hotel_ids),
        "expense_mix": reports.expense_breakdown(start, end, hotel_ids),
    })


def _statement_csv(s, hotel):
    response = HttpResponse(content_type="text/csv")
    response["Content-Disposition"] = f'attachment; filename="income-statement-{s.start}-{s.end}.csv"'
    w = csv.writer(response)
    w.writerow(["Income statement", hotel.hotel_name if hotel else "All hotels", f"{s.start} to {s.end}"])
    w.writerow([])
    w.writerow(["Revenue"])
    for label, amount in s.revenue_rows():
        w.writerow(["", label, amount])
    w.writerow(["Total revenue", "", s.total_revenue])
    w.writerow(["Cost of sales"])
    for label, amount in s.cost_of_sales:
        w.writerow(["", label, amount])
    w.writerow(["Gross profit", "", s.gross_profit])
    w.writerow(["Operating expenses"])
    for label, amount, _ in s.operating:
        w.writerow(["", label, amount])
    w.writerow(["Total operating expenses", "", s.total_operating])
    w.writerow(["Net income", "", s.net_income])
    w.writerow([])
    w.writerow(["VAT collected (owed to GRA, not income)", "", s.vat_collected])
    w.writerow(["Cash received", "", s.cash_received])
    w.writerow(["Refunds paid", "", s.refunds_paid])
    w.writerow(["Accounts receivable (owed by guests)", "", s.receivable])
    w.writerow(["Credits owed to guests", "", s.guest_credits])
    w.writerow(["Deposits for nights not yet stayed", "", s.deposits])
    return response


# ── Expenses ─────────────────────────────────────────────────────

@ensure_csrf_cookie
@_duty_required(roles.VIEW_FINANCE)
def expenses_page(request):
    key, start, end = reports.resolve_period(request.GET.get("period", "this_month"),
                                             request.GET.get("start", ""), request.GET.get("end", ""))
    hotel_ids, hotel, hotels = hotel_filter(request)
    expenses = Expense.objects.select_related("hotel", "recorded_by").filter(expense_date__gte=start, expense_date__lte=end)
    if hotel_ids is not None:
        expenses = expenses.filter(hotel_id__in=hotel_ids)
    category = request.GET.get("category", "")
    if category in Expense.Category.values:
        expenses = expenses.filter(category=category)
    rows = list(expenses[:300])
    return render(request, "frontend/expenses.html", {
        "active": "expenses",
        "expenses": rows,
        "total": sum((e.amount for e in rows), Decimal("0")),
        "categories": Expense.Category.choices,
        "category": category,
        "period": key,
        "periods": reports.PERIODS.items(),
        "start": start,
        "end": end,
        "hotel": hotel,
        "hotels": hotels,
        "can_edit": roles.can(request.user, roles.EXPENSES),
        "today": timezone.localdate(),
        "breakdown": reports.expense_breakdown(start, end, hotel_ids),
    })


@require_http_methods(["POST"])
def expense_save(request):
    if not roles.can(request.user, roles.EXPENSES):
        return JsonResponse({"detail": "Only accounts can record expenses."}, status=403)
    data = _payload_json(request)
    if data is None:
        return JsonResponse({"detail": "Something in that request was not right."}, status=400)
    if is_global_user(request.user):
        hotel_id = data.get("hotel_id")
        if not Hotel.objects.filter(pk=hotel_id or 0).exists():
            return JsonResponse({"detail": "Choose which hotel this expense belongs to."}, status=400)
    else:
        hotel_id = request.user.hotel_id
        if not hotel_id:
            return JsonResponse({"detail": "You are not assigned to a hotel."}, status=400)
    if data.get("category") not in Expense.Category.values:
        return JsonResponse({"detail": "Choose a category."}, status=400)
    try:
        amount = ledger.money(data.get("amount"))
        if amount <= 0:
            raise InvalidOperation
    except (InvalidOperation, TypeError, ValueError):
        return JsonResponse({"detail": "Enter the amount paid."}, status=400)
    try:
        day = date.fromisoformat(str(data.get("expense_date") or ""))
    except ValueError:
        return JsonResponse({"detail": "Enter the date of the bill."}, status=400)
    if day > timezone.localdate():
        return JsonResponse({"detail": "An expense can't be dated in the future."}, status=400)
    description = (data.get("description") or "").strip()
    if not description:
        description = dict(Expense.Category.choices)[data["category"]]
    fields = {
        "hotel_id": hotel_id, "category": data["category"], "description": description[:255],
        "vendor": (data.get("vendor") or "").strip()[:120], "amount": amount, "expense_date": day,
        "reference": (data.get("reference") or "").strip()[:80],
    }
    if data.get("id"):
        expense = _own_expense(request, data.get("id"))
        if expense is None:
            return JsonResponse({"detail": "Expense not found."}, status=404)
        for name, value in fields.items():
            setattr(expense, name, value)
        expense.save()
        return JsonResponse({"detail": "Expense updated."})
    Expense.objects.create(recorded_by=roles.staff_or_none(request.user), **fields)
    return JsonResponse({"detail": f"Recorded {dict(Expense.Category.choices)[data['category']]}: GH₵{amount:,.2f}."})


def _own_expense(request, pk):
    expense = Expense.objects.filter(pk=pk or 0).first()
    if expense is None or (not is_global_user(request.user) and expense.hotel_id != request.user.hotel_id):
        return None
    return expense


@require_http_methods(["POST"])
def expense_delete(request):
    if not roles.can(request.user, roles.EXPENSES):
        return JsonResponse({"detail": "Only accounts can remove expenses."}, status=403)
    data = _payload_json(request) or {}
    expense = _own_expense(request, data.get("id"))
    if expense is None:
        return JsonResponse({"detail": "Expense not found."}, status=404)
    expense.delete()
    return JsonResponse({"detail": "Expense removed."})


# ── Refunds ──────────────────────────────────────────────────────

@require_http_methods(["POST"])
def refund_record(request):
    if not roles.can(request.user, roles.BILLING):
        return JsonResponse({"detail": "Only accounts can record refunds."}, status=403)
    data = _payload_json(request) or {}
    invoice = Invoice.objects.select_related("hotel").filter(pk=data.get("invoice_id") or 0).first()
    if invoice is None:
        return JsonResponse({"detail": "Invoice not found."}, status=404)
    if not is_global_user(request.user) and invoice.hotel_id != request.user.hotel_id:
        return JsonResponse({"detail": "You can only refund invoices at your hotel."}, status=403)
    try:
        payment = booking_payments.record_refund(invoice, data.get("amount"), data.get("method"), request.user, data.get("note", ""))
    except BookingError as exc:
        return JsonResponse({"detail": exc.message}, status=exc.status)
    return JsonResponse({"detail": f"Refund of GH₵{-payment.amount:,.2f} recorded.", "receipt_url": f"/receipts/{payment.pk}/"})


def refunds_owed(hotel_ids=None, limit=20):
    """Invoices where the hotel owes the guest money back."""
    invoices = Invoice.objects.select_related("reservation__guest")
    if hotel_ids is not None:
        invoices = invoices.filter(hotel_id__in=hotel_ids)
    owed = []
    for invoice in invoices.order_by("-issue_date")[:500]:
        credit = ledger.credit_due(invoice)
        if credit > 0:
            from apps.billing import refunds

            invoice.credit = credit
            invoice.paystack = refunds.paystack_share(invoice)
            owed.append(invoice)
            if len(owed) >= limit:
                break
    return owed


# ── Receipts and bills ───────────────────────────────────────────

def _may_see_invoice(request, invoice):
    user = request.user
    if not user.is_authenticated:
        return False
    guest = invoice.reservation.guest
    if not roles.is_staff_member(user):
        return bool(guest and user.email and guest.guest_email.lower() == user.email.lower())
    if not roles.can(user, roles.VIEW_FINANCE, roles.VIEW_RESERVATIONS, roles.FRONT_DESK):
        return False
    return is_global_user(user) or invoice.hotel_id == user.hotel_id


def receipt(request, payment_id):
    payment = (Payment.objects.select_related("invoice__reservation__guest", "invoice__hotel", "recorded_by")
               .filter(pk=payment_id).first())
    if payment is None or payment.status != Payment.PaymentStatus.SUCCESS or not _may_see_invoice(request, payment.invoice):
        return render(request, "frontend/access_denied.html", {"required_role": "The guest or hotel staff"}, status=404 if payment is None else 403)
    invoice = payment.invoice
    ledger.ensure_lines(invoice)
    paid_to_date = ledger.money(sum(p.amount for p in invoice.payments.filter(status="success", pk__lte=payment.pk)))
    return render(request, "frontend/receipt.html", {
        "payment": payment,
        "invoice": invoice,
        "reservation": invoice.reservation,
        "hotel": invoice.hotel or invoice.reservation.hotel,
        "paid_to_date": paid_to_date,
        "balance_after": ledger.money(invoice.total_amount) - paid_to_date,
        "rooms": [link.room for link in invoice.reservation.room_reservations.select_related("room")],
    })


def invoice_folio(request, invoice_id):
    invoice = Invoice.objects.select_related("reservation__guest", "hotel").filter(pk=invoice_id).first()
    if invoice is None or not _may_see_invoice(request, invoice):
        return render(request, "frontend/access_denied.html", {"required_role": "The guest or hotel staff"}, status=404 if invoice is None else 403)
    ledger.ensure_lines(invoice)
    lines = list(invoice.lines.all())
    payments = list(invoice.payments.filter(status=Payment.PaymentStatus.SUCCESS).order_by("payment_date"))
    paid = ledger.amount_paid(invoice)
    return render(request, "frontend/invoice_folio.html", {
        "invoice": invoice,
        "reservation": invoice.reservation,
        "hotel": invoice.hotel or invoice.reservation.hotel,
        "lines": lines,
        "subtotal": ledger.money(sum((l.amount for l in lines if l.kind != "tax"), Decimal("0"))),
        "vat": ledger.money(sum((l.amount for l in lines if l.kind == "tax"), Decimal("0"))),
        "payments": payments,
        "paid": paid,
        "balance": ledger.money(invoice.total_amount) - paid,
        "rooms": [link.room for link in invoice.reservation.room_reservations.select_related("room")],
        "is_staff_view": roles.is_staff_member(request.user),
    })
