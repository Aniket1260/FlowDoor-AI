import asyncio

from app.agent.commands import WhatsAppCommandHandler
from app.config import Settings
from app.db.client import InMemoryRepository


class Messenger:
    async def send_text(self, to_phone, text):
        return {"ok": True}


def test_job_shortlist_and_application_tracking():
    repo = InMemoryRepository()
    job = repo.upsert_opportunity({
        "source": "career_page", "company_name": "Acme", "role_title": "Cloud Engineer",
        "job_url": "https://example.org/job/1", "dedupe_key": "one", "match_score": 85,
    })
    repo.update_opportunity(job["id"], {"status": "skipped", "match_reason": "Relevant cloud skills"})
    handler = WhatsAppCommandHandler(settings=Settings(_env_file=None, min_match_score=50), repo=repo, whatsapp=Messenger(), gmail=object())

    async def run():
        shortlist = await handler.handle_text("1", "jobs")
        assert "https://example.org/job/1" in shortlist
        assert "Relevant cloud skills" in shortlist
        await handler.handle_text("1", f"applied {job['id'][:8]}")
        assert repo.opportunities[job["id"]]["application_status"] == "applied"
        assert "Acme" in await handler.handle_text("1", "applications")
        assert "Acme" not in await handler.handle_text("1", "jobs")
        await handler.handle_text("1", f"saved {job['id'][:8]}")
        assert "Acme" in await handler.handle_text("1", "jobs")

    asyncio.run(run())


def test_manual_jobs_filters_boards_and_job_help(monkeypatch):
    from app.services.job_search import get_profile
    from app.services.llm import LLMService

    async def fake_complete(self, system_prompt, user_prompt, **kwargs):
        assert "Example role" in user_prompt
        assert "never invent" in system_prompt.lower()
        return "Tailored resume content"

    monkeypatch.setattr(LLMService, "complete", fake_complete)
    repo = InMemoryRepository()
    messenger = Messenger()
    cfg = Settings(_env_file=None, llm_api_key="test-key")
    # Avoid a scoring call; enable the model only for resume generation below.
    cfg.llm_api_key = ""
    handler = WhatsAppCommandHandler(settings=cfg, repo=repo, whatsapp=messenger, gmail=object())

    async def run():
        await handler.handle_text("1", "add job https://example.org/jobs/1 | Example | Example role | Python role")
        job = repo.list_opportunities()[0]
        assert "Example" in await handler.handle_text("1", "jobs")
        await handler.handle_text("1", "filter roles Cloud Engineer, Backend Engineer")
        await handler.handle_text("1", "filter remote on")
        await handler.handle_text("1", "board add smartrecruiters Example")
        profile = get_profile(cfg, repo)
        assert profile["targeting"]["roles"] == ["Cloud Engineer", "Backend Engineer"]
        assert profile["targeting"]["remote_only"] is True
        assert "Example" in profile["target_ats_boards"]["smartrecruiters"]
        cfg.llm_api_key = "test-key"
        assert "Tailored resume content" in await handler.handle_text("1", f"resume {job['id'][:8]}")
        assert "saved jobs" in await handler.handle_text("1", "today")
        assert "Last 7 days" in await handler.handle_text("1", "weekly")

    asyncio.run(run())


def test_job_cards_and_applied_button():
    class CardMessenger(Messenger):
        def __init__(self):
            self.cards = []

        async def send_job_card(self, to_phone, job):
            self.cards.append(job)

    repo = InMemoryRepository()
    job = repo.upsert_opportunity({"source": "career_page", "company_name": "Acme", "role_title": "Cloud Engineer", "job_url": "https://example.org/1", "dedupe_key": "card", "match_score": 80})
    messenger = CardMessenger()
    handler = WhatsAppCommandHandler(settings=Settings(_env_file=None), repo=repo, whatsapp=messenger, gmail=object())

    async def run():
        await handler.handle_text("1", "jobs")
        assert len(messenger.cards) == 1
        await handler.handle_button("1", f"jobapplied:{job['id']}")
        assert repo.opportunities[job["id"]]["application_status"] == "applied"

    asyncio.run(run())
