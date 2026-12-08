from rest_framework.permissions import SAFE_METHODS, BasePermission

from .mixins import MANAGER_ROLES


class ManagersCanWrite(BasePermission):
    """Any authenticated staff member may read; only managers/admins may write."""

    message = "Only managers and admins can change this."

    def has_permission(self, request, view):
        user = request.user
        if not user or not user.is_authenticated:
            return False
        if request.method in SAFE_METHODS or getattr(user, "is_superuser", False):
            return True
        return (getattr(user, "role", "") or "").lower() in MANAGER_ROLES


class OperationsStaffCanWrite(BasePermission):
    """Read for all staff; writes for front-desk, housekeeping and managers (not accountants or guests)."""

    WRITE_ROLES = MANAGER_ROLES | {"receptionist", "housekeeping"}
    message = "Your role cannot change this."

    def has_permission(self, request, view):
        user = request.user
        if not user or not user.is_authenticated:
            return False
        if request.method in SAFE_METHODS or getattr(user, "is_superuser", False):
            return True
        return (getattr(user, "role", "") or "").lower() in self.WRITE_ROLES
