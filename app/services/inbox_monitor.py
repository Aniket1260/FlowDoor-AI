from __future__ import annotations

import logging
from dataclasses import dataclass, field
from typing import Any, Dict, List, Optional

from app.config import Settings, get_settings
from app.db.client import BaseRepository, compute_next_followup_at, get_repository
from app.services.gmail_composio import ComposioGmailService
from app.services.llm import LLMService

logger = logging.getLogger(__name__)

# Status mapping from LLM classification -> outreach_threads.status
CLASSIFICATION_TO_STATUS = {
    "interview": "interview",
    "positive": "replied",
    "referral": "replied",
    "reply": "replied",
    "bounce": "bounced",
    "rejection": "closed",
    "ooo": "sent",  # Keep active, just snooze next_followup_at by 7 days
}


@dataclass
class InboxSyncResult:
    checked: int = 0
    updated: List[str] = field(default_factory=list)
    alerts_sent: int = 0


class InboxMonitor:
    """Polls Composio Gmail for replies, bounces, OOO, and interview signals."""

    def __init__(
        self,
        settings: Optional[Settings] = None,
        repo: Optional[BaseRepository] = None,
        gmail: Optional[ComposioGmailService] = None,
        llm: Optional[LLMService] = None,
    ) -> None:
        self.settings = settings or get_settings()
        self.repo = repo or get_repository(self.settings)
        self.gmail = gmail or ComposioGmailService(self.settings)
        self.llm = llm or LLMService(self.settings)

    def _extract_latest_reply(self, messages: List[Dict[str, Any]], last_msg_id: Optional[str]) -> Optional[Dict[str, Any]]:
        if len(messages) <= 1:
            return None
        latest = messages[-1]
        msg_id = str(latest.get("messageId") or latest.get("id") or "")
        if msg_id and last_msg_id and msg_id == last_msg_id:
            return None
        return latest

    async def sync_once(
        self, messenger: Any = None, target_chat: Optional[str] = None
    ) -> InboxSyncResult:
        result = InboxSyncResult()
        sent_threads = self.repo.list_threads(status="sent", limit=100)

        for thread in sent_threads:
            gmail_tid = thread.get("gmail_thread_id")
            if not gmail_tid:
                continue

            result.checked += 1
            messages = self.gmail.fetch_thread_messages(gmail_tid)
            latest = self._extract_latest_reply(messages, thread.get("last_message_id"))
            if not latest:
                continue

            msg_id = str(latest.get("messageId") or latest.get("id") or "")
            subject = str(latest.get("subject") or thread.get("subject") or "")
            body = str(
                latest.get("messageText")
                or latest.get("snippet")
                or latest.get("body")
                or ""
            )

            # Fast deterministic bounce detection before spending an LLM call
            low_blob = f"{subject} {body}".lower()
            if any(
                k in low_blob
                for k in (
                    "delivery status notification",
                    "address not found",
                    "mail delivery subsystem",
                    "undeliverable",
                )
            ):
                label = "bounce"
            elif self.settings.llm_configured:
                label = await self.llm.classify_reply(subject, body)
            else:
                label = "reply"

            new_status = CLASSIFICATION_TO_STATUS.get(label, "replied")
            updates: Dict[str, Any] = {
                "status": new_status,
                "last_message_id": msg_id or thread.get("last_message_id"),
            }
            if label == "ooo":
                updates["next_followup_at"] = compute_next_followup_at(7)
            else:
                updates["next_followup_at"] = None

            self.repo.update_thread(thread["id"], updates)
            kind = "bounce" if label == "bounce" else ("ooo" if label == "ooo" else "reply")
            self.repo.log_email(
                thread_id=thread["id"],
                direction="inbound",
                kind=kind,
                subject=subject,
                body_preview=body,
                classification=label,
                gmail_message_id=msg_id or None,
            )
            result.updated.append(f"{thread['company_name']}: {label}")

            if messenger and target_chat and label in ("interview", "positive", "referral", "reply", "bounce"):
                header = (
                    f"[{label.upper()}] {thread['company_name']} — {thread['role_title']}\n"
                    f"From: {thread['recipient_email']}\n"
                    f"Subject: {subject}\n\n"
                    f"{body[:350]}"
                )
                if label == "bounce":
                    header += "\n\n(Auto follow-ups stopped.)"
                else:
                    header += "\n\n(Auto follow-ups stopped — reply manually or approve your next step!)"
                await messenger.send_text(target_chat, header)
                result.alerts_sent += 1

        return result
