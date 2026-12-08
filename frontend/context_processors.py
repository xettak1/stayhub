from functools import lru_cache

from django.contrib.staticfiles import finders


@lru_cache(maxsize=1)
def _compiled_tailwind_available():
    """True once `npm run build:css` has produced frontend/css/tailwind.css.

    Until then base.html falls back to the in-browser Tailwind script, so
    pages never render unstyled. Cached for the life of the process.
    """
    return bool(finders.find("frontend/css/tailwind.css"))


def stayhub_context(request):
    """Expose small, safe identity/navigation values to every template."""
    base = {"tailwind_compiled": _compiled_tailwind_available()}
    user = getattr(request, "user", None)
    if not user or not user.is_authenticated:
        return {**base, "display_name": "Guest", "user_role": "guest"}
    name = user.get_full_name().strip() or getattr(user, "staff_name", "") or user.get_username()
    return {**base, "display_name": name, "user_role": getattr(user, "role", "guest") or "guest"}
