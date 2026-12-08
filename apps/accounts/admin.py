from django.contrib import admin
from django.contrib.auth.admin import UserAdmin

from .models import Staff


@admin.register(Staff)
class StaffAdmin(UserAdmin):
    list_display = ("email", "staff_name", "role", "hotel", "is_active", "is_superuser", "last_login")
    list_filter = ("role", "hotel", "is_active", "is_superuser", "two_factor_enabled")
    search_fields = ("email", "username", "staff_name", "staff_phone")
    ordering = ("staff_name",)
    fieldsets = UserAdmin.fieldsets + (
        ("StayHub", {"fields": ("staff_name", "staff_phone", "role", "hotel", "department",
                                "profile_picture", "two_factor_enabled")}),
    )
    add_fieldsets = UserAdmin.add_fieldsets + (
        ("StayHub", {"fields": ("email", "staff_name", "staff_phone", "role", "hotel")}),
    )
