import asyncio

from app.config import Settings
from app.services.llm import LLMService
from app.services.company_research import research_query, select_research


def test_research_filters_irrelevant_corporate_and_job_hits():
    hits = [
        {"title": "AI Infrastructure Architect", "link": "https://accenture.com/careers/jobdetails/1", "snippet": "Apply for this Accenture position"},
        {"title": "Infrastructure & Capital Projects", "link": "https://accenture.com/services/infrastructure", "snippet": "Accenture large-scale projects"},
        {"title": "Accenture Open Source", "link": "https://accenture.github.io/", "snippet": "Accenture DevOps Platform is built with open source tools."},
    ]
    selected = select_research("Accenture", hits)
    assert [item["url"] for item in selected] == ["https://accenture.github.io/"]
    assert "kubernetes" in research_query("Accenture", "DevOps Engineer", "Kubernetes and AWS")


def test_draft_prompt_uses_evidence_and_does_not_invent_attachments():
    class RecordingLLM(LLMService):
        async def complete(self, system_prompt, user_prompt, **kwargs):
            self.system = system_prompt
            self.user = user_prompt
            return '{"subject":"Platform role", "body":"Hello"}'

    model = RecordingLLM(Settings(_env_file=None, attach_resume_on_first_email=False))
    result = asyncio.run(model.draft_initial_email(
        company_name="Example", role_title="Platform Engineer", recipient_name=None,
        source="career_page", context_text="Cloud platform role", job_url="https://example.org/jobs/1",
        profile={"candidate": {"full_name": "Example Candidate"}},
        company_research=[{"url": "https://example.org/engineering", "snippet": "Infrastructure project"}],
    ))
    assert result["subject"] == "Platform role"
    assert "Do not invent" in model.system
    assert "attachment enabled: False" in model.system
    assert "https://example.org/engineering" in model.user
