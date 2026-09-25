"""Outbound email notifier — generic, config-driven, no business identity.

Backends:
- ``smtp``: production (config-driven host/credentials)
- ``file``: dev/demo — writes each email to ``outbox_dir`` so local testing
  can verify content without an SMTP server
- ``none``: disabled; all sends are no-ops

The notifier never raises: an email outage must not break the API surface.
"""

from __future__ import annotations

import asyncio
import smtplib
from email.message import EmailMessage
from pathlib import Path


class EmailNotifier:
    def __init__(self, config) -> None:
        self.config = config

    async def send(self, to: str, subject: str, body: str) -> bool:
        """Send a plain-text email. Returns True on success, never raises."""
        if not self.config.enabled:
            return False
        try:
            if self.config.backend == "file":
                return await asyncio.to_thread(self._send_file, to, subject, body)
            if self.config.backend == "smtp":
                return await asyncio.to_thread(self._send_smtp, to, subject, body)
            return False
        except Exception:
            return False

    def _send_file(self, to: str, subject: str, body: str) -> bool:
        outbox = Path(self.config.outbox_dir)
        outbox.mkdir(parents=True, exist_ok=True)
        safe = to.replace("@", "_at_").replace("/", "_")
        path = outbox / f"{safe}-{subject.replace(' ', '-').lower()}.txt"
        reply_to = f"Reply-To: {self.config.reply_to}\n" if self.config.reply_to else ""
        path.write_text(f"To: {to}\n{reply_to}Subject: {subject}\n\n{body}\n", encoding="utf-8")
        return True

    def _build_message(self, to: str, subject: str, body: str) -> EmailMessage:
        message = EmailMessage()
        message["To"] = to
        message["From"] = self.config.from_addr
        message["Subject"] = subject
        if self.config.reply_to:
            message["Reply-To"] = self.config.reply_to
        message.set_content(body)
        return message

    def _send_smtp(self, to: str, subject: str, body: str) -> bool:
        if not self.config.host or not self.config.from_addr:
            return False
        message = self._build_message(to, subject, body)
        with smtplib.SMTP(self.config.host, self.config.port) as server:
            server.starttls()
            if self.config.username and self.config.password:
                server.login(self.config.username, self.config.password)
            server.send_message(message)
        return True
