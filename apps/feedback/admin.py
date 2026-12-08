from django.contrib import admin

from .models import Feedback


@admin.register(Feedback)
class FeedbackAdmin(admin.ModelAdmin):
    list_display = ("guest", "hotel", "rating", "date")
    list_filter = ("rating", "hotel")
    search_fields = ("comments", "guest__guest_name")
