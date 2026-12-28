from __future__ import annotations

import logging
import uuid
from datetime import date, datetime, timedelta, timezone
from typing import Any, Dict, List, Optional

from app.config import Settings, get_settings

logger = logging.getLogger(__name__)


def utc_now_iso() -> str:
    return datetime.now(timezone.utc).isoformat()


class BaseRepository:
    """Storage interface used by services and WhatsApp command handlers."""

    def upsert_opportunity(self, data: Dict[str, Any]) -> Dict[str, Any]:
        raise NotImplementedError

    def list_opportunities(
        self,
        status: Optional[str] = None,
        min_score: int = 0,
        limit: int = 50,
    ) -> List[Dict[str, Any]]:
        raise NotImplementedError

    def update_opportunity(
        self, opportunity_id: str, fields: Dict[str, Any]
    ) -> Optional[Dict[str, Any]]:
        raise NotImplementedError

    def get_contacts_for_opportunity(self, opportunity_id: str) -> List[Dict[str, Any]]:
        raise NotImplementedError

    def create_contact(
        self,
        email: str,
        opportunity_id: Optional[str] = None,
        full_name: Optional[str] = None,
        title: Optional[str] = None,
        email_source: str = "manual",
        email_confidence: int = 100,
        verified: bool = True,
    ) -> Dict[str, Any]:
        raise NotImplementedError

    def create_thread(
        self,
        contact_id: str,
        company_name: str,
        role_title: str,
        recipient_email: str,
        subject: str,
        initial_draft_body: str,
        recipient_name: Optional[str] = None,
        opportunity_id: Optional[str] = None,
        status: str = "pending_approval",
    ) -> Dict[str, Any]:
        raise NotImplementedError

    def get_thread(self, thread_id: str) -> Optional[Dict[str, Any]]:
        raise NotImplementedError

    def has_thread_for_email(
        self, recipient_email: str, statuses: Optional[List[str]] = None
    ) -> bool:
        raise NotImplementedError

    def count_threads_for_company(
        self, company_name: str, statuses: Optional[List[str]] = None
    ) -> int:
        raise NotImplementedError

    def list_threads(
        self, status: Optional[str] = None, limit: int = 20
    ) -> List[Dict[str, Any]]:
        raise NotImplementedError

    def update_thread(self, thread_id: str, fields: Dict[str, Any]) -> Optional[Dict[str, Any]]:
        raise NotImplementedError

    def delete_thread(self, thread_id: str) -> bool:
        raise NotImplementedError

    def log_email(
        self,
        thread_id: str,
        direction: str,
        kind: str,
        subject: str,
        body_preview: str,
        classification: Optional[str] = None,
        gmail_message_id: Optional[str] = None,
    ) -> Dict[str, Any]:
        raise NotImplementedError

    def get_daily_usage(self, usage_date: Optional[str] = None) -> Dict[str, Any]:
        raise NotImplementedError

    def increment_daily_usage(
        self,
        first_emails: int = 0,
        followups: int = 0,
        apollo_credits: int = 0,
        hunter_credits: int = 0,
        usage_date: Optional[str] = None,
    ) -> Dict[str, Any]:
        raise NotImplementedError

    def set_paused(self, paused: bool, usage_date: Optional[str] = None) -> Dict[str, Any]:
        raise NotImplementedError

    def set_bot_state(self, key: str, value: Optional[str]) -> None:
        raise NotImplementedError

    def get_bot_state(self, key: str) -> Optional[str]:
        raise NotImplementedError

    def get_stats(self) -> Dict[str, Any]:
        raise NotImplementedError


