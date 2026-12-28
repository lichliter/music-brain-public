"""Album-art URL validation and safe provider links.

Only ``https`` URLs on known music CDNs are stored or returned. Everything else
becomes ``None`` so the API cannot be turned into an image or script fetch.
"""

import re
from typing import Any
from urllib.parse import urlsplit

_EXACT_HOSTS = frozenset(
    {
        "i.scdn.co",
        "mosaic.scdn.co",
        "image-cdn-ak.spotifycdn.com",
        "image-cdn-fa.spotifycdn.com",
        "lh3.googleusercontent.com",
        "yt3.googleusercontent.com",
        "i.ytimg.com",
        "i9.ytimg.com",
    }
)
_MZSTATIC_HOST = re.compile(r"^is[1-5]-ssl\.mzstatic\.com$")
_GGPHT_HOST = re.compile(r"^(?:yt[0-9]|lh[3-6])\.ggpht\.com$")
_SPOTIFY_ID = re.compile(r"^[A-Za-z0-9]{1,64}$")
_APPLE_ID = re.compile(r"^[0-9]{1,32}$")
_YTM_ID = re.compile(r"^[A-Za-z0-9_-]{1,64}$")
_STOREFRONT = re.compile(r"^[A-Za-z]{2}$")


def sanitize_artwork_url(url: str | None) -> str | None:
    """Return ``url`` when it is an allowlisted ``https`` CDN image, else ``None``."""
    if not isinstance(url, str):
        return None
    if not url or url != url.strip():
        return None
    text = url
    if any(ord(char) < 33 or ord(char) == 127 for char in text):
        return None
    if "\\" in text or text.lower().startswith("javascript:"):
        return None
    try:
        parsed = urlsplit(text)
    except ValueError:
        return None
    if parsed.scheme != "https":
        return None
    if parsed.username is not None or parsed.password is not None:
        return None
    host = (parsed.hostname or "").lower().rstrip(".")
    if not host or not _host_allowed(host):
        return None
    try:
        port = parsed.port
    except ValueError:
        return None
    if port not in (None, 443):
        return None
    if not parsed.path or parsed.path == "/":
        return None
    return text


def valid_apple_id(catalog_id: str) -> bool:
    return _APPLE_ID.fullmatch(catalog_id) is not None


def apple_storefront(value: str | None) -> str:
    return value.lower() if isinstance(value, str) and _STOREFRONT.fullmatch(value) else "us"


def provider_url(
    provider: str | None,
    catalog_id: str | None,
    *,
    storefront: str | None = None,
) -> str | None:
    """Public catalog link. Ids that are not safe path segments are dropped."""
    if not isinstance(catalog_id, str) or not catalog_id:
        return None
    if provider == "spotify" and _SPOTIFY_ID.fullmatch(catalog_id):
        return f"https://open.spotify.com/track/{catalog_id}"
    if provider == "apple" and valid_apple_id(catalog_id):
        front = apple_storefront(storefront.strip() if isinstance(storefront, str) else None)
        return f"https://music.apple.com/{front}/song/{catalog_id}"
    if provider == "ytm" and _YTM_ID.fullmatch(catalog_id):
        return f"https://music.youtube.com/watch?v={catalog_id}"
    return None


def spotify_artwork_url(album: Any) -> str | None:
    """Prefer a ~200–350px album image, otherwise the first http(s) candidate."""
    if not isinstance(album, dict):
        return None
    images = album.get("images")
    if not isinstance(images, list):
        return None
    first: str | None = None
    for image in images:
        if not isinstance(image, dict):
            continue
        raw = image.get("url")
        if not isinstance(raw, str) or not raw.strip():
            continue
        if first is None:
            first = raw.strip()
        width = image.get("width")
        if isinstance(width, bool) or not isinstance(width, int):
            continue
        if 200 <= width <= 350:
            return sanitize_artwork_url(raw.strip())
    return sanitize_artwork_url(first)


def apple_artwork_url(attributes: Any) -> str | None:
    """Fill Apple's ``{w}`` / ``{h}`` template at 200px and validate the host."""
    if not isinstance(attributes, dict):
        return None
    artwork = attributes.get("artwork")
    if not isinstance(artwork, dict):
        return None
    raw = artwork.get("url")
    if not isinstance(raw, str) or not raw.strip():
        return None
    concrete = raw.strip().replace("{w}", "200").replace("{h}", "200")
    return sanitize_artwork_url(concrete)


def ytm_artwork_url(item: Any) -> str | None:
    """Highest-resolution thumbnail, or the last valid one when sizes are absent."""
    if not isinstance(item, dict):
        return None
    thumbs = item.get("thumbnails")
    if not isinstance(thumbs, list):
        return None
    best_url: str | None = None
    best_area = -1
    for thumb in thumbs:
        if not isinstance(thumb, dict):
            continue
        raw = thumb.get("url")
        if not isinstance(raw, str):
            continue
        safe = sanitize_artwork_url(raw.strip())
        if safe is None:
            continue
        width = thumb.get("width")
        height = thumb.get("height")
        if isinstance(width, bool) or not isinstance(width, int):
            width = 0
        if isinstance(height, bool) or not isinstance(height, int):
            height = 0
        area = width * height
        if area >= best_area:
            best_area = area
            best_url = safe
    return best_url


def _host_allowed(host: str) -> bool:
    if host in _EXACT_HOSTS:
        return True
    if _MZSTATIC_HOST.fullmatch(host):
        return True
    if _GGPHT_HOST.fullmatch(host):
        return True
    return False
