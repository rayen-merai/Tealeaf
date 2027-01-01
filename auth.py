"""Accounts: e-mail + password (with e-mail verification), Google and Discord."""
import logging
import hashlib
import os
import re

import psycopg2
from authlib.integrations.base_client.errors import OAuthError
from authlib.integrations.flask_client import OAuth
from flask import abort, flash, g, redirect, render_template, request, session, url_for
from itsdangerous import BadSignature, SignatureExpired, URLSafeTimedSerializer
from werkzeug.security import check_password_hash, generate_password_hash

import db
import mailer
from common import RateLimiter, external_url, safe_next

log = logging.getLogger("fernly.auth")

USERNAME_RE = re.compile(r"^[A-Za-z0-9_.-]{3,30}$")
EMAIL_RE = re.compile(r"^[^@\s]{1,64}@[^@\s]{1,190}\.[^@\s.]{2,}$")
VERIFY_MAX_AGE = 48 * 3600
PROVIDER_COLUMN = {"google": "google_sub", "discord": "discord_id"}  # fixed names: never user input
PROVIDER_LABEL = {"google": "Google", "discord": "Discord"}

_login_fails = RateLimiter(8, 600)   # wrong passwords per (ip, who)
_mail_sends = RateLimiter(6, 600)    # verification mails per ip

oauth = OAuth()
providers = {}


def _serializer():
    from flask import current_app
    return URLSafeTimedSerializer(current_app.config["SECRET_KEY"], salt="fernly-verify-email")


def _fingerprint(pw_hash):
    return hashlib.sha256((pw_hash or "").encode()).hexdigest()[:16]


def make_token(uid, email, pw_hash):
    """The token is tied to the password stored right now: if someone re-registers the same e-mail with another
    password, every older link stops working."""
    return _serializer().dumps({"u": uid, "e": email.lower(), "p": _fingerprint(pw_hash)})


def read_token(token):
    return _serializer().loads(token, max_age=VERIFY_MAX_AGE)


def send_verification(uid, email, username):
    """Mail the confirmation link. Returns the link only when it should be shown on screen (dev switch)."""
    with db.cursor() as cur:
        cur.execute("SELECT password_hash FROM users WHERE id=%s", (uid,))
        row = cur.fetchone()
    link = external_url(url_for("verify_email", token=make_token(uid, email, row["password_hash"] if row else None)))
    mailer.send_mail(
        email,
        f"Confirm your e-mail for {os.getenv('APP_NAME', 'Tealeaf')}",
        f"Hello {username},\n\nOpen this link to confirm your e-mail address and activate your account "
        f"(valid for 48 hours):\n\n{link}\n\nIf you did not create an account, ignore this message.\n",
    )
    if not mailer.configured() and os.getenv("DEV_SHOW_VERIFY_LINK") == "1":
        return link
    return None


def start_session(uid):
    session.clear()
    session.permanent = True
    session["uid"] = uid


def _unique_username(base):
    base = re.sub(r"[^A-Za-z0-9_.-]", "", (base or "").replace(" ", "")).lower()[:24]
    if len(base) < 3:
        base = (base + "garden")[:24]
    name, n = base, 1
    with db.cursor() as cur:
        while True:
            cur.execute("SELECT 1 FROM users WHERE username=%s", (name,))
            if not cur.fetchone():
                return name
            n += 1
            name = f"{base[:24]}{n}"


def link_or_create_oauth_user(provider, identity):
    """identity: {sub, email, email_verified, name}. Returns (user_id, error_message)."""
    col = PROVIDER_COLUMN[provider]
    sub = str(identity.get("sub") or "")
    email = (identity.get("email") or "").strip().lower()
    if not sub:
        return None, "The provider did not send an account id."
    with db.cursor() as cur:
        cur.execute(f"SELECT id FROM users WHERE {col}=%s", (sub,))
        row = cur.fetchone()
        if row:
            return row["id"], None
        if not email or not identity.get("email_verified"):
            return None, (f"{PROVIDER_LABEL[provider]} did not give us a verified e-mail address. "
                          "Verify it there, or sign up with e-mail instead.")
        cur.execute(f"SELECT id, email_verified, {col} AS linked FROM users WHERE lower(email)=%s", (email,))
        existing = cur.fetchone()
        if existing and existing["linked"] and existing["linked"] != sub:
            return None, f"This e-mail is already linked to a different {PROVIDER_LABEL[provider]} account."
        if existing:
            # The provider proved ownership of this address. If the account was never verified, someone else
            # may have registered it with a password they know: drop that password.
            if existing["email_verified"]:
                cur.execute(f"UPDATE users SET {col}=%s WHERE id=%s", (sub, existing["id"]))
            else:
                cur.execute(f"UPDATE users SET {col}=%s, email_verified=TRUE, password_hash=NULL WHERE id=%s",
                            (sub, existing["id"]))
            return existing["id"], None
    username = _unique_username(identity.get("name") or email.split("@")[0])
    try:
        with db.cursor() as cur:
            cur.execute(
                f"INSERT INTO users (username, display_name, email, email_verified, {col}) "
                f"VALUES (%s,%s,%s,TRUE,%s) RETURNING id",
                (username, (identity.get("name") or "").strip()[:40] or None, email, sub),
            )
            return cur.fetchone()["id"], None
    except psycopg2.errors.UniqueViolation:
        return None, "That account could not be created. Please try again."


