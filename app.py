import json
import logging
import os
import secrets
import threading
import uuid
from concurrent.futures import ThreadPoolExecutor
from datetime import timedelta
from urllib.parse import urlparse

from flask import (Flask, abort, flash, g, jsonify, redirect, render_template, request, send_file,
                   session, url_for)
from psycopg2.extras import Json
from werkzeug.middleware.proxy_fix import ProxyFix
from werkzeug.utils import secure_filename

import auth
import db
import documents
import pomodoro
import profiles
import rag
import rooms
import stats
from common import clamp, login_required, safe_next, user_tz

log = logging.getLogger("fernly")
logging.basicConfig(level=logging.INFO)

def _secret_key():
    """The cookie-signing key. Never run with a known default: if .env has none, make one and keep it in the data volume."""
    key = os.getenv("SECRET_KEY", "").strip()
    if key and not key.startswith(("change-this", "change-me", "dev-only")):
        return key
    path = os.path.join(os.getenv("UPLOAD_DIR", "/data/uploads"), ".secret_key")
    try:
        with open(path) as f:
            return f.read().strip()
    except OSError:
        pass
    key = secrets.token_hex(32)
    try:
        os.makedirs(os.path.dirname(path), exist_ok=True)
        with open(os.open(path, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600), "w") as f:
            f.write(key)
        logging.getLogger("fernly").warning("SECRET_KEY is not set in .env: made a private one and kept it in %s", path)
    except OSError:
        logging.getLogger("fernly").warning("SECRET_KEY is not set in .env and could not be saved: logins reset on restart")
    return key


app = Flask(__name__)
app.config.update(
    SECRET_KEY=_secret_key(),
    MAX_CONTENT_LENGTH=int(os.getenv("MAX_UPLOAD_MB", "40")) * 1024 * 1024,
    SESSION_COOKIE_HTTPONLY=True,
    SESSION_COOKIE_SAMESITE="Lax",
    SESSION_COOKIE_SECURE=os.getenv("PUBLIC_URL", "").startswith("https://"),
    PERMANENT_SESSION_LIFETIME=timedelta(days=30),
)
if os.getenv("BEHIND_PROXY") == "1":  # a tunnel (cloudflared, ngrok) or reverse proxy terminates HTTPS in front of us
    app.wsgi_app = ProxyFix(app.wsgi_app, x_for=1, x_proto=1, x_host=1)
UPLOAD_DIR = os.getenv("UPLOAD_DIR", "/data/uploads")
APP_NAME = os.getenv("APP_NAME", "Tealeaf")
BG_PRESETS = {  # key -> label (the scenery is CSS, see style.css)
    "garden": "Moonlit garden", "dusk": "Dusk", "dawn": "Dawn", "meadow": "Meadow", "night": "Deep night",
    "mushroom": "Mushroom Hollow", "firefly": "Firefly Glen", "lavender": "Lavender Dream",
    "pond": "Moonlit Pond",
}
MAX_OWN_BACKGROUNDS = 6
MAX_DOCUMENTS = 60
MAX_FILES_PER_UPLOAD = 10
_workers = ThreadPoolExecutor(max_workers=2)   # reading + indexing documents: at most two at a time, the rest wait their turn
_busy_lock = threading.Lock()
_chat_busy = set()                              # user ids with an answer being written
MAX_BACKGROUND_BYTES = 6 * 1024 * 1024

db.init_db()


# ------------------------------------------------------------------ helpers
@app.template_filter("mmss")
def mmss(seconds):
    s = max(0, int(round(seconds)))
    return f"{s // 60:02d}:{s % 60:02d}"


@app.template_filter("dur")
def dur(seconds):
    s = int(seconds)
    if s < 60:
        return f"{s} s"
    m = s // 60
    return f"{m} min" if m < 60 else f"{m // 60} h {m % 60:02d} min"


@app.template_filter("size")
def size(n):
    n = float(n)
    for unit in ("B", "KB", "MB", "GB"):
        if n < 1024 or unit == "GB":
            return f"{n:.0f} {unit}" if unit == "B" else f"{n:.1f} {unit}"
        n /= 1024


