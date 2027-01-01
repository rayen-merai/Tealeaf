"""Send e-mail through any SMTP server (Gmail, Outlook, Brevo, Mailgun...).

Without SMTP_HOST nothing is sent: the message is written to the server log instead
(`docker compose logs web`), so you can still test sign-up on your own PC.
"""
import logging
import os
import smtplib
import ssl
import threading
from email.message import EmailMessage

log = logging.getLogger("fernly.mail")


def configured():
    return bool(os.getenv("SMTP_HOST", "").strip())


def _deliver(msg):
    host = os.getenv("SMTP_HOST").strip()
    port = int(os.getenv("SMTP_PORT", "587") or 587)
    mode = os.getenv("SMTP_SECURITY", "starttls").lower()  # starttls | ssl | none
    user, password = os.getenv("SMTP_USER", ""), os.getenv("SMTP_PASSWORD", "")
    try:
        ctx = ssl.create_default_context()
        if mode == "ssl":
            server = smtplib.SMTP_SSL(host, port, timeout=20, context=ctx)
        else:
            server = smtplib.SMTP(host, port, timeout=20)
        with server:
            if mode == "starttls":
                server.starttls(context=ctx)
            if user:
                server.login(user, password)
            server.send_message(msg)
        log.info("Mail sent to %s", msg["To"])
    except Exception:
        log.exception("Could not send mail to %s", msg["To"])


def send_mail(to, subject, body):
    """Queue a plain-text mail. Returns True when SMTP is configured, False when it was only logged."""
    if not configured():
        log.warning("SMTP is not configured, so this mail was NOT sent. To: %s | %s\n%s", to, subject, body)
        return False
    msg = EmailMessage()
    msg["To"] = to
    msg["Subject"] = subject
    msg["From"] = os.getenv("SMTP_FROM") or os.getenv("SMTP_USER") or "no-reply@localhost"
    msg.set_content(body)
    threading.Thread(target=_deliver, args=(msg,), daemon=True).start()
    return True
