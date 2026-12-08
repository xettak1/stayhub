from rest_framework.permissions import SAFE_METHODS, BasePermission

from . import roles


class HasDuty(BasePermission):
    """Allow a request only to staff whose role carries the view's duty.

    Views declare ``read_duties`` (GET/HEAD/OPTIONS) and ``write_duties``
    (everything else) as tuples of duties from apps.common.roles; the user
    needs any one of them. An empty tuple means nobody (admins included,
    unless they are listed through ALL_DUTIES).
    """

    message = "This is not part of your role's duties."

    def has_permission(self, request, view):
        user = request.user
        if not user or not user.is_authenticated:
            return False
        duties = getattr(view, "read_duties", ()) if request.method in SAFE_METHODS else getattr(view, "write_duties", ())
        return roles.can(user, *duties)
