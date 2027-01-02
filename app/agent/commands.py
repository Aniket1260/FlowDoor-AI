from __future__ import annotations

import logging
import json
import re
from urllib.parse import urlparse
from typing import Dict, List, Optional

from app.config import Settings, get_settings
from app.db.client import (
    BaseRepository,
    compute_next_followup_at,
    get_repository,
    utc_now_iso,
)
from app.services.gmail_composio import ComposioGmailService
from app.services.inbox_monitor import InboxMonitor
from app.services.llm import LLMService
from app.services.whatsapp import WhatsAppService
from app.services.job_search import FILTER_KEY, digest, get_profile, job_help, weekly_summary
from app.services.discovery import make_dedupe_key
from app.services.job_dedupe import unique_saved_jobs, save_discoveries
from app.agent.intent import translate_request

logger = logging.getLogger(__name__)

EDIT_STATE_KEY = "editing_thread_id"


class WhatsAppCommandHandler:
    """Processes WhatsApp interactive buttons and text commands."""

    def __init__(
        self,
        settings: Optional[Settings] = None,
        repo: Optional[BaseRepository] = None,
        whatsapp: Optional[WhatsAppService] = None,
        gmail: Optional[ComposioGmailService] = None,
    ) -> None:
        self.settings = settings or get_settings()
        self.repo = repo or get_repository(self.settings)
        self.whatsapp = whatsapp or WhatsAppService(self.settings)
        self.gmail = gmail or ComposioGmailService(self.settings)

    def _remaining_slots(self) -> int:
        usage = self.repo.get_daily_usage()
        return max(0, self.settings.daily_first_email_cap - usage["first_emails_sent"])

    def _approve_and_send(self, thread: Dict) -> str:
        usage = self.repo.get_daily_usage()
        if usage["paused"]:
            return "Outreach is currently paused. Reply *resume* to continue."

        if thread["status"] not in ("pending_approval", "editing", "held"):
            return (
                f"{thread['company_name']} is already marked as *{thread['status']}*."
            )

        if self.repo.has_thread_for_email(
            thread["recipient_email"],
            statuses=["sent", "replied", "interview", "closed", "skipped"],
        ):
            self.repo.update_thread(thread["id"], {"status": "skipped"})
            return (
                f"Skipped *{thread['company_name']}* "
                f"({thread['recipient_email']}) — already contacted or previously skipped."
            )

        remaining = self._remaining_slots()
        if remaining <= 0:
            return (
                f"Daily limit reached ({self.settings.daily_first_email_cap}/{self.settings.daily_first_email_cap} "
                f"first emails sent today). {thread['company_name']} stays queued for tomorrow."
            )

        from app.services.enrichment import is_valid_outreach_email

        if not is_valid_outreach_email(thread["recipient_email"]):
            self.repo.update_thread(thread["id"], {"status": "skipped"})
            return (
                f"Blocked invalid/masked/placeholder email for *{thread['company_name']}*: "
                f"`{thread['recipient_email']}`."
            )

        # Atomically claim the thread so rapid double-taps on Send never send twice
        self.repo.update_thread(thread["id"], {"status": "approved"})

        result = self.gmail.send_email(
            recipient_email=thread["recipient_email"],
            subject=thread["subject"],
            body=thread["initial_draft_body"],
            attach_resume=self.settings.attach_resume_on_first_email,
        )
        if not result.ok:
            self.repo.update_thread(thread["id"], {"status": "pending_approval"})
            return (
                f"Could not send to {thread['company_name']} "
                f"({thread['recipient_email']}): {result.error}"
            )

        first_delay = self.settings.followup_days_list[0]
        self.repo.update_thread(
            thread["id"],
            {
                "status": "sent",
                "gmail_thread_id": result.gmail_thread_id,
                "last_message_id": result.gmail_message_id,
                "sent_at": utc_now_iso(),
                "next_followup_at": compute_next_followup_at(first_delay),
            },
        )
        self.repo.log_email(
            thread_id=thread["id"],
            direction="outbound",
            kind="initial",
            subject=thread["subject"],
            body_preview=thread["initial_draft_body"],
            gmail_message_id=result.gmail_message_id,
        )
        self.repo.increment_daily_usage(first_emails=1)
        new_remaining = self._remaining_slots()
        mode_tag = " [DRY-RUN]" if result.dry_run else ""
        return (
            f"Sent{mode_tag} to *{thread['company_name']}* ({thread['recipient_email']}).\n"
            f"Auto follow-up scheduled in {first_delay} days. "
            f"Slots left today: {new_remaining}/{self.settings.daily_first_email_cap}."
        )

    async def handle_button(self, from_phone: str, button_id: str) -> str:
        if ":" not in button_id:
            msg = "Unknown button action."
            await self.whatsapp.send_text(from_phone, msg)
            return msg

        action, thread_id = button_id.split(":", 1)
        if action in ("jobapplied", "jobskip"):
            jobs = [j for j in self.repo.list_opportunities(limit=1000) if j['id'] == thread_id]
            if not jobs:
                msg = "Job not found."
            else:
                status = "applied" if action == "jobapplied" else "skipped"
                job = jobs[0]
                self.repo.update_opportunity(thread_id, {"application_status": status, "application_updated_at": utc_now_iso()})
                msg = f"Marked {job['company_name']} - {job['role_title']} as {status}."
            await self.whatsapp.send_text(from_phone, msg)
            return msg
        thread = self.repo.get_thread(thread_id)
        if not thread:
            msg = "Draft not found (it may have been removed)."
            await self.whatsapp.send_text(from_phone, msg)
            return msg

        if action == "send":
            if self.repo.get_bot_state(EDIT_STATE_KEY) == thread_id:
                self.repo.set_bot_state(EDIT_STATE_KEY, None)
            msg = self._approve_and_send(thread)
            await self.whatsapp.send_text(from_phone, msg)
            return msg

        if action == "edit":
            self.repo.update_thread(thread_id, {"status": "editing"})
            self.repo.set_bot_state(EDIT_STATE_KEY, thread_id)
            msg = (
                f"Reply with the updated email body for *{thread['company_name']}* "
                f"(or reply *cancel* to exit edit mode)."
            )
            await self.whatsapp.send_text(from_phone, msg)
            return msg

        if action == "skip":
            if self.repo.get_bot_state(EDIT_STATE_KEY) == thread_id:
                self.repo.set_bot_state(EDIT_STATE_KEY, None)
            self.repo.update_thread(thread_id, {"status": "skipped"})
            msg = f"Skipped *{thread['company_name']}*."
            await self.whatsapp.send_text(from_phone, msg)
            return msg

        msg = f"Unsupported button action: {action}"
        await self.whatsapp.send_text(from_phone, msg)
        return msg

    async def handle_text(self, from_phone: str, text: str) -> str:
        raw = text.strip()
        lower = raw.lower()

        # Check if user is in active edit mode for a draft
        editing_id = self.repo.get_bot_state(EDIT_STATE_KEY)
        if editing_id:
            if lower == "cancel":
                self.repo.set_bot_state(EDIT_STATE_KEY, None)
                self.repo.update_thread(editing_id, {"status": "pending_approval"})
                msg = "Edit cancelled. Draft is still pending approval."
                await self.whatsapp.send_text(from_phone, msg)
                return msg

            thread = self.repo.get_thread(editing_id)
            self.repo.set_bot_state(EDIT_STATE_KEY, None)
            if thread:
                updated = self.repo.update_thread(
                    editing_id,
                    {"initial_draft_body": raw, "status": "pending_approval"},
                )
                await self.whatsapp.send_draft_preview(
                    to_phone=from_phone,
                    thread_id=updated["id"],
                    company_name=updated["company_name"],
                    role_title=updated["role_title"],
                    recipient_email=updated["recipient_email"],
                    subject=updated["subject"],
                    body=updated["initial_draft_body"],
                    remaining_slots=self._remaining_slots(),
                )
                return f"Updated draft for {updated['company_name']}."

        # Apply only explicit supported intents; never execute arbitrary model output.
        translated = translate_request(raw)
        if translated:
            raw = translated
            lower = raw.lower()

        # Application tracking is independent of outreach status: a job remains
        # useful even when no contact email was found.
        if lower in ("today", "weekly"):
            msg = digest(self.repo) if lower == "today" else weekly_summary(self.repo)
            await self.whatsapp.send_text(from_phone, msg)
            return msg

        if lower.startswith("board ") or lower == "boards":
            profile = get_profile(self.settings, self.repo)
            boards = profile.get("target_ats_boards") or {}
            if lower.startswith("board "):
                match = re.fullmatch(r"board\s+(add|remove)\s+(greenhouse|lever|ashby|smartrecruiters)\s+([A-Za-z0-9_-]+)", raw, re.IGNORECASE)
                if not match:
                    msg = "Use `board add greenhouse|lever|ashby|smartrecruiters <company-slug>` or `board remove <type> <slug>`."
                    await self.whatsapp.send_text(from_phone, msg)
                    return msg
                action, board_type, slug = match.groups()
                board_type = board_type.lower()
                current = list(boards.get(board_type) or [])
                current = [item for item in current if item.lower() != slug.lower()]
                if action.lower() == "add":
                    current.append(slug)
                boards[board_type] = current
                self.repo.set_bot_state("job_search_boards", json.dumps(boards))
                self.repo.set_bot_state("job_search_boards_version", "1")
            msg = "Configured company boards: " + json.dumps(boards) + "\nUse `board add <type> <company-slug>` to search a board on the next `find`."
            await self.whatsapp.send_text(from_phone, msg)
            return msg

        if lower.startswith("add job "):
            parts = [p.strip() for p in raw[8:].split("|", 3)]
            if len(parts) < 3 or not all(parts[:3]) or urlparse(parts[0]).scheme not in ("http", "https") or not urlparse(parts[0]).hostname:
                msg = "Use: add job <https://job-url> | <company> | <role> | <optional job description>"
            else:
                url, company, role = parts[:3]
                job = save_discoveries(self.repo, [{"source": "career_page", "company_name": company, "role_title": role, "job_url": url, "post_text": parts[3] if len(parts) > 3 else "", "dedupe_key": make_dedupe_key(company, role, url)}], self.repo.list_opportunities(limit=1000))[0]
                if not job.get("match_score") and not job.get("match_reason"):
                    self.repo.update_opportunity(job["id"], {"match_reason": "Manually saved"})
                if self.settings.llm_configured and not job.get("match_score"):
                    try:
                        score = await LLMService(self.settings).score_opportunity(company_name=company, role_title=role, source="career_page", post_text=job.get("post_text") or "", profile=get_profile(self.settings, self.repo))
                        self.repo.update_opportunity(job["id"], {"match_score": score["match_score"], "match_reason": score["reason"], "company_size": score["company_size"]})
                    except Exception:
                        logger.exception("Could not score manually added job")
                msg = f"Saved {company} - {role}. Job ID: {job['id'][:8]}. Use `fit {job['id'][:8]}` or `resume {job['id'][:8]}`."
            await self.whatsapp.send_text(from_phone, msg)
            return msg

        if lower == "filters" or lower.startswith("filter "):
            try:
                filters = json.loads(self.repo.get_bot_state(FILTER_KEY) or "{}")
            except (ValueError, TypeError):
                filters = {}
            if lower == "filter reset":
                filters = {}
                self.repo.set_bot_state(FILTER_KEY, "{}")
            elif lower.startswith("filter "):
                fields = {"roles": "roles", "locations": "preferred_locations", "experience": "experience_years", "exclude": "excluded_companies", "remote": "remote_only"}
                match = re.fullmatch(r"filter\s+(roles|locations|experience|exclude|remote)\s+(.+)", raw, re.IGNORECASE)
                if not match:
                    msg = "Use filter roles/locations/exclude <comma-separated values>, filter experience <text>, filter remote on/off, or filter reset."
                    await self.whatsapp.send_text(from_phone, msg)
                    return msg
                name, value = match.groups()
                name = name.lower()
                if name == "remote" and value.lower() not in ("on", "off"):
                    msg = "Use `filter remote on` or `filter remote off`."
                    await self.whatsapp.send_text(from_phone, msg)
                    return msg
                filters[fields[name]] = value.lower() == "on" if name == "remote" else ([v.strip() for v in value.split(",") if v.strip()] if name in ("roles", "locations", "exclude") else value.strip())
                self.repo.set_bot_state(FILTER_KEY, json.dumps(filters))
            msg = "Search preferences for future discovery: " + json.dumps(get_profile(self.settings, self.repo).get("targeting", {}), ensure_ascii=False) + "\nUse filter roles/locations/exclude <values>, filter experience <text>, filter remote on/off, or filter reset."
            await self.whatsapp.send_text(from_phone, msg)
            return msg

        job_action = re.fullmatch(r"(fit|resume|referral)\s+([a-fA-F0-9-]{4,36})(?:\s*\|\s*(.+))?", raw, re.IGNORECASE | re.DOTALL)
        if job_action:
            kind, identifier, extra = job_action.groups()
            matches = [o for o in self.repo.list_opportunities(limit=1000) if o['id'].lower().startswith(identifier.lower())]
            if len(matches) != 1:
                msg = "Job ID not found or ambiguous. Send `jobs` or `applications` to find it."
            elif not self.settings.llm_configured:
                msg = "Configure an LLM provider before generating job-specific help."
            else:
                job = dict(matches[0])
                if extra:
                    job["additional_context"] = extra[:6000]
                try:
                    result = await job_help(LLMService(self.settings), get_profile(self.settings, self.repo), job, kind.lower())
                    if kind.lower() == "resume" and hasattr(self.whatsapp, "send_document_text"):
                        await self.whatsapp.send_document_text(from_phone, f"resume-{job['id'][:8]}.txt", result)
                        msg = "Tailored resume sent as a text file. Review every detail before using it."
                    else:
                        msg = result
                except Exception:
                    logger.exception("Could not prepare job-specific %s", kind)
                    msg = "Could not generate this right now. Check the LLM connection and try again."
            await self.whatsapp.send_text(from_phone, msg)
            return msg

        page_match = re.fullmatch(r"(jobs|shortlist|applications)(?:\s+([1-9]\d{0,2}))?", lower)
        if page_match:
            lower, page_text = page_match.groups()
            page = int(page_text or 1)
            offset = (page - 1) * 10
            rows = self.repo.list_opportunities(limit=1000)
            rows = [o for o in rows if o.get("job_url") and o.get("source") not in ("linkedin_referral", "x_post")]
            if lower == "applications":
                rows = [o for o in rows if o.get("application_status", "saved") != "saved"]
            else:
                rows = unique_saved_jobs(rows, self.settings.min_match_score)
            if not rows:
                msg = "No matching jobs yet. Send `find` to search." if lower != "applications" else "No tracked applications yet. Use `applied <job id>` after applying."
            elif offset >= len(rows):
                msg = f"No jobs on page {page}. Last page: {(len(rows) + 9) // 10}."
            else:
                page_rows = rows[offset:offset + 10]
                navigation = f"Page {page}/{(len(rows) + 9) // 10} | {len(rows)} results. Use {lower} <page>."
                if lower in ("jobs", "shortlist") and hasattr(self.whatsapp, "send_job_card"):
                    for job in page_rows:
                        await self.whatsapp.send_job_card(from_phone, job)
                    await self.whatsapp.send_text(from_phone, navigation)
                    return f"Showing {len(page_rows)} job cards. {navigation}"
                lines = ["Applications:" if lower == "applications" else "Job shortlist (check the listing before applying):"]
                lines.append(navigation)
                for o in page_rows:
                    lines.append(f"\n{o['id'][:8]} | {o['company_name']} | {o['role_title']}\nScore: {o.get('match_score', 0)}/100 | {o.get('application_status', 'saved')}\n{(o.get('match_reason') or 'Review the listing for fit.')[:180]}\n{o['job_url']}")
                lines.append("\nUse `applied <id>`, `interview <id>`, `rejected <id>`, `offer <id>`, or `skip job <id>`.")
                msg = "\n".join(lines)
            await self.whatsapp.send_text(from_phone, msg)
            return msg

        application_command = re.fullmatch(r"(applied|interview|rejected|offer|saved|skip job)\s+([a-fA-F0-9-]{4,36})", raw, re.IGNORECASE)
        if application_command:
            action, identifier = application_command.groups()
            matches = [o for o in self.repo.list_opportunities(limit=1000) if o['id'].lower().startswith(identifier.lower())]
            if len(matches) != 1:
                msg = "Job ID not found or ambiguous. Send `jobs` or `applications` and use the displayed ID."
            else:
                status = "skipped" if action.lower() == "skip job" else action.lower()
                job = matches[0]
                self.repo.update_opportunity(job['id'], {"application_status": status, "application_updated_at": utc_now_iso()})
                msg = f"Marked {job['company_name']} - {job['role_title']} as {status}."
            await self.whatsapp.send_text(from_phone, msg)
            return msg

        if lower == "send all":
            pending = self.repo.list_threads(status="pending_approval", limit=50)
            if not pending:
                msg = "No pending drafts waiting for approval."
                await self.whatsapp.send_text(from_phone, msg)
                return msg

            sent_names: List[str] = []
            held_names: List[str] = []
            errors: List[str] = []
            for thread in pending:
                usage = self.repo.get_daily_usage()
                if usage["paused"]:
                    msg = "Outreach is paused. Reply *resume* first."
                    await self.whatsapp.send_text(from_phone, msg)
                    return msg
                if self._remaining_slots() <= 0:
                    held_names.append(thread["company_name"])
                    continue
                reply = self._approve_and_send(thread)
                if reply.startswith("Sent"):
                    sent_names.append(thread["company_name"])
                else:
                    errors.append(reply)

            parts: List[str] = []
            if sent_names:
                parts.append(f"All {len(sent_names)} sent: {', '.join(sent_names)}.")
            if held_names:
                parts.append(
                    f"Queued for tomorrow (daily cap hit): {', '.join(held_names)}."
                )
            if errors:
                parts.append("Errors:\n" + "\n".join(errors))
            parts.append(
                f"Slots left today: {self._remaining_slots()}/{self.settings.daily_first_email_cap}."
            )
            msg = "\n".join(parts)
            await self.whatsapp.send_text(from_phone, msg)
            return msg

        if lower.startswith("hold "):
            target = raw[5:].strip().lower()
            pending = self.repo.list_threads(status="pending_approval", limit=50)
            matched = [t for t in pending if target in t["company_name"].lower()]
            if not matched:
                msg = f"No pending draft found matching *{raw[5:].strip()}*."
                await self.whatsapp.send_text(from_phone, msg)
                return msg
            for t in matched:
                self.repo.update_thread(t["id"], {"status": "held"})
            names = ", ".join(t["company_name"] for t in matched)
            msg = f"Held: {names}. (Excluded from *send all*.)"
            await self.whatsapp.send_text(from_phone, msg)
            return msg

        if lower == "slots":
            usage = self.repo.get_daily_usage()
            msg = (
                f"First emails today: {usage['first_emails_sent']}/{self.settings.daily_first_email_cap} "
                f"({self._remaining_slots()} left)\n"
                f"Auto follow-ups today: {usage['followups_sent']}/{self.settings.daily_followup_cap}\n"
                f"Status: {'PAUSED' if usage['paused'] else 'ACTIVE'}"
            )
            await self.whatsapp.send_text(from_phone, msg)
            return msg

        if lower == "stats":
            stats = self.repo.get_stats()
            by_status = stats.get("by_status", {})
            lines = [f"Total outreach threads: {stats.get('total_threads', 0)}"]
            for status_key in sorted(by_status.keys()):
                lines.append(f"- {status_key}: {by_status[status_key]}")
            msg = "\n".join(lines)
            await self.whatsapp.send_text(from_phone, msg)
            return msg

        if lower == "pause":
            self.repo.set_paused(True)
            msg = "Outreach paused. No initial emails or follow-ups will be sent until you reply *resume*."
            await self.whatsapp.send_text(from_phone, msg)
            return msg

        if lower == "resume":
            self.repo.set_paused(False)
            msg = "Outreach resumed."
            await self.whatsapp.send_text(from_phone, msg)
            return msg

        # --- Direct natural actions right from Telegram/WhatsApp ---
        wants_discover = any(
            kw in lower
            for kw in (
                "find more",
                "more companies",
                "new companies",
                "search jobs",
                "find jobs",
                "get companies",
                "companies option",
                "discover",
                "find referrals",
            )
        ) or bool(re.match(r"^(find|more|companies|search)(\s+\d+)?$", lower))

        if wants_discover:
            num_match = re.search(r"\b([1-9]|[12][0-9]|30)\b", lower)
            count = int(num_match.group(1)) if num_match else self.settings.max_drafts_per_run
            await self.whatsapp.send_text(
                from_phone,
                f"Searching configured job sources and preparing up to {count} outreach drafts...",
            )
            from app.scheduler import run_discovery_pipeline

            res = await run_discovery_pipeline(
                settings=self.settings,
                repo=self.repo,
                messenger=self.whatsapp,
                target_chat=from_phone,
                max_drafts=count,
            )
            if res["drafted"]:
                msg = (
                    f"Done! Found {res['discovered']} postings ({res.get('saved', res['discovered'])} unique matches), scored {res['scored']}, "
                    f"sent {len(res['drafted'])} draft card(s) above: {', '.join(res['drafted'])}.\n"
                    f"Reply `send all` to approve, or tap Send / Edit / Skip on each."
                )
            else:
                sk = res.get("skipped") or {}
                msg = (
                    f"Checked {res['discovered']} postings ({res.get('saved', res['discovered'])} unique matches, scored {res['scored']}, "
                    f"qualified {res.get('candidates', 0)}):\n"
                    f"- No email found: {sk.get('no_email', 0)}\n"
                    f"- Pattern-only skipped: {sk.get('pattern_only', 0)}\n"
                    f"- Duplicate email: {sk.get('duplicate_email', 0)}\n"
                    f"- Company cap: {sk.get('company_cap', 0)}\n"
                    "Try `find 5` again to score the next batch in your queue!"
                )
            await self.whatsapp.send_text(from_phone, msg)
            await self.whatsapp.send_text(from_phone, "Send `jobs` to see matching job links, including roles without a contact email.")
            return msg

        if any(kw in lower for kw in ("check inbox", "inbox", "replies", "any reply")):
            if self.settings.dry_run or not self.settings.composio_configured:
                msg = "Gmail inbox was not checked: dry-run is enabled or Gmail is not configured."
                await self.whatsapp.send_text(from_phone, msg)
                return msg
            await self.whatsapp.send_text(from_phone, "Checking your Gmail inbox for replies and bounces...")
            monitor = InboxMonitor(settings=self.settings, repo=self.repo, gmail=self.gmail)
            sync_res = await monitor.sync_once(messenger=self.whatsapp, target_chat=from_phone)
            if sync_res.errors:
                msg = f"Checked {sync_res.checked} thread(s); {sync_res.errors} could not be checked. Updates: {', '.join(sync_res.updated) or 'none confirmed'}."
            elif sync_res.updated:
                msg = f"Checked {sync_res.checked} thread(s). Updates: {', '.join(sync_res.updated)}"
            else:
                msg = f"Checked {sync_res.checked} sent thread(s) — no new replies or bounces yet."
            await self.whatsapp.send_text(from_phone, msg)
            return msg

        if lower in ("show", "show cards", "show them", "show again", "show them again", "resend", "cards") or (
            "show" in lower and ("card" in lower or "them" in lower or "draft" in lower or "pending" in lower)
        ):
            pending = self.repo.list_threads(status="pending_approval", limit=self.settings.max_drafts_per_run)
            if not pending:
                msg = "No pending drafts waiting right now. Send `find` to discover fresh companies!"
                await self.whatsapp.send_text(from_phone, msg)
                return msg
            remaining = self._remaining_slots()
            for t in pending:
                await self.whatsapp.send_draft_preview(
                    to_phone=from_phone,
                    thread_id=t["id"],
                    company_name=t["company_name"],
                    role_title=t["role_title"],
                    recipient_email=t["recipient_email"],
                    subject=t["subject"],
                    body=t["initial_draft_body"],
                    remaining_slots=remaining,
                )
            msg = f"Shown {len(pending)} pending draft card(s) above. Tap Send / Edit / Skip, or reply `send all`."
            await self.whatsapp.send_text(from_phone, msg)
            return msg

        if lower in ("pending", "queue", "drafts"):
            pending = self.repo.list_threads(status="pending_approval", limit=20)
            if not pending:
                msg = "No pending drafts waiting right now. Send `find` to discover fresh companies!"
                await self.whatsapp.send_text(from_phone, msg)
                return msg
            lines = [f"{len(pending)} pending draft(s):"]
            for t in pending:
                lines.append(f"- {t['company_name']} — {t['role_title']} ({t['recipient_email']})")
            lines.append(
                "\nReply `send all` to approve, `hold <company>` to exclude, "
                "`delete <company/email>` to remove, or `delete all` to clear unsent drafts."
            )
            msg = "\n".join(lines)
            await self.whatsapp.send_text(from_phone, msg)
            return msg

        # Clear all unsent drafts (never deletes sent/replied/interview threads!)
        if any(
            phrase in lower
            for phrase in ("delete all", "delete them all", "clear pending", "clear all", "clear drafts")
        ):
            unsent = (
                self.repo.list_threads(status="pending_approval", limit=100)
                + self.repo.list_threads(status="editing", limit=50)
                + self.repo.list_threads(status="held", limit=50)
            )
            deleted = 0
            for t in unsent:
                if self.repo.delete_thread(t["id"]):
                    deleted += 1
            self.repo.set_bot_state(EDIT_STATE_KEY, None)
            msg = (
                f"Deleted {deleted} unsent draft(s) from Supabase. "
                "(Your sent/replied history is untouched.)"
            )
            await self.whatsapp.send_text(from_phone, msg)
            return msg

        # Delete matching unsent drafts by company name or email
        if lower.startswith("delete "):
            target = raw[7:].strip().lower()
            if not target:
                msg = "Specify a company or email, e.g. `delete razorpay` or `delete all`."
                await self.whatsapp.send_text(from_phone, msg)
                return msg
            unsent = (
                self.repo.list_threads(status="pending_approval", limit=100)
                + self.repo.list_threads(status="editing", limit=50)
                + self.repo.list_threads(status="held", limit=50)
            )
            matched = [
                t
                for t in unsent
                if target in t["company_name"].lower()
                or target in t["recipient_email"].lower()
            ]
            if not matched:
                msg = f"No unsent draft found matching `{raw[7:].strip()}`."
                await self.whatsapp.send_text(from_phone, msg)
                return msg
            deleted = 0
            for t in matched:
                if self.repo.delete_thread(t["id"]):
                    deleted += 1
            msg = f"Deleted {deleted} unsent draft(s) matching `{raw[7:].strip()}`."
            await self.whatsapp.send_text(from_phone, msg)
            return msg

        if lower in ("help", "commands", "/help"):
            msg = (
                "FlowDoor AI Commands\n"
                "- `today` / `weekly` - daily action list and seven-day outcomes\n"
                "- `add job <url> | <company> | <role> | <description>` - save a job\n"
                "- `fit <id>` / `resume <id>` / `referral <id>` - job-specific assistance\n"
                "- `filters` - view and change search preferences\n"
                "- `boards` / `board add <type> <slug>` - manage company career feeds\n"
                "- `jobs` - ranked job links and match reasons (jobs 2 for page 2)\n"
                "- `applied <id>` / `interview <id>` / `rejected <id>` / `offer <id>` - track progress\n"
                "- `skip job <id>` / `saved <id>` - update shortlist\n"
                "- `applications` - view tracked applications\n"
                "- `find` or `more companies` — discover fresh 0-3 yr verified leads & send cards\n"
                "- `find 5` — fetch up to 5 new draft cards\n"
                "- `pending` — list drafts waiting for approval\n"
                "- `send all` — approve all pending drafts up to today's cap\n"
                "- `hold <company>` — exclude a draft from `send all`\n"
                "- `inbox` — scan Gmail for replies, interviews & bounces\n"
                "- `slots` — check today's remaining email slots\n"
                "- `stats` — view outreach pipeline counts\n"
                "- `pause` / `resume` — kill switch for sending"
            )
            await self.whatsapp.send_text(from_phone, msg)
            return msg

        # Conversational AI fallback using live pipeline context
        if self.settings.llm_configured:
            try:
                usage = self.repo.get_daily_usage()
                stats = self.repo.get_stats()
                llm = LLMService(self.settings)
                context = (
                    f"Slots used today: {usage['first_emails_sent']}/{self.settings.daily_first_email_cap} first emails, "
                    f"{usage['followups_sent']}/{self.settings.daily_followup_cap} follow-ups. "
                    f"Paused: {usage['paused']}. "
                    f"Pipeline counts: {stats.get('by_status', {})}."
                )
                reply = await llm.complete(
                    system_prompt=(
                        "You are FlowDoor AI, Aniket's concise Telegram job-outreach assistant. "
                        "Answer naturally in 1-4 short lines using the live pipeline context. "
                        "Mention exact commands he can send when helpful: "
                        "`find` / `more companies`, `pending`, `send all`, `hold <company>`, "
                        "`inbox`, `slots`, `stats`, `pause`, `resume`."
                        " Never claim a search, change, or email was performed unless the user has received an actual action result."
                    ),
                    user_prompt=f"Live status: {context}\n\nUser message: {raw}",
                    temperature=0.3,
                    max_tokens=200,
                )
                await self.whatsapp.send_text(from_phone, reply)
                return reply
            except Exception as exc:
                logger.warning("Conversational fallback LLM failed: %s", exc)

        msg = (
            "FlowDoor AI Commands\n"
            "- `find` or `more companies` — discover fresh 0-3 yr verified leads & send cards\n"
            "- `pending` — list drafts waiting for approval\n"
            "- `send all` — approve all pending drafts up to today's cap\n"
            "- `hold <company>` — exclude a pending draft from `send all`\n"
            "- `inbox` — scan Gmail for replies, interviews & bounces\n"
            "- `slots` / `stats` / `pause` / `resume`"
        )
        await self.whatsapp.send_text(from_phone, msg)
        return msg

