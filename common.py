"""Small helpers shared by the app, the sign-in module and the rooms module."""
import ipaddress
import os
import threading
import time
from functools import wraps
from urllib.parse import unquote, urlparse
from zoneinfo import ZoneInfo

from flask import g, jsonify, redirect, request, url_for


def clamp(value, default, lo, hi):
    try:
        return max(lo, min(hi, int(value)))
    except (TypeError, ValueError):
        return default


def user_tz():
    tz = unquote(request.cookies.get("tz", "UTC"))
    try:
        ZoneInfo(tz)
        return tz
    except Exception:
        return "UTC"


def safe_next(target):
    """Only allow redirects to paths on this site (no //host, no control characters such as a tab, no backslash)."""
    if target and target.startswith("/") and not target.startswith("//") and not any(
            ord(ch) < 32 or ord(ch) == 127 or ch == "\\" for ch in target):
        parts = urlparse(target)
        if not parts.netloc and not parts.scheme:
            return target
    return url_for("focus")


def _local_host(host):
    """localhost or a private/LAN address: the only hosts we will believe from the Host header."""
    name = host.rsplit(":", 1)[0].strip("[]") if not host.startswith("[") else host.split("]")[0].strip("[")
    if name in ("localhost", "127.0.0.1", "::1"):
        return True
    try:
        return ipaddress.ip_address(name).is_private
    except ValueError:
        return False


def external_url(path):
    """Absolute URL for a path (used in e-mails and invite links).
    PUBLIC_URL wins. Without it we only trust a localhost / LAN Host header, so a forged Host header can never make
    us e-mail someone a link that points to another site."""
    base = os.getenv("PUBLIC_URL", "").strip().rstrip("/")
    if not base:
        base = request.host_url.rstrip("/") if _local_host(request.host) else "http://localhost:5000"
    return base + path


def image_mime(head):
    """(mime, extension) from the first bytes of a picture, or (None, None). SVG is deliberately not allowed."""
    if head.startswith(b"\x89PNG\r\n\x1a\n"):
        return "image/png", ".png"
    if head.startswith(b"\xff\xd8\xff"):
        return "image/jpeg", ".jpg"
    if head[:4] == b"RIFF" and head[8:12] == b"WEBP":
        return "image/webp", ".webp"
    if head[:4] == b"GIF8":
        return "image/gif", ".gif"
    return None, None


def login_required(view):
    @wraps(view)
    def wrapper(*args, **kwargs):
        if g.user is None:
            if request.path.startswith("/api/"):
                return jsonify(error="Please log in again."), 401
            return redirect(url_for("login", next=request.full_path.rstrip("?")))
        return view(*args, **kwargs)

    return wrapper


class RateLimiter:
    """In-memory sliding window: `limit` events per `window` seconds per key."""

    def __init__(self, limit, window):
        self.limit, self.window = limit, window
        self._events = {}
        self._lock = threading.Lock()

    def _recent(self, key, now):
        events = [t for t in self._events.get(key, []) if now - t < self.window]
        if events:
            self._events[key] = events
        else:
            self._events.pop(key, None)
        return events

    def full(self, key):
        with self._lock:
            return len(self._recent(key, time.time())) >= self.limit

    def add(self, key):
        with self._lock:
            now = time.time()
            self._recent(key, now)
            self._events.setdefault(key, []).append(now)

    def hit(self, key):
        """Record an event. Returns False (and records nothing) when the limit is already reached."""
        with self._lock:
            now = time.time()
            if len(self._recent(key, now)) >= self.limit:
                return False
            self._events.setdefault(key, []).append(now)
            return True

    def clear(self, key):
        with self._lock:
            self._events.pop(key, None)