def _fetch_identity(provider):
    """Finish the OAuth dance and return {sub, email, email_verified, name}. Replaced in tests."""
    client = providers[provider]
    token = client.authorize_access_token()
    if provider == "google":
        info = token.get("userinfo") or client.userinfo(token=token)
        return {"sub": info.get("sub"), "email": info.get("email"), "email_verified": bool(info.get("email_verified")),
                "name": info.get("name") or (info.get("email") or "").split("@")[0]}
    data = client.get("users/@me", token=token).json()
    return {"sub": data.get("id"), "email": data.get("email"), "email_verified": bool(data.get("verified")),
            "name": data.get("global_name") or data.get("username")}


def init(app):
    oauth.init_app(app)
    gid, gsecret = os.getenv("GOOGLE_CLIENT_ID"), os.getenv("GOOGLE_CLIENT_SECRET")
    if gid and gsecret:
        providers["google"] = oauth.register(
            "google", client_id=gid, client_secret=gsecret,
            server_metadata_url="https://accounts.google.com/.well-known/openid-configuration",
            client_kwargs={"scope": "openid email profile"},
        )
    did, dsecret = os.getenv("DISCORD_CLIENT_ID"), os.getenv("DISCORD_CLIENT_SECRET")
    if did and dsecret:
        providers["discord"] = oauth.register(
            "discord", client_id=did, client_secret=dsecret,
            access_token_url="https://discord.com/api/oauth2/token",
            authorize_url="https://discord.com/api/oauth2/authorize",
            api_base_url="https://discord.com/api/",
            client_kwargs={"scope": "identify email", "token_endpoint_auth_method": "client_secret_post"},
        )

    @app.context_processor
    def inject_providers():
        # every button is shown; one that is not set up yet explains how to switch it on when clicked
        return {"oauth_providers": [(k, PROVIDER_LABEL[k]) for k in PROVIDER_LABEL]}

    # ------------------------------------------------------------ register + verify
    @app.route("/register", methods=["GET", "POST"])
    def register():
        if g.user:
            return redirect(url_for("focus"))
        if request.method == "POST":
            email = request.form.get("email", "").strip().lower()
            username = request.form.get("username", "").strip().lower()
            password = request.form.get("password", "")
            if not EMAIL_RE.match(email) or len(email) > 254:
                flash("Please enter a valid e-mail address.", "err")
            elif not USERNAME_RE.match(username):
                flash("Username: 3-30 characters, letters, numbers, . _ - only.", "err")
            elif len(password) < 8:
                flash("Password must have at least 8 characters.", "err")
            elif password != request.form.get("confirm", ""):
                flash("The two passwords do not match.", "err")
            elif not _mail_sends.hit(request.remote_addr):
                flash("Too many sign-up attempts. Try again in a few minutes.", "err")
            else:
                with db.cursor() as cur:
                    cur.execute("SELECT id, username, email_verified FROM users WHERE lower(email)=%s", (email,))
                    by_email = cur.fetchone()
                    cur.execute("SELECT 1 FROM users WHERE username=%s", (username,))
                    name_taken = cur.fetchone() is not None
                if by_email:
                    # Same answer as a fresh sign-up, so nobody can probe which e-mails have accounts.
                    if by_email["email_verified"]:
                        mailer.send_mail(email, f"You already have a {os.getenv('APP_NAME', 'Tealeaf')} account",
                                         f"Hello {by_email['username']},\n\nSomeone (hopefully you) tried to create an account "
                                         f"with this address, but you already have one. Just log in with your username "
                                         f"({by_email['username']}) or this e-mail.\n")
                    else:
                        # Still unconfirmed: the newest sign-up wins, so whoever typed this address first
                        # (maybe not its owner) can never keep a password that works after confirmation.
                        with db.cursor() as cur:
                            cur.execute("UPDATE users SET password_hash=%s, username=CASE WHEN %s THEN username ELSE %s END "
                                        "WHERE id=%s AND NOT email_verified",
                                        (generate_password_hash(password), name_taken, username, by_email["id"]))
                        send_verification(by_email["id"], email, username if not name_taken else by_email["username"])
                    session["pending_email"] = email
                    return redirect(url_for("check_email"))
                if name_taken:
                    flash("That username is already taken.", "err")
                else:
                    try:
                        with db.cursor() as cur:
                            cur.execute(
                                "INSERT INTO users (username, email, password_hash) VALUES (%s,%s,%s) RETURNING id",
                                (username, email, generate_password_hash(password)),
                            )
                            uid = cur.fetchone()["id"]
                    except psycopg2.errors.UniqueViolation:
                        flash("That username is already taken.", "err")
                    else:
                        link = send_verification(uid, email, username)
                        session.clear()
                        session["pending_email"] = email
                        if link:
                            flash(f"Development mode (no SMTP configured): {link}", "ok")
                        return redirect(url_for("check_email"))
        return render_template("register.html")

    @app.get("/register/check")
    def check_email():
        return render_template("check_email.html", email=session.get("pending_email"),
                               smtp=mailer.configured())

    @app.post("/register/resend")
    def resend_verification():
        email = session.get("pending_email")
        if email and _mail_sends.hit(request.remote_addr):
            with db.cursor() as cur:
                cur.execute("SELECT id, username FROM users WHERE lower(email)=%s AND NOT email_verified", (email,))
                row = cur.fetchone()
            if row:
                link = send_verification(row["id"], email, row["username"])
                if link:
                    flash(f"Development mode (no SMTP configured): {link}", "ok")
            flash("If that address is waiting for confirmation, a new link is on its way.", "ok")
        elif email:
            flash("Please wait a few minutes before asking for another e-mail.", "err")
        return redirect(url_for("check_email"))

    @app.get("/verify/<token>")
    def verify_email(token):
        try:
            data = read_token(token)
        except SignatureExpired:
            flash("That link has expired. Sign up again or ask for a new one.", "err")
            return redirect(url_for("login"))
        except BadSignature:
            flash("That confirmation link is not valid.", "err")
            return redirect(url_for("login"))
        with db.cursor() as cur:
            cur.execute("SELECT password_hash FROM users WHERE id=%s AND lower(email)=%s",
                        (data.get("u"), data.get("e")))
            row = cur.fetchone()
            ok = None
            if row and data.get("p") == _fingerprint(row["password_hash"]):
                cur.execute("UPDATE users SET email_verified=TRUE WHERE id=%s RETURNING id", (data.get("u"),))
                ok = cur.fetchone()
        if not ok:
            flash("That confirmation link is not valid any more.", "err")
        else:
            session.pop("pending_email", None)
            flash("E-mail confirmed. You can log in now.", "ok")
        return redirect(url_for("login"))

    # ------------------------------------------------------------ login / logout
    @app.route("/login", methods=["GET", "POST"])
    def login():
        if g.user:
            return redirect(url_for("focus"))
        if request.method == "POST":
            who = request.form.get("identifier", "").strip().lower()
            key = (request.remote_addr, who)
            if _login_fails.full(key):
                flash("Too many attempts. Try again in a few minutes.", "err")
            else:
                with db.cursor() as cur:
                    cur.execute(
                        "SELECT id, password_hash, email, email_verified FROM users "
                        "WHERE username=%s OR lower(email)=%s", (who, who))
                    row = cur.fetchone()
                if row and row["password_hash"] and check_password_hash(row["password_hash"], request.form.get("password", "")):
                    if not row["email_verified"]:
                        session.clear()
                        session["pending_email"] = row["email"]
                        flash("Please confirm your e-mail first. We sent you a link.", "err")
                        return redirect(url_for("check_email"))
                    _login_fails.clear(key)
                    start_session(row["id"])
                    return redirect(safe_next(request.args.get("next")))
                _login_fails.add(key)
                flash("Wrong username, e-mail or password.", "err")
        return render_template("login.html")

    @app.post("/logout")
    def logout():
        session.clear()
        return redirect(url_for("login"))

    # ------------------------------------------------------------ Google / Discord
    def callback_url(provider):
        return external_url(url_for("oauth_callback", provider=provider))

    @app.get("/auth/<provider>")
    def oauth_start(provider):
        if provider not in PROVIDER_LABEL:
            abort(404)
        client = providers.get(provider)
        if client is None:
            flash(f"{PROVIDER_LABEL[provider]} sign-in is not switched on yet. Whoever runs this site must add "
                  f"{provider.upper()}_CLIENT_ID and {provider.upper()}_CLIENT_SECRET to the .env file (the README "
                  f"explains how). Until then, use e-mail.", "err")
            return redirect(url_for("login"))
        session["oauth_next"] = safe_next(request.args.get("next"))
        return client.authorize_redirect(callback_url(provider))

    @app.get("/auth/<provider>/callback")
    def oauth_callback(provider):
        if provider not in providers:
            abort(404)
        try:
            identity = _fetch_identity(provider)
        except OAuthError as e:
            log.warning("OAuth %s failed: %s", provider, e)
            flash(f"{PROVIDER_LABEL[provider]} sign-in was cancelled or failed.", "err")
            return redirect(url_for("login"))
        except Exception:
            log.exception("OAuth %s failed", provider)
            flash(f"Could not reach {PROVIDER_LABEL[provider]}. Try again.", "err")
            return redirect(url_for("login"))
        uid, error = link_or_create_oauth_user(provider, identity)
        if error:
            flash(error, "err")
            return redirect(url_for("login"))
        target = safe_next(session.get("oauth_next"))
        start_session(uid)
        return redirect(target)
