from __future__ import annotations

import asyncio
from datetime import datetime, timedelta, timezone
from typing import Any, Dict, List

from app.config import Settings
from app.db.client import InMemoryRepository
from app.services.followup_worker import FollowUpWorker
from app.services.gmail_composio import ComposioGmailService, SendEmailResult
from app.services.llm import LLMService, _extract_json_object


class FakeGmailFollowup(ComposioGmailService):
    def __init__(self, replied_threads: set[str] | None = None) -> None:
        self.replied_threads = replied_threads or set()
        self.sent: List[Dict[str, Any]] = []

    def has_thread_reply(self, gmail_thread_id: str) -> bool:
        return gmail_thread_id in self.replied_threads

    def send_email(
        self,
        recipient_email: str,
        subject: str,
        body: str,
        attach_resume: bool = True,
        thread_id: str | None = None,
    ) -> SendEmailResult:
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
            gmail_thread_id=thread_id,
            gmail_message_id=f"gm_fu_{len(self.sent)}",
        )


class FakeLLM(LLMService):
    async def complete(
        self,
        system_prompt: str,
        user_prompt: str,
        temperature: float = 0.4,
        max_tokens: int = 600,
    ) -> str:
        return "Quick polite follow-up — still excited about the role!"


def test_extract_json_object_handles_fences():
    raw = 'Here you go:\n```json\n{"subject": "Hello", "body": "World"}\n```'
    parsed = _extract_json_object(raw)
    assert parsed["subject"] == "Hello"
    assert parsed["body"] == "World"


def test_followup_worker_sends_due_and_cancels_replied():
    cfg = Settings(
        llm_provider="openai_compat",
        llm_api_key="test-key",
        daily_followup_cap=10,
        followup_delay_days="3,7,12",
        dry_run=True,
    )
    repo = InMemoryRepository()
    gmail = FakeGmailFollowup(replied_threads={"gt_replied"})
    llm = FakeLLM(cfg)
    worker = FollowUpWorker(settings=cfg, repo=repo, gmail=gmail, llm=llm)

    past = (datetime.now(timezone.utc) - timedelta(hours=2)).isoformat()
    future = (datetime.now(timezone.utc) + timedelta(days=2)).isoformat()

    c1 = repo.create_contact(email="a@startup.io")
    t_due = repo.create_thread(
        contact_id=c1["id"],
        company_name="StartupA",
        role_title="Backend Engineer",
        recipient_email="a@startup.io",
        subject="Backend role",
        initial_draft_body="Hi team",
        status="sent",
    )
    repo.update_thread(
        t_due["id"],
        {"gmail_thread_id": "gt_due", "next_followup_at": past, "followup_count": 0},
    )

    c2 = repo.create_contact(email="b@bigco.com")
    t_replied = repo.create_thread(
        contact_id=c2["id"],
        company_name="BigCo",
        role_title="SRE",
        recipient_email="b@bigco.com",
        subject="SRE referral",
        initial_draft_body="Hi there",
        status="sent",
    )
    repo.update_thread(
        t_replied["id"],
        {"gmail_thread_id": "gt_replied", "next_followup_at": past, "followup_count": 0},
    )

    c3 = repo.create_contact(email="c@later.io")
    t_later = repo.create_thread(
        contact_id=c3["id"],
        company_name="LaterCo",
        role_title="SDE",
        recipient_email="c@later.io",
        subject="SDE",
        initial_draft_body="Hi",
        status="sent",
    )
    repo.update_thread(
        t_later["id"],
        {"gmail_thread_id": "gt_later", "next_followup_at": future, "followup_count": 0},
    )

    result = asyncio.run(worker.run_once(ignore_window=True))
    assert result.sent == ["StartupA (#1)"]
    assert result.cancelled_replied == ["BigCo"]
    assert len(gmail.sent) == 1
    assert gmail.sent[0]["attach_resume"] is False
    assert repo.get_thread(t_due["id"])["followup_count"] == 1
    assert repo.get_thread(t_replied["id"])["status"] == "replied"
    assert repo.get_thread(t_replied["id"])["next_followup_at"] is None
    assert repo.get_thread(t_later["id"])["followup_count"] == 0
    assert repo.get_daily_usage()["followups_sent"] == 1
