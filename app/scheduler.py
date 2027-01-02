from __future__ import annotations

import logging
import json
from typing import Any, Dict, List, Optional

from apscheduler.schedulers.asyncio import AsyncIOScheduler

from app.config import Settings, get_settings
from app.db.client import BaseRepository, get_repository
from app.services.discovery import DiscoveryService
from app.services.enrichment import EnrichmentService, is_valid_outreach_email, is_relevant_contact_title
from app.services.followup_worker import FollowUpWorker
from app.services.inbox_monitor import InboxMonitor
from app.services.llm import LLMService
from app.services.telegram import TelegramService
from app.services.whatsapp import WhatsAppService
from app.services.job_search import digest, get_profile, weekly_summary
from app.services.company_research import research_query, select_research
from app.services.mission import balanced_scoring_order
from app.services.job_dedupe import save_discoveries, unique_saved_jobs, unique_outreach_candidates

logger = logging.getLogger(__name__)


def _get_messenger(settings: Settings):
    if settings.messaging_channel.lower() == "telegram":
        return TelegramService(settings), settings.telegram_allowed_chat_id or "0"
    return WhatsAppService(settings), settings.whatsapp_user_phone or "910000000000"


async def run_discovery_pipeline(
    settings: Optional[Settings] = None,
    repo: Optional[BaseRepository] = None,
    discovery: Optional[DiscoveryService] = None,
    enrichment: Optional[EnrichmentService] = None,
    llm: Optional[LLMService] = None,
    messenger: Any = None,
    target_chat: Optional[str] = None,
    max_drafts: Optional[int] = None,
    send_notifications: bool = True,
) -> Dict[str, Any]:
    """End-to-end Phase 4 sweep: discover -> dedupe -> score -> enrich -> draft -> notify."""
    cfg = settings or get_settings()
    db = repo or get_repository(cfg)
    disc = discovery or DiscoveryService(cfg)
    enr = enrichment or EnrichmentService(cfg, db)
    model = llm or LLMService(cfg)
    if messenger is None or target_chat is None:
        messenger, target_chat = _get_messenger(cfg)

    draft_limit = max_drafts if max_drafts is not None else cfg.max_drafts_per_run

    profile = get_profile(cfg, db)
    raw_items = await disc.discover_all(profile=profile)
    existing = db.list_opportunities(limit=1000)
    saved = save_discoveries(db, raw_items, existing)

    # Score newly discovered opportunities (Groq auto-fallback lets us score larger batches)
    scored_count = 0
    # Prioritize fresh discoveries and deduplicate before scoring; older scores
    # must not consume the entire scan when a shortlist grows.
    score_limit = cfg.mission_score_limit if cfg.mission_january_enabled else 35
    backlog = db.list_opportunities(status="new", min_score=0, limit=1000 if cfg.mission_january_enabled else 100)
    score_pool = {o["id"]: o for o in (saved + backlog if cfg.mission_january_enabled else backlog)}
    score_rows = unique_outreach_candidates(list(score_pool.values()), db.list_opportunities(limit=1000))
    if cfg.mission_january_enabled:
        score_rows = balanced_scoring_order(score_rows)
    for opp in score_rows:
        if scored_count >= score_limit:
            break
        if cfg.llm_configured:
            if opp.get("match_score", 0) > 0 or (cfg.mission_january_enabled and opp.get("match_reason")) or opp.get("status") != "new":
                continue
            try:
                score_info = await model.score_opportunity(
                    company_name=opp["company_name"],
                    role_title=opp["role_title"],
                    source=opp["source"],
                    post_text=opp.get("post_text") or "",
                    profile=profile,
                )
                db.update_opportunity(
                    opp["id"],
                    {
                        "match_score": score_info["match_score"],
                        "company_size": score_info["company_size"],
                        "match_reason": score_info.get("reason"),
                    },
                )
                scored_count += 1
            except Exception as exc:
                logger.warning(
                    "LLM scoring paused (%s) — continuing with already-scored opportunities.",
                    exc,
                )
                break

    # Enrich, draft, and send preview cards for top-matching opportunities
    drafted: List[str] = []
    enriched_count = 0
    skipped_no_email = 0
    skipped_unverified = 0
    skipped_cap = 0
    skipped_dup = 0
    research_cache: Dict[tuple[str, str], List[Dict[str, str]]] = {}
    research_queries = 0
    usage = db.get_daily_usage()
    remaining_slots = max(0, cfg.daily_first_email_cap - usage["first_emails_sent"])

    candidates = db.list_opportunities(
        status="new", min_score=cfg.min_match_score, limit=max(60, draft_limit * 4)
    )
    candidates = unique_outreach_candidates(candidates, db.list_opportunities(limit=1000))
    for opp in candidates:
        if len(drafted) >= draft_limit:
            break

        # Smart company-level cap (configurable in .env; set 0 for unlimited):
        # - Startups: default max 1 active contact
        # - Mid-size & Large product companies: default max 5 different contacts
        company_size = (opp.get("company_size") or "startup").lower()
        max_per_company = (
            cfg.max_contacts_startup
            if company_size == "startup"
            else cfg.max_contacts_mid_large
        )
        active_statuses = [
            "pending_approval",
            "editing",
            "held",
            "approved",
            "sent",
            "replied",
            "interview",
            "closed",
        ]
        if (
            max_per_company > 0
            and db.count_threads_for_company(opp["company_name"], statuses=active_statuses)
            >= max_per_company
        ):
            logger.info(
                "Skipping %s — already at company cap (%s contact(s) for size=%s).",
                opp["company_name"],
                max_per_company,
                company_size,
            )
            skipped_cap += 1
            db.update_opportunity(opp["id"], {"status": "skipped"})
            continue

        contact_info = await enr.enrich_opportunity(opp)
        if not contact_info:
            skipped_no_email += 1
            db.update_opportunity(opp["id"], {"status": "skipped"})
            continue

        if (not is_valid_outreach_email(contact_info.get("email", ""))
                or (contact_info.get("email_source") != "direct"
                    and (not is_relevant_contact_title(contact_info.get("title")) or not contact_info.get("verified")))):
            skipped_unverified += 1
            db.update_opportunity(opp["id"], {"status": "skipped"})
            continue

        # Balanced bounce protection:
        # - Always block guessed pattern emails (careers@/founders@) and support/contact/info (filtered in enrichment.py).
        # - Allow direct post emails, verified=True emails, and high-confidence (>=75) provider emails (catches valid catch-all domains).
        if cfg.require_verified_email:
            source = contact_info.get("email_source")
            is_verified = bool(contact_info.get("verified", False))
            conf = int(contact_info.get("email_confidence", 0))
            allowed = source == "direct" or is_verified
            if not allowed:
                logger.info(
                    "Skipping %s — low-confidence/unverified email (%s, verified=%s, conf=%s: %s).",
                    opp["company_name"],
                    source,
                    is_verified,
                    conf,
                    contact_info.get("email"),
                )
                skipped_unverified += 1
                db.update_opportunity(opp["id"], {"status": "skipped"})
                continue

        normalized_email = contact_info["email"].strip().lower()
        contact_info["email"] = normalized_email
        if db.has_thread_for_email(
            normalized_email,
            statuses=[
                "pending_approval",
                "editing",
                "held",
                "approved",
                "sent",
                "replied",
                "interview",
                "bounced",
                "closed",
                "skipped",
            ],
        ):
            logger.info(
                "Skipping %s (%s) — email %s already has a draft or sent thread.",
                opp["company_name"],
                opp["role_title"],
                normalized_email,
            )
            skipped_dup += 1
            db.update_opportunity(opp["id"], {"status": "skipped"})
            continue

        contact = db.create_contact(
            opportunity_id=opp["id"],
            email=contact_info["email"],
            full_name=contact_info.get("full_name"),
            title=contact_info.get("title"),
            email_source=contact_info["email_source"],
            email_confidence=contact_info["email_confidence"],
            verified=contact_info["verified"],
        )
        enriched_count += 1

        if cfg.llm_configured:
            research: List[Dict[str, str]] = []
            company_key = (opp["company_name"].strip().lower(), opp["role_title"].strip().lower())
            if company_key in research_cache:
                research = research_cache[company_key]
            elif cfg.serper_configured and not cfg.dry_run and research_queries < max(0, cfg.company_research_max_queries_per_run):
                research_queries += 1
                try:
                    query = research_query(opp["company_name"], opp["role_title"], opp.get("post_text") or "")
                    hits = await disc.search_serper(query, num=8)
                    research = select_research(opp["company_name"], hits)
                except Exception:
                    logger.warning("Company research failed for %s", opp["company_name"], exc_info=True)
                research_cache[company_key] = research
            draft = await model.draft_initial_email(
                company_name=opp["company_name"],
                role_title=opp["role_title"],
                recipient_name=contact_info.get("full_name"),
                source=opp["source"],
                context_text=opp.get("post_text") or "",
                job_url=opp.get("job_url"),
                company_research=research,
            )
        else:
            draft = {
                "subject": f"{opp['role_title']} at {opp['company_name']}",
                "body": (
                    f"Hi {contact_info.get('full_name') or 'there'},\n\n"
                    f"I saw the {opp['role_title']} opening at {opp['company_name']}. "
                    "Could you point me toward the right person to speak with about the role?\n\nThanks!"
                ),
            }

        thread = db.create_thread(
            opportunity_id=opp["id"],
            contact_id=contact["id"],
            company_name=opp["company_name"],
            role_title=opp["role_title"],
            recipient_name=contact_info.get("full_name"),
            recipient_email=contact_info["email"],
            subject=draft["subject"],
            initial_draft_body=draft["body"],
            status="pending_approval",
        )
        db.update_opportunity(opp["id"], {"status": "queued"})

        if cfg.llm_configured and research:
            db.set_bot_state(f"research:{thread['id']}", json.dumps(research))

        if send_notifications:
            await messenger.send_draft_preview(
                to_phone=target_chat,
                thread_id=thread["id"],
                company_name=opp["company_name"],
                role_title=opp["role_title"],
                recipient_email=contact_info["email"],
                subject=draft["subject"],
                body=draft["body"],
                remaining_slots=remaining_slots,
            )
        drafted.append(f"{opp['company_name']} ({contact_info['email_source']})")

    return {
        "discovered": len(raw_items),
        "saved": len(saved),
        "scored": scored_count,
        "candidates": len(candidates),
        "enriched": enriched_count,
        "drafted": drafted,
        "company_research_queries": research_queries,
        "skipped": {
            "no_email": skipped_no_email,
            "pattern_only": skipped_unverified,
            "company_cap": skipped_cap,
            "duplicate_email": skipped_dup,
        },
    }


