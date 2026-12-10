import json
import logging
import re
import secrets
import smtplib
import time
from decimal import Decimal
from urllib.parse import urlencode, urlparse
from datetime import datetime

import jwt
import requests
from django.conf import settings
from django.contrib.auth import authenticate, get_user_model, login, logout
from django.contrib.auth.decorators import login_required
from django.contrib.auth.forms import PasswordResetForm
from django.contrib.auth.hashers import check_password, make_password
from django.core.mail import send_mail
from django.db import connection, transaction
from django.db.models import Count, Sum
from django.http import JsonResponse
from django.shortcuts import redirect, render
from django.urls import reverse
from django.utils import timezone
from django.views.decorators.csrf import ensure_csrf_cookie
from django.views.decorators.http import require_http_methods

from apps.guests.models import Guest
from apps.billing.models import Invoice
from apps.reservations.models import Reservation, RoomReservation
from apps.rooms.models import Room, RoomType
from apps.hotels.models import Department, Hotel
from apps.accounts import hr
from apps.common import roles
from apps.common.images import shrink as shrink_image, srcset_for
from apps.common.mixins import is_global_user
from apps.reservations.booking import BookingError, availability, lifecycle, payments as booking_payments
from apps.reservations.booking.dates import Stay
from apps.reservations.booking.place import place_booking
from apps.reservations.booking.pricing import nightly_rate

from . import dashboards


Staff = get_user_model()
logger = logging.getLogger(__name__)


def _phone_value(country_code, local_number):
    # Accept numbers as people type them: "24 123 4567", "024-123-4567", "(024) 123.4567".
    country_code = re.sub(r"[\s\-().]", "", country_code or "+233")
    local_number = re.sub(r"[\s\-().]", "", local_number or "")
    if local_number.startswith("+"):
        value = local_number
    else:
        value = f"{country_code}{local_number.lstrip('0')}"
    return value if re.fullmatch(r"\+[1-9]\d{7,14}", value) else ""


# Shown when a request body cannot be read (stale page, broken client).
BAD_REQUEST_MESSAGE = "We couldn't read that request. Please refresh the page and try again."


def _google_redirect_uri(request):
    """Choose the registered callback matching the URL the user opened."""
    request_host = request.get_host().split(":", 1)[0].lower()
    for redirect_uri in settings.GOOGLE_OAUTH_REDIRECT_URIS:
        if urlparse(redirect_uri).hostname == request_host:
            return redirect_uri
    return settings.GOOGLE_OAUTH_REDIRECT_URI


def _begin_two_factor(request, user):
    """Send a short-lived email code before creating an authenticated session."""
    code = f"{secrets.randbelow(1_000_000):06d}"
    request.session["pending_login_user_id"] = user.id
    request.session["pending_login_code"] = make_password(code)
    request.session["pending_login_expires_at"] = time.time() + 600
    channel = request.session.get("pending_login_channel", "email")
    try:
        if channel == "sms":
            phone_number = (user.staff_phone or "").strip()
            if not phone_number:
                raise ValueError("SMS verification requires a phone number")
            _send_verification_sms(phone_number, code)
        else:
            from django.core.mail import send_mail

            send_mail(
                "Your StayHub verification code",
                f"Your verification code is {code}. It expires in 10 minutes.",
                settings.DEFAULT_FROM_EMAIL,
                [user.email],
                fail_silently=False,
            )
    except (smtplib.SMTPException, OSError, requests.RequestException, ValueError):
        logger.exception("Unable to send two-factor %s to %s", channel, user.email)
        for key in ("pending_login_user_id", "pending_login_code", "pending_login_expires_at"):
            request.session.pop(key, None)
        return {"sent": False, "dev_code": None}
    request.session.pop("pending_login_dev_code", None)
    return {"sent": True, "dev_code": None}


def _send_verification_sms(phone_number, code):
    if not settings.BREVO_API_KEY:
        raise ValueError("BREVO_API_KEY is not configured")
    payload = {
        "sender": getattr(settings, "BREVO_SMS_SENDER", "StayHub"),
        "recipient": phone_number,
        "content": f"Your StayHub verification code is {code}. It expires in 10 minutes.",
        "type": "transactional",
        "unicodeEnabled": True,
    }
    response = requests.post(
        "https://api.brevo.com/v3/transactionalSMS/send",
        json=payload,
        headers={"api-key": settings.BREVO_API_KEY},
        timeout=15,
    )
    if response.status_code >= 300:
        raise ValueError(f"Brevo SMS API returned HTTP {response.status_code}: {response.text}")


def _complete_or_challenge_login(request, user):
    """Log the user in, or start 2FA when they enabled it in profile settings."""
    if getattr(user, "two_factor_enabled", False):
        request.session["pending_login_user_id"] = user.id
        request.session["pending_login_channel"] = "email"
        return JsonResponse({
            "detail": "Two-factor verification required.",
            "verification_method_required": True,
            "redirect_url": "/verification-method/",
        }, status=202)
    login(request, user)
    return JsonResponse({
        "detail": "Signed in successfully.",
        "redirect_url": _redirect_for_role(user.role),
    })


def _redirect_for_role(role):
    page = roles.HOME_PAGES.get((role or "").lower())
    return reverse(page) if page else "/home/"


def _staff_home(user):
    """The dashboard a staff member belongs on, or None for guests/anonymous."""
    page = roles.HOME_PAGES.get(roles.role_of(user))
    return page if page and roles.is_staff_member(user) else None


def _hotel_scope(queryset, user, field="hotel_id"):
    """Limit a queryset to the user's hotel; admins see all, hotel-less staff see none."""
    if is_global_user(user):
        return queryset
    if not getattr(user, "hotel_id", None):
        return queryset.none()
    return queryset.filter(**{field: user.hotel_id})

# ─── Public / Customer Pages ────────────────────────────────────

def splash(request):
    """Landing splash screen for StayHub."""
    return render(request, "frontend/splash.html")


def landing(request):
    """Hero landing page between splash and signin."""
    return render(request, "frontend/landing.html")


def _is_demo_guest_email(email):
    return bool(settings.DEMO_GUEST_ENABLED and email and email.strip().lower() == settings.DEMO_GUEST_EMAIL)


def signin(request):
    """Customer sign-in page (shows the shared demo guest login when enabled)."""
    demo = None
    if settings.DEMO_GUEST_ENABLED and Guest.objects.filter(guest_email__iexact=settings.DEMO_GUEST_EMAIL).exists():
        demo = {
            "email": settings.DEMO_GUEST_EMAIL,
            "password": settings.DEMO_GUEST_PASSWORD,
            "test_payments": settings.PAYSTACK_SECRET_KEY.startswith("sk_test_"),
        }
    return render(request, "frontend/signin.html", {"demo_guest": demo})


@require_http_methods(["GET", "POST"])
def password_reset(request):
    """Step 1: ask for email, send a 6-digit verification code."""
    if request.method == "POST":
        email = (request.POST.get("email") or "").strip().lower()
        if not email:
            return render(request, "frontend/password_reset.html", {"error": "Enter your email address.", "email": email})

        user = None
        if "@" in email:
            user = Staff.objects.filter(email__iexact=email).first()
            if user is None:
                user = Guest.objects.filter(guest_email__iexact=email).first()
        if user is None:
            return render(request, "frontend/password_reset.html", {"error": "No account found with that email.", "email": email})
        if _is_demo_guest_email(email):
            return render(request, "frontend/password_reset.html", {"error": "The demo account's password can't be changed.", "email": email})

        code = f"{secrets.randbelow(1_000_000):06d}"
        request.session["reset_email"] = email
        request.session["reset_code"] = make_password(code)
        request.session["reset_expires_at"] = time.time() + 600
        request.session["reset_user_type"] = "staff" if isinstance(user, Staff) else "guest"
        try:
            send_mail(
                "Your StayHub password reset code",
                f"Your verification code is {code}. It expires in 10 minutes.",
                settings.DEFAULT_FROM_EMAIL,
                [email],
                fail_silently=False,
            )
            return render(request, "frontend/password_reset.html", {"sent": True, "email": email})
        except Exception:
            logger.exception("Failed to send password reset code to %s", email)
            return render(request, "frontend/password_reset.html", {"error": "We could not send the email. Try again later.", "email": email})

    return render(request, "frontend/password_reset.html")


@require_http_methods(["POST"])
def password_reset_verify(request):
    """Step 2: verify code and set a new password."""
    email = (request.POST.get("email") or "").strip().lower()
    code = (request.POST.get("code") or "").strip()
    new_password1 = (request.POST.get("new_password1") or "").strip()
    new_password2 = (request.POST.get("new_password2") or "").strip()

    if not email or not code or not new_password1 or not new_password2:
        return render(request, "frontend/password_reset.html", {
            "error": "All fields are required.", "sent": True, "email": email, "code": code,
        })
    if new_password1 != new_password2:
        return render(request, "frontend/password_reset.html", {
            "error": "Passwords do not match.", "sent": True, "email": email, "code": code,
        })
    if len(new_password1) < 8:
        return render(request, "frontend/password_reset.html", {
            "error": "Password must be at least 8 characters.", "sent": True, "email": email, "code": code,
        })

    expected_code = request.session.get("reset_code", "")
    expires_at = request.session.get("reset_expires_at", 0)
    session_email = request.session.get("reset_email", "")
    if not expected_code or time.time() > expires_at or session_email != email:
        return render(request, "frontend/password_reset.html", {
            "error": "This code has expired. Please request a new one.", "email": email,
        })
    if not check_password(code, expected_code):
        return render(request, "frontend/password_reset.html", {
            "error": "Invalid verification code.", "sent": True, "email": email, "code": code,
        })

    user_type = request.session.get("reset_user_type", "guest")
    user = None
    if user_type == "staff":
        user = Staff.objects.filter(email__iexact=email).first()
    else:
        user = Guest.objects.filter(guest_email__iexact=email).first()

    if user is None:
        return render(request, "frontend/password_reset.html", {
            "error": "Account not found.", "email": email,
        })

    if user_type == "staff":
        user.set_password(new_password1)
        user.save(update_fields=["password"])
    else:
        if isinstance(user, Guest):
            user.set_password(new_password1)
            user.save(update_fields=["password"])

    for key in ("reset_email", "reset_code", "reset_expires_at", "reset_user_type"):
        request.session.pop(key, None)

    return redirect("signin")


def database_health(request):
    """Confirm the configured Django database is reachable."""
    try:
        with connection.cursor() as cursor:
            cursor.execute("SELECT 1")
            cursor.fetchone()
        return JsonResponse({"status": "ok", "database": connection.vendor})
    except Exception:
        logger.exception("Database health check failed")
        return JsonResponse({"status": "error", "database": connection.vendor}, status=503)