# ------------------------------------------------------------------ auth plumbing
@app.before_request
def load_user():
    if request.endpoint == "static":
        return
    g.user = None
    if request.method == "POST":  # block cross-site form posts
        origin = request.headers.get("Origin")
        if origin and urlparse(origin).netloc != request.host:
            abort(403)
    uid = session.get("uid")
    if uid:
        with db.cursor() as cur:
            cur.execute("SELECT id, username, display_name, bio, avatar_ver, email, email_verified, daily_goal, notes, "
                        "background, COALESCE(NULLIF(display_name, ''), username) AS shown_name "
                        "FROM users WHERE id=%s", (uid,))
            g.user = cur.fetchone()
        if g.user is None or not g.user["email_verified"]:
            g.user = None
            session.clear()


@app.context_processor
def inject_sidebar():
    def side():
        if not g.user:
            return None
        with db.cursor() as cur:
            return stats.sidebar(cur, g.user["id"], user_tz(), g.user["daily_goal"])

    return {"side": side}


@app.errorhandler(413)
def too_large(_e):
    flash("That upload is too big.", "err")
    return redirect(url_for("documents_page"))


auth.init(app)
profiles.init(app)
rooms.init(app)
socketio = rooms.socketio


@app.context_processor
def inject_theme():
    bg = (g.user["background"] if g.get("user") else None) or "garden"
    own = bg.split(":", 1)[1] if bg.startswith("own:") and bg[4:].isdigit() else None
    return {"app_name": APP_NAME, "bg_class": "own" if own else (bg if bg in BG_PRESETS else "garden"), "bg_own": own}


@app.after_request
def security_headers(resp):
    resp.headers.setdefault("X-Frame-Options", "SAMEORIGIN")                # nobody else may frame our pages (click-jacking)
    resp.headers.setdefault("Content-Security-Policy", "frame-ancestors 'self'")
    resp.headers.setdefault("X-Content-Type-Options", "nosniff")
    resp.headers.setdefault("Referrer-Policy", "same-origin")
    return resp


@app.get("/healthz")
def healthz():
    return "ok"


# ------------------------------------------------------------------ focus (tasks + pomodoro)
@app.get("/")
def home():
    return redirect(url_for("focus"))


@app.get("/focus")
@login_required
def focus():
    with db.cursor() as cur:
        pomodoro.settle(cur, g.user["id"])
        tasks = pomodoro.list_tasks(cur, g.user["id"])
    active = next((t for t in tasks if t["phase"] != "idle"), None)
    return render_template(
        "focus.html",
        todo=[t for t in tasks if not t["done"]],
        finished=[t for t in tasks if t["done"]],
        active=active,
    )


@app.post("/tasks")
@login_required
def create_task():
    title = request.form.get("title", "").strip()[:200]
    if not title:
        flash("Give the task a name.", "err")
        return redirect(url_for("focus"))
    with db.cursor() as cur:
        cur.execute(
            "INSERT INTO pomodoro_tasks (user_id, title, sessions_total, focus_min, break_min) "
            "VALUES (%s,%s,%s,%s,%s)",
            (
                g.user["id"],
                title,
                clamp(request.form.get("sessions"), 4, 1, 12),
                clamp(request.form.get("focus_min"), 25, 1, 180),
                clamp(request.form.get("break_min"), 5, 1, 60),
            ),
        )
    return redirect(url_for("focus"))


@app.post("/tasks/<int:task_id>/<action>")
@login_required
def task_action(task_id, action):
    if action not in {"start", "stop", "reset", "delete"}:
        abort(404)
    uid = g.user["id"]
    with db.cursor() as cur:
        if action == "start":
            problem = pomodoro.start(cur, uid, task_id)
            if problem:
                flash(problem, "err")
        elif action == "stop":
            pomodoro.stop(cur, uid, task_id)
        elif action == "reset":
            pomodoro.reset(cur, uid, task_id)
        else:
            cur.execute("DELETE FROM pomodoro_tasks WHERE id=%s AND user_id=%s", (task_id, uid))
    return redirect(url_for("focus"))


