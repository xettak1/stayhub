from django_filters.rest_framework import DjangoFilterBackend
from rest_framework.exceptions import ValidationError
from rest_framework.viewsets import ModelViewSet

from apps.common.mixins import BranchScopedQuerysetMixin, PinToUserHotelMixin
from apps.common import roles
from apps.common.permissions import HasDuty

from .booking import BookingError, lifecycle
from .models import Reservation, RoomReservation
from .serializers import ReservationSerializer, RoomReservationSerializer


class ReservationViewSet(BranchScopedQuerysetMixin, PinToUserHotelMixin, ModelViewSet):
	queryset = Reservation.objects.select_related("guest").prefetch_related("room_reservations__room")
	serializer_class = ReservationSerializer
	permission_classes = [HasDuty]
	read_duties = (roles.VIEW_RESERVATIONS,)
	write_duties = (roles.FRONT_DESK,)
	filter_backends = [DjangoFilterBackend]
	filterset_fields = ["guest", "status", "check_in", "check_out", "booking_date"]


class RoomReservationViewSet(BranchScopedQuerysetMixin, ModelViewSet):
	"""Room <-> reservation links. Creating one applies the same availability
	rules as the front desk; links cannot be edited in place."""

	queryset = RoomReservation.objects.select_related("resv", "room", "room__hotel", "room__room_type").all()
	serializer_class = RoomReservationSerializer
	permission_classes = [HasDuty]
	read_duties = (roles.VIEW_RESERVATIONS,)
	write_duties = (roles.FRONT_DESK,)
	http_method_names = ["get", "post", "delete", "head", "options"]
	filter_backends = [DjangoFilterBackend]
	filterset_fields = ["resv", "room"]
	branch_field = "room__hotel"

	def perform_create(self, serializer):
		reservation = serializer.validated_data["resv"]
		room = serializer.validated_data["room"]
		user = self.request.user
		if not getattr(user, "is_superuser", False) and reservation.hotel_id != user.hotel_id:
			raise ValidationError({"resv": "You can only manage reservations at your hotel."})
		try:
			lifecycle.assign_room(reservation, room)
		except BookingError as exc:
			raise ValidationError({"detail": exc.message})
		serializer.instance = RoomReservation.objects.get(resv=reservation, room=room)

	def perform_destroy(self, instance):
		try:
			lifecycle.unassign_room(instance)
		except BookingError as exc:
			raise ValidationError({"detail": exc.message})
