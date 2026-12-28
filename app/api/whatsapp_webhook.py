from __future__ import annotations

import hashlib
import hmac
import logging
from typing import Any, Dict, List

from fastapi import APIRouter, HTTPException, Query, Request, Response

from app.agent.commands import WhatsAppCommandHandler
from app.config import get_settings

logger = logging.getLogger(__name__)
router = APIRouter(prefix="/webhooks/whatsapp", tags=["whatsapp"])


def _verify_signature(body: bytes, signature_header: str, app_secret: str) -> bool:
    if not app_secret:
        return True
    if not signature_header or not signature_header.startswith("sha256="):
        return False
    expected = hmac.new(
        app_secret.encode("utf-8"), body, hashlib.sha256
    ).hexdigest()
    provided = signature_header.split("sha256=", 1)[1].strip()
    return hmac.compare_digest(expected, provided)


@router.get("")
async def verify_webhook(
    hub_mode: str = Query(default="", alias="hub.mode"),
    hub_verify_token: str = Query(default="", alias="hub.verify_token"),
    hub_challenge: str = Query(default="", alias="hub.challenge"),
) -> Response:
    """Meta webhook verification handshake."""
    settings = get_settings()
    if hub_mode == "subscribe" and hmac.compare_digest(
        hub_verify_token, settings.whatsapp_verify_token
    ):
        return Response(content=hub_challenge, media_type="text/plain", status_code=200)
    raise HTTPException(status_code=403, detail="Webhook verification failed")


@router.post("")
async def receive_webhook(request: Request) -> Dict[str, Any]:
    """Handle incoming Meta WhatsApp Cloud API messages and button taps."""
    settings = get_settings()
    raw_body = await request.body()
    sig = request.headers.get("X-Hub-Signature-256", "")
    if not _verify_signature(raw_body, sig, settings.whatsapp_app_secret):
        raise HTTPException(status_code=403, detail="Invalid X-Hub-Signature-256")

    payload = await request.json()
    handler = WhatsAppCommandHandler(settings=settings)
    actions_taken: List[str] = []

    for entry in payload.get("entry", []):
        for change in entry.get("changes", []):
            value = change.get("value", {})
            for status_event in value.get("statuses", []):
                st = status_event.get("status")
                recipient = status_event.get("recipient_id")
                errors = status_event.get("errors")
                if errors or st == "failed":
                    logger.error(
                        "WhatsApp delivery FAILED for %s (status=%s): %s",
                        recipient,
                        st,
                        errors,
                    )
                else:
                    logger.info(
                        "WhatsApp delivery status for %s: %s", recipient, st
                    )
            for message in value.get("messages", []):
                sender = message.get("from", "")
                if (
                    settings.whatsapp_user_phone
                    and sender != settings.whatsapp_user_phone
                ):
                    logger.warning("Ignoring WhatsApp message from unauthorized number: %s", sender)
                    continue

                msg_type = message.get("type")
                if msg_type == "interactive":
                    interactive = message.get("interactive", {})
                    if interactive.get("type") == "button_reply":
                        btn_id = interactive.get("button_reply", {}).get("id", "")
                        result = await handler.handle_button(sender, btn_id)
                        actions_taken.append(result)
                elif msg_type == "text":
                    body = message.get("text", {}).get("body", "")
                    result = await handler.handle_text(sender, body)
                    actions_taken.append(result)

    return {"status": "ok", "processed": len(actions_taken), "results": actions_taken}
