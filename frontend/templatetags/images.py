from django import template

from apps.common.images import srcset_for

register = template.Library()


@register.filter
def srcset(url):
    """{{ hotel.image|srcset }} -> WebP copies for the browser to choose from ("" if none)."""
    return srcset_for(str(url or ""))
