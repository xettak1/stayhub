from django.contrib import admin

from .models import Department, Hotel


@admin.register(Hotel)
class HotelAdmin(admin.ModelAdmin):
    list_display = ("hotel_name", "category", "hotel_email", "hotel_phone", "created_at")
    list_filter = ("category",)
    search_fields = ("hotel_name", "hotel_email", "hotel_address")


@admin.register(Department)
class DepartmentAdmin(admin.ModelAdmin):
    list_display = ("dept_name", "hotel")
    list_filter = ("hotel",)
    search_fields = ("dept_name",)
