from django.conf import settings
from django.test import Client, TestCase
from django.urls import reverse

from apps.accounts.models import Staff


class StaleSessionCookieTests(TestCase):
    def test_a_request_with_a_replaced_session_does_not_delete_the_new_cookie(self):
        # Another tab polls with a session that signing in has just replaced.
        client = Client()
        client.cookies[settings.SESSION_COOKIE_NAME] = "replacedsessionkey0000000000000"
        response = client.get(reverse("api_live"))
        self.assertEqual(response.status_code, 401)
        self.assertNotIn(settings.SESSION_COOKIE_NAME, response.cookies)  # no "delete this cookie"

    def test_logging_out_still_clears_the_cookie(self):
        user = Staff.objects.create_user(username="m@x.test", email="m@x.test", password="Passw0rd!x",
                                         staff_name="M", role="admin")
        client = Client()
        client.force_login(user)
        response = client.get(reverse("logout"))
        cookie = response.cookies.get(settings.SESSION_COOKIE_NAME)
        self.assertIsNotNone(cookie)
        self.assertEqual(cookie.value, "")
