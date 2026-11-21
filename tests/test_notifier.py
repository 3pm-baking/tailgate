"""Email notifier tests — file backend output and header handling."""

from __future__ import annotations

from pathlib import Path

import pytest

from tailgate.config import NotifierConfig
from tailgate.notifier import EmailNotifier


@pytest.fixture()
def outbox(tmp_path: Path) -> Path:
    return tmp_path / "outbox"


def make_notifier(outbox: Path, **overrides) -> EmailNotifier:
    data = {
        "enabled": True,
        "backend": "file",
        "outbox_dir": str(outbox),
        "from_addr": "orders@example.com",
    }
    data.update(**{k: v for k, v in overrides.items() if v is not None})
    return EmailNotifier(NotifierConfig(**data))


class TestFileBackend:
    async def test_writes_outbox_file(self, outbox: Path) -> None:
        notifier = make_notifier(outbox)
        assert await notifier.send("jane@example.com", "Your pre-order links", "body")
        files = list(outbox.glob("*.txt"))
        assert len(files) == 1
        content = files[0].read_text()
        assert "To: jane@example.com" in content
        assert "Subject: Your pre-order links" in content
        assert "body" in content

    async def test_reply_to_included_when_set(self, outbox: Path) -> None:
        notifier = make_notifier(outbox, reply_to="demo@example.com")
        await notifier.send("jane@example.com", "links", "body")
        content = next(outbox.glob("*.txt")).read_text()
        assert "Reply-To: demo@example.com" in content

    async def test_no_reply_to_when_unset(self, outbox: Path) -> None:
        notifier = make_notifier(outbox)
        await notifier.send("jane@example.com", "links", "body")
        content = next(outbox.glob("*.txt")).read_text()
        assert "Reply-To" not in content


class TestSmtpBackend:
    async def test_reply_to_header_set(self, outbox: Path) -> None:
        notifier = make_notifier(outbox, backend="smtp", reply_to="demo@example.com")
        message = notifier._build_message("jane@example.com", "links", "body")
        assert message["Reply-To"] == "demo@example.com"
        assert message["From"] == "orders@example.com"

    async def test_no_reply_to_header_when_unset(self, outbox: Path) -> None:
        notifier = make_notifier(outbox, backend="smtp")
        message = notifier._build_message("jane@example.com", "links", "body")
        assert "Reply-To" not in message

    async def test_smtp_requires_host(self, outbox: Path) -> None:
        notifier = make_notifier(outbox, backend="smtp", host=None)
        assert not await notifier.send("jane@example.com", "links", "body")


class TestDisabled:
    async def test_disabled_noop(self, outbox: Path) -> None:
        notifier = make_notifier(outbox, enabled=False)
        assert not await notifier.send("jane@example.com", "links", "body")
        assert not outbox.exists()
