"""
Who does what: the single table of staff duties.

Every page, staff action, mobile endpoint, REST endpoint and menu link asks
``can(user, DUTY)``. Changing what a role may do means editing ROLE_DUTIES
below and nothing else.

  admin         everything, at every hotel (Django superuser)
  manager       runs one hotel: rooms, staff, maintenance sign-off, sees
                reservations / guests / finances, exports reports, moves
                guests between rooms and handles guest complaints and
                requests. Does not do the clerks' work (check-ins, taking
                payments, cleaning status).
  receptionist  the front desk: walk-in bookings, assigning and moving rooms,
                check-in / check-out, cancellations and no-shows, guests,
                complaints, room service and early-departure requests.
  accountant    money: invoices, recording payments and refunds, expenses,
                income statement and reports. Can read reservations for
                context.
  housekeeping  rooms' cleanliness, and coordinates the workers: gives each
                repair to a labourer (maid, plumber, electrician...).
  labourer      a worker (maid, plumber, electrician...): sees the jobs housekeeping
                gives them, marks them started and fixed, and reports new
                issues. Does not change cleaning status or assign jobs.

Everyone except admins is limited to their own hotel (see
apps.common.mixins.is_global_user).
"""

ADMIN = "admin"
MANAGER = "manager"
RECEPTIONIST = "receptionist"
ACCOUNTANT = "accountant"
HOUSEKEEPING = "housekeeping"
LABOURER = "labourer"
STAFF_ROLES = (ADMIN, MANAGER, RECEPTIONIST, ACCOUNTANT, HOUSEKEEPING, LABOURER)

# ── Duties ─────────────────────────────────────────────────────────
OVERSEE = "oversee"                    # hotel overview dashboard
MANAGE_HOTELS = "manage_hotels"        # create / edit / delete hotels
MANAGE_PROPERTY = "manage_property"    # rooms, room types, services
MANAGE_STAFF = "manage_staff"          # staff accounts and departments
VIEW_RESERVATIONS = "view_reservations"
VIEW_GUESTS = "view_guests"
FRONT_DESK = "front_desk"              # walk-ins, assign room, check in/out, cancel, no-show
VIEW_FINANCE = "view_finance"          # invoices and payments (read)
BILLING = "billing"                    # record payments
EXPORT_REPORTS = "export_reports"
VIEW_ROOMS = "view_rooms"
HOUSEKEEPING_STATUS = "housekeeping_status"  # mark rooms dirty / clean / inspected
MAINTENANCE = "maintenance"            # report and progress maintenance tasks
MOVE_ROOMS = "move_rooms"              # move a guest to another room (before or during the stay)
GUEST_CARE = "guest_care"              # complaints, room service orders, early-departure requests
EXPENSES = "expenses"                  # record the hotel's expenses (electricity, wages, ...)
ASSIGN_REPAIRS = "assign_repairs"      # give maintenance jobs to workers and see everyone's jobs

ALL_DUTIES = frozenset({
    OVERSEE, MANAGE_HOTELS, MANAGE_PROPERTY, MANAGE_STAFF, VIEW_RESERVATIONS, VIEW_GUESTS,
    FRONT_DESK, VIEW_FINANCE, BILLING, EXPORT_REPORTS, VIEW_ROOMS, HOUSEKEEPING_STATUS, MAINTENANCE,
    MOVE_ROOMS, GUEST_CARE, EXPENSES, ASSIGN_REPAIRS,
})

ROLE_DUTIES = {
    ADMIN: ALL_DUTIES,
    MANAGER: frozenset({
        OVERSEE, MANAGE_PROPERTY, MANAGE_STAFF, VIEW_RESERVATIONS, VIEW_GUESTS,
        VIEW_FINANCE, EXPORT_REPORTS, VIEW_ROOMS, MAINTENANCE, MOVE_ROOMS, GUEST_CARE, ASSIGN_REPAIRS,
    }),
    RECEPTIONIST: frozenset({FRONT_DESK, VIEW_RESERVATIONS, VIEW_GUESTS, VIEW_ROOMS, MOVE_ROOMS, GUEST_CARE}),
    ACCOUNTANT: frozenset({BILLING, VIEW_FINANCE, EXPORT_REPORTS, VIEW_RESERVATIONS, EXPENSES}),
    HOUSEKEEPING: frozenset({HOUSEKEEPING_STATUS, MAINTENANCE, VIEW_ROOMS, ASSIGN_REPAIRS}),
    LABOURER: frozenset({MAINTENANCE, VIEW_ROOMS}),
}

# Where each role lands after signing in.
HOME_PAGES = {
    ADMIN: "admin_dashboard",
    MANAGER: "manager_dashboard",
    RECEPTIONIST: "receptionist_dashboard",
    ACCOUNTANT: "accountant_dashboard",
    HOUSEKEEPING: "housekeeping_dashboard",
    LABOURER: "housekeeping_dashboard",  # shows only the repairs section (duty-gated)
}


def role_of(user):
    if user is None or not getattr(user, "is_authenticated", False):
        return ""
    if getattr(user, "is_superuser", False):
        return ADMIN
    return (getattr(user, "role", "") or "").strip().lower()


def duties_of(user):
    return ROLE_DUTIES.get(role_of(user), frozenset())


def can(user, *duties):
    """True when the user has at least one of ``duties``."""
    owned = duties_of(user)
    return any(duty in owned for duty in duties)


def needs_hotel(role):
    """Every role except admin works at exactly one hotel."""
    return (role or "").strip().lower() in STAFF_ROLES and (role or "").strip().lower() != ADMIN


def is_staff_member(user):
    return role_of(user) in STAFF_ROLES


def staff_or_none(user):
    """The user when it is a real staff account (for "done by" fields), else None."""
    from apps.accounts.models import Staff

    return user if isinstance(user, Staff) and user.pk else None
