from functools import lru_cache

from django.contrib.staticfiles import finders

from apps.common import roles


@lru_cache(maxsize=1)
def _compiled_tailwind_available():
    """True once `npm run build:css` has produced frontend/css/tailwind.css.

    Until then base.html falls back to the in-browser Tailwind script, so
    pages never render unstyled. Cached for the life of the process.
    """
    return bool(finders.find("frontend/css/tailwind.css"))


def stayhub_context(request):
    """Expose small, safe identity/navigation values to every template."""
    base = {"tailwind_compiled": _compiled_tailwind_available()}
    user = getattr(request, "user", None)
    if not user or not user.is_authenticated:
        return {**base, "display_name": "Guest", "user_role": "guest", "duties": frozenset()}
    name = user.get_full_name().strip() or getattr(user, "staff_name", "") or user.get_username()
    return {
        **base,
        "display_name": name,
        "user_role": roles.role_of(user) or "guest",
        # What this user's role is responsible for (apps.common.roles); menus
        # and buttons only offer these, e.g. {% if "front_desk" in duties %}.
        "duties": roles.duties_of(user),
        "staff_home": roles.HOME_PAGES.get(roles.role_of(user), "guest_home"),
        # Guests who are checked in get a "My stay" tab; templates call this
        # lazily, so other pages pay nothing for it.
        "guest_in_house": (lambda: _in_house(user)) if not roles.is_staff_member(user) else False,
        # Unread count for the bell; counted once, only on pages that show the bell.
        "unread_notifications": _once(lambda: _unread(user)),
    }


def _once(fn):
    cache = []

    def value():
        if not cache:
            cache.append(fn())
        return cache[0]
    return value


def _unread(user):
    from apps.notifications.alerts import unread_count

    return unread_count(user)


def _in_house(user):
    from apps.reservations.models import Reservation

    return Reservation.objects.filter(
        guest__guest_email__iexact=user.email or "", status=Reservation.ReservationStatus.CHECKED_IN,
    ).exists()
