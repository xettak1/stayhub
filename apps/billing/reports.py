"""
Financial reports for a hotel (or every hotel, for admins).

Income statement — accrual basis (the standard for hotels, IFRS/GAAP):
  * Revenue is recognised when it is *earned*, not when cash arrives.
    A room night is earned on the night it is stayed, so a booking paid in
    November for nights in December is December revenue; nights still in the
    future are not revenue yet (they are customer deposits).
  * Room service, fees and adjustments are earned on their service date.
  * Only real stays count: confirmed, in-house, checked-out and no-show
    bookings. Pending (unpaid) and cancelled bookings, and void invoices,
    are not revenue.
  * VAT is collected for the government, so it is reported separately as a
    liability and never counted as income.
  * Expenses are matched to the period they belong to (``expense_date``).

  Revenue − cost of sales = gross profit; − operating expenses = net income.

Cash summary — cash basis: money actually received, refunded and spent.
"""

from collections import OrderedDict, defaultdict
from dataclasses import dataclass, field
from datetime import date, timedelta
from decimal import Decimal

from django.db.models import Sum
from django.utils import timezone

from apps.reservations.models import Reservation

from .ledger import money
from .models import Expense, Invoice, InvoiceLine, Payment

K = InvoiceLine.Kind
S = Reservation.ReservationStatus
EARNING_STATUSES = (S.CONFIRMED, S.CHECKED_IN, S.CHECKED_OUT, S.NO_SHOW)
NIGHTLY_KINDS = (K.ROOM, K.ROOM_CHANGE)
REVENUE_STREAMS = OrderedDict([
    ("rooms", "Room revenue"),
    ("room_service", "Room service"),
    ("fees", "Booking & early-departure fees"),
    ("other", "Other income & adjustments"),
])
STREAM_OF_KIND = {
    K.ROOM: "rooms", K.ROOM_CHANGE: "rooms", K.ROOM_SERVICE: "room_service",
    K.SERVICE_FEE: "fees", K.EARLY_DEPARTURE_FEE: "fees", K.ADJUSTMENT: "other",
}
ZERO = Decimal("0")


def month_start(day):
    return day.replace(day=1)


def month_end(day):
    return (day.replace(day=28) + timedelta(days=4)).replace(day=1) - timedelta(days=1)