class InMemoryRepository(BaseRepository):
    """Lightweight local store for tests and pre-Supabase dry runs."""

    def __init__(self) -> None:
        self.opportunities: Dict[str, Dict[str, Any]] = {}
        self.opportunities_by_key: Dict[str, str] = {}
        self.contacts: Dict[str, Dict[str, Any]] = {}
        self.threads: Dict[str, Dict[str, Any]] = {}
        self.email_logs: List[Dict[str, Any]] = []
        self.daily_usage: Dict[str, Dict[str, Any]] = {}
        self.bot_state: Dict[str, Optional[str]] = {}

    def upsert_opportunity(self, data: Dict[str, Any]) -> Dict[str, Any]:
        key = data["dedupe_key"]
        if key in self.opportunities_by_key:
            return self.opportunities[self.opportunities_by_key[key]]
        oid = str(uuid.uuid4())
        row = {
            "id": oid,
            "source": data["source"],
            "company_name": data["company_name"],
            "company_size": data.get("company_size", "startup"),
            "role_title": data["role_title"],
            "location": data.get("location"),
            "job_url": data.get("job_url"),
            "post_text": data.get("post_text"),
            "dedupe_key": key,
            "match_score": int(data.get("match_score", 0)),
            "match_reason": data.get("match_reason"),
            "application_status": "saved",
            "application_updated_at": None,
            "status": data.get("status", "new"),
            "created_at": utc_now_iso(),
        }
        self.opportunities[oid] = row
        self.opportunities_by_key[key] = oid
        return row

    def list_opportunities(
        self,
        status: Optional[str] = None,
        min_score: int = 0,
        limit: int = 50,
    ) -> List[Dict[str, Any]]:
        items = list(self.opportunities.values())
        if status:
            items = [o for o in items if o["status"] == status]
        items = [o for o in items if o["match_score"] >= min_score]
        items.sort(key=lambda o: o["match_score"], reverse=True)
        return items[:limit]

    def update_opportunity(
        self, opportunity_id: str, fields: Dict[str, Any]
    ) -> Optional[Dict[str, Any]]:
        row = self.opportunities.get(opportunity_id)
        if not row:
            return None
        row.update(fields)
        return row

    def get_contacts_for_opportunity(self, opportunity_id: str) -> List[Dict[str, Any]]:
        return [c for c in self.contacts.values() if c.get("opportunity_id") == opportunity_id]

    def _today(self, usage_date: Optional[str] = None) -> str:
        return usage_date or date.today().isoformat()

    def create_contact(
        self,
        email: str,
        opportunity_id: Optional[str] = None,
        full_name: Optional[str] = None,
        title: Optional[str] = None,
        email_source: str = "manual",
        email_confidence: int = 100,
        verified: bool = True,
    ) -> Dict[str, Any]:
        cid = str(uuid.uuid4())
        row = {
            "id": cid,
            "opportunity_id": opportunity_id,
            "full_name": full_name,
            "title": title,
            "email": email,
            "email_source": email_source,
            "email_confidence": email_confidence,
            "verified": verified,
            "created_at": utc_now_iso(),
        }
        self.contacts[cid] = row
        return row

    def create_thread(
        self,
        contact_id: str,
        company_name: str,
        role_title: str,
        recipient_email: str,
        subject: str,
        initial_draft_body: str,
        recipient_name: Optional[str] = None,
        opportunity_id: Optional[str] = None,
        status: str = "pending_approval",
    ) -> Dict[str, Any]:
        tid = str(uuid.uuid4())
        now = utc_now_iso()
        row = {
            "id": tid,
            "opportunity_id": opportunity_id,
            "contact_id": contact_id,
            "company_name": company_name,
            "role_title": role_title,
            "recipient_name": recipient_name,
            "recipient_email": recipient_email,
            "subject": subject,
            "initial_draft_body": initial_draft_body,
            "gmail_thread_id": None,
            "last_message_id": None,
            "whatsapp_message_id": None,
            "status": status,
            "followup_count": 0,
            "next_followup_at": None,
            "created_at": now,
            "sent_at": None,
            "updated_at": now,
        }
        self.threads[tid] = row
        return row

    def get_thread(self, thread_id: str) -> Optional[Dict[str, Any]]:
        return self.threads.get(thread_id)

    def has_thread_for_email(
        self, recipient_email: str, statuses: Optional[List[str]] = None
    ) -> bool:
        target = recipient_email.strip().lower()
        for t in self.threads.values():
            if t["recipient_email"].strip().lower() != target:
                continue
            if statuses is None or t["status"] in statuses:
                return True
        return False

    def count_threads_for_company(
        self, company_name: str, statuses: Optional[List[str]] = None
    ) -> int:
        target = company_name.strip().lower()
        count = 0
        for t in self.threads.values():
            if t["company_name"].strip().lower() != target:
                continue
            if statuses is None or t["status"] in statuses:
                count += 1
        return count

    def list_threads(
        self, status: Optional[str] = None, limit: int = 20
    ) -> List[Dict[str, Any]]:
        items = list(self.threads.values())
        if status:
            items = [t for t in items if t["status"] == status]
        items.sort(key=lambda t: t["created_at"])
        return items[:limit]

    def update_thread(self, thread_id: str, fields: Dict[str, Any]) -> Optional[Dict[str, Any]]:
        row = self.threads.get(thread_id)
        if not row:
            return None
        row.update(fields)
        row["updated_at"] = utc_now_iso()
        return row

    def delete_thread(self, thread_id: str) -> bool:
        return self.threads.pop(thread_id, None) is not None

    def log_email(
        self,
        thread_id: str,
        direction: str,
        kind: str,
        subject: str,
        body_preview: str,
        classification: Optional[str] = None,
        gmail_message_id: Optional[str] = None,
    ) -> Dict[str, Any]:
        row = {
            "id": str(uuid.uuid4()),
            "thread_id": thread_id,
            "direction": direction,
            "kind": kind,
            "subject": subject,
            "body_preview": body_preview[:500],
            "classification": classification,
            "gmail_message_id": gmail_message_id,
            "created_at": utc_now_iso(),
        }
        self.email_logs.append(row)
        return row

    def get_daily_usage(self, usage_date: Optional[str] = None) -> Dict[str, Any]:
        key = self._today(usage_date)
        if key not in self.daily_usage:
            self.daily_usage[key] = {
                "usage_date": key,
                "first_emails_sent": 0,
                "followups_sent": 0,
                "apollo_credits_used": 0,
                "hunter_credits_used": 0,
                "paused": False,
                "updated_at": utc_now_iso(),
            }
        return self.daily_usage[key]

    def increment_daily_usage(
        self,
        first_emails: int = 0,
        followups: int = 0,
        apollo_credits: int = 0,
        hunter_credits: int = 0,
        usage_date: Optional[str] = None,
    ) -> Dict[str, Any]:
        row = self.get_daily_usage(usage_date)
        row["first_emails_sent"] += first_emails
        row["followups_sent"] += followups
        row["apollo_credits_used"] += apollo_credits
        row["hunter_credits_used"] += hunter_credits
        row["updated_at"] = utc_now_iso()
        return row

    def set_paused(self, paused: bool, usage_date: Optional[str] = None) -> Dict[str, Any]:
        row = self.get_daily_usage(usage_date)
        row["paused"] = paused
        row["updated_at"] = utc_now_iso()
        return row

    def set_bot_state(self, key: str, value: Optional[str]) -> None:
        self.bot_state[key] = value

    def get_bot_state(self, key: str) -> Optional[str]:
        return self.bot_state.get(key)

    def get_stats(self) -> Dict[str, Any]:
        counts: Dict[str, int] = {}
        for t in self.threads.values():
            counts[t["status"]] = counts.get(t["status"], 0) + 1
        return {"by_status": counts, "total_threads": len(self.threads)}


