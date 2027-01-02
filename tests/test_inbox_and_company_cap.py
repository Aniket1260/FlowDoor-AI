from __future__ import annotations

import asyncio
from typing import Any, Dict, List

from app.config import Settings
from app.db.client import InMemoryRepository
from app.services.gmail_composio import ComposioGmailService
from app.services.inbox_monitor import InboxMonitor
from app.services.llm import LLMService


class FakeGmailInbox(ComposioGmailService):
    def __init__(self, threads: Dict[str, List[Dict[str, Any]]]) -> None:
        self.threads = threads

    def fetch_thread_messages(self, gmail_thread_id: str) -> List[Dict[str, Any]]:
        return self.threads.get(gmail_thread_id, [])


class FakeLLMClassifier(LLMService):
    async def complete(self, system_prompt, user_prompt, **kwargs):
        return "The sender requested an interview."

    async def classify_reply(self, subject: str, body: str) -> str:
        if "interview" in body.lower():
            return "interview"
        if "out of office" in body.lower():
            return "ooo"
        return "reply"


class FakeMessenger:
    def __init__(self) -> None:
        self.texts: List[str] = []

    async def send_text(self, to_phone: str, text: str) -> Dict[str, Any]:
        self.texts.append(text)
        return {"ok": True}


def test_inbox_monitor_classifies_interview_bounce_and_ooo():
    cfg = Settings(llm_provider="gemini", gemini_api_key="test-key", dry_run=True)
    repo = InMemoryRepository()
    messenger = FakeMessenger()

    c1 = repo.create_contact(email="hm@bigco.com")
    t_int = repo.create_thread(
        contact_id=c1["id"],
        company_name="BigCo",
        role_title="DevOps Engineer",
        recipient_email="hm@bigco.com",
        subject="OpenTofu contributions",
        initial_draft_body="Hi",
        status="sent",
    )
    repo.update_thread(t_int["id"], {"gmail_thread_id": "gt_int", "last_message_id": "m1"})

    c2 = repo.create_contact(email="bad@deadco.com")
    t_bnc = repo.create_thread(
        contact_id=c2["id"],
        company_name="DeadCo",
        role_title="SRE",
        recipient_email="bad@deadco.com",
        subject="SRE role",
        initial_draft_body="Hi",
        status="sent",
    )
    repo.update_thread(t_bnc["id"], {"gmail_thread_id": "gt_bnc", "last_message_id": "m2"})

    c3 = repo.create_contact(email="cto@startup.io")
    t_ooo = repo.create_thread(
        contact_id=c3["id"],
        company_name="StartupIO",
        role_title="Cloud Engineer",
        recipient_email="cto@startup.io",
        subject="Cloud role",
        initial_draft_body="Hi",
        status="sent",
    )
    repo.update_thread(t_ooo["id"], {"gmail_thread_id": "gt_ooo", "last_message_id": "m3"})

    gmail = FakeGmailInbox(
        {
            "gt_int": [
                {"id": "m1"},
                {"id": "m1_r", "subject": "Re: OpenTofu", "messageText": "Let's schedule an interview next week!"},
            ],
            "gt_bnc": [
                {"id": "m2"},
                {"id": "m2_r", "subject": "Delivery Status Notification (Failure)", "messageText": "Address not found."},
            ],
            "gt_ooo": [
                {"id": "m3"},
                {"id": "m3_r", "subject": "Auto-Reply", "messageText": "I am out of office until Monday."},
            ],
        }
    )
    monitor = InboxMonitor(settings=cfg, repo=repo, gmail=gmail, llm=FakeLLMClassifier(cfg))
    res = asyncio.run(monitor.sync_once(messenger=messenger, target_chat="1242076281"))

    assert res.checked == 3
    assert repo.get_thread(t_int["id"])["status"] == "interview"
    assert repo.get_thread(t_int["id"])["next_followup_at"] is None
    assert repo.get_thread(t_bnc["id"])["status"] == "bounced"
    assert repo.get_thread(t_bnc["id"])["next_followup_at"] is None
    assert repo.get_thread(t_ooo["id"])["status"] == "sent"
    assert repo.get_thread(t_ooo["id"])["next_followup_at"] is not None
    assert res.alerts_sent == 2  # interview + bounce alert (OOO stays quiet)
    assert "https://mail.google.com/mail/u/0/#all/gt_int" in messenger.texts[0]

    gmail.threads["gt_int"].append({"id": "m1_r2", "from": "recruiter@bigco.com", "messageText": "Recruiting will be in touch."})
    res2 = asyncio.run(monitor.sync_once(messenger=messenger, target_chat="1242076281"))
    assert "BigCo: reply" in res2.updated
    assert repo.get_thread(t_int["id"])["status"] == "interview"
    assert "recruiter@bigco.com" in messenger.texts[-1]


def test_company_count_helper():
    repo = InMemoryRepository()
    c1 = repo.create_contact(email="a@google.com")
    c2 = repo.create_contact(email="b@google.com")
    repo.create_thread(c1["id"], "Google", "DevOps", "a@google.com", "S1", "B1", status="sent")
    repo.create_thread(c2["id"], "google", "SRE", "b@google.com", "S2", "B2", status="pending_approval")
    assert repo.count_threads_for_company("Google", statuses=["sent", "pending_approval"]) == 2


def test_changed_subject_reply_in_separate_thread():
    class Gmail(FakeGmailInbox):
        def fetch_recent_inbox(self, addresses):
            return [{"messageId": "reply2", "threadId": "new_thread", "sender": "Alex <alex@example.org>",
                     "subject": "Not here anymore Re: Cloud Engineer role", "messageText": "I have stepped down."}]

    cfg = Settings(_env_file=None, dry_run=False, composio_api_key="test-key")
    repo = InMemoryRepository()
    contact = repo.create_contact(email="alex@example.org")
    thread = repo.create_thread(contact["id"], "Example", "Cloud Engineer", "alex@example.org", "Cloud Engineer role", "Hello", status="sent")
    repo.update_thread(thread["id"], {"gmail_thread_id": "original", "last_message_id": "sent1"})
    gmail = Gmail({"original": [{"id": "sent1"}]})
    messenger = FakeMessenger()
    monitor = InboxMonitor(settings=cfg, repo=repo, gmail=gmail)
    result = asyncio.run(monitor.sync_once(messenger=messenger, target_chat="1"))
    assert result.updated == ["Example: reply"]
    assert repo.get_thread(thread["id"])["next_followup_at"] is None
    assert "#all/new_thread" in messenger.texts[0]
    assert not asyncio.run(monitor.sync_once(messenger=messenger, target_chat="1")).updated
