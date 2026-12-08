from django.contrib.auth import get_user_model
from rest_framework import serializers

from apps.hotels.models import Department, Hotel


Staff = get_user_model()


class HotelMiniSerializer(serializers.ModelSerializer):
    class Meta:
        model = Hotel
        fields = ("id", "hotel_name")


class DepartmentMiniSerializer(serializers.ModelSerializer):
    hotel_detail = HotelMiniSerializer(source="hotel", read_only=True)

    class Meta:
        model = Department
        fields = ("id", "dept_name", "hotel", "hotel_detail")


class StaffSerializer(serializers.ModelSerializer):
    hotel_detail = HotelMiniSerializer(source="hotel", read_only=True)
    department_detail = DepartmentMiniSerializer(source="department", read_only=True)
    password = serializers.CharField(write_only=True, required=False, allow_blank=False)

    class Meta:
        model = Staff
        fields = (
            "id",
            "username",
            "password",
            "first_name",
            "last_name",
            "email",
            "staff_name",
            "staff_phone",
            "role",
            "hotel",
            "department",
            "hotel_detail",
            "department_detail",
            "is_active",
            "is_staff",
            "is_superuser",
            "date_joined",
            "hired_at",
            "profile_picture",
        )
        # Superuser/staff flags follow the role (see Staff.save); never set directly.
        read_only_fields = ("date_joined", "hired_at", "is_staff", "is_superuser")

    def validate_role(self, value):
        from apps.common import roles

        value = (value or "").strip().lower()
        if value not in roles.STAFF_ROLES:
            raise serializers.ValidationError(f"Role must be one of: {', '.join(roles.STAFF_ROLES)}.")
        return value

    def validate(self, attrs):
        from apps.common import roles

        request = self.context.get("request")
        actor = getattr(request, "user", None)
        if actor is None or roles.role_of(actor) == roles.ADMIN:
            role = attrs.get("role", getattr(self.instance, "role", ""))
            hotel = attrs.get("hotel", getattr(self.instance, "hotel", None))
            if roles.needs_hotel(role) and hotel is None:
                raise serializers.ValidationError({"hotel": f"A {role} must be assigned to a hotel."})
            return attrs
        # Managers run their own hotel's team: no admins, no other hotels,
        # and nobody changes their own role.
        new_role = attrs.get("role", getattr(self.instance, "role", ""))
        if new_role == roles.ADMIN or (self.instance is not None and self.instance.role == roles.ADMIN):
            raise serializers.ValidationError({"role": "Only admins can create or change admin accounts."})
        if self.instance is not None and self.instance.pk == actor.pk and "role" in attrs and attrs["role"] != actor.role:
            raise serializers.ValidationError({"role": "You cannot change your own role."})
        attrs["hotel"] = actor.hotel
        return attrs

    def create(self, validated_data):
        password = validated_data.pop("password", None)
        staff = Staff(**validated_data)
        if password:
            staff.set_password(password)
        staff.save()
        return staff

    def update(self, instance, validated_data):
        password = validated_data.pop("password", None)
        instance = super().update(instance, validated_data)
        if password:
            instance.set_password(password)
            instance.save()
        return instance
