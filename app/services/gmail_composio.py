from __future__ import annotations

import hashlib
import logging
import re
import uuid
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Dict, Optional

import httpx

from app.config import Settings, get_settings

logger = logging.getLogger(__name__)


@dataclass
class SendEmailResult:
    ok: bool
    gmail_thread_id: Optional[str] = None
    gmail_message_id: Optional[str] = None
    dry_run: bool = False
    error: Optional[str] = None
    raw: Optional[Dict[str, Any]] = None


class ComposioGmailService:
    """Sends emails & reads threads through Composio's Gmail Connector (modern SDK)."""

    def __init__(self, settings: Optional[Settings] = None) -> None:
        self.settings = settings or get_settings()
        self._client = None
        # Cache uploaded FileUploadable dict keyed by (path, mtime)
        self._cached_attachment: Optional[Dict[str, Any]] = None
        self._cached_attachment_key: Optional[tuple] = None

    def _get_client(self):
        if self._client is None:
            from composio import Composio

            self._client = Composio(api_key=self.settings.composio_api_key)
        return self._client

    def _resolve_attachment_path(self, resume_path: Optional[Path] = None) -> Optional[Path]:
        path = resume_path or self.settings.resolved_resume_path
        if path and path.exists() and path.is_file():
            return path
        logger.warning("Resume PDF not found at %s — sending without attachment.", path)
        return None

    def _upload_attachment(self, path: Path, tool_slug: str = "GMAIL_SEND_EMAIL") -> Dict[str, str]:
        """Upload local PDF to Composio storage and return a FileUploadable dict."""
        stat = path.stat()
        cache_key = (str(path), stat.st_mtime, tool_slug)
        if self._cached_attachment and self._cached_attachment_key == cache_key:
            return self._cached_attachment

        file_bytes = path.read_bytes()
        file_md5 = hashlib.md5(file_bytes).hexdigest()
        upload_name = "Aniket_Resume.pdf"
        mime_type = "application/pdf"

        url = "https://backend.composio.dev/api/v3.1/files/upload/request"
        headers = {
            "Content-Type": "application/json",
            "x-api-key": self.settings.composio_api_key,
        }
        payload = {
            "toolkit_slug": "gmail",
            "tool_slug": tool_slug,
            "filename": upload_name,
            "mimetype": mime_type,
            "md5": file_md5,
        }
        with httpx.Client(timeout=30.0) as http:
            req_resp = http.post(url, json=payload, headers=headers)
            req_resp.raise_for_status()
            data = req_resp.json()

            storage_key = data["key"]
            presigned_url = data.get("new_presigned_url") or data.get("newPresignedUrl")
            if presigned_url:
                put_resp = http.put(
                    presigned_url,
                    content=file_bytes,
                    headers={"Content-Type": mime_type},
                )
                put_resp.raise_for_status()

        file_obj = {
            "s3key": storage_key,
            "name": upload_name,
            "mimetype": mime_type,
        }
        self._cached_attachment = file_obj
        self._cached_attachment_key = cache_key
        logger.info("Uploaded resume PDF to Composio storage (%s).", storage_key)
        return file_obj

    def send_email(
        self,
        recipient_email: str,
        subject: str,
        body: str,
        attach_resume: bool = True,
        thread_id: Optional[str] = None,
    ) -> SendEmailResult:
        """Send an initial email (with optional resume PDF) or threaded follow-up."""
        attachment_path = self._resolve_attachment_path() if attach_resume else None

        if self.settings.dry_run or not self.settings.composio_configured:
            mock_tid = thread_id or f"dry_thread_{uuid.uuid4().hex[:10]}"
            mock_mid = f"dry_msg_{uuid.uuid4().hex[:10]}"
            logger.info(
                "[DRY-RUN Gmail] To=%s | Subject=%s | Thread=%s | Attachment=%s",
                recipient_email,
                subject,
                mock_tid,
                str(attachment_path) if attachment_path else None,
            )
            return SendEmailResult(
                ok=True,
                gmail_thread_id=mock_tid,
                gmail_message_id=mock_mid,
                dry_run=True,
            )

        try:
            client = self._get_client()
            if thread_id:
                arguments: Dict[str, Any] = {
                    "thread_id": thread_id,
                    "recipient_email": recipient_email,
                    "message_body": body,
                }
                if attachment_path:
                    arguments["attachment"] = self._upload_attachment(
                        attachment_path, tool_slug="GMAIL_REPLY_TO_THREAD"
                    )
                resp = client.tools.execute(
                    slug="GMAIL_REPLY_TO_THREAD",
                    arguments=arguments,
                    user_id=self.settings.composio_entity_id,
                    dangerously_skip_version_check=True,
                )
            else:
                arguments = {
                    "recipient_email": recipient_email,
                    "subject": subject,
                    "body": body,
                }
                if attachment_path:
                    arguments["attachment"] = self._upload_attachment(
                        attachment_path, tool_slug="GMAIL_SEND_EMAIL"
                    )
                resp = client.tools.execute(
                    slug="GMAIL_SEND_EMAIL",
                    arguments=arguments,
                    user_id=self.settings.composio_entity_id,
                    dangerously_skip_version_check=True,
                )

            data = resp.get("data", resp) if isinstance(resp, dict) else {}
            if isinstance(resp, dict) and resp.get("successful") is False:
                return SendEmailResult(
                    ok=False,
                    error=str(resp.get("error") or "Composio Gmail action failed"),
                    raw=resp,
                )

            nested = data.get("response_data", data) if isinstance(data, dict) else {}
            gmail_tid = nested.get("threadId") or nested.get("thread_id") or thread_id
            gmail_mid = nested.get("id") or nested.get("message_id")
            return SendEmailResult(
                ok=True,
                gmail_thread_id=gmail_tid,
                gmail_message_id=gmail_mid,
                raw=resp if isinstance(resp, dict) else None,
            )
        except Exception as exc:
            logger.exception("Failed sending email via Composio Gmail: %s", exc)
            return SendEmailResult(ok=False, error=str(exc))

    def fetch_thread_messages(self, gmail_thread_id: str) -> list[Dict[str, Any]]:
        """Fetch messages in a Gmail thread via Composio."""
        if self.settings.dry_run:
            return []
        if not self.settings.composio_configured:
            raise RuntimeError("Gmail connection is not configured")
        try:
            client = self._get_client()
            resp = client.tools.execute(
                slug="GMAIL_FETCH_MESSAGE_BY_THREAD_ID",
                arguments={"thread_id": gmail_thread_id},
                user_id=self.settings.composio_entity_id,
                dangerously_skip_version_check=True,
            )
            if isinstance(resp, dict) and resp.get("successful") is False:
                raise RuntimeError(str(resp.get("error") or "Gmail thread fetch failed"))
            data = resp.get("data", {}) if isinstance(resp, dict) else {}
            if isinstance(data, dict) and isinstance(data.get("response_data"), dict):
                data = data["response_data"]
            if not isinstance(data, dict) or not isinstance(data.get("messages"), list):
                raise RuntimeError("Gmail returned an unrecognized thread response")
            return data["messages"]
        except Exception as exc:
            logger.exception("Error fetching Gmail thread %s: %s", gmail_thread_id, exc)
            raise RuntimeError("Gmail thread could not be checked") from exc

    def fetch_recent_inbox(self, addresses: list[str]) -> list[Dict[str, Any]]:
        if self.settings.dry_run or not self.settings.composio_configured:
            raise RuntimeError("Gmail inbox search is unavailable")
        client = self._get_client()
        addresses = sorted({a.lower() for a in addresses if re.fullmatch(r"[A-Za-z0-9._%+\-]+@[A-Za-z0-9.\-]+", a)})
        if not addresses:
            return []
        if len(addresses) > 100:
            raise RuntimeError("Too many senders for a complete inbox search")
        query = "in:inbox newer_than:30d {" + " ".join(f"from:{a}" for a in addresses) + "}"
        messages: list[Dict[str, Any]] = []
        page_token = None
        for _ in range(10):
            arguments: Dict[str, Any] = {"query": query, "max_results": 100,
                                         "verbose": True, "include_payload": True}
            if page_token:
                arguments["page_token"] = page_token
            resp = client.tools.execute(slug="GMAIL_FETCH_EMAILS", arguments=arguments,
                user_id=self.settings.composio_entity_id, dangerously_skip_version_check=True)
            if not isinstance(resp, dict) or resp.get("successful") is False:
                raise RuntimeError("Gmail inbox search failed")
            data = resp.get("data", {})
            if isinstance(data, dict) and isinstance(data.get("response_data"), dict):
                data = data["response_data"]
            if not isinstance(data, dict) or not isinstance(data.get("messages"), list):
                raise RuntimeError("Unrecognized Gmail inbox search response")
            messages.extend(data["messages"])
            page_token = data.get("nextPageToken") or data.get("next_page_token")
            if not page_token:
                return messages
        raise RuntimeError("Gmail inbox search exceeded 1000 messages; results incomplete")

    def has_thread_reply(self, gmail_thread_id: str) -> bool:
        """Check if a Gmail thread received any reply before sending a follow-up."""
        if self.settings.dry_run or not self.settings.composio_configured:
            return False
        messages = self.fetch_thread_messages(gmail_thread_id)
        return len(messages) > 1
