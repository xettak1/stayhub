from rest_framework import serializers

from apps.guests.models import Guest
from apps.rooms.models import Room

from .models import Reservation, RoomReservation


class GuestMiniSerializer(serializers.ModelSerializer):
    class Meta:
        model = Guest
        fields = ("id", "guest_name", "guest_email", "guest_phone")


class RoomMiniSerializer(serializers.ModelSerializer):
    class Meta:
        model = Room
        fields = ("id", "room_number", "status", "floor")


class RoomReservationSerializer(serializers.ModelSerializer):
    room_detail = RoomMiniSerializer(source="room", read_only=True)

    class Meta:
        model = RoomReservation
        fields = ("id", "resv", "room", "room_detail")


class ReservationSerializer(serializers.ModelSerializer):
    guest_detail = GuestMiniSerializer(source="guest", read_only=True)
    room_reservations = RoomReservationSerializer(many=True, read_only=True)

    class Meta:
        model = Reservation
        fields = (
            "id",
            "guest",
            "guest_detail",
            "check_in",
            "check_out",
            "actual_check_in",
            "actual_check_out",
            "status",
            "booking_date",
            "room_reservations",
        )
        # Status and actual times only change through the front-desk
        # operations (check-in/out, cancel, payment) so their rules apply.
        read_only_fields = ("booking_date", "status", "actual_check_in", "actual_check_out")

    def validate(self, attrs):
        from .booking import availability
        from .booking.dates import Stay

        check_in = attrs.get("check_in", getattr(self.instance, "check_in", None))
        check_out = attrs.get("check_out", getattr(self.instance, "check_out", None))
        if check_in and check_out and check_out <= check_in:
            raise serializers.ValidationError({"check_out": "Check-out must be after check-in."})
        if self.instance is not None and ("check_in" in attrs or "check_out" in attrs):
            stay = Stay(check_in, check_out)
            for link in self.instance.room_reservations.select_related("room"):
                if not availability.is_free(link.room, stay, exclude=self.instance):
                    raise serializers.ValidationError(
                        {"check_in": f"Room {link.room.room_number} is already booked for the new dates."}
                    )
        return attrs