class SupabaseRepository(BaseRepository):
    """Supabase Postgres implementation for production."""

    def __init__(self, url: str, key: str) -> None:
        from supabase import create_client

        self.client = create_client(url, key)

    def _today(self, usage_date: Optional[str] = None) -> str:
        return usage_date or date.today().isoformat()

    def upsert_opportunity(self, data: Dict[str, Any]) -> Dict[str, Any]:
        payload = {
            "source": data["source"],
            "company_name": data["company_name"],
            "company_size": data.get("company_size", "startup"),
            "role_title": data["role_title"],
            "location": data.get("location"),
            "job_url": data.get("job_url"),
            "post_text": data.get("post_text"),
            "dedupe_key": data["dedupe_key"],
            "match_score": int(data.get("match_score", 0)),
            "status": data.get("status", "new"),
        }
        res = (
            self.client.table("opportunities")
            .upsert(payload, on_conflict="dedupe_key", ignore_duplicates=True)
            .execute()
        )
        if res.data:
            return res.data[0]
        existing = (
            self.client.table("opportunities")
            .select("*")
            .eq("dedupe_key", data["dedupe_key"])
            .limit(1)
            .execute()
        )
        return existing.data[0]

    def list_opportunities(
        self,
        status: Optional[str] = None,
        min_score: int = 0,
        limit: int = 50,
    ) -> List[Dict[str, Any]]:
        query = (
            self.client.table("opportunities")
            .select("*")
            .gte("match_score", min_score)
            .order("match_score", desc=True)
        )
        if status:
            query = query.eq("status", status)
        res = query.limit(limit).execute()
        return res.data or []

    def update_opportunity(
        self, opportunity_id: str, fields: Dict[str, Any]
    ) -> Optional[Dict[str, Any]]:
        res = (
            self.client.table("opportunities")
            .update(fields)
            .eq("id", opportunity_id)
            .execute()
        )
        return res.data[0] if res.data else None

    def get_contacts_for_opportunity(self, opportunity_id: str) -> List[Dict[str, Any]]:
        res = (
            self.client.table("contacts")
            .select("*")
            .eq("opportunity_id", opportunity_id)
            .execute()
        )
        return res.data or []

    def create_contact(
        self,
        email: str,
        opportunity_id: Optional[str] = None,
        full_name: Optional[str] = None,
        title: Optional[str] = None,
        email_source: str = "manual",
        email_confidence: int = 100,
        verified: bool = True,
    ) -> Dict[str, Any]:
        payload = {
            "opportunity_id": opportunity_id,
            "full_name": full_name,
            "title": title,
            "email": email,
            "email_source": email_source,
            "email_confidence": email_confidence,
            "verified": verified,
        }
        res = self.client.table("contacts").insert(payload).execute()
        return res.data[0]

    def create_thread(
        self,
        contact_id: str,
        company_name: str,
        role_title: str,
        recipient_email: str,
        subject: str,
        initial_draft_body: str,
        recipient_name: Optional[str] = None,
        opportunity_id: Optional[str] = None,
        status: str = "pending_approval",
    ) -> Dict[str, Any]:
        payload = {
            "opportunity_id": opportunity_id,
            "contact_id": contact_id,
            "company_name": company_name,
            "role_title": role_title,
            "recipient_name": recipient_name,
            "recipient_email": recipient_email,
            "subject": subject,
            "initial_draft_body": initial_draft_body,
            "status": status,
        }
        res = self.client.table("outreach_threads").insert(payload).execute()
        return res.data[0]

    def get_thread(self, thread_id: str) -> Optional[Dict[str, Any]]:
        res = (
            self.client.table("outreach_threads")
            .select("*")
            .eq("id", thread_id)
            .limit(1)
            .execute()
        )
        return res.data[0] if res.data else None

    def has_thread_for_email(
        self, recipient_email: str, statuses: Optional[List[str]] = None
    ) -> bool:
        query = (
            self.client.table("outreach_threads")
            .select("id")
            .eq("recipient_email", recipient_email.strip().lower())
        )
        if statuses:
            query = query.in_("status", statuses)
        res = query.limit(1).execute()
        return bool(res.data)

    def count_threads_for_company(
        self, company_name: str, statuses: Optional[List[str]] = None
    ) -> int:
        query = (
            self.client.table("outreach_threads")
            .select("id")
            .ilike("company_name", company_name.strip())
        )
        if statuses:
            query = query.in_("status", statuses)
        res = query.execute()
        return len(res.data or [])

    def list_threads(
        self, status: Optional[str] = None, limit: int = 20
    ) -> List[Dict[str, Any]]:
        query = self.client.table("outreach_threads").select("*").order("created_at")
        if status:
            query = query.eq("status", status)
        res = query.limit(limit).execute()
        return res.data or []

    def update_thread(self, thread_id: str, fields: Dict[str, Any]) -> Optional[Dict[str, Any]]:
        payload = {**fields, "updated_at": utc_now_iso()}
        res = (
            self.client.table("outreach_threads")
            .update(payload)
            .eq("id", thread_id)
            .execute()
        )
        return res.data[0] if res.data else None

    def delete_thread(self, thread_id: str) -> bool:
        res = (
            self.client.table("outreach_threads")
            .delete()
            .eq("id", thread_id)
            .execute()
        )
        return bool(res.data)

    def log_email(
        self,
        thread_id: str,
        direction: str,
        kind: str,
        subject: str,
        body_preview: str,
        classification: Optional[str] = None,
        gmail_message_id: Optional[str] = None,
    ) -> Dict[str, Any]:
        payload = {
            "thread_id": thread_id,
            "direction": direction,
            "kind": kind,
            "subject": subject,
            "body_preview": body_preview[:500],
            "classification": classification,
            "gmail_message_id": gmail_message_id,
        }
        res = self.client.table("email_logs").insert(payload).execute()
        return res.data[0]

    def get_daily_usage(self, usage_date: Optional[str] = None) -> Dict[str, Any]:
        key = self._today(usage_date)
        res = (
            self.client.table("daily_usage")
            .select("*")
            .eq("usage_date", key)
            .limit(1)
            .execute()
        )
        if res.data:
            return res.data[0]
        new_row = {"usage_date": key}
        inserted = self.client.table("daily_usage").insert(new_row).execute()
        return inserted.data[0]

    def increment_daily_usage(
        self,
        first_emails: int = 0,
        followups: int = 0,
        apollo_credits: int = 0,
        hunter_credits: int = 0,
        usage_date: Optional[str] = None,
    ) -> Dict[str, Any]:
        row = self.get_daily_usage(usage_date)
        payload = {
            "first_emails_sent": row["first_emails_sent"] + first_emails,
            "followups_sent": row["followups_sent"] + followups,
            "apollo_credits_used": row["apollo_credits_used"] + apollo_credits,
            "hunter_credits_used": row["hunter_credits_used"] + hunter_credits,
            "updated_at": utc_now_iso(),
        }
        res = (
            self.client.table("daily_usage")
            .update(payload)
            .eq("usage_date", row["usage_date"])
            .execute()
        )
        return res.data[0]

    def set_paused(self, paused: bool, usage_date: Optional[str] = None) -> Dict[str, Any]:
        row = self.get_daily_usage(usage_date)
        res = (
            self.client.table("daily_usage")
            .update({"paused": paused, "updated_at": utc_now_iso()})
            .eq("usage_date", row["usage_date"])
            .execute()
        )
        return res.data[0]

    def set_bot_state(self, key: str, value: Optional[str]) -> None:
        self.client.table("bot_state").upsert(
            {"key": key, "value": value, "updated_at": utc_now_iso()}
        ).execute()

    def get_bot_state(self, key: str) -> Optional[str]:
        res = (
            self.client.table("bot_state")
            .select("value")
            .eq("key", key)
            .limit(1)
            .execute()
        )
        return res.data[0]["value"] if res.data else None

    def get_stats(self) -> Dict[str, Any]:
        res = self.client.table("outreach_threads").select("status").execute()
        counts: Dict[str, int] = {}
        rows = res.data or []
        for r in rows:
            st = r["status"]
            counts[st] = counts.get(st, 0) + 1
        return {"by_status": counts, "total_threads": len(rows)}


def compute_next_followup_at(delay_days: int) -> str:
    return (datetime.now(timezone.utc) + timedelta(days=delay_days)).isoformat()


_repo_instance: Optional[BaseRepository] = None


def get_repository(settings: Optional[Settings] = None) -> BaseRepository:
    global _repo_instance
    if _repo_instance is not None:
        return _repo_instance
    cfg = settings or get_settings()
    if cfg.supabase_configured:
        logger.info("Using SupabaseRepository (%s)", cfg.supabase_url)
        _repo_instance = SupabaseRepository(cfg.supabase_url, cfg.supabase_service_role_key)
    else:
        logger.warning(
            "Supabase credentials not set — using InMemoryRepository for local/dry-run mode."
        )
        _repo_instance = InMemoryRepository()
    return _repo_instance


def reset_repository(repo: Optional[BaseRepository] = None) -> None:
    """Helper used in tests to swap in a fresh repository."""
    global _repo_instance
    _repo_instance = repo