# ------------------------------------------------------------------ history
@app.get("/history")
@login_required
def history():
    tz = user_tz()
    with db.cursor() as cur:
        pomodoro.settle(cur, g.user["id"])
        overview = stats.history_overview(cur, g.user["id"], tz)
        view = "month" if request.args.get("view") == "month" else "week"
        if view == "week":
            garden = stats.week_view(cur, g.user["id"], tz, request.args.get("w"), g.user["daily_goal"])
        else:
            garden = stats.month_view(cur, g.user["id"], tz, request.args.get("m"))
        rows = stats.history_rows(cur, g.user["id"], tz)
    days = []
    for r in rows:
        d = r["e"].date()
        if not days or days[-1]["date"] != d:
            days.append({"date": d, "rows": []})
        days[-1]["rows"].append(r)
    return render_template("history.html", o=overview, days=days, view=view, garden=garden)


# ------------------------------------------------------------------ sidebar widgets
@app.post("/settings/goal")
@login_required
def set_goal():
    with db.cursor() as cur:
        cur.execute(
            "UPDATE users SET daily_goal=%s WHERE id=%s",
            (clamp(request.form.get("goal"), 4, 1, 24), g.user["id"]),
        )
    return redirect(safe_next(request.form.get("back")))


@app.post("/api/notes")
@login_required
def save_notes():
    data = request.get_json(silent=True) or {}
    with db.cursor() as cur:
        cur.execute("UPDATE users SET notes=%s WHERE id=%s", (str(data.get("notes", ""))[:5000], g.user["id"]))
    return jsonify(ok=True)


# ------------------------------------------------------------------ documents
def _process_document(doc_id, user_id, path, filename):
    """Runs in a background thread: extract text, index it, update the status."""
    status, error, n_pages, n_chunks = "ready", None, 0, 0
    try:
        pages, kind = documents.extract_pages(path, filename)
        n_pages = len(pages)
        n_chunks = rag.index_document(user_id, doc_id, filename, pages,
                                      remove_repeats=kind in documents.SEPARATE_PAGES)
        if n_chunks == 0:
            status, error = "failed", "No readable text was found in this file."
        else:
            with db.cursor() as cur:  # keep a readable copy for the viewer window
                cur.execute("UPDATE documents SET content=%s WHERE id=%s", (Json(pages), doc_id))
    except documents.DocumentError as e:
        status, error = "failed", str(e)
    except Exception as e:
        log.exception("Indexing failed for document %s", doc_id)
        status, error = "failed", f"Indexing failed: {e.__class__.__name__}: {e}"
    with db.cursor() as cur:
        cur.execute(
            "UPDATE documents SET status=%s, error=%s, n_pages=%s, n_chunks=%s WHERE id=%s",
            (status, error, n_pages, n_chunks, doc_id),
        )


@app.get("/documents")
@login_required
def documents_page():
    with db.cursor() as cur:
        cur.execute(
            "SELECT *, (uploaded_at AT TIME ZONE %s) AS up FROM documents WHERE user_id=%s ORDER BY id DESC",
            (user_tz(), g.user["id"]),
        )
        docs = cur.fetchall()
    return render_template("documents.html", docs=docs, busy=any(d["status"] == "processing" for d in docs))