@login_required(login_url="signin")
def profile(request):
    """Show and update the signed-in user's profile (staff or guest)."""
    user = request.user
    # Detect whether the signed-in user is a guest (GuestUser adapter) or staff.
    is_staff = roles.is_staff_member(user)
    guest = None
    if not is_staff:
        # The session user is a GuestUser adapter pointing to a Guest row.
        from apps.guests.auth import GuestUser
        if isinstance(user, GuestUser):
            guest = user._guest
        else:
            # Fallback: look up the guest by email (for safety).
            guest = Guest.objects.filter(guest_email__iexact=user.email).first()

    phone = getattr(user, "staff_phone", "") or (guest.guest_phone if guest else "")
    phone_country_code = "+233"
    phone_number = phone
    for code in ("+233", "+234", "+254", "+27", "+44", "+1"):
        if phone.startswith(code):
            phone_country_code, phone_number = code, phone[len(code):]
            break

    template = "frontend/staff_profile.html" if is_staff else "frontend/profile.html"

    def render_profile(**extra):
        context = {
            "phone_country_code": phone_country_code,
            "phone_number": phone_number,
            "two_factor_enabled": getattr(user, "two_factor_enabled", False),
        }
        context.update(extra)
        return render(request, template, context)

    if request.method == "POST":
        # Detect a 2FA-only toggle submission (no profile fields present).
        post_keys = set(request.POST.keys())
        if post_keys <= {"csrfmiddlewaretoken", "two_factor_enabled"}:
            user.two_factor_enabled = request.POST.get("two_factor_enabled") == "1"
            user.save(update_fields=["two_factor_enabled"])
            return redirect("staff_profile" if is_staff else "profile")

        full_name = (request.POST.get("full_name") or "").strip()
        email = (request.POST.get("email") or "").strip().lower()
        staff_phone = _phone_value(request.POST.get("country_code"), request.POST.get("staff_phone"))
        upload = shrink_image(request.FILES.get("profile_picture"), 512)
        if not full_name or not email or not staff_phone:
            return render_profile(profile_error="Name, email, and a valid phone number are required.")
        # Prevent email collisions across the two entity kinds.
        if Staff.objects.filter(email__iexact=email).exists() and is_staff:
            if Staff.objects.filter(email__iexact=email).exclude(pk=user.pk).exists():
                return render_profile(profile_error="That email is already in use.")
        if guest is not None and Guest.objects.filter(guest_email__iexact=email).exclude(pk=guest.pk).exists():
            return render_profile(profile_error="That email is already in use.")

        if guest is not None and _is_demo_guest_email(guest.guest_email):
            return render_profile(profile_error="The demo account is shared, so its details can't be changed. Create your own account to edit a profile.")
        if guest is not None:
            # Guest profile: persist changes to the guest table.
            guest.guest_name = full_name
            guest.guest_email = email
            guest.guest_phone = staff_phone
            guest.save(update_fields=["guest_name", "guest_email", "guest_phone"])
            return redirect("profile")

        parts = full_name.split(maxsplit=1)
        user.staff_name = full_name
        user.first_name = parts[0]
        user.last_name = parts[1] if len(parts) > 1 else ""
        user.email = email
        user.username = email
        user.staff_phone = staff_phone
        user.two_factor_enabled = request.POST.get("two_factor_enabled") == "1"
        if request.POST.get("clear_picture") == "1" and user.profile_picture:
            user.profile_picture.delete(save=False)
            user.profile_picture = None
        if upload:
            if upload.size > 5 * 1024 * 1024 or not (upload.content_type or "").startswith("image/"):
                return render_profile(profile_error="Use an image file smaller than 5 MB.")
            user.profile_picture = upload
        user.save()
        return redirect("staff_profile" if is_staff else "profile")
    return render_profile()


@require_http_methods(["POST"])
def api_login(request):
    """Authenticate a user and establish a Django session."""
    try:
        payload = json.loads(request.body.decode("utf-8")) if request.body else {}
    except json.JSONDecodeError:
        return JsonResponse({"detail": BAD_REQUEST_MESSAGE}, status=400)

    identifier = (
        payload.get("username")
        or payload.get("email")
        or payload.get("identifier")
        or ""
    ).strip()
    password = (payload.get("password") or "").strip()
    staff_only = bool(payload.get("staff_login"))

    if not identifier or not password:
        return JsonResponse({"detail": "Enter your email and password."}, status=400)

    user = None
    if "@" in identifier:
        user = Staff.objects.filter(email__iexact=identifier).first()
    if user is None:
        user = Staff.objects.filter(username__iexact=identifier).first()

    # If no staff account exists, try to authenticate a registered guest.
    if user is None:
        guest = Guest.objects.filter(guest_email__iexact=identifier).first()
        if guest is not None:
            if staff_only:
                return JsonResponse({"detail": "This account is not a staff account."}, status=403)
            if not guest.password:
                return JsonResponse({"detail": "This guest has no password set (they may have booked as a walk-in). Please create an account first."}, status=400)
            if not guest.check_password(password):
                return JsonResponse({"detail": "Incorrect email or password."}, status=400)
            # Build a GuestUser adapter and log in via Django's session auth.
            from apps.guests.auth import GuestUser
            authenticated_guest = GuestUser(guest)
            login(request, authenticated_guest)
            return JsonResponse({
                "detail": "Signed in successfully.",
                "redirect_url": "/home/",
            })
        return JsonResponse({"detail": "Incorrect email or password."}, status=400)

    if staff_only and (user.role or "").lower() == "guest":
        return JsonResponse({"detail": "This account is not a staff account."}, status=403)

    authenticated_user = authenticate(request, username=user.username, password=password)
    if authenticated_user is None:
        # If authentication failed, provide clearer reasons when possible.
        if not user.is_active and user.check_password(password):
            if user.employment_status == "suspended":
                return JsonResponse({"detail": "Your account is suspended. Please speak to your manager."}, status=403)
            if user.employment_status == "dismissed":
                return JsonResponse({"detail": "This account is closed because your employment has ended."}, status=403)
            return JsonResponse({"detail": "This account has been disabled. Contact support or an administrator."}, status=403)
        if not user.has_usable_password():
            return JsonResponse({"detail": "This account does not have a usable password (created via social login). Use the social sign-in method or reset your password."}, status=400)
        return JsonResponse({"detail": "Incorrect email or password."}, status=400)

    return _complete_or_challenge_login(request, authenticated_user)


def staff_login(request):
    """Staff portal login page."""
    if not Staff.objects.exists():
        return redirect("admin_signup")
    return render(request, "frontend/staff_login.html")


def admin_signup(request):
    """Create the first admin account or additional admins with signup key."""
    first_admin = not Staff.objects.exists()
    if request.method == "POST":
        # For first admin, skip signup key validation
        if not first_admin:
            signup_key = request.POST.get("signup_key") or ""
            if settings.ADMIN_SIGNUP_KEY and signup_key != settings.ADMIN_SIGNUP_KEY:
                return render(request, "frontend/admin_signup.html", {"error": "The admin signup key is invalid.", "first_admin": first_admin})
            if not settings.ADMIN_SIGNUP_KEY and not settings.DEBUG:
                return render(request, "frontend/admin_signup.html", {"error": "Admin sign-up is turned off. Ask an existing admin to add your account.", "first_admin": first_admin})
        
        full_name = (request.POST.get("full_name") or "").strip()
        email = (request.POST.get("email") or "").strip().lower()
        password = request.POST.get("password") or ""
        staff_phone = _phone_value(request.POST.get("country_code"), request.POST.get("staff_phone"))
        if not full_name or not email or len(password) < 8 or not staff_phone:
            return render(request, "frontend/admin_signup.html", {"error": "Enter a name, valid email, password, and phone number.", "first_admin": first_admin})
        if Staff.objects.filter(email__iexact=email).exists() or Staff.objects.filter(username__iexact=email).exists():
            return render(request, "frontend/admin_signup.html", {"error": "An account with that email already exists.", "first_admin": first_admin})
        parts = full_name.split(maxsplit=1)
        Staff.objects.create_superuser(
            username=email, email=email, password=password, first_name=parts[0],
            last_name=parts[1] if len(parts) > 1 else "", staff_name=full_name, staff_phone=staff_phone, role="admin",
        )
        return redirect("staff_login")
    return render(request, "frontend/admin_signup.html", {"first_admin": first_admin})


def logout_view(request):
    """Log out and redirect staff to staff_login, guests to signin."""
    if not request.user.is_authenticated:
        return redirect("signin")
    # Capture role BEFORE logout clears the session
    was_staff = roles.is_staff_member(request.user)
    user_id = request.user.pk
    logout(request)
    if was_staff:
        return redirect("staff_login")
    return redirect("signin")


def create_account(request):
    """New user registration page."""
    if request.user.is_authenticated:
        return redirect("guest_home")
    return render(request, "frontend/create_account.html")


def two_factor(request):
    if not request.session.get("pending_login_user_id"):
        return redirect("signin")
    return render(request, "frontend/verification.html", {
        "verification_channel": request.session.get("pending_login_channel", "email"),
    })


def verification_method(request):
    user_id = request.session.get("pending_login_user_id")
    user = Staff.objects.filter(pk=user_id, is_active=True).first() if user_id else None
    if user is None:
        return redirect("signin")
    if request.method == "POST":
        channel = (request.POST.get("verification_channel") or "").strip().lower()
        if channel not in {"email", "sms"}:
            return render(request, "frontend/verification_method.html", {"user": user, "error": "Choose email or SMS."})
        if channel == "sms" and not (user.staff_phone or "").strip():
            return render(request, "frontend/verification_method.html", {"user": user, "error": "Add a phone number to your profile before using SMS."})
        request.session["pending_login_channel"] = channel
        challenge = _begin_two_factor(request, user)
        if not challenge["sent"]:
            return render(request, "frontend/verification_method.html", {"user": user, "error": "We could not send the verification code. Try again."})
        return redirect("verification")
    return render(request, "frontend/verification_method.html", {"user": user})


@require_http_methods(["POST"])
def api_two_factor_verify(request):
    try:
        payload = json.loads(request.body.decode("utf-8")) if request.body else {}
    except json.JSONDecodeError:
        return JsonResponse({"detail": BAD_REQUEST_MESSAGE}, status=400)
    user_id = request.session.get("pending_login_user_id")
    expires_at = request.session.get("pending_login_expires_at", 0)
    expected_code = request.session.get("pending_login_code", "")
    code = str(payload.get("code", "")).strip()
    if not user_id or time.time() > expires_at:
        request.session.flush()
        return JsonResponse({"detail": "This code has expired. Sign in again."}, status=400)
    if not code or not check_password(code, expected_code):
        return JsonResponse({"detail": "That verification code is not valid."}, status=400)
    user = Staff.objects.filter(pk=user_id, is_active=True).first()
    if user is None:
        return JsonResponse({"detail": "Account unavailable."}, status=400)
    login(request, user, backend="django.contrib.auth.backends.ModelBackend")
    for key in ("pending_login_user_id", "pending_login_code", "pending_login_expires_at"):
        request.session.pop(key, None)
    return JsonResponse({"detail": "Signed in successfully.", "redirect_url": _redirect_for_role(user.role)})


def google_login(request):
    if not settings.GOOGLE_OAUTH_CLIENT_ID or not settings.GOOGLE_OAUTH_CLIENT_SECRET:
        return redirect("signin")
    state = secrets.token_urlsafe(32)
    request.session["google_oauth_state"] = state
    request.session["google_oauth_staff"] = request.GET.get("staff") == "1"
    redirect_uri = _google_redirect_uri(request)
    request.session["google_oauth_redirect_uri"] = redirect_uri
    query = urlencode({
        "client_id": settings.GOOGLE_OAUTH_CLIENT_ID,
        "redirect_uri": redirect_uri,
        "response_type": "code",
        "scope": "openid email profile",
        "state": state,
        "prompt": "select_account",
    })
    return redirect(f"https://accounts.google.com/o/oauth2/v2/auth?{query}")


