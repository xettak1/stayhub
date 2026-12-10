"""
Cache headers for static files served by WhiteNoise.

On Vercel every static file goes through the Python function, and WhiteNoise's
default (max-age=60) meant photos were fetched again almost every visit, which
is slow on a weak connection. Now:

* ``s-maxage`` lets Vercel's CDN keep every static file at the edge. Vercel
  clears that cache on each deployment, so new CSS/JS still shows at once.
* Browsers keep photos and fonts for 30 days (they rarely change; a changed
  photo should get a new file name), but CSS and JS for only 10 minutes,
  because their names don't change between deployments.
"""

LONG = (".jpg", ".jpeg", ".png", ".webp", ".avif", ".gif", ".svg", ".ico", ".woff", ".woff2", ".ttf", ".otf")


def add_headers(headers, path, url):
    if path.lower().endswith(LONG):
        headers["Cache-Control"] = "public, max-age=2592000, s-maxage=31536000, stale-while-revalidate=604800"
    else:
        headers["Cache-Control"] = "public, max-age=600, s-maxage=31536000, stale-while-revalidate=86400"