def add_months(day, months):
    index = day.year * 12 + day.month - 1 + months
    return date(index // 12, index % 12 + 1, 1)


# ── Earned amounts, day by day ───────────────────────────────────

def earning_lines(hotel_ids=None):
    """Bill lines that can be revenue: real stays, invoices not void."""
    lines = InvoiceLine.objects.filter(
        invoice__reservation__status__in=EARNING_STATUSES,
    ).exclude(invoice__status=Invoice.InvoiceStatus.VOID)
    if hotel_ids is not None:
        lines = lines.filter(invoice__hotel_id__in=hotel_ids)
    return lines.only("kind", "amount", "service_date", "nights")


def earned_on(line, start, end):
    """[(day, amount)] of ``line`` earned between start and end (inclusive)."""
    if line.kind in NIGHTLY_KINDS and line.nights:
        per_night = Decimal(line.amount) / line.nights
        days = (line.service_date + timedelta(days=i) for i in range(line.nights))
        return [(d, per_night) for d in days if start <= d <= end]
    return [(line.service_date, Decimal(line.amount))] if start <= line.service_date <= end else []


# ── Income statement ─────────────────────────────────────────────

@dataclass
class IncomeStatement:
    start: date
    end: date
    revenue: "OrderedDict[str, Decimal]"
    vat_collected: Decimal
    cost_of_sales: list = field(default_factory=list)       # [(label, amount)]
    operating: list = field(default_factory=list)           # [(label, amount, is_utility)]
    cash_received: Decimal = ZERO
    refunds_paid: Decimal = ZERO
    receivable: Decimal = ZERO
    guest_credits: Decimal = ZERO
    deposits: Decimal = ZERO                                  # paid, for nights not yet stayed

    @property
    def total_revenue(self):
        return money(sum(self.revenue.values(), ZERO))

    @property
    def total_cost_of_sales(self):
        return money(sum((a for _, a in self.cost_of_sales), ZERO))

    @property
    def gross_profit(self):
        return self.total_revenue - self.total_cost_of_sales

    @property
    def total_operating(self):
        return money(sum((a for _, a, _ in self.operating), ZERO))

    @property
    def total_utilities(self):
        return money(sum((a for _, a, u in self.operating if u), ZERO))

    @property
    def total_expenses(self):
        return self.total_cost_of_sales + self.total_operating

    @property
    def net_income(self):
        return self.gross_profit - self.total_operating

    @property
    def margin(self):
        return round(100 * self.net_income / self.total_revenue, 1) if self.total_revenue else None

    @property
    def cash_spent(self):
        return self.total_expenses

    @property
    def net_cash(self):
        return self.cash_received - self.refunds_paid - self.cash_spent

    def revenue_rows(self):
        return [(REVENUE_STREAMS[key], money(value)) for key, value in self.revenue.items()]


def income_statement(start, end, hotel_ids=None):
    today = timezone.localdate()
    earned_until = min(end, today)
    revenue = OrderedDict((key, ZERO) for key in REVENUE_STREAMS)
    vat = ZERO
    for line in earning_lines(hotel_ids):
        for _, amount in earned_on(line, start, earned_until):
            if line.kind == K.TAX:
                vat += amount
            else:
                revenue[STREAM_OF_KIND.get(line.kind, "other")] += amount
    revenue = OrderedDict((k, money(v)) for k, v in revenue.items())

    expenses = Expense.objects.filter(expense_date__gte=start, expense_date__lte=end)
    if hotel_ids is not None:
        expenses = expenses.filter(hotel_id__in=hotel_ids)
    by_category = dict(expenses.values_list("category").annotate(t=Sum("amount")).values_list("category", "t"))
    labels = dict(Expense.Category.choices)
    cost_of_sales = [(labels[c], money(by_category[c])) for c in Expense.Category.values
                     if c in Expense.COST_OF_SALES and by_category.get(c)]
    operating = [(labels[c], money(by_category[c]), c in Expense.UTILITIES) for c in Expense.Category.values
                 if c not in Expense.COST_OF_SALES and by_category.get(c)]

    payments = Payment.objects.filter(status=Payment.PaymentStatus.SUCCESS,
                                      payment_date__date__gte=start, payment_date__date__lte=end)
    if hotel_ids is not None:
        payments = payments.filter(hotel_id__in=hotel_ids)
    received = money(payments.filter(amount__gt=0).aggregate(t=Sum("amount"))["t"])
    refunded = -money(payments.filter(amount__lt=0).aggregate(t=Sum("amount"))["t"])

    receivable, credits = balances(hotel_ids)
    return IncomeStatement(
        start=start, end=end, revenue=revenue, vat_collected=money(vat), cost_of_sales=cost_of_sales,
        operating=operating, cash_received=received, refunds_paid=refunded, receivable=receivable,
        guest_credits=credits, deposits=deposits_held(hotel_ids),
    )


def balances(hotel_ids=None):
    """(accounts receivable, credits owed to guests) right now."""
    invoices = Invoice.objects.select_related("reservation").exclude(reservation__status=S.CANCELLED).annotate(
        paid=Sum("payments__amount", filter=_success()),
    )
    if hotel_ids is not None:
        invoices = invoices.filter(hotel_id__in=hotel_ids)
    receivable = credits = ZERO
    for inv in invoices:
        paid = money(inv.paid)
        if inv.status == Invoice.InvoiceStatus.VOID:
            credits += max(ZERO, paid)
            continue
        if inv.reservation.status == S.PENDING:
            continue  # not a sale yet
        balance = money(inv.total_amount) - paid
        if balance > 0:
            receivable += balance
        else:
            credits += -balance
    return money(receivable), money(credits)


def deposits_held(hotel_ids=None):
    """Money received for nights not yet stayed (a liability until earned)."""
    today = timezone.localdate()
    future = ZERO
    for line in earning_lines(hotel_ids).filter(kind__in=NIGHTLY_KINDS):
        future += sum((a for _, a in earned_on(line, today + timedelta(days=1), date.max)), ZERO)
    return money(future)


def _success():
    from django.db.models import Q

    return Q(payments__status=Payment.PaymentStatus.SUCCESS)


# ── Monthly figures for charts ───────────────────────────────────

def monthly_series(months=12, hotel_ids=None, today=None):
    """Revenue, expenses and net income for each of the last ``months`` months."""
    today = today or timezone.localdate()
    first = add_months(month_start(today), -(months - 1))
    keys = [add_months(first, i) for i in range(months)]
    revenue = defaultdict(lambda: ZERO)
    for line in earning_lines(hotel_ids).exclude(kind=K.TAX):
        for day, amount in earned_on(line, first, today):
            revenue[month_start(day)] += amount
    expenses = Expense.objects.filter(expense_date__gte=first, expense_date__lte=month_end(today))
    if hotel_ids is not None:
        expenses = expenses.filter(hotel_id__in=hotel_ids)
    spent = defaultdict(lambda: ZERO)
    for day, amount in expenses.values_list("expense_date", "amount"):
        spent[month_start(day)] += amount
    return {
        "labels": [k.strftime("%b %Y") for k in keys],
        "revenue": [float(money(revenue[k])) for k in keys],
        "expenses": [float(money(spent[k])) for k in keys],
        "net": [float(money(revenue[k] - spent[k])) for k in keys],
    }


def expense_breakdown(start, end, hotel_ids=None):
    expenses = Expense.objects.filter(expense_date__gte=start, expense_date__lte=end)
    if hotel_ids is not None:
        expenses = expenses.filter(hotel_id__in=hotel_ids)
    labels = dict(Expense.Category.choices)
    rows = expenses.values("category").annotate(t=Sum("amount")).order_by("-t")
    return {"labels": [labels.get(r["category"], r["category"]) for r in rows], "values": [float(r["t"]) for r in rows]}


def payment_methods(start, end, hotel_ids=None):
    payments = Payment.objects.filter(status=Payment.PaymentStatus.SUCCESS, amount__gt=0,
                                      payment_date__date__gte=start, payment_date__date__lte=end)
    if hotel_ids is not None:
        payments = payments.filter(hotel_id__in=hotel_ids)
    labels = dict(Payment.PaymentMethod.choices)
    rows = payments.values("method").annotate(t=Sum("amount")).order_by("-t")
    return {"labels": [labels.get(r["method"], r["method"]) for r in rows], "values": [float(r["t"]) for r in rows]}


# ── Periods ─────────────────────────────────────────────────────

PERIODS = OrderedDict([
    ("this_month", "This month"),
    ("last_month", "Last month"),
    ("this_quarter", "This quarter"),
    ("this_year", "This year"),
    ("last_year", "Last year"),
    ("custom", "Custom dates"),
])


def resolve_period(key, raw_start="", raw_end="", today=None):
    """(key, start, end) for a named period or custom dates (falls back to this month)."""
    today = today or timezone.localdate()
    if key == "last_month":
        start = add_months(month_start(today), -1)
        return key, start, month_end(start)
    if key == "this_quarter":
        start = date(today.year, 3 * ((today.month - 1) // 3) + 1, 1)
        return key, start, month_end(add_months(start, 2))
    if key == "this_year":
        return key, date(today.year, 1, 1), date(today.year, 12, 31)
    if key == "last_year":
        return key, date(today.year - 1, 1, 1), date(today.year - 1, 12, 31)
    if key == "custom":
        try:
            start, end = date.fromisoformat(raw_start), date.fromisoformat(raw_end)
            if start <= end:
                return key, start, end
        except (TypeError, ValueError):
            pass
    return "this_month", month_start(today), month_end(today)