@app.post("/documents/upload")
@login_required
def upload_documents():
    files = [f for f in request.files.getlist("files") if f and f.filename]
    if not files:
        flash("Choose at least one file.", "err")
        return redirect(url_for("documents_page"))
    if len(files) > MAX_FILES_PER_UPLOAD:
        flash(f"Please add at most {MAX_FILES_PER_UPLOAD} files at a time.", "err")
        return redirect(url_for("documents_page"))
    with db.cursor() as cur:
        cur.execute("SELECT count(*) AS n FROM documents WHERE user_id=%s", (g.user["id"],))
        have = cur.fetchone()["n"]
    if have + len(files) > MAX_DOCUMENTS:
        flash(f"You can keep {MAX_DOCUMENTS} documents. Delete some first.", "err")
        return redirect(url_for("documents_page"))
    folder = os.path.join(UPLOAD_DIR, str(g.user["id"]))
    os.makedirs(folder, exist_ok=True)
    for f in files:
        name = f.filename.replace("\\", "/").split("/")[-1][:200]
        stored = os.path.join(folder, f"{uuid.uuid4().hex}-{secure_filename(name) or 'file'}")
        f.save(stored)
        with db.cursor() as cur:
            cur.execute(
                "INSERT INTO documents (user_id, filename, stored_path, size_bytes) VALUES (%s,%s,%s,%s) RETURNING id",
                (g.user["id"], name, stored, os.path.getsize(stored)),
            )
            doc_id = cur.fetchone()["id"]
        _workers.submit(_process_document, doc_id, g.user["id"], stored, name)
    flash(f"{len(files)} file(s) received. Reading them now.", "ok")
    return redirect(url_for("documents_page"))


@app.get("/documents/<int:doc_id>/download")
@login_required
def download_document(doc_id):
    with db.cursor() as cur:
        cur.execute("SELECT filename, stored_path FROM documents WHERE id=%s AND user_id=%s", (doc_id, g.user["id"]))
        doc = cur.fetchone()
    if not doc or not os.path.exists(doc["stored_path"]):
        abort(404)
    return send_file(doc["stored_path"], as_attachment=True, download_name=doc["filename"])


@app.post("/documents/<int:doc_id>/delete")
@login_required
def delete_document(doc_id):
    with db.cursor() as cur:
        cur.execute("DELETE FROM documents WHERE id=%s AND user_id=%s RETURNING stored_path", (doc_id, g.user["id"]))
        row = cur.fetchone()
    if row:
        try:
            rag.delete_document(doc_id)
        except Exception:
            log.exception("Could not remove chunks of document %s", doc_id)
        try:
            os.remove(row["stored_path"])
        except OSError:
            pass
    return redirect(url_for("documents_page"))


@app.get("/documents/<int:doc_id>/content")
@login_required
def document_content(doc_id):
    with db.cursor() as cur:
        cur.execute("SELECT filename, stored_path, status, content FROM documents WHERE id=%s AND user_id=%s",
                    (doc_id, g.user["id"]))
        doc = cur.fetchone()
    if not doc:
        abort(404)
    if doc["status"] != "ready":
        return jsonify(error="This document is not ready to read."), 409
    pages = doc["content"]
    if pages is None:  # indexed before the viewer existed: read it again once and keep the result
        try:
            pages, _ = documents.extract_pages(doc["stored_path"], doc["filename"])
        except (documents.DocumentError, OSError) as e:
            return jsonify(error=f"Could not open this file: {e}"), 422
        with db.cursor() as cur:
            cur.execute("UPDATE documents SET content=%s WHERE id=%s", (Json(pages), doc_id))
    ext = os.path.splitext(doc["filename"])[1].lower().lstrip(".")
    budget, out, truncated = 600_000, [], False
    for n, text in enumerate(pages, start=1):
        if budget <= 0:
            truncated = True
            break
        out.append({"n": n, "text": text[:budget]})
        budget -= len(text)
    unit = {"pdf": "Page", "pptx": "Slide", "xlsx": "Sheet", "xlsm": "Sheet"}.get(ext, "Part")
    is_pdf = ext == "pdf" and os.path.exists(doc["stored_path"])
    return jsonify(filename=doc["filename"], unit=unit, pages=out, truncated=truncated,
                   original=url_for("original_document", doc_id=doc_id) if is_pdf else None)


