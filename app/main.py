from __future__ import annotations

import asyncio
import logging
from contextlib import asynccontextmanager
from typing import Optional

from fastapi import FastAPI
from pydantic import BaseModel, EmailStr

from app.api.telegram_webhook import router as telegram_router, run_telegram_polling
from app.api.whatsapp_webhook import router as whatsapp_router
from app.config import get_settings
from app.db.client import get_repository
from app.scheduler import create_scheduler, run_discovery_pipeline
from app.services.followup_worker import FollowUpWorker
from app.services.inbox_monitor import InboxMonitor
from app.services.llm import LLMService
from app.services.telegram import TelegramService
from app.services.whatsapp import WhatsAppService

logging.basicConfig(
    level=logging.INFO,
    format="%(asctime)s [%(levelname)s] %(name)s: %(message)s",
)
# Prevent httpx from logging Telegram Bot API URLs containing the bot token
logging.getLogger("httpx").setLevel(logging.WARNING)
logging.getLogger("httpcore").setLevel(logging.WARNING)
logger = logging.getLogger(__name__)


@asynccontextmanager
async def lifespan(_app: FastAPI):
    cfg = get_settings()
    stop_event = asyncio.Event()
    polling_task: Optional[asyncio.Task] = None

    async def monitor_inbox():
        while not stop_event.is_set():
            try:
                messenger = TelegramService(cfg) if cfg.messaging_channel.lower() == "telegram" else WhatsAppService(cfg)
                target = cfg.telegram_allowed_chat_id if cfg.messaging_channel.lower() == "telegram" else cfg.whatsapp_user_phone
                if not cfg.composio_configured:
                    raise RuntimeError("Gmail connection is not configured")
                if cfg.dry_run:
                    raise RuntimeError("Dry-run mode cannot monitor Gmail")
                if not target:
                    raise RuntimeError("Inbox alert destination is not configured")
                result = await InboxMonitor(settings=cfg).sync_once(messenger=messenger, target_chat=target)
                if result.errors:
                    await messenger.send_text(target, f"Inbox monitoring failed for {result.errors} thread(s); check the Gmail connection.")
            except Exception:
                logger.exception("Background inbox monitoring failed")
                try:
                    if target:
                        await messenger.send_text(target, "Inbox monitoring failed. Check the Gmail connection and application logs.")
                except Exception:
                    logger.exception("Could not deliver inbox monitoring failure alert")
            try:
                await asyncio.wait_for(stop_event.wait(), timeout=300)
            except asyncio.TimeoutError:
                pass

    inbox_task = asyncio.create_task(monitor_inbox())

    if (
        cfg.messaging_channel.lower() == "telegram"
        and cfg.telegram_polling
        and cfg.telegram_configured
    ):
        polling_task = asyncio.create_task(run_telegram_polling(stop_event, cfg))
    else:
        logger.info(
            "Telegram polling disabled (channel=%s, polling=%s, configured=%s)",
            cfg.messaging_channel,
            cfg.telegram_polling,
            cfg.telegram_configured,
        )

    scheduler = None
    if cfg.scheduler_enabled:
        scheduler = create_scheduler(cfg)
        scheduler.start()
        _app.state.scheduler = scheduler
        job_times = {
            j.id: j.next_run_time.isoformat() if j.next_run_time else None
            for j in scheduler.get_jobs()
        }
        logger.info("APScheduler started (tz=%s). Next runs: %s", cfg.timezone, job_times)
    else:
        _app.state.scheduler = None
        logger.warning("APScheduler is DISABLED (set SCHEDULER_ENABLED=true in Railway Variables!).")

    try:
        yield
    finally:
        if scheduler is not None:
            scheduler.shutdown(wait=False)
        stop_event.set()
        inbox_task.cancel()
        try:
            await inbox_task
        except asyncio.CancelledError:
            pass
        if polling_task is not None:
            polling_task.cancel()
            try:
                await polling_task
            except asyncio.CancelledError:
                pass


app = FastAPI(
    title="FlowDoor AI",
    description="Telegram/WhatsApp-controlled job outreach & referral automation agent",
    version="0.2.0",
    lifespan=lifespan,
)
app.include_router(telegram_router)
app.include_router(whatsapp_router)


