from django_filters.rest_framework import DjangoFilterBackend
from rest_framework.viewsets import ModelViewSet

from apps.common.mixins import BranchScopedQuerysetMixin, PinToUserHotelMixin
from apps.common import roles
from apps.common.permissions import HasDuty

from .models import Maintenance, Room, RoomType
from .serializers import MaintenanceSerializer, RoomSerializer, RoomTypeSerializer


class RoomTypeViewSet(BranchScopedQuerysetMixin, PinToUserHotelMixin, ModelViewSet):
	queryset = RoomType.objects.all()
	serializer_class = RoomTypeSerializer
	permission_classes = [HasDuty]
	read_duties = (roles.VIEW_ROOMS, roles.OVERSEE)
	write_duties = (roles.MANAGE_PROPERTY,)
	filter_backends = [DjangoFilterBackend]
	filterset_fields = ["type_name", "price_per_night"]


class RoomViewSet(BranchScopedQuerysetMixin, PinToUserHotelMixin, ModelViewSet):
	queryset = Room.objects.select_related("hotel", "room_type").all()
	serializer_class = RoomSerializer
	permission_classes = [HasDuty]
	read_duties = (roles.VIEW_ROOMS, roles.OVERSEE)
	write_duties = (roles.MANAGE_PROPERTY,)
	filter_backends = [DjangoFilterBackend]
	filterset_fields = ["hotel", "room_type", "status", "floor", "housekeeping_status"]


class MaintenanceViewSet(BranchScopedQuerysetMixin, ModelViewSet):
	queryset = Maintenance.objects.select_related("staff", "room", "room__hotel", "room__room_type").all()
	serializer_class = MaintenanceSerializer
	permission_classes = [HasDuty]
	read_duties = (roles.MAINTENANCE, roles.VIEW_ROOMS)
	write_duties = (roles.MAINTENANCE,)
	filter_backends = [DjangoFilterBackend]
	filterset_fields = ["staff", "room", "status", "report_date", "resolve_date"]
	branch_field = "room__hotel"

	def perform_create(self, serializer):
		serializer.save(hotel=serializer.validated_data["room"].hotel)
