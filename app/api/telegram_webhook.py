from __future__ import annotations

import asyncio
import hmac
import logging
from typing import Any, Dict, Optional

from fastapi import APIRouter, HTTPException, Request

from app.agent.commands import WhatsAppCommandHandler
from app.config import Settings, get_settings
from app.services.telegram import TelegramService

logger = logging.getLogger(__name__)
router = APIRouter(prefix="/webhooks/telegram", tags=["telegram"])


async def process_telegram_update(
    update: Dict[str, Any],
    settings: Optional[Settings] = None,
    telegram: Optional[TelegramService] = None,
    handler: Optional[WhatsAppCommandHandler] = None,
) -> Optional[str]:
    """Process one Telegram Update object (used by both webhook and long polling)."""
    cfg = settings or get_settings()
    tg = telegram or TelegramService(cfg)
    cmd_handler = handler or WhatsAppCommandHandler(settings=cfg, whatsapp=tg)

    allowed_chat = str(cfg.telegram_allowed_chat_id).strip()

    # 1. Inline button tap (Send / Edit / Skip)
    callback = update.get("callback_query")
    if callback:
        cb_id = str(callback.get("id", ""))
        data = str(callback.get("data", ""))
        message = callback.get("message", {})
        chat_id = str(message.get("chat", {}).get("id", ""))

        if allowed_chat and chat_id != allowed_chat:
            logger.warning("Ignoring Telegram callback from unauthorized chat_id=%s", chat_id)
            if cb_id:
                await tg.answer_callback_query(cb_id, "Unauthorized chat.")
            return None

        if cb_id:
            await tg.answer_callback_query(cb_id, "Processing...")
        return await cmd_handler.handle_button(chat_id, data)

    # 2. Text message (commands, edit text, /start)
    message = update.get("message")
    if message:
        chat_id = str(message.get("chat", {}).get("id", ""))
        text = str(message.get("text", "")).strip()
        if not text:
            return None

        if allowed_chat and chat_id != allowed_chat:
            logger.warning(
                "Ignoring Telegram message from unauthorized chat_id=%s (set TELEGRAM_ALLOWED_CHAT_ID=%s to allow)",
                chat_id,
                chat_id,
            )
            return None

        # Helpful hint if user sends /start (especially handy for grabbing their chat_id)
        if text.lower() == "/start":
            msg = (
                f"Connected to FlowDoor AI!\n"
                f"Your chat ID: {chat_id}\n\n"
                "Commands:\n"
                "- today / weekly - daily actions and recent outcomes\n"
                "- add job <url> | <company> | <role> | <description> - save a job\n"
                "- fit <id> / resume <id> / referral <id> - prepare an application\n"
                "- filters / boards - adjust search preferences and company feeds\n"
                "- jobs - view your ranked job shortlist and links\n"
                "- applied <id> / interview <id> / rejected <id> / offer <id> - track applications\n"
                "- applications - view your tracked applications\n"
                "- Tap Send / Edit / Skip on any draft card\n"
                "- find / more companies — discover fresh 0-3 yr verified leads\n"
                "- pending — list drafts waiting for approval\n"
                "- send all — approve all pending drafts up to today's cap\n"
                "- hold <company> — exclude a pending draft from send all\n"
                "- inbox — check Gmail for replies, interviews & bounces\n"
                "- slots — check today's remaining email slots\n"
                "- stats — view outreach pipeline counts\n"
                "- pause / resume — kill switch for sending"
            )
            await tg.send_text(chat_id, msg)
            return msg

        return await cmd_handler.handle_text(chat_id, text)

    return None


@router.post("")
async def receive_telegram_webhook(request: Request) -> Dict[str, Any]:
    """Handle incoming Telegram Bot API webhook updates."""
    settings = get_settings()
    if settings.telegram_webhook_secret:
        provided = request.headers.get("X-Telegram-Bot-Api-Secret-Token", "")
        if not hmac.compare_digest(provided, settings.telegram_webhook_secret):
            raise HTTPException(status_code=403, detail="Invalid Telegram webhook secret")

    update = await request.json()
    result = await process_telegram_update(update, settings=settings)
    return {"status": "ok", "result": result}


async def run_telegram_polling(stop_event: asyncio.Event, settings: Settings) -> None:
    """Background long-polling loop so Telegram works locally with zero tunnel."""
    tg = TelegramService(settings)
    offset: Optional[int] = None

    try:
        await tg.delete_webhook()
    except Exception as exc:
        logger.warning("Could not clear Telegram webhook before polling: %s", exc)

    logger.info("Telegram long-polling started (no Cloudflare Tunnel needed!).")
    while not stop_event.is_set():
        try:
            updates = await tg.get_updates(offset=offset, timeout=20)
            for upd in updates:
                upd_id = upd.get("update_id")
                if upd_id is not None:
                    offset = int(upd_id) + 1
                try:
                    await process_telegram_update(upd, settings=settings, telegram=tg)
                except Exception as exc:
                    logger.exception("Error processing Telegram update %s: %s", upd_id, exc)
        except asyncio.CancelledError:
            break
        except Exception as exc:
            logger.warning("Telegram polling error: %s — retrying in 3s", exc)
            try:
                await asyncio.wait_for(stop_event.wait(), timeout=3.0)
            except asyncio.TimeoutError:
                pass

    logger.info("Telegram long-polling stopped.")