def google_callback(request):
    if request.GET.get("state") != request.session.pop("google_oauth_state", None):
        return redirect("signin")
    if request.GET.get("error") or not request.GET.get("code"):
        return redirect("signin")
    redirect_uri = request.session.pop("google_oauth_redirect_uri", None) or _google_redirect_uri(request)
    staff_login_flow = request.session.pop("google_oauth_staff", False)
    try:
        token_response = requests.post(
            "https://oauth2.googleapis.com/token",
            data={
                "code": request.GET["code"],
                "client_id": settings.GOOGLE_OAUTH_CLIENT_ID,
                "client_secret": settings.GOOGLE_OAUTH_CLIENT_SECRET,
                "redirect_uri": redirect_uri,
                "grant_type": "authorization_code",
            },
            timeout=10,
        )
        token_response.raise_for_status()
        token_data = token_response.json()
        claims = jwt.decode(token_data["id_token"], options={"verify_signature": False})
        if claims.get("aud") != settings.GOOGLE_OAUTH_CLIENT_ID or claims.get("iss") not in {"accounts.google.com", "https://accounts.google.com"} or not claims.get("email_verified"):
            raise ValueError("Invalid Google identity token")
        email = claims["email"].lower()
        full_name = claims.get("name") or email.split("@", 1)[0]
        if staff_login_flow:
            user = Staff.objects.filter(email__iexact=email).exclude(role__iexact="guest").first()
            if user is None:
                return redirect("staff_login")
        else:
            user, created = Staff.objects.get_or_create(email=email, defaults={
                "username": email, "staff_name": full_name, "role": "guest",
                "first_name": claims.get("given_name", ""), "last_name": claims.get("family_name", ""),
            })
            if created:
                user.set_unusable_password()
                user.save(update_fields=["password"])
    except Exception:
        return redirect("staff_login" if staff_login_flow else "signin")
    if getattr(user, "two_factor_enabled", False):
        request.session["pending_login_user_id"] = user.id
        request.session["pending_login_channel"] = "email"
        return redirect("verification_method")
    login(request, user, backend="django.contrib.auth.backends.ModelBackend")
    return redirect(_redirect_for_role(user.role))


@require_http_methods(["POST"])
def api_register(request):
    """Create a public guest account from the registration form.

    Guests are stored in the ``guest`` table (not ``staff``) so the staff
    roster stays clean and admins never confuse guests with employees.
    """
    try:
        payload = json.loads(request.body.decode("utf-8")) if request.body else {}
    except json.JSONDecodeError:
        return JsonResponse({"detail": BAD_REQUEST_MESSAGE}, status=400)

    full_name = (payload.get("full_name") or payload.get("name") or "").strip()
    email = (payload.get("email") or "").strip().lower()
    staff_phone = _phone_value(payload.get("country_code"), payload.get("staff_phone") or payload.get("phone"))
    password = (payload.get("password") or "").strip()

    if not full_name or not email or not password or not staff_phone:
        return JsonResponse({"detail": "Enter your full name, email, phone number and a password."}, status=400)

    # Guests live in the guest table, staff in the staff table.
    if Guest.objects.filter(guest_email__iexact=email).exists() or Staff.objects.filter(email__iexact=email).exists():
        return JsonResponse({"detail": "An account with that email already exists."}, status=409)

    guest = Guest.objects.create(
        guest_name=full_name,
        guest_phone=staff_phone,
        guest_email=email,
    )
    guest.set_password(password)
    guest.save(update_fields=["password"])

    # If a walk-in guest already exists for this email (from a booking),
    # link them by setting the password rather than duplicating.
    # (We check uniqueness first above, so this is the fresh-registration path.)

    return JsonResponse(
        {
            "detail": "Account created successfully.",
            "user": {
                "id": guest.id,
                "email": guest.guest_email,
                "role": "guest",
            },
        },
        status=201,
    )


def guest_home(request):
    """Main customer home/explore page after login. Redirect staff to their dashboards."""
    if request.user.is_authenticated:
        if _staff_home(request.user):
            return redirect(_staff_home(request.user))
    name = request.user.get_full_name().strip() if request.user.is_authenticated else "Guest"
    name = name or (request.user.staff_name if request.user.is_authenticated else "Guest")
    hotels = _hotel_cards()
    # Feature the best-rated stays first, then those with the most rooms.
    featured = sorted(hotels, key=lambda h: (h["rating"] or 0, h["room_count"]), reverse=True)[:3]
    from .stay_views import current_stay, guest_of, stay_summary

    reservation = current_stay(guest_of(request))
    return render(request, "frontend/guest_home.html", {
        "display_name": name,
        "featured_hotels": featured,
        "hotel_total": len(hotels),
        "current_stay": reservation,
        "stay": stay_summary(reservation) if reservation else None,
    })


FALLBACK_HOTEL_IMAGES = (
    "frontend/img/7113f748cb477fa2fec71cdca34d7400.jpg",
    "frontend/img/d903519e676e485832027f1ced40bc7b.jpg",
    "frontend/img/acb50fa45400182975c5ad13e56831a3.jpg",
    "frontend/img/961517923804f2e48a85a5c1ac83e837.jpg",
)


def _hotel_cards(category="", search=""):
    """Real hotels for the guest-facing listings, with price, rating and photo."""
    from django.db.models import Avg, Count, Q
    from django.templatetags.static import static


    hotels = Hotel.objects.annotate(
        rating_avg=Avg("feedbacks__rating"), rating_count=Count("feedbacks", distinct=True),
    ).prefetch_related("rooms__room_type").order_by("hotel_name")
    if category:
        hotels = hotels.filter(category=category)
    if search:
        hotels = hotels.filter(Q(hotel_name__icontains=search) | Q(hotel_address__icontains=search))

    cards = []
    for index, hotel in enumerate(hotels):
        rooms = [r for r in hotel.rooms.all() if r.status != Room.RoomStatus.MAINTENANCE]
        prices = [nightly_rate(r) for r in rooms if nightly_rate(r)]
        if hotel.hotel_image:
            image = hotel.hotel_image.url
        else:
            room_image = next((r.image for r in rooms if r.image), "")
            image = static(room_image or FALLBACK_HOTEL_IMAGES[index % len(FALLBACK_HOTEL_IMAGES)])
        cards.append({
            "id": hotel.id,
            "name": hotel.hotel_name,
            "address": hotel.hotel_address,
            "category": hotel.category,
            "category_label": hotel.get_category_display(),
            "image": image,
            "price_from": min(prices) if prices else None,
            "rating": round(hotel.rating_avg, 1) if hotel.rating_avg else None,
            "rating_count": hotel.rating_count,
            "room_count": len(rooms),
        })
    return cards


def explore_stays(request):
    """Room booking / explore stays page."""
    if _staff_home(request.user):
        return redirect(_staff_home(request.user))
    name = request.user.get_full_name().strip() if request.user.is_authenticated else "Guest"
    name = name or (request.user.staff_name if request.user.is_authenticated else "Guest")
    category = request.GET.get("category", "")
    search_query = request.GET.get("q", "")
    hotel_categories = Hotel.Category.choices
    return render(request, "frontend/explore_stays.html", {
        "display_name": name,
        "category": category,
        "search_query": search_query,
        "hotel_categories": hotel_categories,
        "hotels": _hotel_cards(category, search_query.strip()),
    })


def hotel_details(request):
    """Detailed view of a single hotel."""
    if _staff_home(request.user):
        return redirect(_staff_home(request.user))
    name = request.user.get_full_name().strip() if request.user.is_authenticated else "Guest"
    name = name or (request.user.staff_name if request.user.is_authenticated else "Guest")
    # Prefer a real Hotel record when available so links use the correct PK
    hotel_id = request.GET.get("hotel", None)
    hotel = None
    if hotel_id:
        try:
            hotel = Hotel.objects.filter(pk=int(hotel_id)).first()
        except (ValueError, TypeError):
            hotel = None

    if hotel is None:
        # No (valid) hotel id given: show the first hotel rather than an error.
        hotel = Hotel.objects.first()

    if hotel is None:
        return render(request, "frontend/access_denied.html", {"required_role": "Guest"}, status=404)

    from django.db.models import Avg, Count
    from django.templatetags.static import static

    from apps.feedback.models import Feedback

    rooms = list(Room.objects.filter(hotel=hotel).exclude(status=Room.RoomStatus.MAINTENANCE).select_related("room_type"))
    prices = [nightly_rate(r) for r in rooms if nightly_rate(r)]
    reviews = Feedback.objects.filter(hotel=hotel).aggregate(avg=Avg("rating"), count=Count("id"))

    # Gallery: the uploaded hotel photo first, then distinct room photos.
    gallery = []
    if hotel.hotel_image:
        gallery.append({"url": hotel.hotel_image.url, "alt": hotel.hotel_name})
    for room in rooms:
        if room.image and len(gallery) < 6:
            url = static(room.image)
            if all(g["url"] != url for g in gallery):
                gallery.append({"url": url, "alt": f"Room {room.room_number}"})
    if not gallery:
        gallery.append({"url": static("frontend/img/961517923804f2e48a85a5c1ac83e837.jpg"), "alt": hotel.hotel_name})

    room_types = {}
    for room in rooms:
        if room.room_type and room.room_type.type_name not in room_types:
            room_types[room.room_type.type_name] = nightly_rate(room)

    return render(request, "frontend/hotel_details.html", {
        "display_name": name,
        "hotel": hotel,
        "hotel_id": hotel.id,
        "hotel_name": hotel.hotel_name,
        "hotel_location": hotel.hotel_address,
        "hotel_phone": hotel.hotel_phone,
        "hotel_email": hotel.hotel_email,
        "hotel_category": hotel.get_category_display(),
        "rating_avg": round(reviews["avg"], 1) if reviews["avg"] else None,
        "rating_count": reviews["count"],
        "price_from": min(prices) if prices else None,
        "room_count": len(rooms),
        "room_types": sorted(room_types.items(), key=lambda kv: kv[1]),
        "gallery": gallery,
        "services": list(hotel.services.order_by("category", "service_name")[:12]),
    })


def booking(request):
    """Booking configuration / reservation page."""
    # Guests sign in before booking, so the hold they create is one they can pay.
    if not request.user.is_authenticated:
        return redirect(f"{reverse('signin')}?{urlencode({'next': request.get_full_path()})}")
    name = request.user.get_full_name().strip() if request.user.is_authenticated else "Guest"
    name = name or (request.user.staff_name if request.user.is_authenticated else "Guest")
    user_email = request.user.email if request.user.is_authenticated else ""
    user_phone = getattr(request.user, 'staff_phone', '') if request.user.is_authenticated else ""
    user_name = getattr(request.user, 'staff_name', name) if request.user.is_authenticated else name
    is_staff = roles.is_staff_member(request.user)
    hotel_id = request.GET.get("hotel", "")
    hotels = _hotel_cards()
    if is_staff and not is_global_user(request.user) and getattr(request.user, "hotel_id", None):
        # Front-desk staff book for their own hotel only.
        hotels = [h for h in hotels if h["id"] == request.user.hotel_id]
        hotel_id = str(request.user.hotel_id)
    return render(request, "frontend/booking.html", {
        "hotels": hotels,
        "display_name": name,
        "user_email": user_email,
        "user_phone": user_phone,
        "user_name": user_name,
        "is_staff": is_staff,
        "hotel_id": hotel_id,
    })


