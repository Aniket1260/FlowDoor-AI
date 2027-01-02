import asyncio
import unittest

from app.agent.commands import WhatsAppCommandHandler
from app.config import Settings
from app.db.client import InMemoryRepository
from app.services.discovery import make_dedupe_key
from app.services.job_dedupe import (
    canonical_url, job_groups, save_discoveries, unique_saved_jobs,
    unique_outreach_candidates,
)


def row(url, company="Firefly", title="Site Reliability Engineer - Firefly",
        location=None, text="", source="career_page", score=90):
    return {"job_url": url, "company_name": company, "role_title": title,
            "source": source, "location": location, "post_text": text,
            "match_score": score, "dedupe_key": make_dedupe_key(company, title, url)}


DIRECT = "https://jobs.lever.co/fireflyon/abc"
GOOGLE = "https://www.google.com/goto?url=opaque-one&gsessionid=one"


class DedupeTest(unittest.TestCase):
    def test_tracking_and_identity_parameters(self):
        self.assertEqual(canonical_url(DIRECT+"?utm_source=google"), canonical_url(DIRECT))
        self.assertEqual(canonical_url("https://boards.greenhouse.io/acme/jobs/123"),
                         canonical_url("https://job-boards.greenhouse.io/acme/jobs/123"))
        self.assertNotEqual(canonical_url("https://example.com/job?id=1"),
                            canonical_url("https://example.com/job?id=2"))
        self.assertNotEqual(make_dedupe_key("Firefly", "SRE", GOOGLE),
                            make_dedupe_key("Firefly", "SRE", GOOGLE.replace("opaque-one", "opaque-two")))

    def test_observed_firefly_and_brainguru(self):
        firefly = [row(DIRECT), row(GOOGLE)]
        title = "Cloud/DevOps Engineer - Noida - Brainguru Technologies"
        brainguru = [
            row("https://www.naukri.com/job-listings-cloud-devops-engineer-brainguru-123", "Brainguru Technologies", title),
            row(GOOGLE.replace("opaque-one", "opaque-two"), "Brainguru Technologies", title),
        ]
        self.assertEqual(len(job_groups(firefly + brainguru)), 2)
        self.assertEqual(unique_saved_jobs(firefly)[0]["job_url"], DIRECT)
        self.assertIn("naukri.com", unique_saved_jobs(brainguru)[0]["job_url"])

    def test_distinct_requisitions_preserved(self):
        other = row(DIRECT.replace("abc", "xyz"))
        rows = [row(DIRECT), other, row(GOOGLE)]
        self.assertEqual(len(job_groups(rows)), 3)  # ambiguous redirect stays separate
        different_location = row(GOOGLE, location="Pune")
        self.assertEqual(len(job_groups([row(DIRECT, location="Noida"), different_location])), 2)
        self.assertEqual(len(job_groups([row(DIRECT), row(GOOGLE, title="Senior SRE")])), 2)

    def test_explicit_requisition_across_direct_platforms(self):
        a = row(DIRECT, text="Requisition ID: REQ12345")
        b = row("https://linkedin.com/jobs/view/444", text="Requisition ID: REQ12345")
        c = row("https://linkedin.com/jobs/view/555", text="Requisition ID: REQ22222")
        self.assertEqual(len(job_groups([a, b, c])), 2)

    def test_exact_referral_and_job_stay_separate(self):
        a = row(DIRECT)
        b = row(DIRECT, source="linkedin_referral")
        self.assertEqual(len(job_groups([a, b])), 2)
        self.assertEqual(len(job_groups([b, dict(b)])), 1)

    def test_cross_run_reuse_and_preserve_history(self):
        repo = InMemoryRepository()
        old = repo.upsert_opportunity(row(GOOGLE))
        old_id = old["id"]
        result = save_discoveries(repo, [row(DIRECT)], repo.list_opportunities())
        self.assertEqual(result[0]["id"], old_id)
        self.assertEqual(result[0]["job_url"], DIRECT)
        self.assertEqual(len(repo.list_opportunities()), 1)
        repo.update_opportunity(old_id, {"application_status": "applied"})
        result = save_discoveries(repo, [row(GOOGLE)], repo.list_opportunities())
        self.assertEqual(result[0]["application_status"], "applied")
        self.assertEqual(unique_saved_jobs(repo.list_opportunities()), [])

    def test_legacy_rows_hidden_without_deleting(self):
        repo = InMemoryRepository()
        a = repo.upsert_opportunity(row(DIRECT))
        b = repo.upsert_opportunity(row(GOOGLE))
        self.assertEqual(len(unique_saved_jobs(repo.list_opportunities(), 50)), 1)
        repo.update_opportunity(b["id"], {"application_status": "interview", "status": "skipped"})
        self.assertEqual(unique_saved_jobs(repo.list_opportunities(), 50), [])
        self.assertEqual(len(repo.list_opportunities()), 2)
        self.assertEqual(unique_outreach_candidates([a], repo.list_opportunities()), [])
        self.assertEqual(repo.opportunities[b["id"]]["application_status"], "interview")

    def test_telegram_shortlist_reports_one_vacancy(self):
        class Messenger:
            async def send_text(self, to_phone, text): return {"ok": True}
        repo = InMemoryRepository()
        repo.upsert_opportunity(row(DIRECT))
        repo.upsert_opportunity(row(GOOGLE))
        handler = WhatsAppCommandHandler(settings=Settings(_env_file=None), repo=repo, whatsapp=Messenger(), gmail=object())
        reply = asyncio.run(handler.handle_text("1", "jobs"))
        self.assertIn("1 results", reply)
        self.assertIn(DIRECT, reply)
        self.assertNotIn("google.com/goto", reply)
