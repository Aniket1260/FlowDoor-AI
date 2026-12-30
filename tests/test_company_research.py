import asyncio

from app.config import Settings
from app.services.llm import LLMService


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