class TestDraftRequest(BaseModel):
    company_name: str = "Razorpay"
    role_title: str = "Backend Engineer"
    recipient_name: Optional[str] = "Ananya"
    recipient_email: EmailStr = "test@example.com"
    subject: str = "Quick question about Backend Engineer referral at Razorpay"
    body: str = (
        "Hi Ananya,\n\n"
        "Saw your LinkedIn post offering referrals at Razorpay. I'd love to be considered "
        "for the Backend Engineer role — I've attached my resume for quick context.\n\n"
        "Thanks!"
    )


@app.get("/health")
async def health():
    cfg = get_settings()
    sched = getattr(app.state, "scheduler", None)
    next_runs = (
        {
            j.id: j.next_run_time.isoformat() if j.next_run_time else None
            for j in sched.get_jobs()
        }
        if sched is not None
        else {}
    )
    return {
        "status": "ok",
        "env": cfg.app_env,
        "dry_run": cfg.dry_run,
        "messaging_channel": cfg.messaging_channel.lower(),
        "storage": "supabase" if cfg.supabase_configured else "in_memory",
        "telegram_configured": cfg.telegram_configured,
        "whatsapp_configured": cfg.whatsapp_configured,
        "composio_configured": cfg.composio_configured,
        "scheduler_enabled": cfg.scheduler_enabled,
        "timezone": cfg.timezone,
        "next_scheduled_runs": next_runs,
    }


@app.post("/api/dev/send-test-draft")
async def send_test_draft(req: TestDraftRequest):
    """Create a sample draft and push an interactive Send / Edit / Skip card."""
    cfg = get_settings()
    repo = get_repository(cfg)
    channel = cfg.messaging_channel.lower()

    contact = repo.create_contact(
        email=str(req.recipient_email),
        full_name=req.recipient_name,
        email_source="manual",
        email_confidence=100,
        verified=True,
    )
    thread = repo.create_thread(
        contact_id=contact["id"],
        company_name=req.company_name,
        role_title=req.role_title,
        recipient_name=req.recipient_name,
        recipient_email=str(req.recipient_email),
        subject=req.subject,
        initial_draft_body=req.body,
        status="pending_approval",
    )

    usage = repo.get_daily_usage()
    remaining = max(0, cfg.daily_first_email_cap - usage["first_emails_sent"])

    if channel == "telegram":
        tg = TelegramService(cfg)
        target_chat = cfg.telegram_allowed_chat_id or "0"
        resp = await tg.send_draft_preview(
            to_phone=target_chat,
            thread_id=thread["id"],
            company_name=thread["company_name"],
            role_title=thread["role_title"],
            recipient_email=thread["recipient_email"],
            subject=thread["subject"],
            body=thread["initial_draft_body"],
            remaining_slots=remaining,
        )
        return {
            "channel": "telegram",
            "thread_id": thread["id"],
            "status": thread["status"],
            "telegram": resp,
        }

    whatsapp = WhatsAppService(cfg)
    target_phone = cfg.whatsapp_user_phone or "910000000000"
    wa_resp = await whatsapp.send_draft_preview(
        to_phone=target_phone,
        thread_id=thread["id"],
        company_name=thread["company_name"],
        role_title=thread["role_title"],
        recipient_email=thread["recipient_email"],
        subject=thread["subject"],
        body=thread["initial_draft_body"],
        remaining_slots=remaining,
    )
    return {
        "channel": "whatsapp",
        "thread_id": thread["id"],
        "status": thread["status"],
        "whatsapp": wa_resp,
    }


class AIDraftRequest(BaseModel):
    company_name: str = "Razorpay"
    role_title: str = "Backend Engineer"
    recipient_name: Optional[str] = "Ananya"
    recipient_email: EmailStr = "test@example.com"
    source: str = "linkedin_referral"
    context_text: str = (
        "Happy to refer folks for Backend Engineer roles at Razorpay. "
        "Send me your resume and role link."
    )
    job_url: Optional[str] = None


