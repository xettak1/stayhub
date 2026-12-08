from django.contrib import admin

from .models import Maintenance, Room, RoomType


@admin.register(RoomType)
class RoomTypeAdmin(admin.ModelAdmin):
    list_display = ("type_name", "hotel", "price_per_night")
    list_filter = ("hotel",)
    search_fields = ("type_name",)


@admin.register(Room)
class RoomAdmin(admin.ModelAdmin):
    list_display = ("room_number", "hotel", "room_type", "price_per_night", "status", "housekeeping_status", "floor")
    list_filter = ("hotel", "status", "housekeeping_status", "room_type")
    search_fields = ("room_number",)
    list_select_related = ("hotel", "room_type")
    # Occupancy follows check-in/check-out; change it from the front desk.
    readonly_fields = ("reservation",)


@admin.register(Maintenance)
class MaintenanceAdmin(admin.ModelAdmin):
    list_display = ("room", "hotel", "status", "report_date", "resolve_date", "staff")
    list_filter = ("status", "hotel")
    search_fields = ("issue", "room__room_number")
    list_select_related = ("room", "hotel", "staff")
