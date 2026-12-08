from django_filters.rest_framework import DjangoFilterBackend
from rest_framework.exceptions import ValidationError
from rest_framework.viewsets import ModelViewSet

from apps.common.mixins import BranchScopedQuerysetMixin, PinToUserHotelMixin
from apps.common.permissions import OperationsStaffCanWrite

from . import operations as front_desk
from .models import Reservation, RoomReservation
from .serializers import ReservationSerializer, RoomReservationSerializer


class ReservationViewSet(BranchScopedQuerysetMixin, PinToUserHotelMixin, ModelViewSet):
	queryset = Reservation.objects.select_related("guest").prefetch_related("room_reservations__room")
	serializer_class = ReservationSerializer
	permission_classes = [OperationsStaffCanWrite]
	filter_backends = [DjangoFilterBackend]
	filterset_fields = ["guest", "status", "check_in", "check_out", "booking_date"]


class RoomReservationViewSet(BranchScopedQuerysetMixin, ModelViewSet):
	"""Room <-> reservation links. Creating one applies the same availability
	rules as the front desk; links cannot be edited in place."""

	queryset = RoomReservation.objects.select_related("resv", "room", "room__hotel", "room__room_type").all()
	serializer_class = RoomReservationSerializer
	permission_classes = [OperationsStaffCanWrite]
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
			front_desk.assign_room(reservation, room)
		except front_desk.OperationError as exc:
			raise ValidationError({"detail": exc.message})
		serializer.instance = RoomReservation.objects.get(resv=reservation, room=room)

	def perform_destroy(self, instance):
		if instance.resv.status == Reservation.ReservationStatus.CHECKED_IN:
			raise ValidationError({"detail": "Check the guest out before removing their room."})
		instance.delete()