@app.post("/api/dev/draft-with-ai")
async def draft_with_ai(req: AIDraftRequest):
    """Use the configured LLM (AgentRouter/Gemini) to draft a tailored email and send it to Telegram/WhatsApp."""
    cfg = get_settings()
    repo = get_repository(cfg)
    llm = LLMService(cfg)

    draft = await llm.draft_initial_email(
        company_name=req.company_name,
        role_title=req.role_title,
        recipient_name=req.recipient_name,
        source=req.source,
        context_text=req.context_text,
        job_url=req.job_url,
    )

    contact = repo.create_contact(
        email=str(req.recipient_email),
        full_name=req.recipient_name,
        email_source="manual",
        email_confidence=100,
        verified=True,
    )
    thread = repo.create_thread(
        contact_id=contact["id"],
        company_name=req.company_name,
        role_title=req.role_title,
        recipient_name=req.recipient_name,
        recipient_email=str(req.recipient_email),
        subject=draft["subject"],
        initial_draft_body=draft["body"],
        status="pending_approval",
    )

    usage = repo.get_daily_usage()
    remaining = max(0, cfg.daily_first_email_cap - usage["first_emails_sent"])
    if cfg.messaging_channel.lower() == "telegram":
        tg = TelegramService(cfg)
        msg_resp = await tg.send_draft_preview(
            to_phone=cfg.telegram_allowed_chat_id or "0",
            thread_id=thread["id"],
            company_name=thread["company_name"],
            role_title=thread["role_title"],
            recipient_email=thread["recipient_email"],
            subject=thread["subject"],
            body=thread["initial_draft_body"],
            remaining_slots=remaining,
        )
    else:
        wa = WhatsAppService(cfg)
        msg_resp = await wa.send_draft_preview(
            to_phone=cfg.whatsapp_user_phone or "910000000000",
            thread_id=thread["id"],
            company_name=thread["company_name"],
            role_title=thread["role_title"],
            recipient_email=thread["recipient_email"],
            subject=thread["subject"],
            body=thread["initial_draft_body"],
            remaining_slots=remaining,
        )

    return {
        "thread_id": thread["id"],
        "model": cfg.llm_model if cfg.llm_provider != "gemini" else cfg.gemini_model,
        "draft": draft,
        "messaging": msg_resp,
    }


@app.post("/api/dev/run-followups")
async def run_followups(ignore_window: bool = True):
    """Manually trigger the zero-tap follow-up worker once."""
    worker = FollowUpWorker(settings=get_settings())
    result = await worker.run_once(ignore_window=ignore_window)
    return {
        "sent": result.sent,
        "cancelled_replied": result.cancelled_replied,
        "errors": result.errors,
        "skipped_reason": result.skipped_reason,
    }


@app.post("/api/pipeline/discover")
async def trigger_discovery(max_drafts: Optional[int] = None):
    """Run the 6-source discovery -> score -> waterfall enrich -> draft -> notify pipeline."""
    return await run_discovery_pipeline(settings=get_settings(), max_drafts=max_drafts)


@app.post("/api/pipeline/check-inbox")
async def trigger_inbox_check():
    """Poll Composio Gmail for replies/interviews/bounces/OOO and send Telegram alerts."""
    cfg = get_settings()
    monitor = InboxMonitor(settings=cfg)
    if cfg.messaging_channel.lower() == "telegram":
        messenger = TelegramService(cfg)
        target = cfg.telegram_allowed_chat_id or "0"
    else:
        messenger = WhatsAppService(cfg)
        target = cfg.whatsapp_user_phone or "910000000000"
    res = await monitor.sync_once(messenger=messenger, target_chat=target)
    return {
        "checked": res.checked,
        "updated": res.updated,
        "alerts_sent": res.alerts_sent,
    }


@app.get("/api/opportunities")
async def list_opportunities(
    status: Optional[str] = None, min_score: int = 0, limit: int = 50
):
    """List discovered opportunities ranked by match_score."""
    repo = get_repository(get_settings())
    return {"items": repo.list_opportunities(status=status, min_score=min_score, limit=limit)}