def reservation_confirmed(request):
    """Booking confirmation screen.

    After a successful Paystack payment the user is redirected here with
    ``reservation_id`` and ``invoice_id`` query params. When the reservation
    exists in the database we render its REAL data (real reservation ID, dates,
    room, totals) instead of relying on the query string.
    """
    reservation_id = request.GET.get("reservation_id")
    invoice_id = request.GET.get("invoice_id")
    check_in = request.GET.get("check_in")
    check_out = request.GET.get("check_out")
    guests = request.GET.get("guests", "1")
    total = request.GET.get("total", "0")
    room_number = request.GET.get("room_number", "")
    room_type = request.GET.get("room_type", "")
    hotel_name = request.GET.get("hotel_name", "")
    guest_email = request.GET.get("guest_email", "")

    reservation = None
    invoice = None
    if reservation_id:
        try:
            reservation = (
                Reservation.objects.select_related("hotel", "guest")
                .prefetch_related("room_reservations__room__room_type")
                .get(pk=reservation_id)
            )
            invoice = Invoice.objects.filter(reservation=reservation).first()
            if not invoice and invoice_id:
                try:
                    invoice = Invoice.objects.get(pk=invoice_id)
                except Invoice.DoesNotExist:
                    invoice = None
        except Reservation.DoesNotExist:
            reservation = None
            invoice = None

    # Prefer the real database record so the screen always shows genuine data.
    nights = None
    first_room = None
    check_in_display = None
    check_out_display = None
    if reservation:
        reservation_id = str(reservation.pk)
        room_links = list(reservation.room_reservations.select_related("room", "room__room_type").all())
        first_room = room_links[0].room if room_links else None
        if first_room:
            room_number = first_room.room_number
            room_type = first_room.room_type.type_name if first_room.room_type else room_type
        if reservation.hotel:
            hotel_name = reservation.hotel.hotel_name
        check_in = reservation.check_in.strftime("%Y-%m-%d")
        check_out = reservation.check_out.strftime("%Y-%m-%d")
        check_in_display = reservation.check_in.strftime("%b %d, %Y")
        check_out_display = reservation.check_out.strftime("%b %d, %Y")
        nights = max(1, (reservation.check_out.date() - reservation.check_in.date()).days)
        if invoice and invoice.total_amount is not None:
            total = f"{invoice.total_amount:,.2f}"
        if reservation.guest and reservation.guest.guest_email:
            guest_email = reservation.guest.guest_email

    display_name = "Guest"
    if request.user.is_authenticated:
        display_name = (
            request.user.get_full_name().strip()
            or request.user.staff_name
            or request.user.username
        )
    guest_name = reservation.guest.guest_name if reservation else (
        guest_email.split("@")[0].title() if guest_email else display_name
    )

    context = {
        "reservation": reservation,
        "invoice": invoice,
        "status_display": (reservation.status or "Confirmed").replace("_", " ") if reservation else "Confirmed",
        "reservation_id": reservation_id or "",
        "invoice_id": invoice_id or (str(invoice.pk) if invoice else ""),
        "check_in": check_in,
        "check_out": check_out,
        "check_in_display": check_in_display,
        "check_out_display": check_out_display,
        "guests": guests,
        "total": total,
        "room_number": room_number,
        "room_type": room_type,
        "hotel_name": hotel_name,
        "first_room": first_room,
        "nights": nights,
        "guest_name": guest_name,
        "guest_email": guest_email,
        "user_name": display_name,
        "user_email": getattr(request.user, "email", "") or "",
    }
    return render(request, "frontend/reservation_confirmed.html", context)


@require_http_methods(["GET"])
def reservation_status(request, reservation_id):
    """Return live status for a reservation owned by the current guest/staff user."""
    reservation = Reservation.objects.select_related("guest").filter(pk=reservation_id).first()
    if not reservation:
        return JsonResponse({"detail": "Reservation not found."}, status=404)

    guest_email = (reservation.guest.guest_email or "") if reservation.guest else ""
    if not request.user.is_authenticated:
        if not guest_email or request.GET.get("email", "").lower() != guest_email.lower():
            return JsonResponse({"detail": "Please sign in to continue."}, status=403)
    else:
        is_owner = (request.user.email or "").lower() == guest_email.lower()
        can_view = roles.can(request.user, roles.VIEW_RESERVATIONS) and (
            is_global_user(request.user) or reservation.hotel_id == request.user.hotel_id
        )
        if not (is_owner or can_view):
            return JsonResponse({"detail": "Not allowed."}, status=403)
    return JsonResponse({"id": reservation.pk, "status": reservation.status})


def _paid_reservation(request, reservations):
    """The booking named by ?paid=<id> after a payment, if it is one this person may see."""
    try:
        return reservations.filter(pk=int(request.GET.get("paid", ""))).first()
    except (TypeError, ValueError):
        return None


@login_required(login_url="signin")
def my_bookings(request):
    """The signed-in guest's list of reservations (their "Bookings" tab).

    Reservations are matched to the account through the guest email used at
    booking time. Staff users are sent to their own dashboard instead.
    """
    if _staff_home(request.user):
        return redirect(_staff_home(request.user))

    guest = Guest.objects.filter(guest_email__iexact=request.user.email).first()
    reservations = Reservation.objects.none()
    if guest is not None:
        reservations = (
            Reservation.objects.filter(guest=guest)
            .select_related("hotel", "guest")
            .prefetch_related("room_reservations__room__room_type")
            .order_by("-booking_date")
        )

    display_name = (
        request.user.get_full_name().strip()
        or request.user.staff_name
        or request.user.username
    )
    return render(request, "frontend/my_bookings.html", {
        "guest": guest,
        "reservations": reservations,
        "paid_reservation": _paid_reservation(request, reservations),
        "display_name": display_name,
    })


@ensure_csrf_cookie
def reservation_detail(request, reservation_id):
    """Full details for a single reservation.

    Accessible by the guest who owns the reservation (matched by email) and by
    staff. Non-admin staff are scoped to reservations at their own hotel.
    """
    reservation = (
        Reservation.objects.select_related("hotel", "guest")
        .prefetch_related("room_reservations__room__room_type")
        .filter(pk=reservation_id)
        .first()
    )
    if reservation is None:
        return render(request, "frontend/access_denied.html", {
            "required_role": "Guest or Staff",
        }, status=404)

    # Staff whose duties include reservations, at the reservation's hotel.
    is_staff = roles.can(request.user, roles.VIEW_RESERVATIONS)
    is_owner = (
        request.user.is_authenticated
        and request.user.email
        and reservation.guest
        and request.user.email.lower() == (reservation.guest.guest_email or "").lower()
    )

    if not (is_owner or (is_staff and request.user.is_authenticated)):
        return render(request, "frontend/access_denied.html", {
            "required_role": "Guest or Staff",
        }, status=403)
    # Non-admin staff can only inspect reservations at their own hotel.
    if (
        is_staff and not is_owner
        and not is_global_user(request.user)
        and reservation.hotel_id != getattr(request.user, "hotel_id", None)
    ):
        return render(request, "frontend/access_denied.html", {
            "required_role": "Manager",
        }, status=403)

    invoice = Invoice.objects.filter(reservation=reservation).first()
    payments = invoice.payments.order_by("-payment_date") if invoice else []
    rooms = [rr.room for rr in reservation.room_reservations.select_related("room", "room__room_type").all()]
    nights = Stay.of(reservation).nights

    # Only the front desk checks guests in/out, assigns rooms and cancels.
    can_manage_operations = is_staff and roles.can(request.user, roles.FRONT_DESK)
    available_assignable_rooms = []
    if can_manage_operations and reservation.status in (Reservation.ReservationStatus.PENDING, Reservation.ReservationStatus.CONFIRMED):
        assigned_room_ids = list(Room.objects.filter(room_reservations__resv=reservation).values_list("pk", flat=True))
        available_assignable_rooms = (
            availability.free_rooms(
                Room.objects.select_related("room_type").filter(hotel_id=reservation.hotel_id),
                Stay.of(reservation), exclude=reservation,
            )
            .exclude(pk__in=assigned_room_ids)
            .order_by("room_number")[:50]
        )
    # Moving a guest between rooms: front desk and managers.
    from .stay_views import move_options

    can_move_rooms = is_staff and roles.can(request.user, roles.MOVE_ROOMS)
    options, move_nights = [], 0
    if can_move_rooms:
        _, options, move_nights = move_options(reservation)
    return render(request, "frontend/reservation_detail.html", {
        "reservation": reservation,
        "invoice": invoice,
        "payments": payments,
        "rooms": rooms,
        "nights": nights,
        "is_staff": is_staff and request.user.is_authenticated,
        "is_owner": bool(is_owner) and not is_staff,
        "can_manage_operations": can_manage_operations,
        "available_assignable_rooms": available_assignable_rooms,
        "can_move_rooms": can_move_rooms,
        "move_options": options,
        "move_nights": move_nights,
        "room_moves": reservation.room_moves.select_related("from_room", "to_room", "moved_by"),
        "cancel_terms": lifecycle.cancellation_terms(reservation)
        if reservation.status in (Reservation.ReservationStatus.PENDING, Reservation.ReservationStatus.CONFIRMED) else None,
        "free_cancel_hours": lifecycle.free_cancellation_hours(),
    })


@require_http_methods(["POST"])
def api_guest_cancel_booking(request):
    """The signed-in guest cancels their own booking (free until 48 hours before check-in)."""
    if not request.user.is_authenticated or _staff_home(request.user):
        return JsonResponse({"detail": "Sign in as the guest who made this booking."}, status=403)
    payload = _payload_json(request)
    if payload is None:
        return JsonResponse({"detail": BAD_REQUEST_MESSAGE}, status=400)
    reservation = Reservation.objects.select_related("guest").filter(
        pk=payload.get("reservation_id"), guest__guest_email__iexact=request.user.email or "",
    ).first()
    if reservation is None:
        return JsonResponse({"detail": "Booking not found."}, status=404)
    try:
        terms = lifecycle.cancel_by_guest(reservation)
    except BookingError as exc:
        return JsonResponse({"detail": exc.message}, status=exc.status)
    return JsonResponse({"detail": f"Booking {reservation.reference} is cancelled. {_refund_words(terms)}"})


def _refund_words(terms):
    """What a cancellation did with the guest's money, in their words."""
    if terms.paid <= 0:
        return "You were not charged."
    kept = f"The hotel kept GH₵{terms.keep:,.2f} (the first night, as it was within {lifecycle.free_cancellation_hours()} hours of check-in). " if terms.keep else ""
    if not terms.refund:
        return kept.strip()
    sent = terms.sent_to_paystack or 0
    if sent >= terms.refund:
        return f"{kept}GH₵{terms.refund:,.2f} is on its way back to the card or mobile money you paid with."
    if sent:
        return (f"{kept}GH₵{sent:,.2f} is on its way back to the card or mobile money you paid with; "
                f"the hotel will refund the other GH₵{terms.refund - sent:,.2f}.")
    return f"{kept}The hotel will refund you GH₵{terms.refund:,.2f}."


def team(request):
    """Team / About page showing the StayHub team."""
    return render(request, "frontend/team.html")