def create_scheduler(settings: Optional[Settings] = None) -> AsyncIOScheduler:
    cfg = settings or get_settings()
    scheduler = AsyncIOScheduler(timezone=cfg.timezone)

    async def _job_discover():
        # Run silently at 12:00 AM IST — save drafts to Supabase without buzzing Telegram.
        # Cards are delivered together at 6:00 AM IST by _job_morning_delivery.
        logger.info("Running nightly 12:00 AM discovery pipeline (silent)...")
        res = await run_discovery_pipeline(settings=cfg, send_notifications=False)
        logger.info("Nightly discovery pipeline done (queued for 6 AM): %s", res)

    async def _job_morning_delivery():
        logger.info("Delivering 6:00 AM IST morning draft cards to Telegram...")
        db = get_repository(cfg)
        messenger, target_chat = _get_messenger(cfg)
        pending = db.list_threads(status="pending_approval", limit=cfg.max_drafts_per_run)
        usage = db.get_daily_usage()
        remaining_slots = max(0, cfg.daily_first_email_cap - usage["first_emails_sent"])

        await messenger.send_text(target_chat, digest(db))

        jobs = unique_saved_jobs(db.list_opportunities(limit=1000), cfg.min_match_score)[:5]
        if jobs:
            lines = ["Today's job shortlist (check each listing before applying):"]
            for job in jobs:
                lines.append(f"\n{job['id'][:8]} | {job['company_name']} | {job['role_title']} ({job['match_score']}/100)\n{(job.get('match_reason') or 'Review the listing for fit.')[:140]}\n{job['job_url']}")
            lines.append("\nSend `jobs` for more; use `applied <id>` after applying.")
            await messenger.send_text(target_chat, "\n".join(lines))

        if not pending:
            await messenger.send_text(
                target_chat,
                "Good morning! No new verified drafts are queued from last night's sweep. "
                "Send `find` anytime to run a fresh search.",
            )
            return

        for thread in pending:
            await messenger.send_draft_preview(
                to_phone=target_chat,
                thread_id=thread["id"],
                company_name=thread["company_name"],
                role_title=thread["role_title"],
                recipient_email=thread["recipient_email"],
                subject=thread["subject"],
                body=thread["initial_draft_body"],
                remaining_slots=remaining_slots,
            )

        await messenger.send_text(
            target_chat,
            f"Good morning! {len(pending)} ready draft(s) from last night's 12:00 AM sweep are above.\n"
            f"Slots left today: {remaining_slots}/{cfg.daily_first_email_cap}.\n"
            "Reply `send all` to approve them, `hold <company>` to exclude one, or tap Send / Edit / Skip on each.",
        )

    async def _job_followups():
        logger.info("Running scheduled zero-tap follow-up worker...")
        worker = FollowUpWorker(settings=cfg)
        res = await worker.run_once(ignore_window=False)
        if res.sent or res.cancelled_replied or res.errors:
            messenger, target_chat = _get_messenger(cfg)
            lines = ["Auto Follow-Up Update"]
            if res.sent:
                lines.append("Sent: " + ", ".join(res.sent))
            if res.cancelled_replied:
                lines.append("Replies detected (stopped): " + ", ".join(res.cancelled_replied))
            if res.errors:
                lines.append("Follow-ups need attention: " + "; ".join(res.errors))
            await messenger.send_text(target_chat, "\n".join(lines))

    async def _job_inbox_sync():
        logger.info("Running scheduled Gmail inbox monitor...")
        messenger, target_chat = _get_messenger(cfg)
        monitor = InboxMonitor(settings=cfg)
        res = await monitor.sync_once(messenger=messenger, target_chat=target_chat)
        if res.errors:
            await messenger.send_text(target_chat, f"Inbox monitoring failed for {res.errors} thread(s); check Gmail connection and logs.")
        logger.info("Inbox sync done: checked=%s updated=%s", res.checked, res.updated)

    async def _job_weekly():
        messenger, target_chat = _get_messenger(cfg)
        await messenger.send_text(target_chat, weekly_summary(get_repository(cfg)))

    scheduler.add_job(
        _job_discover,
        "cron",
        hour=cfg.discovery_cron_hour,
        minute=cfg.discovery_cron_minute,
        id="flowdoor_discovery",
        replace_existing=True,
    )
    scheduler.add_job(
        _job_morning_delivery,
        "cron",
        hour=cfg.morning_digest_hour,
        minute=cfg.morning_digest_minute,
        id="flowdoor_morning_delivery",
        replace_existing=True,
    )
    scheduler.add_job(
        _job_followups,
        "interval",
        hours=cfg.followup_interval_hours,
        id="flowdoor_followups",
        replace_existing=True,
    )
    scheduler.add_job(_job_weekly, "cron", day_of_week="mon", hour=cfg.morning_digest_hour,
                      minute=cfg.morning_digest_minute, id="flowdoor_weekly", replace_existing=True)
    return scheduler

