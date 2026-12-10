"""Transactional mail: Microsoft Graph app authentication or TLS SMTP."""
import base64
import os
import ssl
import smtplib
from email.message import EmailMessage
from urllib.parse import quote
import httpx
from auth.email_templates import brand_email, plain_text


def send_email(to_email: str, subject: str, html: str, *, attachments: list[tuple[str, bytes]] | None = None) -> None:
    attachments = attachments or []
    if sum(len(data) for _, data in attachments) > 2_000_000:
        raise ValueError("Email attachments exceed the safe size limit")
    html = brand_email(subject, html)
    provider = os.getenv("MAIL_PROVIDER", "smtp")
    sender = os.getenv("MAIL_FROM") or os.getenv("SMTP_USER")
    if not sender:
        raise RuntimeError("MAIL_FROM is required")
    if provider == "microsoft_graph":
        tenant = os.getenv("MS_TENANT_ID")
        client_id = os.getenv("MS_CLIENT_ID")
        client_secret = os.getenv("MS_CLIENT_SECRET")
        if not all((tenant, client_id, client_secret)):
            raise RuntimeError("Microsoft Graph mail credentials are incomplete")
        with httpx.Client(timeout=10) as client:
            token = client.post(f"https://login.microsoftonline.com/{quote(tenant, safe='')}/oauth2/v2.0/token", data={
                "client_id": client_id, "client_secret": client_secret,
                "scope": "https://graph.microsoft.com/.default", "grant_type": "client_credentials",
            })
            if token.status_code != 200:
                raise RuntimeError(f"Microsoft mail authentication failed ({token.status_code})")
            response = client.post(f"https://graph.microsoft.com/v1.0/users/{quote(sender, safe='')}/sendMail",
                headers={"Authorization": f"Bearer {token.json()['access_token']}"}, json={"message": {
                    "subject": subject, "body": {"contentType": "HTML", "content": html},
                    "toRecipients": [{"emailAddress": {"address": to_email}}],
                    "attachments": [{"@odata.type": "#microsoft.graph.fileAttachment", "name": name, "contentType": "application/pdf", "contentBytes": base64.b64encode(data).decode("ascii")} for name, data in attachments],
                }})
            if response.status_code != 202:
                raise RuntimeError(f"Microsoft mail submission failed ({response.status_code})")
        return
    if provider != "smtp":
        raise RuntimeError("Unsupported MAIL_PROVIDER")
    host, user, password = (os.getenv(k) for k in ("SMTP_HOST", "SMTP_USER", "SMTP_PASS"))
    if not all((host, user, password)):
        raise RuntimeError("SMTP credentials are incomplete")
    msg = EmailMessage()
    msg["From"], msg["To"], msg["Subject"] = sender, to_email, subject
    msg.set_content(plain_text(html))
    msg.add_alternative(html, subtype="html")
    for name, data in attachments:
        msg.add_attachment(data, maintype="application", subtype="pdf", filename=name)
    port = int(os.getenv("SMTP_PORT", "587"))
    transport = smtplib.SMTP_SSL if port == 465 else smtplib.SMTP
    with transport(host, port, timeout=10) as server:
        if port != 465:
            server.ehlo()
            server.starttls(context=ssl.create_default_context())
        server.login(user, password)
        server.send_message(msg)
