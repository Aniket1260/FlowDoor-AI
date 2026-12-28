from __future__ import annotations

import asyncio
from typing import Any, Dict, List

from app.agent.commands import WhatsAppCommandHandler
from app.api.telegram_webhook import process_telegram_update
from app.config import Settings
from app.db.client import InMemoryRepository
from app.services.gmail_composio import ComposioGmailService, SendEmailResult


class FakeTelegram:
    def __init__(self) -> None:
        self.texts: List[Dict[str, str]] = []
        self.previews: List[Dict[str, Any]] = []
        self.answers: List[Dict[str, str]] = []

    async def send_text(self, to_phone: str, text: str) -> Dict[str, Any]:
        self.texts.append({"chat_id": to_phone, "text": text})
        return {"ok": True}

    async def send_draft_preview(self, **kwargs) -> Dict[str, Any]:
        self.previews.append(kwargs)
        return {"ok": True}

    async def answer_callback_query(
        self, callback_query_id: str, text: str = ""
    ) -> Dict[str, Any]:
        self.answers.append({"id": callback_query_id, "text": text})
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
        self.sent.append({"to": recipient_email, "subject": subject, "body": body})
        return SendEmailResult(ok=True, gmail_thread_id="gt_tg_1", gmail_message_id="gm_tg_1")


def test_telegram_inline_button_and_commands():
    cfg = Settings(
        messaging_channel="telegram",
        telegram_allowed_chat_id="123456789",
        daily_first_email_cap=5,
        followup_delay_days="3,7,12",
        dry_run=True,
    )
    repo = InMemoryRepository()
    tg = FakeTelegram()
    gmail = FakeGmail()
    handler = WhatsAppCommandHandler(settings=cfg, repo=repo, whatsapp=tg, gmail=gmail)

    contact = repo.create_contact(email="hr@zepto.com", full_name="Priya")
    thread = repo.create_thread(
        contact_id=contact["id"],
        company_name="Zepto",
        role_title="Backend Engineer",
        recipient_email="hr@zepto.com",
        subject="Backend Engineer referral",
        initial_draft_body="Hi Priya, interested in the role!",
        status="pending_approval",
    )

    async def run():
        # Unauthorized chat is ignored
        unauth = await process_telegram_update(
            {"message": {"chat": {"id": 999999}, "text": "slots"}},
            settings=cfg,
            telegram=tg,
            handler=handler,
        )
        assert unauth is None

        # /start replies with chat_id + commands
        start_reply = await process_telegram_update(
            {"message": {"chat": {"id": 123456789}, "text": "/start"}},
            settings=cfg,
            telegram=tg,
            handler=handler,
        )
        assert "123456789" in start_reply

        # Tapping inline Send button sends Gmail and answers callback
        send_reply = await process_telegram_update(
            {
                "callback_query": {
                    "id": "cb_1",
                    "data": f"send:{thread['id']}",
                    "message": {"chat": {"id": 123456789}},
                }
            },
            settings=cfg,
            telegram=tg,
            handler=handler,
        )
        assert "Zepto" in send_reply
        assert len(gmail.sent) == 1
        assert repo.get_thread(thread["id"])["status"] == "sent"
        assert len(tg.answers) == 1

        # Tapping Send a second time on the same card must NOT send again
        dup_reply = await process_telegram_update(
            {
                "callback_query": {
                    "id": "cb_2",
                    "data": f"send:{thread['id']}",
                    "message": {"chat": {"id": 123456789}},
                }
            },
            settings=cfg,
            telegram=tg,
            handler=handler,
        )
        assert "already marked as" in dup_reply
        assert len(gmail.sent) == 1

        # Even a brand new draft with the SAME email must be blocked from sending twice
        t2 = repo.create_thread(
            contact_id=contact["id"],
            company_name="Zepto",
            role_title="Platform Engineer",
            recipient_email="hr@zepto.com",
            subject="Another role",
            initial_draft_body="Hi again",
            status="pending_approval",
        )
        dup_email_reply = await process_telegram_update(
            {
                "callback_query": {
                    "id": "cb_3",
                    "data": f"send:{t2['id']}",
                    "message": {"chat": {"id": 123456789}},
                }
            },
            settings=cfg,
            telegram=tg,
            handler=handler,
        )
        assert "already contacted" in dup_email_reply.lower()
        assert len(gmail.sent) == 1

    asyncio.run(run())
