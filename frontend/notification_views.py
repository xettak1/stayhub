"""The bell: every signed-in person's notifications, guests and staff alike."""

from django.shortcuts import get_object_or_404, redirect, render
from django.utils.http import url_has_allowed_host_and_scheme
from django.views.decorators.http import require_http_methods

from apps.common import roles
from apps.notifications.alerts import for_user


def _signin_for(request):
    return redirect("signin")


@require_http_methods(["GET"])
def notifications(request):
    if not request.user.is_authenticated:
        return _signin_for(request)
    mine = for_user(request.user)
    items = list(mine.order_by("-created_at")[:100])
    # Opening the list counts as reading them; the unread ones stay highlighted this once.
    mine.filter(is_read=False).update(is_read=True)
    is_staff = roles.staff_or_none(request.user) is not None
    return render(request, "frontend/notifications.html", {
        "items": items,
        "is_staff_page": is_staff,
        "active": "notifications",
    })


@require_http_methods(["GET"])
def notification_open(request, notification_id):
    """Mark one as read and go where it points (only ever to a page on this site)."""
    if not request.user.is_authenticated:
        return _signin_for(request)
    note = get_object_or_404(for_user(request.user), pk=notification_id)
    if not note.is_read:
        note.is_read = True
        note.save(update_fields=["is_read"])
    if note.link and url_has_allowed_host_and_scheme(note.link, allowed_hosts={request.get_host()}):
        return redirect(note.link)
    return redirect("notifications")
