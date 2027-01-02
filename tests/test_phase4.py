from __future__ import annotations

import asyncio
from typing import Any, Dict, List

from app.config import Settings
from app.db.client import InMemoryRepository
from app.scheduler import run_discovery_pipeline
from app.services.discovery import (
    DiscoveryService,
    _guess_company_from_result,
    is_senior_or_high_exp,
    make_dedupe_key,
)
from app.services.enrichment import (
    EnrichmentService,
    extract_emails_from_text,
    infer_domain,
    is_valid_outreach_email,
    is_relevant_contact_title,
)
from app.services.llm import LLMService


class FakeDiscovery(DiscoveryService):
    async def discover_all(self, profile=None, max_per_query=8) -> List[Dict[str, Any]]:
        item = {
            "source": "linkedin_referral",
            "company_name": "Razorpay",
            "company_size": "large",
            "role_title": "Backend Engineer",
            "location": "Bengaluru",
            "job_url": "https://linkedin.com/posts/demo-1",
            "post_text": "Happy to refer for Backend Engineer at Razorpay! Email me at ananya@razorpay.com",
            "dedupe_key": make_dedupe_key("Razorpay", "Backend Engineer", "https://linkedin.com/posts/demo-1"),
        }
        # Duplicate entry should be deduplicated automatically
        return [item, dict(item)]


class FakeLLM(LLMService):
    async def score_opportunity(self, **kwargs) -> Dict[str, Any]:
        return {"match_score": 88, "company_size": "large", "reason": "Strong backend match"}

    async def draft_initial_email(self, **kwargs) -> Dict[str, str]:
        return {
            "subject": f"Referral for {kwargs['role_title']} at {kwargs['company_name']}",
            "body": "Hi, would love to be considered! Resume attached.",
        }


class FakeMessenger:
    def __init__(self) -> None:
        self.previews: List[Dict[str, Any]] = []

    async def send_draft_preview(self, **kwargs) -> Dict[str, Any]:
        self.previews.append(kwargs)
        return {"ok": True}


def test_email_extraction_and_domain_inference():
    emails = extract_emails_from_text(
        "Send resumes to priya@zepto.in or noreply@zepto.in (cc test@example.com)."
    )
    assert emails == ["priya@zepto.in"]
    assert infer_domain("Zepto", "https://boards.greenhouse.io/zepto/jobs/123") == "zepto.com"
    assert infer_domain("Acme Corp", "https://careers.acmecorp.io/jobs/1") == "careers.acmecorp.io"
    assert infer_domain("X", "https://x.com/someone/status/12345") is None
    assert infer_domain("LinkedIn", "https://linkedin.com/jobs/123") is None
    assert _guess_company_from_result("DevOps Engineer (Remote) We're looking...", "https://x.com/someone/status/123") == "Unknown"
    assert _guess_company_from_result("Cloud Engineer", "https://boards.greenhouse.io/razorpay/jobs/99") == "Razorpay"
    assert _guess_company_from_result("Cloud Engineer", "https://job-boards.greenhouse.io/stripe/jobs/99") == "Stripe"
    assert _guess_company_from_result("Platform Engineer", "https://jobs.ashbyhq.com/strac/abc") == "Strac"
    assert _guess_company_from_result("DevOps Engineer", "https://acme.myworkdayjobs.com/en-US/careers/job/123") == "Acme"
    assert _guess_company_from_result("SRE", "https://apply.workable.com/cloudflare/j/ABC123/") == "Cloudflare"
    assert _guess_company_from_result("DevOps", "https://jobs.smartrecruiters.com/Visa/743999") == "Visa"
    assert _guess_company_from_result("Cloud", "https://datadog.recruitee.com/o/devops") == "Datadog"
    assert _guess_company_from_result("SRE", "https://postman.applytojob.com/apply/xyz") == "Postman"


def test_is_valid_outreach_email_blocks_masked_and_placeholders():
    assert is_valid_outreach_email("n*******@accenture.com") is False
    assert is_valid_outreach_email("careers@crewlia.com") is False
    assert is_valid_outreach_email("superman@superapp.com") is False
    assert is_valid_outreach_email("support@outmarket.com") is False
    assert is_valid_outreach_email("contact@jobs.com") is False
    assert is_valid_outreach_email("pavan.telluru@shipconsole.com") is True
    assert is_valid_outreach_email("rohan@kantiv.com") is True
    assert is_valid_outreach_email("office.of.the.company.secretary@accenture.com") is False
    assert is_relevant_contact_title("Company Secretary") is False
    assert is_relevant_contact_title("Engineering Manager") is True
    assert is_relevant_contact_title("Talent Acquisition Specialist") is True
    assert extract_emails_from_text("Hiring: office.of.the.company.secretary@accenture.com") == []


def test_senior_and_high_exp_prefilter():
    assert is_senior_or_high_exp("Senior DevOps Engineer", "2 years") is True
    assert is_senior_or_high_exp("Staff Software Engineer", "") is True
    assert is_senior_or_high_exp("Founding Engineer", "1-2 years") is True
    assert is_senior_or_high_exp("Backend Engineer", "Requires 5+ years of Go") is True
    assert is_senior_or_high_exp("Software Engineer", "4-6 yrs experience") is True
    assert is_senior_or_high_exp("Junior DevOps Engineer", "1-2 years experience") is False
    assert is_senior_or_high_exp("SDE-1 Backend", "0-2 yrs Python & K8s") is False
    assert is_senior_or_high_exp("Cloud Engineer", "3 years max") is False


def test_full_phase4_discovery_to_telegram_pipeline():
    cfg = Settings(
        llm_provider="gemini",
        gemini_api_key="test-key",
        min_match_score=60,
        max_drafts_per_run=5,
        daily_first_email_cap=12,
        dry_run=True,
    )
    repo = InMemoryRepository()
    disc = FakeDiscovery(cfg)
    enr = EnrichmentService(cfg, repo)
    llm = FakeLLM(cfg)
    messenger = FakeMessenger()

    res = asyncio.run(
        run_discovery_pipeline(
            settings=cfg,
            repo=repo,
            discovery=disc,
            enrichment=enr,
            llm=llm,
            messenger=messenger,
            target_chat="1242076281",
        )
    )
    assert res["discovered"] == 2
    assert res["scored"] == 1  # deduplicated to 1 opportunity!
    assert res["enriched"] == 1
    assert res["drafted"] == ["Razorpay (direct)"]
    assert len(messenger.previews) == 1
    assert messenger.previews[0]["recipient_email"] == "ananya@razorpay.com"
