from __future__ import annotations

import logging
from typing import Any, Dict, List, Optional

import httpx

from app.config import Settings, get_settings

logger = logging.getLogger(__name__)

MAX_TELEGRAM_TEXT_LEN = 4096


class TelegramService:
    """Async client for the Telegram Bot API matching WhatsAppService's interface."""

    def __init__(self, settings: Optional[Settings] = None) -> None:
        self.settings = settings or get_settings()

    @property
    def _base_url(self) -> str:
        return f"https://api.telegram.org/bot{self.settings.telegram_bot_token}"

    async def _post(
        self, method: str, payload: Dict[str, Any], timeout: float = 20.0
    ) -> Dict[str, Any]:
        if self.settings.dry_run or not self.settings.telegram_configured:
            logger.info("[DRY-RUN Telegram] %s payload=%s", method, payload)
            return {
                "dry_run": True,
                "ok": True,
                "result": {"message_id": 0},
                "payload": payload,
            }

        async with httpx.AsyncClient(timeout=timeout) as client:
            resp = await client.post(f"{self._base_url}/{method}", json=payload)
            if resp.is_error:
                logger.error("Telegram API error %s (%s): %s", resp.status_code, method, resp.text)
            resp.raise_for_status()
            return resp.json()

    async def send_text(self, to_phone: str, text: str) -> Dict[str, Any]:
        """Send a plain message to a Telegram chat_id (named to_phone for interface parity)."""
        # Strip WhatsApp-style *bold* markers so plain Telegram messages stay clean
        cleaned = text.replace("*", "")
        payload = {
            "chat_id": to_phone,
            "text": cleaned[:MAX_TELEGRAM_TEXT_LEN],
            "disable_web_page_preview": True,
        }
        return await self._post("sendMessage", payload)

    async def send_document_text(self, to_phone: str, filename: str, content: str) -> Dict[str, Any]:
        if self.settings.dry_run or not self.settings.telegram_configured:
            return {"ok": True, "dry_run": True}
        async with httpx.AsyncClient(timeout=30.0) as client:
            response = await client.post(
                f"{self._base_url}/sendDocument",
                data={"chat_id": to_phone},
                files={"document": (filename, content.encode("utf-8"), "text/plain")},
            )
            response.raise_for_status()
            return response.json()

    async def send_job_card(self, to_phone: str, job: Dict[str, Any]) -> Dict[str, Any]:
        from app.services.mission import resume_variant
        variant = f"Resume suggestion: {resume_variant(job['role_title'])}\n" if self.settings.mission_january_enabled else ""
        text = (f"{job['company_name']} — {job['role_title']}\n"
                f"Match: {job.get('match_score', 0)}/100 | {job.get('application_status', 'saved')}\n"
                f"{variant}{job.get('match_reason') or 'Review the listing for fit.'}\n{job.get('job_url') or ''}")
        return await self._post("sendMessage", {"chat_id": to_phone, "text": text[:MAX_TELEGRAM_TEXT_LEN],
            "disable_web_page_preview": True, "reply_markup": {"inline_keyboard": [[
                {"text": "Applied", "callback_data": f"jobapplied:{job['id']}"},
                {"text": "Skip job", "callback_data": f"jobskip:{job['id']}"},
            ]]}})

    async def send_draft_preview(
        self,
        to_phone: str,
        thread_id: str,
        company_name: str,
        role_title: str,
        recipient_email: str,
        subject: str,
        body: str,
        remaining_slots: int,
    ) -> Dict[str, Any]:
        """Send an email draft with inline Send / Edit / Skip buttons."""
        header = (
            f"{company_name} — {role_title}\n"
            f"To: {recipient_email}\n"
            f"Subject: {subject}\n"
            f"Slots left today: {remaining_slots}\n\n"
        )
        available = MAX_TELEGRAM_TEXT_LEN - len(header)
        body_snippet = body.strip()
        if len(body_snippet) > available:
            body_snippet = body_snippet[: max(0, available - 3)].rstrip() + "..."

        payload = {
            "chat_id": to_phone,
            "text": f"{header}{body_snippet}",
            "disable_web_page_preview": True,
            "reply_markup": {
                "inline_keyboard": [
                    [
                        {"text": "Send", "callback_data": f"send:{thread_id}"},
                        {"text": "Edit", "callback_data": f"edit:{thread_id}"},
                        {"text": "Skip", "callback_data": f"skip:{thread_id}"},
                    ]
                ]
            },
        }
        return await self._post("sendMessage", payload)

    async def answer_callback_query(
        self, callback_query_id: str, text: str = ""
    ) -> Dict[str, Any]:
        payload: Dict[str, Any] = {"callback_query_id": callback_query_id}
        if text:
            payload["text"] = text[:200]
        return await self._post("answerCallbackQuery", payload)

    async def get_updates(
        self, offset: Optional[int] = None, timeout: int = 25
    ) -> List[Dict[str, Any]]:
        if not self.settings.telegram_configured:
            return []
        payload: Dict[str, Any] = {
            "timeout": timeout,
            "allowed_updates": ["message", "callback_query"],
        }
        if offset is not None:
            payload["offset"] = offset
        data = await self._post("getUpdates", payload, timeout=timeout + 10)
        return data.get("result", []) if isinstance(data, dict) else []

    async def delete_webhook(self) -> Dict[str, Any]:
        """Ensure long polling works even if a webhook was previously set."""
        return await self._post("deleteWebhook", {"drop_pending_updates": False})

