"""Booking starts with the hotel; images are served small and cached; smooth refresh helper is present."""

import io

from django.core.files.uploadedfile import SimpleUploadedFile
from django.templatetags.static import static
from django.test import Client, TestCase
from django.urls import reverse

from apps.accounts.models import Staff
from apps.common.images import shrink, srcset_for
from apps.guests.models import Guest
from apps.hotels.models import Hotel
from config.static_headers import add_headers


class BookingStartsWithHotelTests(TestCase):
    def setUp(self):
        self.a = Hotel.objects.create(hotel_name="Alpha", hotel_email="a@h.test", hotel_address="x", hotel_phone="1")
        self.b = Hotel.objects.create(hotel_name="Beta", hotel_email="b@h.test", hotel_address="y", hotel_phone="2")

    def test_guest_chooses_from_every_hotel(self):
        from django.contrib.auth.hashers import make_password

        Guest.objects.create(guest_name="Ama", guest_email="ama@x.test", id_number="P1", password=make_password("Passw0rd!x"))
        client = Client()
        self.assertTrue(client.login(username="ama@x.test", password="Passw0rd!x"))
        page = client.get(reverse("booking"))
        self.assertContains(page, 'id="section-hotel"')
        self.assertContains(page, f'data-hotel-id="{self.a.pk}"')
        self.assertContains(page, f'data-hotel-id="{self.b.pk}"')
        self.assertContains(page, 'id="step-hotel"')

    def test_desk_books_only_its_own_hotel(self):
        desk = Staff.objects.create_user(username="d@x.test", email="d@x.test", password="Passw0rd!x",
                                         staff_name="Desk", role="receptionist", hotel=self.b)
        client = Client()
        client.force_login(desk)
        page = client.get(reverse("booking"))
        self.assertContains(page, f'data-hotel-id="{self.b.pk}"')
        self.assertNotContains(page, f'data-hotel-id="{self.a.pk}"')


class ImageTests(TestCase):
    def test_static_photos_have_small_webp_copies(self):
        srcset = srcset_for(static("frontend/rooms/photo_9_2026-08-05_07-00-29.jpg"))
        self.assertIn("-640.webp 640w", srcset)
        self.assertIn("-1280.webp 1280w", srcset)
        self.assertEqual(srcset_for("https://example.com/x.jpg"), "")

    def test_uploads_are_shrunk_to_webp_and_non_images_left_alone(self):
        from PIL import Image

        raw = io.BytesIO()
        Image.new("RGB", (3000, 2000), "blue").save(raw, "JPEG")
        out = shrink(SimpleUploadedFile("p.jpg", raw.getvalue(), "image/jpeg"), 512)
        self.assertEqual((out.name, out.content_type), ("p.webp", "image/webp"))
        self.assertEqual(Image.open(out).size, (512, 341))
        text = SimpleUploadedFile("notes.txt", b"hello", "text/plain")
        self.assertIs(shrink(text, 512), text)

    def test_photos_cache_long_and_css_short(self):
        photo, css = {}, {}
        add_headers(photo, "/x/rooms/a-640.webp", "/static/rooms/a-640.webp")
        add_headers(css, "/x/css/tailwind.css", "/static/css/tailwind.css")
        self.assertIn("max-age=2592000", photo["Cache-Control"])
        self.assertIn("max-age=600", css["Cache-Control"])
        self.assertIn("s-maxage", css["Cache-Control"])
