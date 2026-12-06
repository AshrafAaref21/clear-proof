import asyncio
import smtplib
from email.message import EmailMessage
from typing import Protocol
from urllib.parse import urlencode

from app.core.config import get_settings


class EmailDeliveryError(Exception):
    pass


class EmailSender(Protocol):
    async def send_invitation(self, email: str, token: str) -> None: ...

    async def send_password_reset(self, email: str, token: str) -> None: ...


class SMTPEmailSender:
    async def send_invitation(self, email: str, token: str) -> None:
        await self._send(
            email, token, "Invitation to ClearProof", "/invitations/accept"
        )

    async def send_password_reset(self, email: str, token: str) -> None:
        await self._send(
            email, token, "Reset your ClearProof password", "/password-reset/confirm"
        )

    async def _send(self, recipient: str, token: str, subject: str, path: str) -> None:
        settings = get_settings()
        if settings.app_env == "prod":
            raise EmailDeliveryError("Development SMTP is not available in production")
        link = f"{settings.client_base_url.rstrip('/')}{path}#{urlencode({'token': token})}"
        message = EmailMessage()
        message["From"] = settings.email_from
        message["To"] = recipient
        message["Subject"] = subject
        message.set_content(f"Open this link to continue:\n\n{link}\n")

        def send() -> None:
            with smtplib.SMTP(
                settings.smtp_host, settings.smtp_port, timeout=5
            ) as smtp:
                smtp.send_message(message)

        try:
            await asyncio.to_thread(send)
        except (OSError, smtplib.SMTPException) as error:
            raise EmailDeliveryError("Email delivery failed") from error


def get_email_sender() -> EmailSender:
    return SMTPEmailSender()
