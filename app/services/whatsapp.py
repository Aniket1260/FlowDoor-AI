from __future__ import annotations

import logging
from typing import Any, Dict, Optional

import httpx

from app.config import Settings, get_settings

logger = logging.getLogger(__name__)

# Meta WhatsApp Cloud API limits for interactive button messages
MAX_INTERACTIVE_BODY_LEN = 1024
MAX_BUTTON_TITLE_LEN = 20


class WhatsAppService:
    """Thin async client for the Meta WhatsApp Business Cloud API (Direct)."""

    def __init__(self, settings: Optional[Settings] = None) -> None:
        self.settings = settings or get_settings()

    @property
    def _messages_url(self) -> str:
        return (
            f"https://graph.facebook.com/{self.settings.whatsapp_graph_api_version}"
            f"/{self.settings.whatsapp_phone_number_id}/messages"
        )

    @property
    def _headers(self) -> Dict[str, str]:
        return {
            "Authorization": f"Bearer {self.settings.whatsapp_access_token}",
            "Content-Type": "application/json",
        }

    async def _post(self, payload: Dict[str, Any]) -> Dict[str, Any]:
        if self.settings.dry_run or not self.settings.whatsapp_configured:
            logger.info("[DRY-RUN WhatsApp] Would send payload: %s", payload)
            return {
                "dry_run": True,
                "messages": [{"id": "wamid.dry_run_mock"}],
                "payload": payload,
            }

        async with httpx.AsyncClient(timeout=20.0) as client:
            resp = await client.post(
                self._messages_url, headers=self._headers, json=payload
            )
            if resp.is_error:
                logger.error("WhatsApp API error %s: %s", resp.status_code, resp.text)
            resp.raise_for_status()
            return resp.json()

    async def send_text(self, to_phone: str, text: str) -> Dict[str, Any]:
        payload = {
            "messaging_product": "whatsapp",
            "recipient_type": "individual",
            "to": to_phone,
            "type": "text",
            "text": {"preview_url": False, "body": text[:4096]},
        }
        return await self._post(payload)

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
        """Send an interactive approval card with Send / Edit / Skip buttons."""
        header = (
            f"*{company_name}* — {role_title}\n"
            f"To: {recipient_email}\n"
            f"Subject: {subject}\n"
            f"Slots left today: {remaining_slots}\n\n"
        )
        available = MAX_INTERACTIVE_BODY_LEN - len(header)
        body_snippet = body.strip()
        if len(body_snippet) > available:
            body_snippet = body_snippet[: max(0, available - 3)].rstrip() + "..."

        payload = {
            "messaging_product": "whatsapp",
            "recipient_type": "individual",
            "to": to_phone,
            "type": "interactive",
            "interactive": {
                "type": "button",
                "body": {"text": f"{header}{body_snippet}"},
                "action": {
                    "buttons": [
                        {
                            "type": "reply",
                            "reply": {
                                "id": f"send:{thread_id}",
                                "title": "Send"[:MAX_BUTTON_TITLE_LEN],
                            },
                        },
                        {
                            "type": "reply",
                            "reply": {
                                "id": f"edit:{thread_id}",
                                "title": "Edit"[:MAX_BUTTON_TITLE_LEN],
                            },
                        },
                        {
                            "type": "reply",
                            "reply": {
                                "id": f"skip:{thread_id}",
                                "title": "Skip"[:MAX_BUTTON_TITLE_LEN],
                            },
                        },
                    ]
                },
            },
        }
        return await self._post(payload)
