from django.contrib import admin

from .models import Complaint, Feedback


@admin.register(Feedback)
class FeedbackAdmin(admin.ModelAdmin):
    list_display = ("guest", "hotel", "rating", "date")
    list_filter = ("rating", "hotel")
    search_fields = ("comments", "guest__guest_name")


@admin.register(Complaint)
class ComplaintAdmin(admin.ModelAdmin):
    list_display = ("id", "created_at", "hotel", "guest", "room", "category", "urgent", "status", "handled_by")
    list_filter = ("status", "category", "urgent", "hotel")
    search_fields = ("description", "response", "guest__guest_name")
