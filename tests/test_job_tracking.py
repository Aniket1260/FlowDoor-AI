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
