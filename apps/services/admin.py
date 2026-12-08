from django.contrib import admin

from .models import Service, ServiceRequest


@admin.register(Service)
class ServiceAdmin(admin.ModelAdmin):
    list_display = ("service_name", "hotel", "category", "price")
    list_filter = ("hotel", "category")
    search_fields = ("service_name",)


@admin.register(ServiceRequest)
class ServiceRequestAdmin(admin.ModelAdmin):
    list_display = ("service", "resv", "staff", "status", "request_time")
    list_filter = ("status",)
