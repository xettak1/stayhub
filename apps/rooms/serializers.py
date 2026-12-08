from rest_framework import serializers

from apps.accounts.models import Staff
from apps.hotels.models import Hotel

from .models import Maintenance, Room, RoomType


class HotelMiniSerializer(serializers.ModelSerializer):
    class Meta:
        model = Hotel
        fields = ("id", "hotel_name")


class RoomTypeSerializer(serializers.ModelSerializer):
    class Meta:
        model = RoomType
        fields = ("id", "type_name", "price_per_night", "description")


class RoomSerializer(serializers.ModelSerializer):
    hotel_detail = HotelMiniSerializer(source="hotel", read_only=True)
    room_type_detail = RoomTypeSerializer(source="room_type", read_only=True)
    effective_price_per_night = serializers.SerializerMethodField()

    class Meta:
        model = Room
        fields = (
            "id",
            "hotel",
            "hotel_detail",
            "room_type",
            "room_type_detail",
            "room_number",
            "image",
            "price_per_night",
            "effective_price_per_night",
            "status",
            "floor",
            "housekeeping_status",
        )
        # Non-superusers always get their own hotel (PinToUserHotelMixin).
        extra_kwargs = {"hotel": {"required": False}}

    def get_effective_price_per_night(self, room):
        from apps.reservations.booking.pricing import nightly_rate

        return str(nightly_rate(room))

    def validate(self, attrs):
        hotel = attrs.get("hotel") or getattr(self.instance, "hotel", None)
        request = self.context.get("request")
        if request and not getattr(request.user, "is_superuser", False):
            hotel = request.user.hotel  # PinToUserHotelMixin will enforce this on save
        if hotel is None:
            raise serializers.ValidationError({"hotel": "Choose the hotel this room belongs to."})
        room_type = attrs.get("room_type", getattr(self.instance, "room_type", None))
        if room_type is not None and hotel is not None and room_type.hotel_id not in (None, hotel.pk):
            raise serializers.ValidationError({"room_type": "This room type belongs to a different hotel."})
        if attrs.get("status") == Room.RoomStatus.OCCUPIED and (self.instance is None or self.instance.status != Room.RoomStatus.OCCUPIED):
            raise serializers.ValidationError({"status": "Rooms become occupied by checking a guest in, not by editing the room."})
        return attrs


class StaffMiniSerializer(serializers.ModelSerializer):
    class Meta:
        model = Staff
        fields = ("id", "username", "staff_name", "role")


class MaintenanceSerializer(serializers.ModelSerializer):
    staff_detail = StaffMiniSerializer(source="staff", read_only=True)
    room_detail = RoomSerializer(source="room", read_only=True)

    class Meta:
        model = Maintenance
        fields = (
            "id",
            "staff",
            "staff_detail",
            "room",
            "room_detail",
            "issue",
            "report_date",
            "resolve_date",
            "status",
        )
        read_only_fields = ("report_date",)

    def validate_room(self, room):
        request = self.context.get("request")
        user = getattr(request, "user", None)
        if user and not getattr(user, "is_superuser", False) and room.hotel_id != user.hotel_id:
            raise serializers.ValidationError("You can only report maintenance for rooms at your hotel.")
        return room