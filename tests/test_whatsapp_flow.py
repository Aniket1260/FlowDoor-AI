from __future__ import annotations

import asyncio
from typing import Any, Dict, List

from fastapi.testclient import TestClient

from app.agent.commands import WhatsAppCommandHandler
from app.config import Settings
from app.db.client import InMemoryRepository, reset_repository
from app.main import app
from app.services.gmail_composio import ComposioGmailService, SendEmailResult


class FakeWhatsApp:
    def __init__(self) -> None:
        self.texts: List[Dict[str, str]] = []
        self.previews: List[Dict[str, Any]] = []

    async def send_text(self, to_phone: str, text: str) -> Dict[str, Any]:
        self.texts.append({"to": to_phone, "text": text})
        return {"ok": True}

    async def send_draft_preview(self, **kwargs) -> Dict[str, Any]:
        self.previews.append(kwargs)
        return {"ok": True}


class FakeGmail(ComposioGmailService):
    def __init__(self) -> None:
        self.sent: List[Dict[str, Any]] = []

    def send_email(
        self,
        recipient_email: str,
        subject: str,
        body: str,
        attach_resume: bool = True,
        thread_id: str | None = None,
    ) -> SendEmailResult:
        idx = len(self.sent) + 1
        self.sent.append(
            {
                "to": recipient_email,
                "subject": subject,
                "body": body,
                "attach_resume": attach_resume,
                "thread_id": thread_id,
            }
        )
        return SendEmailResult(
            ok=True,
            gmail_thread_id=f"gt_{idx}",
            gmail_message_id=f"gm_{idx}",
            dry_run=False,
        )


def _make_handler(daily_cap: int = 2):
    cfg = Settings(
        dry_run=True,
        daily_first_email_cap=daily_cap,
        followup_delay_days="3,7,12",
        whatsapp_verify_token="test_verify_token",
    )
    repo = InMemoryRepository()
    wa = FakeWhatsApp()
    gmail = FakeGmail()
    handler = WhatsAppCommandHandler(settings=cfg, repo=repo, whatsapp=wa, gmail=gmail)
    return cfg, repo, wa, gmail, handler


def _seed_thread(repo: InMemoryRepository, company: str, email: str) -> Dict[str, Any]:
    contact = repo.create_contact(email=email, full_name="Hiring Lead")
    return repo.create_thread(
        contact_id=contact["id"],
        company_name=company,
        role_title="Software Engineer",
        recipient_email=email,
        subject=f"Role at {company}",
        initial_draft_body=f"Hi team at {company}, would love to connect.",
        status="pending_approval",
    )


def test_webhook_verify_and_health():
    reset_repository(InMemoryRepository())
    client = TestClient(app)
    r = client.get("/health")
    assert r.status_code == 200
    assert r.json()["status"] == "ok"

    bad = client.get(
        "/webhooks/whatsapp",
        params={"hub.mode": "subscribe", "hub.verify_token": "wrong", "hub.challenge": "123"},
    )
    assert bad.status_code == 403


def test_send_edit_skip_and_send_all_cap():
    _, repo, wa, gmail, handler = _make_handler(daily_cap=2)
    t1 = _seed_thread(repo, "PhonePe", "a@phonepe.com")
    t2 = _seed_thread(repo, "Zepto", "b@zepto.com")
    t3 = _seed_thread(repo, "Swiggy", "c@swiggy.com")
    t4 = _seed_thread(repo, "Masters India", "d@masters.com")

    async def run():
        # Edit flow on t1
        await handler.handle_button("911111111111", f"edit:{t1['id']}")
        assert repo.get_thread(t1["id"])["status"] == "editing"
        await handler.handle_text("911111111111", "Updated custom pitch for PhonePe.")
        assert repo.get_thread(t1["id"])["initial_draft_body"] == "Updated custom pitch for PhonePe."
        assert repo.get_thread(t1["id"])["status"] == "pending_approval"
        assert len(wa.previews) == 1

        # Skip t2
        await handler.handle_button("911111111111", f"skip:{t2['id']}")
        assert repo.get_thread(t2["id"])["status"] == "skipped"

        # Hold Masters India
        await handler.handle_text("911111111111", "hold Masters India")
        assert repo.get_thread(t4["id"])["status"] == "held"

        # Send all: should send t1 and t3 (cap=2) and keep t4 held
        reply = await handler.handle_text("911111111111", "send all")
        assert "PhonePe" in reply and "Swiggy" in reply
        assert len(gmail.sent) == 2
        assert repo.get_thread(t1["id"])["status"] == "sent"
        assert repo.get_thread(t1["id"])["next_followup_at"] is not None
        assert repo.get_thread(t3["id"])["status"] == "sent"
        assert repo.get_thread(t4["id"])["status"] == "held"

        # Pause & resume
        await handler.handle_text("911111111111", "pause")
        assert repo.get_daily_usage()["paused"] is True
        await handler.handle_text("911111111111", "resume")
        assert repo.get_daily_usage()["paused"] is False

        # Stats & slots
        slots = await handler.handle_text("911111111111", "slots")
        assert "2/2" in slots
        stats = await handler.handle_text("911111111111", "stats")
        assert "sent: 2" in stats

    asyncio.run(run())
