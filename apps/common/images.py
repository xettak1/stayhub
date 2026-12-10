"""
Images that load fast on slow connections.

* Photos shipped with the site (frontend/static/frontend/{img,rooms}) get WebP
  copies at two widths, made once by ``manage.py optimise_images`` and
  committed: phones download the 640px one (a fraction of the JPEG's size),
  wide screens the 1280px one. ``srcset_for(url)`` lists whichever exist, so a
  photo without copies simply keeps its original.
* Uploads (hotel photos, profile pictures) are shrunk and saved as WebP before
  they are stored, so a 5 MB phone photo becomes a few hundred KB.
"""

import io
from functools import lru_cache
from pathlib import Path

from django.conf import settings
from django.contrib.staticfiles import finders
from django.core.files.base import ContentFile

WIDTHS = (640, 1280)
QUALITY = 74


def variant_name(path, width):
    """frontend/rooms/x.jpg -> frontend/rooms/x-640.webp"""
    p = Path(path)
    return str(p.with_name(f"{p.stem}-{width}.webp")).replace("\\", "/")


@lru_cache(maxsize=1024)
def _variants(static_path):
    return tuple((w, variant_name(static_path, w)) for w in WIDTHS if finders.find(variant_name(static_path, w)))


def srcset_for(url):
    """A srcset of WebP copies for a static image URL, or "" when there are none."""
    if not url or not url.startswith(settings.STATIC_URL):
        return ""
    path = url[len(settings.STATIC_URL):].split("?")[0]
    return ", ".join(f"{settings.STATIC_URL}{name} {w}w" for w, name in _variants(path))


def make_variants(source, overwrite=False):
    """Write the WebP copies next to ``source`` (a Path). Returns the files written."""
    from PIL import Image, ImageOps

    written = []
    with Image.open(source) as im:
        im = ImageOps.exif_transpose(im).convert("RGB")
        for width in WIDTHS:
            target = source.with_name(f"{source.stem}-{width}.webp")
            if target.exists() and not overwrite:
                continue
            copy = im.copy()
            if copy.width > width:
                copy = copy.resize((width, round(copy.height * width / copy.width)), Image.LANCZOS)
            copy.save(target, "WEBP", quality=QUALITY, method=6)
            written.append(target)
    return written


def shrink(upload, max_px):
    """An uploaded image resized to fit ``max_px`` and re-encoded as WebP.

    Returns the upload unchanged if it can't be read as an image.
    """
    if upload is None:
        return None
    try:
        from PIL import Image, ImageOps

        upload.seek(0)
        with Image.open(upload) as im:
            im = ImageOps.exif_transpose(im)
            im = im.convert("RGBA" if im.mode in ("RGBA", "LA", "P") else "RGB")
            im.thumbnail((max_px, max_px), Image.LANCZOS)
            out = io.BytesIO()
            im.save(out, "WEBP", quality=78, method=6)
    except Exception:
        upload.seek(0)
        return upload
    stem = Path(getattr(upload, "name", "image") or "image").stem[:80] or "image"
    shrunk = ContentFile(out.getvalue(), name=f"{stem}.webp")
    shrunk.content_type = "image/webp"
    return shrunk
