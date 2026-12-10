"""People management: pay, suspensions and dismissals.

Who may manage whom:
  admin    anyone except themselves (pay changes included)
  manager  staff at their own hotel, except admins and other managers;
           never themselves

  Suspend   the person can't sign in until reinstated (e.g. during an inquiry).
  Dismiss   they've left: can't sign in, and their open repair jobs go back to
            housekeeping. The record stays, so past payments, bookings and
            repairs still show who did them. Reinstating re-hires them.
  Delete    only for accounts created by mistake (see the admin page).

Every pay change is kept in PayChange (old, new, reason, who, when).
"""

from decimal import Decimal, InvalidOperation

from django.db import transaction
from django.urls import reverse
from django.utils import timezone

from apps.common import roles
from apps.reservations.booking.errors import BookingError

from .models import PayChange, Staff

E = Staff.Employment
MAX_SALARY = Decimal("1000000")


def may_manage(actor, staff):
    """Can ``actor`` change ``staff``'s job details, pay or status?"""
    if actor is None or staff is None or actor.pk == staff.pk:
        return False
    if roles.can(actor, roles.MANAGE_HOTELS):  # admin
        return True
    if not roles.can(actor, roles.MANAGE_STAFF):
        return False
    return (staff.hotel_id is not None and staff.hotel_id == actor.hotel_id
            and staff.role not in (roles.ADMIN, roles.MANAGER))


def _check(actor, staff):
    if staff.pk == getattr(actor, "pk", None):
        raise BookingError("You can't change your own pay or employment. Ask an admin.", 403)
    if not may_manage(actor, staff):
        raise BookingError("You can only manage staff at your own hotel (not managers or admins).", 403)


def money(value):
    try:
        amount = Decimal(str(value).replace(",", "").strip()).quantize(Decimal("0.01"))
    except (InvalidOperation, ValueError):
        raise BookingError("Enter the monthly pay as a number.", 400)
    if amount < 0 or amount > MAX_SALARY:
        raise BookingError("Enter a monthly pay between 0 and 1,000,000.", 400)
    return amount


def set_pay(staff, amount, actor, reason=""):
    _check(actor, staff)
    amount = money(amount)
    if amount == staff.monthly_salary:
        return None
    with transaction.atomic():
        change = PayChange.objects.create(staff=staff, old_amount=staff.monthly_salary, new_amount=amount,
                                          reason=(reason or "").strip()[:255], changed_by=roles.staff_or_none(actor))
        staff.monthly_salary = amount
        staff.save(update_fields=["monthly_salary"])
    _tell(staff, f"Your monthly pay is now GH₵{amount:,.2f}"
                 f"{' (+GH₵%s)' % format(change.difference, ',.2f') if change.difference > 0 else ''}.")
    return change


def suspend(staff, actor, reason):
    _check(actor, staff)
    if staff.employment_status != E.ACTIVE:
        raise BookingError(f"{staff.staff_name} is already {staff.get_employment_status_display().lower()}.")
    return _set_status(staff, E.SUSPENDED, reason, actor, needs_reason=True)


def dismiss(staff, actor, reason):
    _check(actor, staff)
    if staff.employment_status == E.DISMISSED:
        raise BookingError(f"{staff.staff_name} has already been dismissed.")
    return _set_status(staff, E.DISMISSED, reason, actor, needs_reason=True)


def reinstate(staff, actor, reason=""):
    _check(actor, staff)
    if staff.employment_status == E.ACTIVE:
        raise BookingError(f"{staff.staff_name} is already active.")
    return _set_status(staff, E.ACTIVE, reason, actor)


def _set_status(staff, status, reason, actor, needs_reason=False):
    reason = (reason or "").strip()
    if needs_reason and len(reason) < 3:
        raise BookingError("Give a short reason; it's kept on their record.", 400)
    with transaction.atomic():
        staff.employment_status = status
        staff.is_active = status == E.ACTIVE
        staff.status_reason = reason[:255]
        staff.status_changed_at = timezone.now()
        staff.save(update_fields=["employment_status", "is_active", "status_reason", "status_changed_at"])
        if status != E.ACTIVE:
            _hand_back_jobs(staff)
    return staff


def _hand_back_jobs(staff):
    """Open repair jobs of someone who can't work go back to housekeeping to give out again."""
    from apps.notifications.alerts import notify_hotel
    from apps.notifications.models import Notification
    from apps.rooms.models import Maintenance

    jobs = list(Maintenance.objects.filter(assigned_to=staff, status__in=Maintenance.ACTIVE_STATUSES)
                .select_related("room"))
    if not jobs:
        return
    Maintenance.objects.filter(pk__in=[j.pk for j in jobs]).update(assigned_to=None, assigned_at=None)
    rooms = ", ".join(sorted({j.room.room_number for j in jobs}))
    notify_hotel(staff.hotel_id, f"{staff.staff_name} is no longer available; their {len(jobs)} job"
                                 f"{'s' if len(jobs) != 1 else ''} (room {rooms}) need someone else.",
                 roles=(roles.HOUSEKEEPING, roles.MANAGER), kind=Notification.NotificationType.REPAIR_TASK,
                 link=reverse("housekeeping_dashboard"))


def _tell(staff, message):
    from apps.notifications.alerts import notify_staff

    notify_staff(staff, message, link=reverse("staff_profile"))