@require_http_methods(["GET"])
def booking_options(request):
    """Return rooms that can be booked, optionally for a specific stay.

    Query params:
      hotel     - limit to one hotel (staff walk-ins pass their own hotel)
      check_in  - ISO date/datetime
      check_out - ISO date/datetime

    With dates, only rooms free for that whole stay are returned (see
    apps.reservations.booking.availability). Without dates every room that is not under
    maintenance is listed, since availability cannot be judged yet.
    """
    from django.templatetags.static import static

    try:
        stay = Stay.parse_optional(request.GET.get("check_in"), request.GET.get("check_out"))
    except BookingError as exc:
        return JsonResponse({"detail": exc.message}, status=exc.status)

    rooms = Room.objects.select_related("hotel", "room_type")
    hotel_id = request.GET.get("hotel")
    if hotel_id:
        try:
            rooms = rooms.filter(hotel_id=int(hotel_id))
        except (TypeError, ValueError):
            return JsonResponse({"detail": "Choose a valid hotel."}, status=400)
    rooms = availability.free_rooms(rooms, stay).order_by("hotel__hotel_name", "price_per_night", "room_number")

    payload = [
        {
            "id": room.id,
            "room_number": room.room_number,
            "status": room.status,
            "floor": room.floor,
            "image": static(room.image) if room.image else "",
            "image_srcset": srcset_for(static(room.image)) if room.image else "",
            "hotel": {
                "id": room.hotel_id,
                "hotel_name": room.hotel.hotel_name,
            },
            "room_type": {
                "id": room.room_type_id,
                "type_name": room.room_type.type_name if room.room_type else None,
                "price_per_night": str(nightly_rate(room)),
                "description": room.room_type.description if room.room_type else "",
            },
        }
        for room in rooms
    ]
    return JsonResponse({"results": payload, "dates_applied": stay is not None})


@require_http_methods(["POST"])
def create_booking(request):
    """Create a guest, reservation, and room link in one request (see booking.place)."""
    try:
        payload = json.loads(request.body.decode("utf-8")) if request.body else {}
    except json.JSONDecodeError:
        return JsonResponse({"detail": BAD_REQUEST_MESSAGE}, status=400)
    # A signed-in guest books for themself, so they can pay for (and see) it.
    if request.user.is_authenticated and not roles.is_staff_member(request.user) and isinstance(payload, dict):
        payload["guest_email"] = request.user.email
    try:
        result = place_booking(payload, actor=request.user)
    except BookingError as exc:
        return JsonResponse({"detail": exc.message}, status=exc.status)
    return _booking_response(result.reservation, result.invoice, status=201 if result.created else 200)


def _booking_response(reservation, invoice, status):
    return JsonResponse(
        {
            "detail": "Booking created successfully.",
            "reservation": {
                "id": reservation.id,
                "status": reservation.status,
                "check_in": reservation.check_in.isoformat(),
                "check_out": reservation.check_out.isoformat(),
            },
            "invoice": {
                "id": invoice.id,
                "total_amount": str(invoice.total_amount),
                "status": invoice.status,
            },
        },
        status=status,
    )


# ─── Staff Dashboard Pages ──────────────────────────────────────

DUTY_LABELS = {
    roles.OVERSEE: "Manager",
    roles.FRONT_DESK: "Receptionist",
    roles.VIEW_RESERVATIONS: "Reservations staff",
    roles.VIEW_FINANCE: "Accountant",
    roles.HOUSEKEEPING_STATUS: "Housekeeping",
    roles.MAINTENANCE: "Housekeeping",
    roles.MANAGE_PROPERTY: "Manager",
    roles.MANAGE_STAFF: "Manager",
}


def _duty_required(*duties):
    """Page decorator: the user's role must carry one of ``duties`` (apps.common.roles)."""
    def decorator(view_func):
        @login_required(login_url="staff_login")
        def _wrapped_view(request, *args, **kwargs):
            if not roles.is_staff_member(request.user):
                # Guests never see staff pages: send them back to their own home.
                return redirect("guest_home")
            if not roles.can(request.user, *duties):
                return render(request, "frontend/access_denied.html", {
                    "required_role": DUTY_LABELS.get(duties[0], "Authorised staff"),
                }, status=403)
            return view_func(request, *args, **kwargs)
        return _wrapped_view
    return decorator


@ensure_csrf_cookie
@_duty_required(roles.MANAGE_HOTELS)
def admin_dashboard(request):
    """Company-wide view for admins: every hotel side by side."""
    return render(request, "frontend/admin_dashboard.html", dashboards.admin_context(request))


@ensure_csrf_cookie
@_duty_required(roles.OVERSEE)
def manager_dashboard(request):
    """One hotel at a glance for its manager (admins may look too)."""
    return render(request, "frontend/manager_dashboard.html", dashboards.manager_context(request))


@ensure_csrf_cookie
@_duty_required(roles.FRONT_DESK)
def walkin_booking(request):
    """Dedicated staff walk-in booking page.

    Uses a different structure than the public booking page: the staff member
    captures the client's details (name, phone, national ID, nationality) and
    books a room at their own hotel. Payment is mobile-money only via Paystack.
    """
    hotel_id = request.user.hotel_id or ""
    hotel_name = ""
    if request.user.hotel_id:
        hotel = Hotel.objects.filter(pk=request.user.hotel_id).first()
        hotel_name = hotel.hotel_name if hotel else ""
    return render(request, "frontend/walkin_booking.html", {
        "active": "walkin",
        "hotel_id": hotel_id,
        "hotel_name": hotel_name,
    })


@_duty_required(roles.VIEW_RESERVATIONS)
def staff_reservations(request):
    """Full reservations list for staff, with a status filter."""
    from apps.reservations.models import Reservation

    status_filter = (request.GET.get("status") or "").strip()
    reservation_qs = _hotel_scope(
        Reservation.objects.select_related("guest", "hotel").prefetch_related("room_reservations__room__room_type"),
        request.user,
    )
    if status_filter:
        reservation_qs = reservation_qs.filter(status__iexact=status_filter)
    query = (request.GET.get("q") or "").strip()
    if query:
        # A booking reference however it was typed ("sh4k7q9mxt"), or the guest's name, email or phone.
        from django.db.models import Q

        from apps.reservations.models import normalise_reference

        match = Q(guest__guest_name__icontains=query) | Q(guest__guest_email__icontains=query) | Q(guest__guest_phone__icontains=query)
        if normalise_reference(query):
            match |= Q(reference=normalise_reference(query))
        reservation_qs = reservation_qs.filter(match)
    reservations = reservation_qs.order_by("-booking_date")[:100]

    return render(request, "frontend/staff_reservations.html", {
        "active": "bookings",
        "reservations": reservations,
        "query": query,
        "paid_reservation": _paid_reservation(request, reservation_qs),
        "status_filter": status_filter,
        "status_choices": Reservation.ReservationStatus.choices,
    })


@ensure_csrf_cookie
@_duty_required(roles.FRONT_DESK)
def receptionist_dashboard(request):
    """Today's front desk: arrivals, in-house guests, departures, holds."""
    return render(request, "frontend/receptionist_dashboard.html", dashboards.receptionist_context(request))


@ensure_csrf_cookie
@_duty_required(roles.VIEW_FINANCE)
def accountant_dashboard(request):
    """Money in, money owed."""
    return render(request, "frontend/accountant_dashboard.html", dashboards.accountant_context(request))


@ensure_csrf_cookie
@_duty_required(roles.HOUSEKEEPING_STATUS, roles.MAINTENANCE)
def housekeeping_dashboard(request):
    """Rooms to clean and inspect, turnovers, and repairs."""
    return render(request, "frontend/housekeeping_dashboard.html", dashboards.housekeeping_context(request))


@ensure_csrf_cookie
@_duty_required(roles.MANAGE_PROPERTY, roles.MANAGE_STAFF, roles.MANAGE_HOTELS)
def admin_management(request):
    """Admin management page for rooms, images, and employees."""
    from apps.rooms.models import Room, Maintenance
    from apps.accounts.models import Staff
    
    user = request.user
    is_admin = roles.can(user, roles.MANAGE_HOTELS)

    staff_qs = Staff.objects.all()
    rooms_qs = Room.objects.select_related("room_type", "hotel").all()
    hotels_qs = Hotel.objects.all()
    maintenance_qs = Maintenance.objects.select_related("room", "staff").order_by("-report_date")

    staff_qs = _hotel_scope(staff_qs, user)
    rooms_qs = _hotel_scope(rooms_qs, user)
    maintenance_qs = _hotel_scope(maintenance_qs, user, "room__hotel_id")[:20]
    
    staff_list = list(staff_qs.select_related("department", "hotel").prefetch_related("pay_changes__changed_by")
                      .order_by("employment_status", "role", "staff_name"))
    for member in staff_list:
        member.can_manage = hr.may_manage(user, member)
        member.is_self = member.pk == user.pk
    context = {
        "active": "manage",
        "staff_members": staff_list,
        "rooms": rooms_qs.order_by("room_number"),
        "hotels": hotels_qs.order_by("category", "hotel_name"),
        "maintenance_tasks": maintenance_qs,
        "is_admin": is_admin,
        "user_hotel_id": user.hotel_id,
        "room_types": RoomType.objects.select_related("hotel").order_by("type_name"),
        "hotel_categories": Hotel.Category.choices,
        # Plain lists: json_script does the encoding (json.dumps here double-encoded
        # them into strings, which broke every Edit button on the page).
        "rooms_json": [{
            "id": r.id,
            "room_number": r.room_number,
            "floor": r.floor,
            "price_per_night": str(r.price_per_night or (r.room_type.price_per_night if r.room_type else 0)),
            "status": r.status,
            "housekeeping_status": r.housekeeping_status,
            "room_type_id": r.room_type_id,
            "hotel_id": r.hotel_id,
        } for r in rooms_qs],
        "staff_json": [{
            "id": s.id,
            "staff_name": s.staff_name,
            "email": s.email,
            "staff_phone": s.staff_phone,
            "role": s.role,
            "hotel_id": s.hotel_id,
            "department_id": s.department_id,
            "monthly_salary": str(s.monthly_salary),
            "employment_status": s.employment_status,
            "status_reason": s.status_reason,
            "can_manage": s.can_manage,
            "is_self": s.is_self,
            "pay_history": [
                {"date": c.created_at.strftime("%d %b %Y"), "old": str(c.old_amount), "new": str(c.new_amount),
                 "reason": c.reason, "by": c.changed_by.staff_name if c.changed_by else ""}
                for c in s.pay_changes.all()[:8]
            ],
        } for s in staff_list],
        "hotels_json": [{
            "id": h.id,
            "hotel_name": h.hotel_name,
            "hotel_email": h.hotel_email,
            "hotel_phone": h.hotel_phone,
            "hotel_address": h.hotel_address,
            "category": h.category,
            "has_image": bool(h.hotel_image),
            "image_url": h.hotel_image.url if h.hotel_image else "",
        } for h in hotels_qs],
        "room_types_json": [{
            "id": t.id, "type_name": t.type_name, "price_per_night": str(t.price_per_night),
            "hotel_id": t.hotel_id, "description": t.description, "rooms": t.room_count,
            "hotel_name": t.hotel.hotel_name if t.hotel_id else "",
        } for t in _hotel_scope(RoomType.objects.select_related("hotel").annotate(room_count=Count("rooms")), user)
                  .order_by("hotel__hotel_name", "price_per_night")],
        "departments": _hotel_scope(Department.objects.all(), user).order_by("dept_name"),
        "payroll": staff_qs.filter(employment_status="active").aggregate(total=Sum("monthly_salary"), people=Count("pk")),
    }
    return render(request, "frontend/admin_management.html", context)


# ─── Admin Management CRUD API (JSON, session-auth, CSRF-protected) ───

ROOM_STATUSES = Room.RoomStatus.choices
ROOM_HOUSEKEEPING = Room.HousekeepingStatus.choices
STAFF_ROLES = roles.STAFF_ROLES


def _admin_manage_context(request, duty):
    """Return (acts_on_all_hotels, hotel_id) when the user's role carries ``duty``, else None."""
    if not roles.can(request.user, duty):
        return None
    return is_global_user(request.user), request.user.hotel_id