@app.get("/documents/<int:doc_id>/original")
@login_required
def original_document(doc_id):
    """PDF shown in the viewer exactly as uploaded. Only real PDFs are ever served inline."""
    with db.cursor() as cur:
        cur.execute("SELECT filename, stored_path FROM documents WHERE id=%s AND user_id=%s", (doc_id, g.user["id"]))
        doc = cur.fetchone()
    if not doc or not os.path.exists(doc["stored_path"]):
        abort(404)
    with open(doc["stored_path"], "rb") as f:
        if f.read(5) != b"%PDF-":
            abort(404)
    resp = send_file(doc["stored_path"], mimetype="application/pdf", as_attachment=False, download_name=doc["filename"])
    resp.headers["X-Content-Type-Options"] = "nosniff"
    return resp


# ------------------------------------------------------------------ settings (scenery + account)
def _image_mime(head):
    if head.startswith(b"\x89PNG\r\n\x1a\n"):
        return "image/png", ".png"
    if head.startswith(b"\xff\xd8\xff"):
        return "image/jpeg", ".jpg"
    if head[:4] == b"RIFF" and head[8:12] == b"WEBP":
        return "image/webp", ".webp"
    if head[:4] == b"GIF8":
        return "image/gif", ".gif"
    return None, None


@app.get("/settings")
@login_required
def settings_page():
    with db.cursor() as cur:
        cur.execute("SELECT id FROM backgrounds WHERE user_id=%s ORDER BY id", (g.user["id"],))
        own = cur.fetchall()
        cur.execute("SELECT google_sub IS NOT NULL AS google, discord_id IS NOT NULL AS discord, "
                    "password_hash IS NOT NULL AS has_password FROM users WHERE id=%s", (g.user["id"],))
        linked = cur.fetchone()
    return render_template("settings.html", presets=BG_PRESETS, own=own, linked=linked,
                           max_own=MAX_OWN_BACKGROUNDS)


@app.post("/settings/background")
@login_required
def set_background():
    choice = request.form.get("choice", "")
    if choice.startswith("own:") and choice[4:].isdigit():
        with db.cursor() as cur:
            cur.execute("SELECT 1 FROM backgrounds WHERE id=%s AND user_id=%s", (int(choice[4:]), g.user["id"]))
            if not cur.fetchone():
                abort(404)
    elif choice not in BG_PRESETS:
        abort(400)
    with db.cursor() as cur:
        cur.execute("UPDATE users SET background=%s WHERE id=%s", (choice, g.user["id"]))
    return redirect(url_for("settings_page"))


@app.post("/settings/background/upload")
@login_required
def upload_background():
    f = request.files.get("image")
    if not f or not f.filename:
        flash("Choose a picture first.", "err")
        return redirect(url_for("settings_page"))
    head = f.stream.read(16)
    f.stream.seek(0)
    mime, ext = _image_mime(head)
    if not mime:
        flash("Only PNG, JPG, WebP or GIF pictures can be used.", "err")
        return redirect(url_for("settings_page"))
    with db.cursor() as cur:
        cur.execute("SELECT count(*) AS n FROM backgrounds WHERE user_id=%s", (g.user["id"],))
        if cur.fetchone()["n"] >= MAX_OWN_BACKGROUNDS:
            flash(f"You can keep {MAX_OWN_BACKGROUNDS} pictures. Delete one first.", "err")
            return redirect(url_for("settings_page"))
    folder = os.path.join(UPLOAD_DIR, str(g.user["id"]), "backgrounds")
    os.makedirs(folder, exist_ok=True)
    stored = os.path.join(folder, uuid.uuid4().hex + ext)
    f.save(stored)
    if os.path.getsize(stored) > MAX_BACKGROUND_BYTES:
        os.remove(stored)
        flash("That picture is bigger than 6 MB. Pick a smaller one.", "err")
        return redirect(url_for("settings_page"))
    with db.cursor() as cur:
        cur.execute("INSERT INTO backgrounds (user_id, stored_path, mime) VALUES (%s,%s,%s) RETURNING id",
                    (g.user["id"], stored, mime))
        bid = cur.fetchone()["id"]
        cur.execute("UPDATE users SET background=%s WHERE id=%s", (f"own:{bid}", g.user["id"]))
    flash("Background added.", "ok")
    return redirect(url_for("settings_page"))


