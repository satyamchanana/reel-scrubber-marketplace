from __future__ import annotations

import hashlib
import json
import re
import urllib.error
import urllib.parse
import urllib.request
from typing import Iterator

from reel_scrubber.config import Settings, normalize_owner, validate_shortcode
from reel_scrubber.discoverers.base import Discoverer
from reel_scrubber.models import DiscoveredReel, ErrorClass

_HASHTAG_RE = re.compile(r"#([\w\u0900-\u097F]+)")
_ALLOWED_HOSTS = {"instagram.com", "www.instagram.com", "m.instagram.com"}
_SHORTCODE_PATH_RE = re.compile(r"^/(?:reel|reels|p)/([A-Za-z0-9_-]+)(?:/|$)")
_GRAPH_API_BASE = "https://graph.facebook.com/v22.0"


class MetaApiError(RuntimeError):
    def __init__(self, error_class: ErrorClass, message: str):
        super().__init__(message)
        self.error_class = error_class
        self.message = message


def extract_shortcode_from_permalink(url: str) -> str:
    parsed = urllib.parse.urlparse((url or "").strip())
    if parsed.scheme not in ("http", "https") or (parsed.hostname or "").lower() not in _ALLOWED_HOSTS:
        raise ValueError(f"Unsupported Instagram permalink: {url!r}")
    m = _SHORTCODE_PATH_RE.match(parsed.path)
    if not m:
        raise ValueError(f"Could not extract shortcode from permalink: {url!r}")
    return validate_shortcode(m.group(1))


def sanitize_local_shortcode(stem: str) -> str:
    cleaned = re.sub(r"[^A-Za-z0-9_-]+", "_", stem).strip("_-")
    if cleaned and cleaned == stem and len(cleaned) <= 48:
        return cleaned
    short_hash = hashlib.sha1(stem.encode("utf-8")).hexdigest()[:8]
    prefix = cleaned[:36] if cleaned else "local"
    return f"{prefix}_{short_hash}"


class BusinessDiscoveryDiscoverer(Discoverer):
    """Official Meta Graph API Business Discovery listing for public Business/Creator accounts."""

    def __init__(self, settings: Settings):
        self.settings = settings
        if not settings.meta_access_token or not settings.meta_ig_user_id:
            raise ValueError("Business Discovery requires META_ACCESS_TOKEN and META_IG_USER_ID.")

    def _fetch(self, url: str) -> dict:
        req = urllib.request.Request(url, headers={"Accept": "application/json"})
        try:
            with urllib.request.urlopen(req, timeout=30) as resp:
                return json.loads(resp.read().decode("utf-8"))
        except urllib.error.HTTPError as exc:
            body = exc.read().decode("utf-8", errors="replace")
            if exc.code in (401, 403, 429):
                raise MetaApiError(ErrorClass.BLOCKED, f"Graph API HTTP {exc.code}: {body}") from exc
            if exc.code == 400:
                raise MetaApiError(ErrorClass.PERMANENT, f"Graph API HTTP 400: {body}") from exc
            raise MetaApiError(ErrorClass.TRANSIENT, f"Graph API HTTP {exc.code}: {body}") from exc
        except (urllib.error.URLError, TimeoutError) as exc:
            raise MetaApiError(ErrorClass.TRANSIENT, f"Graph API network error: {exc}") from exc

    def discover(self, target: str, limit: int) -> Iterator[DiscoveredReel]:
        username = normalize_owner(target)
        after_cursor: str | None = None
        seen_cursors: set[str] = set()
        yielded = 0

        while True:
            page_limit = 50 if limit <= 0 else min(50, max(1, limit - yielded))
            media_clause = f"media.limit({page_limit})"
            if after_cursor:
                media_clause = f"media.after({after_cursor}).limit({page_limit})"
            fields = (
                f"business_discovery.username({username})"
                f"{{{media_clause}{{id,caption,media_type,media_product_type,permalink,timestamp,like_count,comments_count,view_count}}}}"
            )
            params = urllib.parse.urlencode(
                {"fields": fields, "access_token": self.settings.meta_access_token}
            )
            data = self._fetch(f"{_GRAPH_API_BASE}/{self.settings.meta_ig_user_id}?{params}")
            media = (data.get("business_discovery") or {}).get("media") or {}
            items = media.get("data") or []
            if not items:
                return

            for item in items:
                if item.get("media_product_type") not in (None, "REELS") and item.get("media_type") != "VIDEO":
                    continue
                permalink = item.get("permalink") or ""
                if not permalink:
                    continue
                try:
                    sc = extract_shortcode_from_permalink(permalink)
                except ValueError:
                    continue
                caption = item.get("caption") or ""
                yield DiscoveredReel(
                    shortcode=sc,
                    owner=username,
                    source_url=permalink,
                    posted_at=item.get("timestamp"),
                    caption=caption,
                    hashtags=_HASHTAG_RE.findall(caption),
                    views=item.get("view_count"),
                    likes=item.get("like_count"),
                    comments=item.get("comments_count"),
                )
                yielded += 1
                if limit > 0 and yielded >= limit:
                    return

            next_cursor = (media.get("paging") or {}).get("cursors", {}).get("after")
            if not next_cursor or next_cursor in seen_cursors:
                return
            seen_cursors.add(next_cursor)
            after_cursor = next_cursor
