"""Sending email over plain SMTP, so any provider works (Brevo, Zoho, Resend, Gmail...).

With no SMTP_HOST set, development prints the message to the log instead, so sign-up still
works locally; production refuses, because a code nobody receives locks people out.
"""

from __future__ import annotations

import logging
import smtplib
import ssl
from email.message import EmailMessage

from app.core.config import get_settings

log = logging.getLogger("synchela.mail")


class MailNotConfigured(RuntimeError):
    pass


def configured() -> bool:
    return bool(get_settings().smtp_host)


def send(to: str, subject: str, text: str, html: str | None = None) -> None:
    s = get_settings()
    if not s.smtp_host:
        if s.is_production:
            raise MailNotConfigured("Email isn't set up on the server yet.")
        log.warning("SMTP not configured; would send to %s: %s\n%s", to, subject, text)
        return

    msg = EmailMessage()
    msg["From"] = s.mail_from or s.smtp_user
    msg["To"] = to
    msg["Subject"] = subject
    msg.set_content(text)
    if html:
        msg.add_alternative(html, subtype="html")

    context = ssl.create_default_context()
    if s.smtp_port == 465:
        with smtplib.SMTP_SSL(s.smtp_host, s.smtp_port, context=context, timeout=15) as smtp:
            if s.smtp_user:
                smtp.login(s.smtp_user, s.smtp_password)
            smtp.send_message(msg)
    else:
        with smtplib.SMTP(s.smtp_host, s.smtp_port, timeout=15) as smtp:
            smtp.starttls(context=context)
            if s.smtp_user:
                smtp.login(s.smtp_user, s.smtp_password)
            smtp.send_message(msg)
