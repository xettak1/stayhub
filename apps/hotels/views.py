from django_filters.rest_framework import DjangoFilterBackend
from rest_framework.viewsets import ModelViewSet

from apps.common.mixins import BranchScopedQuerysetMixin, is_global_user
from apps.common import roles
from apps.common.permissions import HasDuty

from .models import Department, Hotel
from .serializers import DepartmentSerializer, HotelSerializer


class HotelViewSet(BranchScopedQuerysetMixin, ModelViewSet):
	queryset = Hotel.objects.all()
	serializer_class = HotelSerializer
	permission_classes = [HasDuty]
	read_duties = tuple(roles.ALL_DUTIES)  # every staff member may see hotel details
	write_duties = (roles.MANAGE_HOTELS,)
	filter_backends = [DjangoFilterBackend]
	filterset_fields = ["hotel_name", "hotel_email", "hotel_phone"]
	branch_field = None  # Hotel is the branch itself; scoped below

	def get_queryset(self):
		qs = super().get_queryset()
		user = self.request.user
		if not user or not user.is_authenticated:
			return qs.none()
		if is_global_user(user):
			return qs
		# Branch staff can only see their own hotel
		if user.hotel_id:
			return qs.filter(pk=user.hotel_id)
		return qs.none()


class DepartmentViewSet(BranchScopedQuerysetMixin, ModelViewSet):
	queryset = Department.objects.select_related("hotel").all()
	serializer_class = DepartmentSerializer
	permission_classes = [HasDuty]
	read_duties = write_duties = (roles.MANAGE_STAFF,)
	filter_backends = [DjangoFilterBackend]
	filterset_fields = ["hotel", "dept_name"]
