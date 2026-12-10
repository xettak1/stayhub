"""
Session middleware that doesn't sign people out by accident.

Django's SessionMiddleware deletes the session cookie whenever a request
arrives with a cookie for a session that no longer exists. Signing in swaps
the session for a new one and deletes the old one, so a request still carrying
the old cookie (a live-update poll from another tab, sent at the same moment)
finds nothing, and its response tells the browser to delete the cookie. If that
response arrives just after the sign-in response, it wipes the brand-new
session and the person is signed out seconds after signing in.

Here the cookie is only deleted when this request itself emptied the session
(logout, flush). A request that merely carried a stale cookie leaves the
browser's cookie alone; if it really is stale, it does no harm.
"""

from django.conf import settings
from django.contrib.sessions.middleware import SessionMiddleware as DjangoSessionMiddleware
from django.utils.cache import patch_vary_headers


class SessionMiddleware(DjangoSessionMiddleware):
    def process_response(self, request, response):
        session = getattr(request, "session", None)
        if (session is not None and settings.SESSION_COOKIE_NAME in request.COOKIES
                and not session.modified and session.is_empty()):
            if session.accessed:
                patch_vary_headers(response, ("Cookie",))
            return response
        return super().process_response(request, response)
