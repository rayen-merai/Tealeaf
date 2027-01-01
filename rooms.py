"""Rooms: invite link, text chat (saved), YouTube watched in sync, and signalling for WebRTC voice/video/screen share.

Audio, video and screen share travel directly between the browsers (WebRTC, one connection per pair of people).
This server only relays the connection set-up messages, so nothing here touches the media itself.
All live state (who is in the room, what the video is doing) is in memory: run ONE worker (see the Dockerfile).
"""
import json
import logging
import os
import re
import secrets
import threading
import time
from urllib.parse import parse_qs, urlparse

from flask import abort, flash, g, jsonify, redirect, render_template, request, session, url_for
from flask_socketio import SocketIO, emit, join_room, leave_room

import db
from common import RateLimiter, external_url, login_required
from profiles import avatar_url

log = logging.getLogger("fernly.rooms")

socketio = SocketIO()
MAX_LIVE = int(os.getenv("ROOM_MAX_PEOPLE", "6"))      # a full mesh of video calls gets heavy beyond ~6
MAX_ROOMS_PER_USER = 20
YT_ID = re.compile(r"^[A-Za-z0-9_-]{11}$")

_chat_rate = RateLimiter(10, 10)       # chat messages per 10 s per user
_yt_rate = RateLimiter(30, 10)
_create_rate = RateLimiter(10, 600)

lock = threading.RLock()
live = {}       # room id -> {"people": {sid: {"uid", "name", "avatar", "media"}}, "yt": {...}}
conns = {}      # sid -> {"uid", "name", "avatar", "room"}


def ice_servers():
    """STUN by default. For people behind strict networks add a TURN server through ICE_SERVERS (JSON)."""
    raw = os.getenv("ICE_SERVERS", "").strip()
    if raw:
        try:
            parsed = json.loads(raw)
            if isinstance(parsed, list):
                return parsed
        except ValueError:
            log.warning("ICE_SERVERS is not valid JSON, using the default STUN server")
    return [{"urls": "stun:stun.l.google.com:19302"}]


def parse_youtube(text):
    """Video id from a YouTube link (or a bare 11-character id). None when it is not one."""
    text = (text or "").strip()
    if YT_ID.match(text):
        return text
    try:
        url = urlparse(text if "//" in text else "https://" + text)
        host = (url.hostname or "").lower()
    except ValueError:
        return None
    for prefix in ("www.", "m.", "music."):
        if host.startswith(prefix):
            host = host[len(prefix):]
    vid = None
    if host in ("youtube.com", "youtube-nocookie.com"):
        if url.path == "/watch":
            vid = (parse_qs(url.query).get("v") or [""])[0]
        else:
            m = re.match(r"^/(?:embed|shorts|live|v)/([A-Za-z0-9_-]{11})", url.path)
            vid = m.group(1) if m else None
    elif host == "youtu.be":
        vid = url.path.lstrip("/")[:11]
    return vid if vid and YT_ID.match(vid) else None


def _new_yt():
    return {"video": None, "playing": False, "pos": 0.0, "at": time.time(), "by": None}


def _yt_snapshot(yt):
    pos = yt["pos"] + ((time.time() - yt["at"]) if yt["playing"] else 0.0)
    return {"video": yt["video"], "playing": yt["playing"], "pos": round(max(0.0, pos), 2), "by": yt["by"]}


def _float(v, default=0.0, hi=60 * 60 * 24):
    try:
        v = float(v)
    except (TypeError, ValueError):
        return default
    return max(0.0, min(hi, v)) if v == v else default


def has_access(room_id, user_id):
    with db.cursor() as cur:
        cur.execute(
            "SELECT 1 FROM rooms r WHERE r.id=%s AND (r.owner_id=%s OR EXISTS "
            "(SELECT 1 FROM room_members m WHERE m.room_id=r.id AND m.user_id=%s))",
            (room_id, user_id, user_id),
        )
        return cur.fetchone() is not None


MAX_SOCKETS_PER_USER = 6


def _kick(rid, uid, message):
    """Cut every live connection of a user out of a room (they left, or the owner removed them)."""
    with lock:
        sids = [s for s, p in live.get(rid, {}).get("people", {}).items() if p["uid"] == uid]
    for sid in sids:
        socketio.emit("fatal", {"error": message}, to=sid)
        _drop(sid)