def _payload_json(request):
    try:
        return json.loads(request.body.decode("utf-8")) if request.body else {}
    except json.JSONDecodeError:
        return None


@require_http_methods(["POST"])
def admin_room_save(request):
    """Create or update a room. Managers are scoped to their own hotel."""
    ctx = _admin_manage_context(request, roles.MANAGE_PROPERTY)
    if ctx is None:
        return JsonResponse({"detail": "You do not have permission to manage rooms."}, status=403)
    is_admin, hotel_id = ctx
    payload = _payload_json(request)
    if payload is None:
        return JsonResponse({"detail": BAD_REQUEST_MESSAGE}, status=400)

    room_id = payload.get("id")
    room = None
    if room_id:
        room = Room.objects.filter(pk=room_id).first()
        if room is None:
            return JsonResponse({"detail": "Room not found."}, status=404)
        if not is_admin and room.hotel_id != hotel_id:
            return JsonResponse({"detail": "You can only edit rooms at your hotel."}, status=403)

    target_hotel_id = payload.get("hotel_id")
    if not is_admin:
        target_hotel_id = hotel_id
    if not target_hotel_id:
        return JsonResponse({"detail": "You are not assigned to a hotel. Ask an admin to assign you first."}, status=400)
    hotel = Hotel.objects.filter(pk=target_hotel_id).first()
    if hotel is None:
        return JsonResponse({"detail": "Choose a valid hotel."}, status=400)

    room_number = (payload.get("room_number") or "").strip()
    floor_raw = payload.get("floor")
    price_raw = payload.get("price_per_night")
    status = (payload.get("status") or "").strip().upper()
    housekeeping = (payload.get("housekeeping_status") or "").strip().upper()
    room_type_id = payload.get("room_type_id")

    if not room_number:
        return JsonResponse({"detail": "Room number is required."}, status=400)
    if not all(c.isalnum() or c in "-/" for c in room_number):
        return JsonResponse({"detail": "Room number may only contain letters, numbers, dashes, and slashes."}, status=400)
    if Room.objects.filter(hotel=hotel, room_number__iexact=room_number).exclude(pk=room.pk if room else None).exists():
        return JsonResponse({"detail": f"A room numbered {room_number} already exists at {hotel.hotel_name}."}, status=409)

    floor = None
    if floor_raw not in (None, ""):
        try:
            floor = int(floor_raw)
        except (TypeError, ValueError):
            return JsonResponse({"detail": "Floor must be a whole number."}, status=400)
    try:
        price = Decimal(price_raw) if price_raw not in (None, "") else Decimal(0)
        if price < 0:
            raise ValueError
    except Exception:
        return JsonResponse({"detail": "Price must be a positive number."}, status=400)
    if status not in dict(ROOM_STATUSES):
        status = Room.RoomStatus.AVAILABLE
    if housekeeping not in dict(ROOM_HOUSEKEEPING):
        housekeeping = Room.HousekeepingStatus.DIRTY

    room_type = None
    if room_type_id:
        # Scoped to the target hotel so a manager cannot attach another hotel's type.
        room_type = RoomType.objects.filter(pk=room_type_id, hotel=hotel).first()
        if room_type is None:
            return JsonResponse({"detail": "Selected room type does not belong to this hotel."}, status=400)

    if room is None:
        room = Room(hotel=hotel)
    room.hotel = hotel
    room.room_type = room_type
    room.room_number = room_number.upper()
    room.floor = floor
    room.price_per_night = price
    room.status = status
    room.housekeeping_status = housekeeping
    room.save()
    return JsonResponse({"detail": f"Room {room.room_number} saved.", "id": room.pk})


@require_http_methods(["POST"])
def admin_room_delete(request):
    """Delete a room. Occupied/reserved rooms cannot be removed."""
    ctx = _admin_manage_context(request, roles.MANAGE_PROPERTY)
    if ctx is None:
        return JsonResponse({"detail": "You do not have permission to manage rooms."}, status=403)
    is_admin, hotel_id = ctx
    payload = _payload_json(request)
    if payload is None:
        return JsonResponse({"detail": BAD_REQUEST_MESSAGE}, status=400)

    room = Room.objects.filter(pk=payload.get("id")).first()
    if room is None:
        return JsonResponse({"detail": "Room not found."}, status=404)
    from apps.rooms.models import Maintenance

    if not is_admin and room.hotel_id != hotel_id:
        return JsonResponse({"detail": "You can only delete rooms at your hotel."}, status=403)
    if room.status == Room.RoomStatus.OCCUPIED or availability.has_future_commitments(room):
        return JsonResponse({"detail": f"Room {room.room_number} has a current or upcoming booking and cannot be deleted."}, status=409)
    if Maintenance.objects.filter(room=room).exclude(status__in=(Maintenance.MaintenanceStatus.RESOLVED, Maintenance.MaintenanceStatus.CLOSED)).exists():
        return JsonResponse({"detail": f"Room {room.room_number} has open maintenance tasks. Resolve them first."}, status=409)
    label = room.room_number
    room.delete()
    return JsonResponse({"detail": f"Room {label} deleted."})


@require_http_methods(["POST"])
def admin_staff_save(request):
    """Create or update an employee. Managers are scoped to their own hotel."""
    ctx = _admin_manage_context(request, roles.MANAGE_STAFF)
    if ctx is None:
        return JsonResponse({"detail": "You do not have permission to manage employees."}, status=403)
    is_admin, hotel_id = ctx
    payload = _payload_json(request)
    if payload is None:
        return JsonResponse({"detail": BAD_REQUEST_MESSAGE}, status=400)

    from apps.accounts.models import Staff

    staff_id = payload.get("id")
    staff = None
    if staff_id:
        staff = Staff.objects.filter(pk=staff_id).first()
        if staff is None:
            return JsonResponse({"detail": "Employee not found."}, status=404)
        if not is_admin and staff.hotel_id != hotel_id:
            return JsonResponse({"detail": "You can only edit employees at your hotel."}, status=403)
        if staff.role == "admin" and not is_admin:
            return JsonResponse({"detail": "Only admins can edit admin accounts."}, status=403)
        if staff.pk != request.user.pk and not hr.may_manage(request.user, staff):
            return JsonResponse({"detail": "Managers can't edit other managers. Ask an admin."}, status=403)

    staff_name = (payload.get("staff_name") or "").strip()
    email = (payload.get("email") or "").strip().lower()
    role = (payload.get("role") or "").strip().lower()
    password = payload.get("password") or ""
    staff_phone = _phone_value(payload.get("country_code"), payload.get("staff_phone"))

    if not staff_name or not email:
        return JsonResponse({"detail": "Name and email are required."}, status=400)
    if role not in STAFF_ROLES:
        return JsonResponse({"detail": "Choose a valid role."}, status=400)
    if role == "admin" and not is_admin:
        return JsonResponse({"detail": "Only admins can create admin accounts."}, status=403)
    if role == "manager" and not is_admin and not (staff and staff.pk == request.user.pk):
        return JsonResponse({"detail": "Only admins can appoint managers."}, status=403)
    if staff is not None and staff.pk == request.user.pk and role != staff.role:
        return JsonResponse({"detail": "You can't change your own role."}, status=403)
    department = None
    if payload.get("department_id"):
        department = Department.objects.filter(pk=payload.get("department_id")).first()
        if department is None or (not is_admin and department.hotel_id != hotel_id):
            return JsonResponse({"detail": "Choose a department at this hotel."}, status=400)
    salary = payload.get("monthly_salary")
    salary = None if salary in (None, "") else salary
    if Staff.objects.filter(email__iexact=email).exclude(pk=staff.pk if staff else None).exists():
        return JsonResponse({"detail": "An account with that email already exists."}, status=409)

    target_hotel_id = payload.get("hotel_id")
    if not is_admin:
        target_hotel_id = hotel_id
    hotel = Hotel.objects.filter(pk=target_hotel_id).first() if target_hotel_id else None
    if roles.needs_hotel(role) and hotel is None:
        return JsonResponse({"detail": f"Choose the hotel this {role} works at."}, status=400)

    if staff is None:
        if len(password) < 8:
            return JsonResponse({"detail": "New employees need a password of at least 8 characters."}, status=400)
        parts = staff_name.split(maxsplit=1)
        try:
            starting_pay = hr.money(salary) if salary is not None else Decimal("0")
        except BookingError as exc:
            return JsonResponse({"detail": exc.message}, status=exc.status)
        with transaction.atomic():
            staff = Staff.objects.create_user(
                username=email, email=email, password=password, staff_name=staff_name,
                staff_phone=staff_phone, role=role, hotel=hotel, department=department,
                first_name=parts[0], last_name=parts[1] if len(parts) > 1 else "", monthly_salary=starting_pay,
            )
            if starting_pay:
                from apps.accounts.models import PayChange

                PayChange.objects.create(staff=staff, old_amount=0, new_amount=starting_pay, reason="Starting pay",
                                         changed_by=roles.staff_or_none(request.user))
        return JsonResponse({"detail": f"{staff.staff_name} added.", "id": staff.pk})
    else:
        staff.staff_name = staff_name
        staff.email = email
        staff.username = email
        staff.staff_phone = staff_phone
        staff.role = role
        staff.hotel = hotel
        staff.department = department
        if password:
            if len(password) < 8:
                return JsonResponse({"detail": "Password must be at least 8 characters."}, status=400)
            staff.set_password(password)
        try:
            with transaction.atomic():
                staff.save()
                if salary is not None and hr.money(salary) != staff.monthly_salary:
                    hr.set_pay(staff, salary, request.user, payload.get("pay_reason", ""))
        except BookingError as exc:
            return JsonResponse({"detail": exc.message}, status=exc.status)
    return JsonResponse({"detail": f"{staff.staff_name} saved.", "id": staff.pk})


@require_http_methods(["POST"])
def admin_staff_status(request):
    """Suspend, dismiss (fire) or reinstate an employee."""
    ctx = _admin_manage_context(request, roles.MANAGE_STAFF)
    if ctx is None:
        return JsonResponse({"detail": "You do not have permission to manage employees."}, status=403)
    payload = _payload_json(request)
    if payload is None:
        return JsonResponse({"detail": BAD_REQUEST_MESSAGE}, status=400)
    staff = Staff.objects.filter(pk=payload.get("id")).first()
    if staff is None:
        return JsonResponse({"detail": "Employee not found."}, status=404)
    action = {"suspend": hr.suspend, "dismiss": hr.dismiss, "reinstate": hr.reinstate}.get(payload.get("action"))
    if action is None:
        return JsonResponse({"detail": "Choose suspend, dismiss or reinstate."}, status=400)
    try:
        action(staff, request.user, payload.get("reason", ""))
    except BookingError as exc:
        return JsonResponse({"detail": exc.message}, status=exc.status)
    return JsonResponse({"detail": f"{staff.staff_name} is now {staff.get_employment_status_display().lower()}."})