@app.post("/settings/background/<int:bg_id>/delete")
@login_required
def delete_background(bg_id):
    with db.cursor() as cur:
        cur.execute("DELETE FROM backgrounds WHERE id=%s AND user_id=%s RETURNING stored_path", (bg_id, g.user["id"]))
        row = cur.fetchone()
        if row:
            cur.execute("UPDATE users SET background='garden' WHERE id=%s AND background=%s",
                        (g.user["id"], f"own:{bg_id}"))
    if row:
        try:
            os.remove(row["stored_path"])
        except OSError:
            pass
    return redirect(url_for("settings_page"))


@app.get("/backgrounds/<int:bg_id>")
@login_required
def background_image(bg_id):
    with db.cursor() as cur:
        cur.execute("SELECT stored_path, mime FROM backgrounds WHERE id=%s AND user_id=%s", (bg_id, g.user["id"]))
        row = cur.fetchone()
    if not row or not os.path.exists(row["stored_path"]):
        abort(404)
    resp = send_file(row["stored_path"], mimetype=row["mime"], max_age=3600)
    resp.headers["X-Content-Type-Options"] = "nosniff"
    return resp


# ------------------------------------------------------------------ assistant (RAG chat)
@app.get("/assistant")
@login_required
def assistant():
    with db.cursor() as cur:
        cur.execute(
            "SELECT role, content, sources FROM (SELECT * FROM chat_messages WHERE user_id=%s "
            "ORDER BY id DESC LIMIT 200) t ORDER BY id",
            (g.user["id"],),
        )
        messages = cur.fetchall()
        cur.execute("SELECT count(*) AS n FROM documents WHERE user_id=%s AND status='ready'", (g.user["id"],))
        n_ready = cur.fetchone()["n"]
    return render_template("assistant.html", messages=messages, n_ready=n_ready)


@app.post("/api/chat")
@login_required
def chat():
    payload = request.get_json(silent=True) or {}
    question = str(payload.get("message", "")).strip()[:2000]
    use_documents = payload.get("use_documents") is True
    if not question:
        return jsonify(error="Write a question first."), 400
    uid = g.user["id"]
    with db.cursor() as cur:
        cur.execute(
            "SELECT role, content FROM (SELECT * FROM chat_messages WHERE user_id=%s ORDER BY id DESC LIMIT %s) t "
            "ORDER BY id",
            (uid, rag.HISTORY_MESSAGES),
        )
        history = cur.fetchall()
    with _busy_lock:
        if uid in _chat_busy:
            return jsonify(error="Wait for the previous answer first."), 429
        _chat_busy.add(uid)
    try:
        text, chunks = rag.answer(uid, question, history, use_documents=use_documents)
    except rag.LLMUnavailable as e:
        return jsonify(error=f"{e} Start Ollama and check that the model '{rag.MODEL}' is installed."), 503
    except Exception as e:
        log.exception("Chat failed")
        return jsonify(error=f"Something went wrong: {e.__class__.__name__}: {e}"), 500
    finally:
        with _busy_lock:
            _chat_busy.discard(uid)
    sources = [
        {"source": c["source"], "page": c["page"], "match": round(max(0.0, min(1.0, 1 - c["distance"])), 2),
         "text": c["text"][:300] + ("..." if len(c["text"]) > 300 else "")}
        for c in chunks
    ]
    with db.cursor() as cur:
        cur.execute("INSERT INTO chat_messages (user_id, role, content) VALUES (%s,'user',%s)", (uid, question))
        cur.execute(
            "INSERT INTO chat_messages (user_id, role, content, sources) VALUES (%s,'assistant',%s,%s)",
            (uid, text, json.dumps(sources)),
        )
    return jsonify(answer=text, sources=sources)


@app.post("/assistant/clear")
@login_required
def clear_chat():
    with db.cursor() as cur:
        cur.execute("DELETE FROM chat_messages WHERE user_id=%s", (g.user["id"],))
    return redirect(url_for("assistant"))


if __name__ == "__main__":
    socketio.run(app, host="0.0.0.0", port=5000, allow_unsafe_werkzeug=True)