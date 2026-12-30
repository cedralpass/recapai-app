"""The rules for links people save. The web form and the API both use them."""

import re
from urllib.parse import urlparse

from recap.aiapi_helper import normalize_url

# Browsers encode these when a link is copied, so a real link doesn't contain them; HTML and scripts need them.
_UNSAFE_CHARS = re.compile(r'[<>"\\\s\x00-\x1f\x7f-\x9f]')


def link_problem(url):
    """Why `url` can't be saved, as a message for the user, or None if it's fine."""
    try:
        parsed = urlparse(url.strip())
        hostname = parsed.hostname
        stored = normalize_url(url)  # what we'd save: its query is already encoded, so only the rest can be unsafe
    except ValueError:  # e.g. an unclosed [ in the hostname
        return "Please enter a valid URL."
    if parsed.scheme != "https":
        return "Only HTTPS URLs are accepted. Please check the link starts with https:// and try again."
    if not hostname:
        return "Please enter a valid URL including a hostname."
    if _UNSAFE_CHARS.search(stored):
        return "That link contains characters that aren't allowed. Please copy it from your browser's address bar."
    return None