@require_http_methods(["GET"])
def admin_staff_export(request):
    """Download the workforce as CSV: contact details, role, department, pay, status, open jobs."""
    import csv

    from django.http import HttpResponse
    from django.db.models import Q

    from apps.rooms.models import Maintenance

    ctx = _admin_manage_context(request, roles.MANAGE_STAFF)
    if ctx is None:
        return JsonResponse({"detail": "You do not have permission to export employees."}, status=403)
    people = (_hotel_scope(Staff.objects.select_related("hotel", "department"), request.user)
              .annotate(open_jobs=Count("assigned_repairs", filter=Q(assigned_repairs__status__in=Maintenance.ACTIVE_STATUSES)))
              .order_by("hotel__hotel_name", "role", "staff_name"))
    response = HttpResponse(content_type="text/csv")
    response["Content-Disposition"] = f'attachment; filename="stayhub-staff-{timezone.localdate():%Y-%m-%d}.csv"'
    writer = csv.writer(response)
    writer.writerow(["Name", "Email", "Phone", "Role", "Department", "Hotel", "Status", "Status reason",
                     "Monthly pay (GHS)", "Hired", "Last sign-in", "Open repair jobs"])
    for p in people:
        writer.writerow([
            p.staff_name, p.email, p.staff_phone, p.role.title(), p.department.dept_name if p.department else "",
            p.hotel.hotel_name if p.hotel else "All hotels", p.get_employment_status_display(), p.status_reason,
            f"{p.monthly_salary:.2f}", f"{p.hired_at:%Y-%m-%d}" if p.hired_at else "",
            f"{timezone.localtime(p.last_login):%Y-%m-%d %H:%M}" if p.last_login else "never", p.open_jobs,
        ])
    total = sum((p.monthly_salary for p in people if p.employment_status == "active"), Decimal("0"))
    writer.writerow([])
    writer.writerow(["Monthly payroll (active staff)", "", "", "", "", "", "", "", f"{total:.2f}"])
    return response


@require_http_methods(["POST"])
def admin_room_type_save(request):
    """Create or reprice a room type; optionally apply the new price to every room of that type."""
    ctx = _admin_manage_context(request, roles.MANAGE_PROPERTY)
    if ctx is None:
        return JsonResponse({"detail": "You do not have permission to manage rooms."}, status=403)
    is_admin, hotel_id = ctx
    payload = _payload_json(request)
    if payload is None:
        return JsonResponse({"detail": BAD_REQUEST_MESSAGE}, status=400)
    room_type = None
    if payload.get("id"):
        room_type = RoomType.objects.filter(pk=payload.get("id")).first()
        if room_type is None:
            return JsonResponse({"detail": "Room type not found."}, status=404)
        if not is_admin and room_type.hotel_id != hotel_id:
            return JsonResponse({"detail": "You can only change room types at your hotel."}, status=403)
    name = (payload.get("type_name") or "").strip()
    if not name:
        return JsonResponse({"detail": "Give the room type a name."}, status=400)
    try:
        price = Decimal(str(payload.get("price_per_night")).replace(",", ""))
        if price <= 0:
            raise ValueError
    except Exception:
        return JsonResponse({"detail": "Enter a nightly price above zero."}, status=400)
    target_hotel = room_type.hotel_id if room_type else (payload.get("hotel_id") if is_admin else hotel_id)
    if not Hotel.objects.filter(pk=target_hotel).exists():
        return JsonResponse({"detail": "Choose a hotel."}, status=400)
    with transaction.atomic():
        if room_type is None:
            room_type = RoomType(hotel_id=target_hotel)
        room_type.type_name = name[:100]
        room_type.price_per_night = price.quantize(Decimal("0.01"))
        room_type.description = (payload.get("description") or room_type.description or "")[:2000]
        room_type.save()
        updated = 0
        if payload.get("apply_to_rooms"):
            updated = Room.objects.filter(room_type=room_type).update(price_per_night=room_type.price_per_night)
    note = f" and {updated} room{'s' if updated != 1 else ''}" if updated else ""
    return JsonResponse({"detail": f"{room_type.type_name} is now GH₵{room_type.price_per_night:,.2f}/night{note}. "
                                   "Existing bookings keep the price they were booked at."})


@require_http_methods(["POST"])
def admin_staff_delete(request):
    """Remove an employee. Admins and the current user cannot be removed."""
    ctx = _admin_manage_context(request, roles.MANAGE_STAFF)
    if ctx is None:
        return JsonResponse({"detail": "You do not have permission to manage employees."}, status=403)
    is_admin, hotel_id = ctx
    payload = _payload_json(request)
    if payload is None:
        return JsonResponse({"detail": BAD_REQUEST_MESSAGE}, status=400)

    from apps.accounts.models import Staff

    staff = Staff.objects.filter(pk=payload.get("id")).first()
    if staff is None:
        return JsonResponse({"detail": "Employee not found."}, status=404)
    if staff.pk == request.user.pk:
        return JsonResponse({"detail": "You cannot remove your own account."}, status=400)
    if staff.role == "admin":
        return JsonResponse({"detail": "Admin accounts cannot be removed."}, status=403)
    if not is_admin and staff.hotel_id != hotel_id:
        return JsonResponse({"detail": "You can only remove employees at your hotel."}, status=403)
    if not hr.may_manage(request.user, staff):
        return JsonResponse({"detail": "Managers can't remove other managers. Ask an admin."}, status=403)
    name = staff.staff_name
    staff.delete()
    return JsonResponse({"detail": f"{name} removed."})


@require_http_methods(["POST"])
def admin_hotel_save(request):
    """Create or update a hotel (admins only). Accepts JSON or multipart (image)."""
    ctx = _admin_manage_context(request, roles.MANAGE_HOTELS)
    if ctx is None:
        return JsonResponse({"detail": "You do not have permission to manage hotels."}, status=403)
    is_admin, _ = ctx
    if not is_admin:
        return JsonResponse({"detail": "Only admins can add or edit hotels."}, status=403)

    if request.content_type and request.content_type.startswith("multipart"):
        payload = request.POST
        upload = shrink_image(request.FILES.get("hotel_image"), 1600)
    else:
        payload = _payload_json(request)
        upload = None
    if payload is None:
        return JsonResponse({"detail": "We couldn't read that form. Please refresh the page and try again."}, status=400)

    hotel_id = payload.get("id")
    hotel = None
    if hotel_id:
        hotel = Hotel.objects.filter(pk=hotel_id).first()
        if hotel is None:
            return JsonResponse({"detail": "Hotel not found."}, status=404)

    hotel_name = (payload.get("hotel_name") or "").strip()
    hotel_email = (payload.get("hotel_email") or "").strip().lower()
    hotel_phone = (payload.get("hotel_phone") or "").strip()
    hotel_address = (payload.get("hotel_address") or "").strip()
    category = (payload.get("category") or "").strip().upper()

    if not all([hotel_name, hotel_email, hotel_phone, hotel_address]):
        return JsonResponse({"detail": "Name, email, phone, and address are required."}, status=400)
    if category not in dict(Hotel.Category.choices):
        return JsonResponse({"detail": "Choose a valid category."}, status=400)
    if Hotel.objects.filter(hotel_email__iexact=hotel_email).exclude(pk=hotel.pk if hotel else None).exists():
        return JsonResponse({"detail": "A hotel with that email already exists."}, status=409)

    if hotel is None:
        hotel = Hotel()
    hotel.hotel_name = hotel_name
    hotel.hotel_email = hotel_email
    hotel.hotel_phone = hotel_phone
    hotel.hotel_address = hotel_address
    hotel.category = category
    if upload:
        if upload.size > 5 * 1024 * 1024 or not (upload.content_type or "").startswith("image/"):
            return JsonResponse({"detail": "Use an image file smaller than 5 MB."}, status=400)
        hotel.hotel_image = upload
    if payload.get("clear_image") == "1" and hotel.hotel_image:
        hotel.hotel_image.delete(save=False)
        hotel.hotel_image = None
    hotel.save()
    return JsonResponse({"detail": f"{hotel.hotel_name} saved.", "id": hotel.pk})


@require_http_methods(["POST"])
def admin_hotel_delete(request):
    """Delete a hotel (admins only)."""
    ctx = _admin_manage_context(request, roles.MANAGE_HOTELS)
    if ctx is None:
        return JsonResponse({"detail": "You do not have permission to manage hotels."}, status=403)
    is_admin, _ = ctx
    if not is_admin:
        return JsonResponse({"detail": "Only admins can delete hotels."}, status=403)
    payload = _payload_json(request)
    if payload is None:
        return JsonResponse({"detail": BAD_REQUEST_MESSAGE}, status=400)

    hotel = Hotel.objects.filter(pk=payload.get("id")).first()
    if hotel is None:
        return JsonResponse({"detail": "Hotel not found."}, status=404)
    if hotel.rooms.exists() or hotel.staff_members.exists():
        return JsonResponse({"detail": "Move or remove this hotel's rooms and staff before deleting it."}, status=409)
    name = hotel.hotel_name
    hotel.delete()
    return JsonResponse({"detail": f"{name} removed."})


def design_system(request):
    """Design system / hero welcome page."""
    return render(request, "frontend/design_system.html")


# ─── Staff Dashboard Operations API (JSON, session-auth, CSRF-protected) ───

def _dashboard_context(request, *duties):
    """Return (acts_on_all_hotels, hotel_id) when the user's role carries one of ``duties``, else None.

    Only admins work across hotels; everyone else is limited to their own.
    """
    if not roles.can(request.user, *duties):
        return None
    return is_global_user(request.user), request.user.hotel_id


def _front_desk_reservation(request, action):
    """Shared preamble for reservation operations. Returns (reservation, None) or (None, error_response)."""
    ctx = _dashboard_context(request, roles.FRONT_DESK)
    if ctx is None:
        return None, JsonResponse({"detail": f"You do not have permission to {action}."}, status=403)
    is_global, hotel_id = ctx
    if not is_global and not hotel_id:
        return None, JsonResponse({"detail": NO_HOTEL_MESSAGE}, status=400)
    payload = _payload_json(request)
    if payload is None:
        return None, JsonResponse({"detail": BAD_REQUEST_MESSAGE}, status=400)
    reservation = Reservation.objects.select_related("guest", "hotel").filter(pk=payload.get("reservation_id")).first()
    if reservation is None:
        return None, JsonResponse({"detail": "Reservation not found."}, status=404)
    if not is_global and reservation.hotel_id != hotel_id:
        return None, JsonResponse({"detail": f"You can only {action} at your hotel."}, status=403)
    reservation._payload = payload
    reservation._is_global = is_global
    reservation._hotel_id = hotel_id
    return reservation, None


NO_HOTEL_MESSAGE = "You are not assigned to a hotel. Ask an admin to assign you first."


@require_http_methods(["POST"])
def staff_checkin(request):
    """Check a confirmed reservation into all of its rooms."""
    reservation, error = _front_desk_reservation(request, "check in guests")
    if error:
        return error
    try:
        rooms = lifecycle.check_in(reservation)
    except BookingError as exc:
        return JsonResponse({"detail": exc.message}, status=exc.status)
    numbers = ", ".join(r.room_number for r in rooms)
    return JsonResponse({"detail": f"{reservation.guest.guest_name} checked in to Room {numbers}."})


@require_http_methods(["POST"])
def staff_checkout(request):
    """Check a guest out; their rooms become available and dirty for housekeeping."""
    reservation, error = _front_desk_reservation(request, "check out guests")
    if error:
        return error
    try:
        lifecycle.check_out(reservation)
    except BookingError as exc:
        return JsonResponse({"detail": exc.message}, status=exc.status)
    return JsonResponse({"detail": f"{reservation.guest.guest_name} checked out."})


