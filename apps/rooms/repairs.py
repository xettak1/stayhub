"""Repair jobs: who does them, and keeping everyone in step.

  1. Anyone with the maintenance duty reports an issue (or the front desk sends
     a guest complaint to maintenance). Housekeeping and the manager are told.
  2. Housekeeping (or the manager) gives the job to a worker: a labourer such
     as a maid, plumber or electrician, or a housekeeper. The worker is told.
  3. The worker marks it Started, then Fixed. A worker can only update jobs
     given to them; housekeeping and managers can update any job.
  4. Fixed: if the job came from a guest complaint, the complaint is resolved
     and the guest is told; the front desk and housekeeping hear it is done.
  5. A manager signs it off (Closed).
"""

from django.db import transaction
from django.urls import reverse
from django.utils import timezone

from apps.common import roles
from apps.notifications.alerts import notify_hotel, notify_staff
from apps.notifications.models import Notification
from apps.reservations.booking.errors import BookingError

from .models import Maintenance

M = Maintenance.MaintenanceStatus
WORKER_ROLES = (roles.LABOURER, roles.HOUSEKEEPING)
NEXT = {M.OPEN: (M.IN_PROGRESS, M.RESOLVED), M.IN_PROGRESS: (M.RESOLVED, M.OPEN), M.RESOLVED: (M.CLOSED, M.IN_PROGRESS)}


def _board():
    return reverse("housekeeping_dashboard")


def workers(hotel_id):
    """People a job can be given to at this hotel, with how many jobs they already have."""
    from django.db.models import Count, Q

    from apps.accounts.models import Staff

    return (Staff.objects.filter(is_active=True, hotel_id=hotel_id, role__in=WORKER_ROLES)
            .select_related("department")
            .annotate(open_jobs=Count("assigned_repairs", filter=Q(assigned_repairs__status__in=Maintenance.ACTIVE_STATUSES)))
            .order_by("role", "staff_name"))


def worker_label(staff):
    trade = staff.department.dept_name if getattr(staff, "department", None) else staff.role.title()
    return f"{staff.staff_name or staff.username} ({trade})"


def report(room, issue, actor):
    issue = (issue or "").strip()
    if len(issue) < 5:
        raise BookingError("Describe the issue in a few words.", 400)
    task = Maintenance.objects.create(room=room, hotel=room.hotel, issue=issue[:1000], staff=roles.staff_or_none(actor))
    if not roles.can(actor, roles.ASSIGN_REPAIRS):
        who = getattr(actor, "staff_name", "") or "A worker"
        notify_hotel(room.hotel_id, f"{who} reported a problem in room {room.room_number}: {issue[:140]}. Give it to someone.",
                     roles=(roles.HOUSEKEEPING, roles.MANAGER), kind=Notification.NotificationType.REPAIR_TASK, link=_board())
    return task


def assign(task, worker, actor):
    if not roles.can(actor, roles.ASSIGN_REPAIRS):
        raise BookingError("Only housekeeping or a manager can give out jobs.", 403)
    if task.status not in Maintenance.ACTIVE_STATUSES:
        raise BookingError("This job is already done.")
    if worker is None or not worker.is_active or worker.role not in WORKER_ROLES or worker.hotel_id != task.room.hotel_id:
        raise BookingError("Choose a worker at this hotel.", 400)
    task.assigned_to, task.assigned_at = worker, timezone.now()
    task.save(update_fields=["assigned_to", "assigned_at"])
    if worker.pk != getattr(actor, "pk", None):
        notify_staff(worker, f"New job: room {task.room.room_number}: {task.issue[:160]}",
                     kind=Notification.NotificationType.REPAIR_TASK, link=_board())
    return task


def set_status(task, status, actor):
    status = (status or "").strip().upper()
    if status not in M.values:
        raise BookingError("That repair status isn't allowed.", 400)
    if status == M.CLOSED and not roles.can(actor, roles.OVERSEE):
        raise BookingError("Only a manager can sign off (close) a maintenance task.", 403)
    coordinator = roles.can(actor, roles.ASSIGN_REPAIRS)
    if not coordinator and task.assigned_to_id != getattr(actor, "pk", None):
        raise BookingError("This job isn't assigned to you. Ask housekeeping.", 403)
    if status == task.status:
        return task
    if status != M.CLOSED and status not in NEXT.get(task.status, ()):  # a manager may close any job
        raise BookingError(f"This job is {task.get_status_display().lower()}; it can't become {M(status).label.lower()}.")

    with transaction.atomic():
        task.status = status
        task.resolve_date = timezone.localdate() if status in (M.RESOLVED, M.CLOSED) else None
        if status == M.IN_PROGRESS and task.assigned_to_id is None and roles.staff_or_none(actor):
            task.assigned_to, task.assigned_at = actor, timezone.now()  # whoever starts it owns it
        task.save()
        if status == M.RESOLVED:
            _fixed(task, actor)
    return task


def _fixed(task, actor):
    from apps.feedback.complaints import repair_finished

    who = getattr(actor, "staff_name", "") or "Someone"
    linked = repair_finished(task)
    room = task.room.room_number
    if not roles.can(actor, roles.HOUSEKEEPING_STATUS):
        notify_hotel(task.room.hotel_id, f"{who} finished the repair in room {room}: {task.issue[:120]}",
                     roles=(roles.HOUSEKEEPING,), kind=Notification.NotificationType.REPAIR_TASK, link=_board())
    if linked:
        notify_hotel(task.room.hotel_id,
                     f"Repair done in room {room}; the guest's complaint is resolved and they've been told.",
                     roles=(roles.RECEPTIONIST, roles.MANAGER), link=reverse("staff_guest_requests"))
