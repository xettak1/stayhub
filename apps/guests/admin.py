from django.contrib import admin

from .models import Guest


@admin.register(Guest)
class GuestAdmin(admin.ModelAdmin):
    list_display = ("guest_name", "guest_email", "guest_phone", "nationality", "is_active", "created_at")
    list_filter = ("is_active", "nationality")
    search_fields = ("guest_name", "guest_email", "guest_phone", "id_number")
    exclude = ("password",)
