"""
Shared competitor-handle parsing.

sync_content.py and generate_dashboard.py both import this, so the two scripts
always agree on what '@Nike', 'instagram.com/nike/', 'youtube.com/@Nike' or a
Xiaohongshu profile link mean. Returns the handle with its ORIGINAL case
(YouTube channel ids and xhslink codes are case-sensitive); compare with
.lower() when you need a key.

Returns "" for a link that is not a profile (a post / video link), so callers
can warn and skip it.
"""

import urllib.parse


def _path_parts(url):
    if "://" not in url:
        url = "https://" + url
    return [p for p in urllib.parse.urlparse(url).path.split("/") if p]


def normalize_handle(name):
    n = (name or "").strip()
    low = n.lower()

    if "instagram.com" in low:
        parts = _path_parts(n)
        if not parts or parts[0].lower() in ("p", "reel", "reels", "stories", "tv"):
            return ""
        n = parts[0]

    elif "youtube.com" in low or "youtu.be" in low:
        parts = _path_parts(n)
        if not parts:
            return ""
        first = parts[0]
        if first.startswith("@"):
            n = first
        elif first.lower() in ("channel", "c", "user") and len(parts) > 1:
            n = parts[1]
        else:  # /watch, /shorts, youtu.be/<id> ... = a video, not a channel
            return ""

    elif "xhslink.com" in low:
        return n  # share link: kept as-is, the scraper resolves it

    elif "xiaohongshu.com" in low or "rednote.com" in low:  # rednote.com = international site
        parts = _path_parts(n)
        if "profile" in parts and parts.index("profile") + 1 < len(parts):
            n = parts[parts.index("profile") + 1]
        else:  # /explore/<note>, /discovery/item/<note> ... = a note, not a creator
            return ""

    return n.lstrip("@").strip()