def _drop(sid):
    """Remove a connection from its live room and tell the others."""
    with lock:
        info = conns.get(sid)
        if not info or info["room"] is None:
            return
        rid = info["room"]
        info["room"] = None
        room = live.get(rid)
        if room:
            room["people"].pop(sid, None)
            if not room["people"]:
                live.pop(rid, None)
    leave_room(f"room:{rid}", sid=sid, namespace="/")
    socketio.emit("peer_left", {"sid": sid}, to=f"room:{rid}")


def init(app):
    origin = os.getenv("PUBLIC_URL", "").strip().rstrip("/")
    socketio.init_app(app, async_mode="threading", cors_allowed_origins=[origin] if origin else None,
                      max_http_buffer_size=64 * 1024)

    # ------------------------------------------------------------ pages
    @app.get("/rooms")
    @login_required
    def rooms_page():
        uid = g.user["id"]
        with db.cursor() as cur:
            cur.execute(
                "SELECT r.id, r.name, r.owner_id, " + db.name_sql("u") + " AS owner, "
                "(SELECT count(*) FROM room_members m WHERE m.room_id=r.id) AS members "
                "FROM rooms r JOIN users u ON u.id=r.owner_id "
                "WHERE r.owner_id=%s OR r.id IN (SELECT room_id FROM room_members WHERE user_id=%s) "
                "ORDER BY r.id DESC", (uid, uid))
            rows = cur.fetchall()
        with lock:
            for r in rows:
                r["online"] = len(live.get(r["id"], {}).get("people", {}))
        return render_template("room_list.html", rooms=rows)

    @app.post("/rooms")
    @login_required
    def create_room():
        name = request.form.get("name", "").strip()[:60]
        if not name:
            flash("Give the room a name.", "err")
            return redirect(url_for("rooms_page"))
        if not _create_rate.hit(g.user["id"]):
            flash("You are creating rooms very fast. Wait a moment.", "err")
            return redirect(url_for("rooms_page"))
        with db.cursor() as cur:
            cur.execute("SELECT count(*) AS n FROM rooms WHERE owner_id=%s", (g.user["id"],))
            if cur.fetchone()["n"] >= MAX_ROOMS_PER_USER:
                flash(f"You already own {MAX_ROOMS_PER_USER} rooms. Delete one first.", "err")
                return redirect(url_for("rooms_page"))
            cur.execute("INSERT INTO rooms (code, name, owner_id) VALUES (%s,%s,%s) RETURNING id",
                        (secrets.token_urlsafe(9), name, g.user["id"]))
            rid = cur.fetchone()["id"]
        return redirect(url_for("room_page", room_id=rid))

    @app.get("/rooms/<int:room_id>")
    @login_required
    def room_page(room_id):
        if not has_access(room_id, g.user["id"]):
            abort(404)
        with db.cursor() as cur:
            cur.execute("SELECT r.id, r.name, r.code, r.owner_id, " + db.name_sql("u") + " AS owner FROM rooms r "
                        "JOIN users u ON u.id=r.owner_id WHERE r.id=%s", (room_id,))
            room = cur.fetchone()
            cur.execute(
                "SELECT m.id, m.user_id, " + db.name_sql("u") + " AS name, u.avatar_ver, m.content, m.created_at FROM "
                "(SELECT * FROM room_messages WHERE room_id=%s ORDER BY id DESC LIMIT 100) m "
                "JOIN users u ON u.id=m.user_id ORDER BY m.id", (room_id,))
            messages = cur.fetchall()
            # everybody who belongs to the room, the owner first (the page marks who is here right now)
            cur.execute(
                "SELECT u.id, u.username, " + db.name_sql("u") + " AS name, u.avatar_ver, u.id=%s AS is_owner "
                "FROM users u WHERE u.id=%s OR u.id IN (SELECT user_id FROM room_members WHERE room_id=%s) "
                "ORDER BY (u.id=%s) DESC, lower(" + db.name_sql("u") + ")",
                (room["owner_id"], room["owner_id"], room_id, room["owner_id"]))
            roster = cur.fetchall()
            cur.execute(
                "SELECT r.id, r.name FROM rooms r WHERE r.owner_id=%s OR r.id IN "
                "(SELECT room_id FROM room_members WHERE user_id=%s) ORDER BY r.id DESC LIMIT 12",
                (g.user["id"], g.user["id"]))
            my_rooms = cur.fetchall()
        for p in roster:
            p["avatar"] = avatar_url(p["id"], p["avatar_ver"])
        cfg = {"room": room_id, "me": g.user["shown_name"], "meId": g.user["id"],
               "meAvatar": avatar_url(g.user["id"], g.user["avatar_ver"]), "ice": ice_servers(), "max": MAX_LIVE,
               "roster": [{"id": p["id"], "name": p["name"], "username": p["username"], "avatar": p["avatar"],
                           "owner": p["is_owner"]} for p in roster]}
        return render_template("rooms.html", room=room, messages=messages, cfg=cfg, roster=roster, my_rooms=my_rooms,
                               invite=external_url(url_for("join_page", code=room["code"])),
                               is_owner=room["owner_id"] == g.user["id"])

    @app.post("/rooms/<int:room_id>/delete")
    @login_required
    def delete_room(room_id):
        with db.cursor() as cur:
            cur.execute("DELETE FROM rooms WHERE id=%s AND owner_id=%s RETURNING id", (room_id, g.user["id"]))
            gone = cur.fetchone()
        if gone:
            socketio.emit("closed", {}, to=f"room:{room_id}")
            with lock:
                live.pop(room_id, None)
            flash("Room deleted.", "ok")
        return redirect(url_for("rooms_page"))

    @app.post("/rooms/<int:room_id>/leave")
    @login_required
    def leave_room_page(room_id):
        with db.cursor() as cur:
            cur.execute("DELETE FROM room_members WHERE room_id=%s AND user_id=%s", (room_id, g.user["id"]))
        _kick(room_id, g.user["id"], "You left this room.")
        flash("You left the room.", "ok")
        return redirect(url_for("rooms_page"))

    @app.post("/rooms/<int:room_id>/members/<int:user_id>/remove")
    @login_required
    def remove_member(room_id, user_id):
        with db.cursor() as cur:
            cur.execute("DELETE FROM room_members WHERE room_id=%s AND user_id=%s AND user_id<>%s AND EXISTS "
                        "(SELECT 1 FROM rooms WHERE id=%s AND owner_id=%s) RETURNING user_id",
                        (room_id, user_id, g.user["id"], room_id, g.user["id"]))
            gone = cur.fetchone()
        if gone:
            _kick(room_id, user_id, "The owner removed you from this room.")
            flash("Removed. Make a new invite link too, or they can use the old one to come back.", "ok")
        else:
            flash("Only the owner can remove other people.", "err")
        return redirect(url_for("room_page", room_id=room_id))

    @app.post("/rooms/<int:room_id>/newlink")
    @login_required
    def rotate_invite(room_id):
        with db.cursor() as cur:
            cur.execute("UPDATE rooms SET code=%s WHERE id=%s AND owner_id=%s RETURNING id",
                        (secrets.token_urlsafe(9), room_id, g.user["id"]))
            ok = cur.fetchone()
        flash("New invite link created. The old one no longer works." if ok else "Only the owner can do that.",
              "ok" if ok else "err")
        return redirect(url_for("room_page", room_id=room_id))

    @app.route("/join/<code>", methods=["GET", "POST"])
    @login_required
    def join_page(code):
        with db.cursor() as cur:
            cur.execute("SELECT r.id, r.name, r.owner_id, " + db.name_sql("u") + " AS owner FROM rooms r "
                        "JOIN users u ON u.id=r.owner_id WHERE r.code=%s", (code,))
            room = cur.fetchone()
        if not room:
            return render_template("join.html", room=None), 404
        if request.method == "POST" or has_access(room["id"], g.user["id"]):
            with db.cursor() as cur:
                cur.execute("INSERT INTO room_members (room_id, user_id) VALUES (%s,%s) ON CONFLICT DO NOTHING",
                            (room["id"], g.user["id"]))
            return redirect(url_for("room_page", room_id=room["id"]))
        return render_template("join.html", room=room)

    # ------------------------------------------------------------ live events
    @socketio.on("connect")
    def on_connect():
        uid = session.get("uid")
        if not uid:
            return False
        with db.cursor() as cur:
            cur.execute("SELECT username, " + db.name_sql("users") + " AS name, avatar_ver FROM users WHERE id=%s AND email_verified", (uid,))
            row = cur.fetchone()
        if not row:
            return False
        with lock:
            if sum(1 for c in conns.values() if c["uid"] == uid) >= MAX_SOCKETS_PER_USER:
                return False
            conns[request.sid] = {"uid": uid, "username": row["username"], "name": row["name"], "avatar": avatar_url(uid, row["avatar_ver"]), "room": None}

    @socketio.on("disconnect")
    def on_disconnect(*_):
        sid = request.sid
        _drop(sid)
        with lock:
            conns.pop(sid, None)

    def current():
        with lock:
            info = conns.get(request.sid)
            return (info, info["room"]) if info and info["room"] is not None else (info, None)

    @socketio.on("join")
    def on_join(data):
        sid = request.sid
        info = conns.get(sid)
        try:
            rid = int((data or {}).get("room"))
        except (TypeError, ValueError):
            return
        if not info or not has_access(rid, info["uid"]):
            emit("fatal", {"error": "You do not have access to this room."})
            return
        _drop(sid)
        with lock:
            room = live.setdefault(rid, {"people": {}, "yt": _new_yt()})
            if len(room["people"]) >= MAX_LIVE:
                emit("fatal", {"error": f"This room is full ({MAX_LIVE} people at once)."})
                return
            peers = [{"sid": s, "uid": p["uid"], "username": p["username"], "name": p["name"], "avatar": p["avatar"],
                      "media": p["media"]}
                     for s, p in room["people"].items()]
            room["people"][sid] = {"uid": info["uid"], "username": info["username"], "name": info["name"],
                                   "avatar": info["avatar"], "media": {}}
            info["room"] = rid
            snapshot = _yt_snapshot(room["yt"])
        join_room(f"room:{rid}")
        emit("joined", {"sid": sid, "peers": peers, "yt": snapshot})
        emit("peer_joined", {"sid": sid, "uid": info["uid"], "username": info["username"], "name": info["name"],
                         "avatar": info["avatar"], "media": {}},
             to=f"room:{rid}", include_self=False)

    @socketio.on("chat")
    def on_chat(data):
        info, rid = current()
        if rid is None:
            return
        text = str((data or {}).get("text", "")).strip()[:1000]
        if not text:
            return
        if not _chat_rate.hit(info["uid"]):
            emit("notice", {"error": "Slow down a little."})
            return
        with db.cursor() as cur:
            cur.execute("INSERT INTO room_messages (room_id, user_id, content) VALUES (%s,%s,%s) "
                        "RETURNING id, created_at", (rid, info["uid"], text))
            row = cur.fetchone()
        emit("chat", {"id": row["id"], "uid": info["uid"], "name": info["name"], "avatar": info["avatar"], "text": text,
                      "at": row["created_at"].isoformat()}, to=f"room:{rid}")

    @socketio.on("rtc")
    def on_rtc(data):
        info, rid = current()
        if rid is None or not isinstance(data, dict):
            return
        target, payload = data.get("to"), data.get("data")
        if not isinstance(target, str) or not isinstance(payload, dict):
            return
        with lock:
            other = conns.get(target)
            if not other or other["room"] != rid or target == request.sid:
                return
        if len(json.dumps(payload)) > 40000:
            return
        emit("rtc", {"from": request.sid, "data": payload}, to=target)

    @socketio.on("media")
    def on_media(data):
        info, rid = current()
        if rid is None or not isinstance(data, dict):
            return
        streams = data.get("streams") if isinstance(data.get("streams"), dict) else {}
        media = {
            "mic": bool(data.get("mic")), "cam": bool(data.get("cam")), "screen": bool(data.get("screen")),
            "streams": {k: str(streams.get(k))[:80] for k in ("cam", "screen") if streams.get(k)},
        }
        with lock:
            person = live.get(rid, {}).get("people", {}).get(request.sid)
            if person is None:
                return
            person["media"] = media
        emit("peer_media", {"sid": request.sid, "media": media}, to=f"room:{rid}", include_self=False)

    @socketio.on("yt")
    def on_yt(data):
        info, rid = current()
        if rid is None or not isinstance(data, dict):
            return
        if not _yt_rate.hit(request.sid):
            return
        action = data.get("action")
        with lock:
            room = live.get(rid)
            if room is None:
                return
            yt = room["yt"]
            now = time.time()
            if action == "load":
                vid = parse_youtube(data.get("url"))
                if not vid:
                    emit("notice", {"error": "That does not look like a YouTube link."})
                    return
                yt.update(video=vid, playing=True, pos=0.0, at=now, by=info["name"])
            elif action == "clear":
                yt.update(_new_yt())
            elif action in ("play", "pause", "seek") and yt["video"]:
                pos = _float(data.get("time"))
                if action == "play":
                    yt.update(playing=True, pos=pos, at=now, by=info["name"])
                elif action == "pause":
                    yt.update(playing=False, pos=pos, at=now, by=info["name"])
                else:
                    yt.update(pos=pos, at=now, by=info["name"])
            else:
                return
            snapshot = _yt_snapshot(yt)
        emit("yt", snapshot, to=f"room:{rid}", include_self=(action in ("load", "clear")))