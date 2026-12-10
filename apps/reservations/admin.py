from django.contrib import admin, messages

from .booking import BookingError, lifecycle
from .models import EarlyDeparture, RoomMove, Reservation, RoomReservation


class RoomReservationInline(admin.TabularInline):
    model = RoomReservation
    extra = 0
    fields = ("room",)
    readonly_fields = ("room",)
    can_delete = False

    def has_add_permission(self, request, obj=None):
        return False  # assign rooms from the reservation page so availability is checked


def _run(modeladmin, request, queryset, operation, done):
    ok = 0
    for reservation in queryset:
        try:
            operation(reservation)
            ok += 1
        except BookingError as exc:
            modeladmin.message_user(request, f"Reservation {reservation.reference}: {exc.message}", messages.ERROR)
    if ok:
        modeladmin.message_user(request, f"{ok} reservation(s) {done}.", messages.SUCCESS)


@admin.action(description="Cancel selected reservations")
def cancel_reservations(modeladmin, request, queryset):
    _run(modeladmin, request, queryset, lifecycle.cancel, "cancelled")


@admin.action(description="Mark selected reservations as no-show")
def mark_no_show(modeladmin, request, queryset):
    _run(modeladmin, request, queryset, lambda r: lifecycle.cancel(r, no_show=True), "marked as no-show")


@admin.action(description="Check in selected reservations")
def check_in(modeladmin, request, queryset):
    _run(modeladmin, request, queryset, lifecycle.check_in, "checked in")


@admin.action(description="Check out selected reservations")
def check_out(modeladmin, request, queryset):
    _run(modeladmin, request, queryset, lifecycle.check_out, "checked out")


@admin.register(Reservation)
class ReservationAdmin(admin.ModelAdmin):
    list_display = ("id", "guest", "hotel", "check_in", "check_out", "status", "booking_date")
    list_filter = ("status", "hotel")
    search_fields = ("id", "guest__guest_name", "guest__guest_email")
    list_select_related = ("guest", "hotel")
    date_hierarchy = "check_in"
    inlines = (RoomReservationInline,)
    actions = (cancel_reservations, mark_no_show, check_in, check_out)
    # Status and actual times change only through the booking rules (actions above).
    readonly_fields = ("status", "actual_check_in", "actual_check_out", "booking_date")


@admin.register(RoomMove)
class RoomMoveAdmin(admin.ModelAdmin):
    list_display = ("moved_at", "resv", "from_room", "to_room", "reason", "nights_affected", "rate_difference", "moved_by")
    list_filter = ("reason",)


@admin.register(EarlyDeparture)
class EarlyDepartureAdmin(admin.ModelAdmin):
    list_display = ("requested_at", "resv", "new_departure", "status", "unused_nights", "fee_charged", "fee_waived", "handled_by")
    list_filter = ("status", "fee_waived")
