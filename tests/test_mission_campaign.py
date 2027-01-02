import asyncio
import unittest

from app.config import Settings
from app.db.client import InMemoryRepository
from app.agent.commands import WhatsAppCommandHandler
from app.services.mission import campaign_targeting, campaign_queries, resume_variant, balanced_scoring_order
from app.services.job_search import get_profile
from app.services.discovery import DiscoveryService

class Messenger:
    async def send_text(self, to_phone, text):
        return {"ok": True}

class CampaignTests(unittest.TestCase):
    def test_default_off_and_caps(self):
        cfg = Settings(_env_file=None)
        enabled = Settings(_env_file=None, mission_january_enabled=True)
        self.assertFalse(cfg.mission_january_enabled)
        self.assertEqual(cfg.daily_first_email_cap, enabled.daily_first_email_cap)
        self.assertEqual(cfg.max_drafts_per_run, enabled.max_drafts_per_run)

    def test_role_groups_and_sponsorship(self):
        t = campaign_targeting()
        queries = campaign_queries(t["roles"], t["preferred_locations"], t)
        self.assertEqual(len(queries), 25)
        self.assertEqual(sum("visa sponsorship" in q[1] for q in queries), 5)
        for title in ["DevOps Engineer", "Cloud Engineer", "Data Engineer", "Software Engineer", "AI Engineer"]:
            self.assertTrue(any(title in q[1] for q in queries))
        t["remote_only"] = True
        queries = campaign_queries(t["roles"], ["Remote"], t)
        self.assertTrue(all("visa sponsorship" not in q[1] and '"Remote"' in q[1] for q in queries))

    def test_title_routing_and_balance(self):
        self.assertEqual(resume_variant("Data Platform Engineer"), "Data Engineering")
        self.assertEqual(resume_variant("MLOps Engineer"), "AI / MLOps")
        self.assertEqual(resume_variant("Cloud Engineer"), "Cloud / Infrastructure")
        rows = [{"role_title": title} for title in ["DevOps Engineer", "DevOps Engineer", "Data Engineer"]]
        self.assertEqual(list(balanced_scoring_order(rows))[1]["role_title"], "Data Engineer")

    def test_saved_filters_override(self):
        cfg = Settings(_env_file=None, mission_january_enabled=True, mission_notice_days=60)
        repo = InMemoryRepository()
        repo.set_bot_state("job_search_filters", '{"roles":["Cloud Engineer"],"remote_only":true}')
        p = get_profile(cfg, repo)["targeting"]
        self.assertEqual(p["roles"], ["Cloud Engineer"])
        self.assertTrue(p["remote_only"])
        self.assertEqual(p["notice_period_days"], 60)

    def test_paginated_commands(self):
        repo = InMemoryRepository()
        cfg = Settings(_env_file=None, mission_january_enabled=True)
        for i in range(12):
            repo.upsert_opportunity({"source":"career_page", "company_name":f"Example {i}", "role_title":"Cloud Engineer", "job_url":f"https://example.org/jobs/{i}", "dedupe_key":str(i), "match_score":90-i})
        handler = WhatsAppCommandHandler(settings=cfg, repo=repo, whatsapp=Messenger(), gmail=object())
        async def run():
            page1 = await handler.handle_text("1", "jobs")
            page2 = await handler.handle_text("1", "jobs 2")
            self.assertIn("Page 1/2", page1)
            self.assertIn("Page 2/2", page2)
            self.assertIn("https://example.org/jobs/11", page2)
            self.assertNotIn("https://example.org/jobs/11", page1)
            self.assertIn("Last page: 2", await handler.handle_text("1", "jobs 3"))
        asyncio.run(run())

    def test_discovery_query_budget(self):
        class FakeDiscovery(DiscoveryService):
            def __init__(self, settings):
                super().__init__(settings)
                self.calls = []
            async def fetch_ats_boards(self, **kwargs): return []
            async def fetch_smartrecruiters(self, *args): return []
            async def search_serper(self, query, num=8):
                self.calls.append((query,num))
                return []
        cfg = Settings(_env_file=None, mission_january_enabled=True, serper_api_key="test", mission_search_query_limit=7)
        service = FakeDiscovery(cfg)
        asyncio.run(service.discover_all({"targeting":campaign_targeting()}))
        self.assertEqual(len(service.calls), 7)
        self.assertTrue(all(num == 10 for _,num in service.calls))
