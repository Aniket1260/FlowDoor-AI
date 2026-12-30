from __future__ import annotations

import logging
from dataclasses import dataclass, field
from datetime import datetime, timezone
from typing import List, Optional
from zoneinfo import ZoneInfo

from app.config import Settings, get_settings
from app.db.client import BaseRepository, compute_next_followup_at, get_repository
from app.services.gmail_composio import ComposioGmailService
from app.services.llm import LLMService

logger = logging.getLogger(__name__)


@dataclass
class FollowUpRunResult:
    sent: List[str] = field(default_factory=list)
    cancelled_replied: List[str] = field(default_factory=list)
    errors: List[str] = field(default_factory=list)
    skipped_reason: Optional[str] = None


class FollowUpWorker:
    """Sends zero-tap threaded follow-ups after verifying no reply has arrived."""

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

    def _in_send_window(self) -> bool:
        try:
            tz = ZoneInfo(self.settings.timezone)
        except Exception:
            tz = timezone.utc
        now_local = datetime.now(tz)
        return (
            self.settings.send_window_start_hour
            <= now_local.hour
            < self.settings.send_window_end_hour
        )

    def _is_due(self, next_followup_at: Optional[str], now_utc: datetime) -> bool:
        if not next_followup_at:
            return False
        try:
            due_dt = datetime.fromisoformat(next_followup_at.replace("Z", "+00:00"))
            if due_dt.tzinfo is None:
                due_dt = due_dt.replace(tzinfo=timezone.utc)
            return due_dt <= now_utc
        except ValueError:
            return False

    async def run_once(self, ignore_window: bool = False) -> FollowUpRunResult:
        result = FollowUpRunResult()
        usage = self.repo.get_daily_usage()

        if usage.get("paused"):
            result.skipped_reason = "paused"
            return result

        if not ignore_window and not self._in_send_window():
            result.skipped_reason = "outside_send_window"
            return result

        remaining = max(0, self.settings.daily_followup_cap - usage["followups_sent"])
        if remaining <= 0:
            result.skipped_reason = "daily_followup_cap_reached"
            return result

        now_utc = datetime.now(timezone.utc)
        delays = self.settings.followup_days_list
        sent_threads = self.repo.list_threads(status="sent", limit=100)

        for thread in sent_threads:
            if remaining <= 0:
                break
            if not self._is_due(thread.get("next_followup_at"), now_utc):
                continue

            gmail_tid = thread.get("gmail_thread_id")
            if not gmail_tid:
                continue

            # Guard: stop follow-ups automatically if recipient replied
            try:
                has_reply = self.gmail.has_thread_reply(gmail_tid)
            except Exception as exc:
                result.errors.append(f"{thread['company_name']}: inbox check failed; follow-up not sent ({exc})")
                continue
            if has_reply:
                self.repo.update_thread(
                    thread["id"],
                    {"status": "replied", "next_followup_at": None},
                )
                result.cancelled_replied.append(thread["company_name"])
                logger.info(
                    "Reply detected on %s (%s) — cancelled future follow-ups.",
                    thread["company_name"],
                    gmail_tid,
                )
                continue

            followup_num = int(thread.get("followup_count", 0)) + 1
            try:
                if self.settings.llm_configured:
                    body = await self.llm.draft_followup_email(
                        company_name=thread["company_name"],
                        role_title=thread["role_title"],
                        recipient_name=thread.get("recipient_name"),
                        initial_body=thread["initial_draft_body"],
                        followup_number=followup_num,
                    )
                else:
                    name = thread.get("recipient_name") or "there"
                    body = (
                        f"Hi {name},\n\n"
                        f"Just floating this back up in case it got buried — I'd still love to be "
                        f"considered for the {thread['role_title']} role at {thread['company_name']}.\n\n"
                        "Thanks!"
                    )
            except Exception as exc:
                logger.exception("Failed drafting follow-up for %s: %s", thread["company_name"], exc)
                result.errors.append(f"{thread['company_name']}: draft failed ({exc})")
                continue

            send_res = self.gmail.send_email(
                recipient_email=thread["recipient_email"],
                subject=f"Re: {thread['subject']}",
                body=body,
                attach_resume=False,
                thread_id=gmail_tid,
            )
            if not send_res.ok:
                result.errors.append(
                    f"{thread['company_name']}: send failed ({send_res.error})"
                )
                continue

            # Compute next scheduled follow-up or close sequence after final touch
            if followup_num < len(delays):
                next_gap = max(1, delays[followup_num] - delays[followup_num - 1])
                next_at = compute_next_followup_at(next_gap)
                next_status = "sent"
            else:
                next_at = None
                next_status = "closed"

            self.repo.update_thread(
                thread["id"],
                {
                    "status": next_status,
                    "followup_count": followup_num,
                    "next_followup_at": next_at,
                    "last_message_id": send_res.gmail_message_id,
                },
            )
            self.repo.log_email(
                thread_id=thread["id"],
                direction="outbound",
                kind="followup",
                subject=f"Re: {thread['subject']}",
                body_preview=body,
                gmail_message_id=send_res.gmail_message_id,
            )
            self.repo.increment_daily_usage(followups=1)
            remaining -= 1
            result.sent.append(f"{thread['company_name']} (#{followup_num})")

        return result
