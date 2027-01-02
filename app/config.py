from __future__ import annotations

from functools import lru_cache
from pathlib import Path
from typing import List

from pydantic import Field
from pydantic_settings import BaseSettings, SettingsConfigDict


class Settings(BaseSettings):
    model_config = SettingsConfigDict(
        env_file=".env",
        env_file_encoding="utf-8",
        extra="ignore",
    )

    # App settings
    app_env: str = "development"
    app_host: str = "0.0.0.0"
    app_port: int = 8000
    timezone: str = "Asia/Kolkata"
    dry_run: bool = True

    # Daily outreach safeguards
    daily_first_email_cap: int = 20
    daily_followup_cap: int = 25
    followup_delay_days: str = "3,7"
    attach_resume_on_first_email: bool = False
    send_window_start_hour: int = 9
    send_window_end_hour: int = 19

    # Active messaging channel: "telegram" (instant, free) or "whatsapp"
    messaging_channel: str = "telegram"

    # Telegram Bot API (free, no template/lock issues)
    telegram_bot_token: str = ""
    telegram_allowed_chat_id: str = ""
    telegram_webhook_secret: str = ""
    telegram_polling: bool = True

    # Meta WhatsApp Cloud API
    whatsapp_access_token: str = ""
    whatsapp_phone_number_id: str = ""
    whatsapp_business_account_id: str = ""
    whatsapp_verify_token: str = "flowdoor_verify_secret_change_me"
    whatsapp_app_secret: str = ""
    whatsapp_user_phone: str = ""
    whatsapp_graph_api_version: str = "v22.0"

    # Composio Gmail connector
    composio_api_key: str = ""
    composio_entity_id: str = "default"
    resume_pdf_path: str = "data/resume.pdf"

    # Supabase
    supabase_url: str = ""
    supabase_service_role_key: str = ""

    # --- LLM Configuration ---
    # "openai_compat" (AgentRouter, OpenAI, DeepSeek, etc.) or "gemini" (Google AI Studio)
    llm_provider: str = "openai_compat"
    llm_base_url: str = "https://agentrouter.org/v1"
    llm_api_key: str = ""
    llm_model: str = "deepseek-v4.1-flash"
    profile_yaml_path: str = "data/profile.yaml"

    # --- Scheduler (off by default in dev to avoid accidental credit spend) ---
    scheduler_enabled: bool = False
    discovery_cron_hour: int = 0
    discovery_cron_minute: int = 0
    morning_digest_hour: int = 6
    morning_digest_minute: int = 0
    discovery_interval_hours: int = 6
    followup_interval_hours: int = 2
    min_match_score: int = 50
    max_drafts_per_run: int = 20
    # Opt-in application campaign; independent of email sending limits.
    mission_january_enabled: bool = False
    mission_search_query_limit: int = Field(default=25, ge=1, le=40)
    mission_results_per_query: int = Field(default=10, ge=1, le=20)
    mission_score_limit: int = Field(default=80, ge=1, le=150)
    mission_min_annual_compensation_inr: int = Field(default=0, ge=0)
    mission_notice_days: int = Field(default=0, ge=0, le=365)
    company_research_max_queries_per_run: int = 3
    require_verified_email: bool = True
    max_contacts_startup: int = 1
    max_contacts_mid_large: int = 5

    # Phase 3 & 4 keys
    gemini_api_key: str = ""
    gemini_model: str = "gemini-2.5-flash"
    groq_api_key: str = ""
    groq_model: str = "openai/gpt-oss-20b"
    serper_api_key: str = ""
    apollo_api_key: str = ""
    hunter_api_key: str = ""
    prospeo_api_key: str = ""
    snov_client_id: str = ""
    snov_client_secret: str = ""

    @property
    def followup_days_list(self) -> List[int]:
        days: List[int] = []
        for raw in self.followup_delay_days.split(","):
            raw = raw.strip()
            if raw.isdigit():
                days.append(int(raw))
        return days or [3, 7, 12]

    @property
    def telegram_configured(self) -> bool:
        return bool(
            self.telegram_bot_token
            and not self.telegram_bot_token.startswith(("your_", "<"))
        )

    @property
    def whatsapp_configured(self) -> bool:
        return bool(
            self.whatsapp_access_token
            and self.whatsapp_phone_number_id
            and not self.whatsapp_access_token.startswith("your_")
        )

    @property
    def composio_configured(self) -> bool:
        return bool(
            self.composio_api_key
            and not self.composio_api_key.startswith("your_")
        )

    @property
    def supabase_configured(self) -> bool:
        return bool(
            self.supabase_url
            and self.supabase_service_role_key
            and "your-project" not in self.supabase_url
        )

    @property
    def serper_configured(self) -> bool:
        return bool(self.serper_api_key and not self.serper_api_key.startswith(("your_", "<")))

    @property
    def apollo_configured(self) -> bool:
        return bool(self.apollo_api_key and not self.apollo_api_key.startswith(("your_", "<")))

    @property
    def hunter_configured(self) -> bool:
        return bool(self.hunter_api_key and not self.hunter_api_key.startswith(("your_", "<")))

    @property
    def prospeo_configured(self) -> bool:
        return bool(self.prospeo_api_key and not self.prospeo_api_key.startswith(("your_", "<")))

    @property
    def snov_configured(self) -> bool:
        return bool(
            self.snov_client_id
            and self.snov_client_secret
            and not self.snov_client_id.startswith(("your_", "<"))
        )

    @property
    def groq_configured(self) -> bool:
        return bool(self.groq_api_key and not self.groq_api_key.startswith(("your_", "<")))

    @property
    def llm_configured(self) -> bool:
        if self.llm_provider.lower() == "gemini":
            return bool(
                (self.gemini_api_key and not self.gemini_api_key.startswith(("your_", "<")))
                or self.groq_configured
            )
        return bool(self.llm_api_key and not self.llm_api_key.startswith(("your_", "<")))

    @property
    def resolved_resume_path(self) -> Path:
        return Path(self.resume_pdf_path).resolve()


@lru_cache(maxsize=1)
def get_settings() -> Settings:
    return Settings()