@require_http_methods(["POST"])
def staff_cancel_reservation(request):
    """Cancel a reservation, or mark it a no-show with {"no_show": true}."""
    reservation, error = _front_desk_reservation(request, "cancel reservations")
    if error:
        return error
    no_show = bool(reservation._payload.get("no_show"))
    waive = bool(reservation._payload.get("waive_fee"))
    terms = None if no_show else lifecycle.cancellation_terms(reservation)
    try:
        lifecycle.cancel(reservation, no_show=no_show, keep=0 if (no_show or waive) else terms.keep, actor=request.user)
    except BookingError as exc:
        return JsonResponse({"detail": exc.message}, status=exc.status)
    if no_show:
        return JsonResponse({"detail": f"Reservation {reservation.reference} marked as a no-show."})
    from apps.billing import ledger, refunds

    invoice = Invoice.objects.filter(reservation=reservation).first()
    owed = ledger.credit_due(invoice) if invoice else 0
    sent = refunds.auto_refund(invoice, f"Booking {reservation.reference} cancelled", actor=request.user) if owed else 0
    detail = f"Reservation {reservation.reference} cancelled."
    if terms and terms.keep and not waive:
        detail += f" Late cancellation: the hotel keeps GH₵{terms.keep:,.2f}."
    if owed:
        detail += (f" GH₵{sent:,.2f} went back to the guest through Paystack." if sent else "")
        if owed - sent > 0:
            detail += f" Accounts must refund GH₵{owed - sent:,.2f}."
            from apps.notifications.alerts import notify_hotel

            notify_hotel(reservation.hotel_id, f"Booking {reservation.reference} was cancelled: refund the guest "
                                               f"GH₵{owed - sent:,.2f}.", roles=("accountant",),
                         link=reverse("accountant_dashboard"))
    from apps.notifications.alerts import notify_guest

    notify_guest(reservation.guest, f"The hotel cancelled booking {reservation.reference}." + (
        f" GH₵{sent:,.2f} is on its way back to the card or mobile money you paid with." if sent else
        f" You'll be refunded GH₵{owed:,.2f}." if owed else ""), link=reverse("reservation_detail", args=[reservation.pk]))
    return JsonResponse({"detail": detail})


@require_http_methods(["POST"])
def staff_housekeeping_update(request):
    """Update a room's housekeeping status (housekeeping / receptionist / manager / admin)."""
    ctx = _dashboard_context(request, roles.HOUSEKEEPING_STATUS)
    if ctx is None:
        return JsonResponse({"detail": "You do not have permission to update room status."}, status=403)
    is_global, hotel_id = ctx
    if not is_global and not hotel_id:
        return JsonResponse({"detail": NO_HOTEL_MESSAGE}, status=400)
    payload = _payload_json(request)
    if payload is None:
        return JsonResponse({"detail": BAD_REQUEST_MESSAGE}, status=400)

    room = Room.objects.select_related("hotel").filter(pk=payload.get("room_id")).first()
    if room is None:
        return JsonResponse({"detail": "Room not found."}, status=404)
    if not is_global and room.hotel_id != hotel_id:
        return JsonResponse({"detail": "You can only update rooms at your hotel."}, status=403)

    status = (payload.get("status") or "").strip().upper()
    if status not in dict(Room.HousekeepingStatus.choices):
        return JsonResponse({"detail": "That cleaning status isn't allowed."}, status=400)
    room.housekeeping_status = status
    room.save(update_fields=["housekeeping_status"])
    return JsonResponse({"detail": f"Room {room.room_number} marked {status.replace('_', ' ').title()}."})


@require_http_methods(["POST"])
def staff_maintenance_update(request):
    """Advance a maintenance task's status (housekeeping / manager / admin)."""
    ctx = _dashboard_context(request, roles.MAINTENANCE)
    if ctx is None:
        return JsonResponse({"detail": "You do not have permission to update maintenance."}, status=403)
    is_global, hotel_id = ctx
    if not is_global and not hotel_id:
        return JsonResponse({"detail": NO_HOTEL_MESSAGE}, status=400)
    payload = _payload_json(request)
    if payload is None:
        return JsonResponse({"detail": BAD_REQUEST_MESSAGE}, status=400)

    from apps.rooms.models import Maintenance

    task = Maintenance.objects.select_related("room", "room__hotel").filter(pk=payload.get("task_id")).first()
    if task is None:
        return JsonResponse({"detail": "Maintenance task not found."}, status=404)
    if not is_global and task.room.hotel_id != hotel_id:
        return JsonResponse({"detail": "You can only update tasks at your hotel."}, status=403)

    from apps.rooms import repairs

    try:
        repairs.set_status(task, payload.get("status"), request.user)
    except BookingError as exc:
        return JsonResponse({"detail": exc.message}, status=exc.status)
    return JsonResponse({"detail": f"Room {task.room.room_number}: {task.get_status_display().lower()}."})


@require_http_methods(["POST"])
def staff_maintenance_assign(request):
    """Housekeeping / manager gives a repair job to a worker."""
    ctx = _dashboard_context(request, roles.ASSIGN_REPAIRS)
    if ctx is None:
        return JsonResponse({"detail": "Only housekeeping or a manager can give out jobs."}, status=403)
    is_global, hotel_id = ctx
    payload = _payload_json(request)
    if payload is None:
        return JsonResponse({"detail": BAD_REQUEST_MESSAGE}, status=400)
    from apps.rooms import repairs
    from apps.rooms.models import Maintenance

    task = Maintenance.objects.select_related("room").filter(pk=payload.get("task_id")).first()
    if task is None:
        return JsonResponse({"detail": "Maintenance task not found."}, status=404)
    if not is_global and task.room.hotel_id != hotel_id:
        return JsonResponse({"detail": "You can only give out jobs at your hotel."}, status=403)
    worker = Staff.objects.filter(pk=payload.get("worker_id")).first()
    try:
        repairs.assign(task, worker, request.user)
    except BookingError as exc:
        return JsonResponse({"detail": exc.message}, status=exc.status)
    return JsonResponse({"detail": f"Room {task.room.room_number} job given to {repairs.worker_label(worker)}."})


@require_http_methods(["POST"])
def staff_maintenance_report(request):
    """Log a new maintenance issue for a room (housekeeping / manager / admin)."""
    ctx = _dashboard_context(request, roles.MAINTENANCE)
    if ctx is None:
        return JsonResponse({"detail": "You do not have permission to report maintenance."}, status=403)
    is_global, hotel_id = ctx
    if not is_global and not hotel_id:
        return JsonResponse({"detail": NO_HOTEL_MESSAGE}, status=400)
    payload = _payload_json(request)
    if payload is None:
        return JsonResponse({"detail": BAD_REQUEST_MESSAGE}, status=400)
    from apps.rooms.models import Maintenance

    room = Room.objects.filter(pk=payload.get("room_id")).first()
    if room is None:
        return JsonResponse({"detail": "Room not found."}, status=404)
    if not is_global and room.hotel_id != hotel_id:
        return JsonResponse({"detail": "You can only report issues at your hotel."}, status=403)
    from apps.rooms import repairs

    try:
        repairs.report(room, payload.get("issue"), request.user)
    except BookingError as exc:
        return JsonResponse({"detail": exc.message}, status=exc.status)
    return JsonResponse({"detail": f"Issue logged for Room {room.room_number}."}, status=201)


@require_http_methods(["POST"])
def staff_assign_room(request):
    """Assign a room that is free for the reservation's dates."""
    reservation, error = _front_desk_reservation(request, "assign rooms")
    if error:
        return error
    room = Room.objects.select_related("hotel").filter(pk=reservation._payload.get("room_id")).first()
    if room is None:
        return JsonResponse({"detail": "Room not found."}, status=404)
    if not reservation._is_global and room.hotel_id != reservation._hotel_id:
        return JsonResponse({"detail": "You can only assign rooms at your hotel."}, status=403)
    try:
        lifecycle.assign_room(reservation, room)
    except BookingError as exc:
        return JsonResponse({"detail": exc.message}, status=exc.status)
    return JsonResponse({"detail": f"Room {room.room_number} assigned to reservation {reservation.reference}."})


@require_http_methods(["GET"])
def accountant_export(request):
    """Download invoices + payments as a CSV report (accountant / manager / admin)."""
    ctx = _dashboard_context(request, roles.EXPORT_REPORTS)
    if ctx is None:
        return JsonResponse({"detail": "You do not have permission to export reports."}, status=403)
    is_global, hotel_id = ctx
    if not is_global and not hotel_id:
        return JsonResponse({"detail": NO_HOTEL_MESSAGE}, status=400)

    import csv
    from django.http import HttpResponse

    invoices = Invoice.objects.select_related("reservation", "reservation__guest").order_by("-issue_date")
    if not is_global and hotel_id:
        invoices = invoices.filter(hotel_id=hotel_id)

    response = HttpResponse(content_type="text/csv; charset=utf-8")
    response["Content-Disposition"] = 'attachment; filename="stayhub-invoices.csv"'
    writer = csv.writer(response)
    writer.writerow(["Invoice #", "Guest", "Hotel", "Amount (GHS)", "Status", "Issued"])
    for invoice in invoices:
        writer.writerow([
            invoice.id,
            invoice.reservation.guest.guest_name if invoice.reservation and invoice.reservation.guest else "-",
            invoice.hotel.hotel_name if invoice.hotel else "-",
            invoice.total_amount,
            invoice.status,
            invoice.issue_date.strftime("%Y-%m-%d %H:%M"),
        ])
    return response


@require_http_methods(["GET"])
def staff_guest_search(request):
    """Search guests by name/email/phone so reception can prefill a walk-in booking."""
    ctx = _dashboard_context(request, roles.FRONT_DESK)
    if ctx is None:
        return JsonResponse({"detail": "You do not have permission to search guests."}, status=403)
    query = (request.GET.get("q") or "").strip()
    if not query:
        return JsonResponse({"results": []})
    from django.db.models import Q

    guests = Guest.objects.filter(
        Q(guest_name__icontains=query) | Q(guest_email__icontains=query) | Q(guest_phone__icontains=query)
    )[:10]
    return JsonResponse({"results": [{
        "id": g.id,
        "guest_name": g.guest_name,
        "guest_email": g.guest_email,
        "guest_phone": g.guest_phone,
        "id_number": g.id_number,
        "nationality": g.nationality,
    } for g in guests]})


@require_http_methods(["POST"])
def staff_record_payment(request):
    """Record a payment against an invoice and update its status (accountant / manager / admin)."""
    ctx = _dashboard_context(request, roles.BILLING)
    if ctx is None:
        return JsonResponse({"detail": "You do not have permission to record payments."}, status=403)
    is_global, hotel_id = ctx
    if not is_global and not hotel_id:
        return JsonResponse({"detail": NO_HOTEL_MESSAGE}, status=400)
    payload = _payload_json(request)
    if payload is None:
        return JsonResponse({"detail": BAD_REQUEST_MESSAGE}, status=400)

    invoice = (
        Invoice.objects.select_related("reservation", "reservation__guest", "hotel")
        .filter(pk=payload.get("invoice_id"))
        .first()
    )
    if invoice is None:
        return JsonResponse({"detail": "Invoice not found."}, status=404)
    if not is_global and invoice.hotel_id != hotel_id:
        return JsonResponse({"detail": "You can only record payments at your hotel."}, status=403)

    amount_raw = payload.get("amount")
    try:
        amount = Decimal(amount_raw) if amount_raw not in (None, "") else Decimal(0)
        if amount <= 0:
            raise ValueError
    except Exception:
        return JsonResponse({"detail": "Amount must be a positive number."}, status=400)

    method = (payload.get("method") or "").strip()
    try:
        booking_payments.record_desk_payment(invoice, amount, method, actor=request.user)
    except BookingError as exc:
        return JsonResponse({"detail": exc.message}, status=exc.status)
    return JsonResponse({"detail": f"GH₵{amount} recorded for Invoice {invoice.number}."})