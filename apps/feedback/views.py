from django_filters.rest_framework import DjangoFilterBackend
from rest_framework.viewsets import ModelViewSet

from apps.common.mixins import BranchScopedQuerysetMixin
from apps.common import roles
from apps.common.permissions import HasDuty

from .models import Feedback
from .serializers import FeedbackSerializer


class FeedbackViewSet(BranchScopedQuerysetMixin, ModelViewSet):
	queryset = Feedback.objects.select_related("guest", "resv", "resv__guest").all()
	serializer_class = FeedbackSerializer
	permission_classes = [HasDuty]
	read_duties = (roles.OVERSEE,)
	write_duties = (roles.MANAGE_HOTELS,)  # feedback comes from guests; only admins correct it
	filter_backends = [DjangoFilterBackend]
	filterset_fields = ["guest", "resv", "rating", "date"]
	branch_field = "resv__hotel"
