"""Profiles: display name, username, bio and profile picture."""
import os
import re
import uuid

import psycopg2
from flask import abort, flash, g, redirect, render_template, request, send_file, url_for

import db
from common import RateLimiter, image_mime, login_required

USERNAME_RE = re.compile(r"^[A-Za-z0-9_.-]{3,30}$")
MAX_AVATAR_BYTES = 2 * 1024 * 1024
MAX_NAME, MAX_BIO = 40, 280
_changes = RateLimiter(10, 3600)      # profile saves per user per hour
_CONTROL = re.compile(r"[\x00-\x08\x0b-\x1f\x7f]")


def clean_name(text):
    return re.sub(r"\s+", " ", _CONTROL.sub("", text or "")).strip()[:MAX_NAME]


def clean_bio(text):
    text = _CONTROL.sub("", (text or "").replace("\r\n", "\n").replace("\r", "\n")).strip()
    return re.sub(r"\n{3,}", "\n\n", text)[:MAX_BIO]


def avatar_url(user_id, ver):
    """URL of a person's picture, or None. `ver` changes whenever the picture does, so browsers can cache it."""
    return url_for("avatar_image", user_id=user_id, v=ver) if ver else None


def shares_room(cur, a, b):
    """True when both people are in at least one room together (or are the same person)."""
    if a == b:
        return True
    cur.execute(
        "SELECT 1 FROM rooms r WHERE "
        "(r.owner_id=%(a)s OR EXISTS (SELECT 1 FROM room_members m WHERE m.room_id=r.id AND m.user_id=%(a)s)) AND "
        "(r.owner_id=%(b)s OR EXISTS (SELECT 1 FROM room_members m WHERE m.room_id=r.id AND m.user_id=%(b)s)) LIMIT 1",
        {"a": a, "b": b})
    return cur.fetchone() is not None


def init(app):
    @app.template_global()
    def avatar_for(user_id, ver):
        return avatar_url(user_id, ver)

    @app.get("/profile")
    @login_required
    def profile_page():
        return render_template("profile.html", max_name=MAX_NAME, max_bio=MAX_BIO)

    @app.post("/profile")
    @login_required
    def save_profile():
        uid = g.user["id"]
        display = clean_name(request.form.get("display_name"))
        bio = clean_bio(request.form.get("bio"))
        username = request.form.get("username", "").strip().lower()
        if not _changes.hit(uid):
            flash("You changed your profile a lot just now. Please try again later.", "err")
            return redirect(url_for("profile_page"))
        if not USERNAME_RE.match(username):
            flash("Username: 3-30 characters, letters, numbers, . _ - only.", "err")
            return redirect(url_for("profile_page"))
        try:
            with db.cursor() as cur:
                cur.execute("UPDATE users SET username=%s, display_name=%s, bio=%s WHERE id=%s",
                            (username, display or None, bio, uid))
        except psycopg2.errors.UniqueViolation:
            flash("That username is already taken.", "err")
            return redirect(url_for("profile_page"))
        flash("Profile saved.", "ok")
        return redirect(url_for("profile_page"))

    @app.post("/profile/avatar")
    @login_required
    def upload_avatar():
        f = request.files.get("avatar")
        if not f or not f.filename:
            flash("Choose a picture first.", "err")
            return redirect(url_for("profile_page"))
        data = f.stream.read(MAX_AVATAR_BYTES + 1)
        if len(data) > MAX_AVATAR_BYTES:
            flash("That picture is bigger than 2 MB. Pick a smaller one.", "err")
            return redirect(url_for("profile_page"))
        mime, ext = image_mime(data[:16])
        if not mime:
            flash("Only PNG, JPG, WebP or GIF pictures can be used.", "err")
            return redirect(url_for("profile_page"))
        folder = os.path.join(os.getenv("UPLOAD_DIR", "/data/uploads"), str(g.user["id"]), "avatar")
        os.makedirs(folder, exist_ok=True)
        stored = os.path.join(folder, uuid.uuid4().hex + ext)
        with open(stored, "wb") as out:
            out.write(data)
        with db.cursor() as cur:
            cur.execute("SELECT avatar_path FROM users WHERE id=%s", (g.user["id"],))
            old = cur.fetchone()["avatar_path"]
            cur.execute("UPDATE users SET avatar_path=%s, avatar_mime=%s, avatar_ver=avatar_ver+1 WHERE id=%s",
                        (stored, mime, g.user["id"]))
        _remove(old)
        flash("Profile picture updated.", "ok")
        return redirect(url_for("profile_page"))

    @app.post("/profile/avatar/delete")
    @login_required
    def delete_avatar():
        with db.cursor() as cur:
            cur.execute("SELECT avatar_path FROM users WHERE id=%s", (g.user["id"],))
            old = cur.fetchone()["avatar_path"]
            cur.execute("UPDATE users SET avatar_path=NULL, avatar_mime=NULL, avatar_ver=avatar_ver+1 WHERE id=%s",
                        (g.user["id"],))
        _remove(old)
        flash("Profile picture removed.", "ok")
        return redirect(url_for("profile_page"))

    @app.get("/avatar/<int:user_id>")
    @login_required
    def avatar_image(user_id):
        with db.cursor() as cur:
            if not shares_room(cur, g.user["id"], user_id):
                abort(404)
            cur.execute("SELECT avatar_path, avatar_mime FROM users WHERE id=%s", (user_id,))
            row = cur.fetchone()
        if not row or not row["avatar_path"] or not os.path.exists(row["avatar_path"]):
            abort(404)
        resp = send_file(row["avatar_path"], mimetype=row["avatar_mime"], max_age=3600)
        resp.headers["X-Content-Type-Options"] = "nosniff"
        resp.headers["Cache-Control"] = "private, max-age=3600"
        return resp

    @app.get("/u/<username>")
    @login_required
    def public_profile(username):
        with db.cursor() as cur:
            cur.execute("SELECT id, username, display_name, bio, avatar_ver, created_at FROM users "
                        "WHERE username=%s AND email_verified", (username.lower(),))
            person = cur.fetchone()
            if not person or not shares_room(cur, g.user["id"], person["id"]):
                abort(404)           # you can only look at people you share a room with
        return render_template("person.html", p=person)


def _remove(path):
    if path:
        try:
            os.remove(path)
        except OSError:
            pass