from __future__ import annotations

import hashlib
import html
import logging
import re
from typing import Any, Dict, List, Optional

import httpx

from app.config import Settings, get_settings
from app.services.llm import load_candidate_profile
from app.services.mission import campaign_queries
from app.services.job_dedupe import canonical_url

logger = logging.getLogger(__name__)


SENIOR_TITLE_RE = re.compile(
    r"\b(senior|sr\.?|staff|principal|lead|founding|manager|director|architect|vp|head)\b",
    re.IGNORECASE,
)
HIGH_EXP_RE = re.compile(
    r"\b([4-9]|1[0-9])\s*(\+|to|-)\s*([0-9]+\s*)?(years?|yrs?)\b",
    re.IGNORECASE,
)


def is_senior_or_high_exp(title: str, text: str = "") -> bool:
    """Hard pre-filter to drop Senior/Staff/Lead roles or 3+ year postings before saving."""
    if SENIOR_TITLE_RE.search(title or ""):
        return True
    if HIGH_EXP_RE.search(f"{title} {text}"):
        return True
    return False


def make_dedupe_key(company_name: str, role_title: str, job_url: str = "") -> str:
    """Stable deduplication key across all 6 discovery channels."""
    norm_company = re.sub(r"[^a-z0-9]+", "", company_name.lower())
    norm_role = re.sub(r"[^a-z0-9]+", "", role_title.lower())
    url_part = canonical_url(job_url)
    raw = f"{norm_company}|{norm_role}|{url_part}"
    return hashlib.sha256(raw.encode("utf-8")).hexdigest()[:32]


NOISE_COMPANY_NAMES = {
    "x",
    "twitter",
    "linkedin",
    "naukri",
    "foundit",
    "monster",
    "monster vietnam",
    "indeed",
    "glassdoor",
    "greenhouse",
    "lever",
    "ashby",
    "ashbyhq",
    "workday",
    "myworkdayjobs",
    "workable",
    "smartrecruiters",
    "icims",
    "jobvite",
    "recruitee",
    "jazzhr",
    "applytojob",
    "apply",
    "careers",
    "boards",
    "jobs",
    "job search",
    "unknown",
    # Cities, countries, regions & work modes (never treat as a company name!)
    "bengaluru",
    "bangalore",
    "hyderabad",
    "pune",
    "noida",
    "delhi",
    "new delhi",
    "mumbai",
    "chennai",
    "kolkata",
    "gurugram",
    "gurgaon",
    "ahmedabad",
    "jaipur",
    "indore",
    "india",
    "remote",
    "hybrid",
    "onsite",
    "vietnam",
    "singapore",
    "dubai",
    "uae",
    "uk",
    "usa",
    "us",
    "canada",
    "germany",
    "netherlands",
    "switzerland",
    "japan",
    "ireland",
    "sweden",
    "denmark",
    "australia",
    "new zealand",
    "europe",
    "apac",
    "emea",
    "full time",
    "intern",
    "internship",
}


def _guess_company_from_result(title: str, url: str) -> str:
    """Extract real company name from all 10 ATS URL formats or search result titles.

    Never returns social/job-board/ATS hostnames like 'X', 'LinkedIn', 'Workday', or 'Workable'.
    """
    low_url = (url or "").lower()

    # 1a. Path-based ATS boards: greenhouse, job-boards.greenhouse, lever, ashby, workable, smartrecruiters, jobvite
    ats_path_match = re.search(
        r"https?://(?:(?:job-boards|boards)\.greenhouse\.io|jobs\.lever\.co|jobs\.ashbyhq\.com|apply\.workable\.com|jobs\.smartrecruiters\.com|jobs\.jobvite\.com)/([a-zA-Z0-9\-_]+)",
        low_url,
    )
    if ats_path_match:
        slug = ats_path_match.group(1).strip("-_")
        if slug and slug not in NOISE_COMPANY_NAMES:
            return slug.replace("-", " ").replace("_", " ").title()

    # 1b. Subdomain-based ATS boards: <company>.myworkdayjobs.com, <company>.recruitee.com, <company>.applytojob.com, <company>.icims.com
    ats_sub_match = re.search(
        r"https?://([a-zA-Z0-9\-]+)\.(?:wd\d+\.)?(?:myworkdayjobs\.com|recruitee\.com|applytojob\.com|icims\.com)",
        low_url,
    )
    if ats_sub_match:
        slug = ats_sub_match.group(1).strip("-")
        if slug and slug not in NOISE_COMPANY_NAMES:
            return slug.replace("-", " ").title()

    # 2. Extract from title separators ("Role at Company", "Role - Company")
    for sep in (" at ", " - ", " | ", " — "):
        if sep in title:
            parts = [p.strip() for p in title.split(sep) if p.strip()]
            if len(parts) >= 2:
                candidate = parts[1] if sep == " at " else parts[-1]
                for noise in ("LinkedIn", "Naukri.com", "Naukri", "foundit", "Foundit", "on X", "X", "Twitter", "Job Search"):
                    candidate = re.sub(rf"\b{re.escape(noise)}\b", "", candidate, flags=re.IGNORECASE).strip(" -|—:().…")
                # Strip trailing truncation ellipses and split remaining trailing separators
                candidate = candidate.rstrip(".… ").strip()
                if (
                    candidate
                    and 2 < len(candidate) <= 50
                    and candidate.lower() not in NOISE_COMPANY_NAMES
                    and "monster" not in candidate.lower()
                ):
                    return candidate

    # 3. Direct company career page hostname (only if NOT a social/job board/ATS)
    host_match = re.search(r"https?://(?:www\.)?([^/]+)", low_url)
    if host_match:
        host = host_match.group(1).lower()
        blocked = (
            "x.com",
            "twitter.com",
            "linkedin.com",
            "naukri.com",
            "foundit.in",
            "indeed.com",
            "glassdoor.com",
            "greenhouse.io",
            "lever.co",
            "ashbyhq.com",
            "myworkdayjobs.com",
            "workable.com",
            "smartrecruiters.com",
            "icims.com",
            "jobvite.com",
            "recruitee.com",
            "applytojob.com",
            "wellfound.com",
        )
        if not any(host.endswith(b) for b in blocked):
            name = host.split(".")[0].replace("-", " ").title()
            if len(name) > 2 and name.lower() not in NOISE_COMPANY_NAMES:
                return name

    return "Unknown"


class DiscoveryService:
    """Discovers opportunities across all 6 channels:
    1. Company career pages (free Greenhouse / Lever / Ashby JSON APIs + Serper)
    2. LinkedIn Jobs
    3. LinkedIn Referral Posts
    4. Naukri
    5. Foundit
    6. X (Twitter) hiring posts
    """

    def __init__(self, settings: Optional[Settings] = None) -> None:
        self.settings = settings or get_settings()

    async def discover_all(
        self,
        profile: Optional[Dict[str, Any]] = None,
        max_per_query: int = 8,
    ) -> List[Dict[str, Any]]:
        prof = profile or load_candidate_profile(self.settings.profile_yaml_path)
        targeting = prof.get("targeting") or {}
        roles: List[str] = targeting.get("roles") or ["Software Engineer"]
        locations: List[str] = targeting.get("preferred_locations") or ["India", "Remote"]
        ats_boards = prof.get("target_ats_boards") or {}
        if targeting.get("remote_only"):
            locations = ["Remote"]

        results: List[Dict[str, Any]] = []

        # 1. Free direct ATS JSON feeds (₹0 cost)
        results.extend(
            await self.fetch_ats_boards(
                greenhouse=ats_boards.get("greenhouse") or [],
                lever=ats_boards.get("lever") or [],
                ashby=ats_boards.get("ashby") or [],
                role_keywords=roles,
                location_keywords=locations,
            )
        )
        results.extend(await self.fetch_smartrecruiters(ats_boards.get("smartrecruiters") or [], roles, locations))

        # 2. Serper.dev Google index sweeps across all 6 channels
        if self.settings.serper_configured:
            role_query = " OR ".join(f'"{r}"' for r in roles)
            loc_query = " OR ".join(f'"{l}"' for l in locations[:5])
            exp_terms = ([str(targeting["experience_years"])] if targeting.get("experience_years") else []) + (targeting.get("experience_keywords") or [])
            exp_query = (
                " (" + " OR ".join(f'"{e}"' for e in exp_terms[:4]) + ")"
                if exp_terms
                else ""
            )
            visa_enabled = bool(targeting.get("visa_sponsorship", False))
            visa_terms = targeting.get("visa_keywords") or ["visa sponsorship", "relocation"]
            visa_query = " OR ".join(f'"{v}"' for v in visa_terms[:3])
            queries = [
                (
                    "linkedin_referral",
                    f'site:linkedin.com/posts ("happy to refer" OR "referring" OR "DM resume") ({role_query})',
                    "large",
                ),
                (
                    "linkedin_job",
                    f"site:linkedin.com/jobs ({role_query}) ({loc_query}){exp_query}",
                    "mid",
                ),
                (
                    "x_post",
                    f'site:x.com ("we\'re hiring" OR "hiring" OR "send resume") ({role_query})',
                    "startup",
                ),
                (
                    "naukri",
                    f"site:naukri.com/job-listings ({role_query}) ({loc_query}){exp_query}",
                    "mid",
                ),
                (
                    "foundit",
                    f"site:foundit.in ({role_query}) ({loc_query}){exp_query}",
                    "mid",
                ),
                (
                    "career_page",
                    f"(site:job-boards.greenhouse.io OR site:boards.greenhouse.io OR site:jobs.lever.co OR site:jobs.ashbyhq.com) ({role_query}) ({loc_query}){exp_query}",
                    "startup",
                ),
                (
                    "career_page",
                    f"(site:myworkdayjobs.com OR site:apply.workable.com OR site:jobs.smartrecruiters.com OR site:icims.com OR site:jobs.jobvite.com OR site:recruitee.com OR site:applytojob.com) ({role_query}) ({loc_query}){exp_query}",
                    "mid",
                ),
                (
                    "career_page",
                    f'("careers" OR "jobs") ({role_query}) ({loc_query}){exp_query} -site:linkedin.com -site:naukri.com -site:foundit.in',
                    "mid",
                ),
            ]
            if visa_enabled:
                countries = targeting.get("relocation_countries") or []
                country_part = (
                    " (" + " OR ".join(f'"{c}"' for c in countries[:6]) + ")"
                    if countries
                    else ""
                )
                queries.append(
                    (
                        "career_page",
                        f"(site:job-boards.greenhouse.io OR site:boards.greenhouse.io OR site:jobs.lever.co OR site:jobs.ashbyhq.com OR site:myworkdayjobs.com OR site:jobs.smartrecruiters.com) ({role_query}) ({visa_query}){country_part}{exp_query}",
                        "large",
                    )
                )
            if self.settings.mission_january_enabled:
                queries = campaign_queries(roles, locations, targeting)[:self.settings.mission_search_query_limit]
                max_per_query = self.settings.mission_results_per_query
            for source, query, default_size in queries:
                try:
                    hits = await self.search_serper(query, num=max_per_query)
                    for item in hits:
                        title = str(item.get("title", "")).strip()
                        link = str(item.get("link", "")).strip()
                        snippet = str(item.get("snippet", "")).strip()
                        if not link or not title:
                            continue
                        if is_senior_or_high_exp(title, snippet):
                            logger.debug("Filtered out senior/high-exp posting: %s", title)
                            continue
                        company = _guess_company_from_result(title, link)
                        if company == "Unknown":
                            logger.debug("Skipping posting with unknown company: %s (%s)", title, link)
                            continue
                        results.append(
                            {
                                "source": source,
                                "company_name": company,
                                "company_size": default_size,
                                "role_title": title[:140],
                                "location": None,
                                "job_url": link,
                                "post_text": f"{title}\n{snippet}",
                                "dedupe_key": make_dedupe_key(company, title, link),
                            }
                        )
                except Exception as exc:
                    logger.warning("Search discovery failed for %s: %s", source, type(exc).__name__)
        else:
            logger.warning("Search provider not configured — skipping indexed discovery.")

        excluded = {str(name).strip().lower() for name in targeting.get("excluded_companies", [])}
        results = [item for item in results if item.get("company_name", "").strip().lower() not in excluded]
        if targeting.get("remote_only"):
            results = [item for item in results if "remote" in f"{item.get('location') or ''} {item.get('post_text') or ''}".lower()]
        return results

    async def fetch_smartrecruiters(self, companies: List[str], role_keywords: List[str], location_keywords: List[str]) -> List[Dict[str, Any]]:
        """Read configured company boards from SmartRecruiters' public postings feed."""
        found: List[Dict[str, Any]] = []
        async with httpx.AsyncClient(timeout=20.0) as client:
            for company in companies:
                if not re.fullmatch(r"[A-Za-z0-9_-]+", company):
                    continue
                try:
                    response = await client.get(f"https://api.smartrecruiters.com/v1/companies/{company}/postings", params={"limit": 100})
                    response.raise_for_status()
                    for job in response.json().get("content", []):
                        title = str(job.get("name") or "")
                        loc = job.get("location") or {}
                        location = ", ".join(str(loc.get(k)) for k in ("city", "region", "country") if loc.get(k))
                        if loc.get("remote"):
                            location += " Remote"
                        if not self._matches_keywords(title, role_keywords) or is_senior_or_high_exp(title):
                            continue
                        if location_keywords and location and not self._matches_keywords(location, location_keywords + ["india", "remote"]):
                            continue
                        job_id = str(job.get("id") or "")
                        if not job_id:
                            continue
                        url = f"https://jobs.smartrecruiters.com/{company}/{job_id}"
                        found.append({"source": "career_page", "company_name": company, "company_size": "mid", "role_title": title[:140], "location": location, "job_url": url, "post_text": f"{title} at {company} ({location})", "dedupe_key": make_dedupe_key(company, title, url)})
                except Exception as exc:
                    logger.warning("SmartRecruiters fetch failed for %s: %s", company, exc)
        return found

    async def search_serper(self, query: str, num: int = 8) -> List[Dict[str, Any]]:
        url = "https://google.serper.dev/search"
        headers = {
            "X-API-KEY": self.settings.serper_api_key,
            "Content-Type": "application/json",
        }
        payload = {"q": query, "num": num, "gl": "in"}
        async with httpx.AsyncClient(timeout=20.0) as client:
            resp = await client.post(url, headers=headers, json=payload)
            resp.raise_for_status()
            data = resp.json()
            return data.get("organic", []) if isinstance(data, dict) else []

    def _matches_keywords(self, text: str, keywords: List[str]) -> bool:
        if not keywords:
            return True
        low = text.lower()
        return any(k.lower() in low for k in keywords)

    async def fetch_ats_boards(
        self,
        greenhouse: List[str],
        lever: List[str],
        ashby: List[str],
        role_keywords: List[str],
        location_keywords: List[str],
    ) -> List[Dict[str, Any]]:
        found: List[Dict[str, Any]] = []
        async with httpx.AsyncClient(timeout=20.0) as client:
            # Greenhouse public JSON API
            for slug in greenhouse:
                try:
                    url = f"https://boards-api.greenhouse.io/v1/boards/{slug}/jobs?content=true"
                    resp = await client.get(url)
                    if resp.is_error:
                        continue
                    for job in resp.json().get("jobs", []):
                        title = str(job.get("title", ""))
                        loc = str((job.get("location") or {}).get("name", ""))
                        details = html.unescape(re.sub(r"<[^>]+>", " ", str(job.get("content") or "")))
                        if is_senior_or_high_exp(title, details):
                            continue
                        if not self._matches_keywords(title, role_keywords):
                            continue
                        if location_keywords and loc and not self._matches_keywords(
                            loc, location_keywords + ["india", "remote"]
                        ):
                            continue
                        job_url = str(job.get("absolute_url", ""))
                        company = slug.replace("-", " ").title()
                        found.append(
                            {
                                "source": "career_page",
                                "company_name": company,
                                "company_size": "mid",
                                "role_title": title[:140],
                                "location": loc,
                                "job_url": job_url,
                                "post_text": details[:3000] or f"{title} at {company} ({loc})",
                                "dedupe_key": make_dedupe_key(company, title, job_url),
                            }
                        )
                except Exception as exc:
                    logger.warning("Greenhouse fetch failed for %s: %s", slug, exc)

            # Lever public JSON API
            for slug in lever:
                try:
                    url = f"https://api.lever.co/v0/postings/{slug}?mode=json"
                    resp = await client.get(url)
                    if resp.is_error:
                        continue
                    for job in resp.json():
                        title = str(job.get("text", ""))
                        loc = str((job.get("categories") or {}).get("location", ""))
                        if is_senior_or_high_exp(title, str(job.get("descriptionPlain") or "")):
                            continue
                        if not self._matches_keywords(title, role_keywords):
                            continue
                        if location_keywords and loc and not self._matches_keywords(
                            loc, location_keywords + ["india", "remote"]
                        ):
                            continue
                        job_url = str(job.get("hostedUrl", ""))
                        company = slug.replace("-", " ").title()
                        found.append(
                            {
                                "source": "career_page",
                                "company_name": company,
                                "company_size": "mid",
                                "role_title": title[:140],
                                "location": loc,
                                "job_url": job_url,
                                "post_text": str(job.get("descriptionPlain", ""))[:1500] or title,
                                "dedupe_key": make_dedupe_key(company, title, job_url),
                            }
                        )
                except Exception as exc:
                    logger.warning("Lever fetch failed for %s: %s", slug, exc)

            # Ashby public JSON API
            for slug in ashby:
                try:
                    url = f"https://api.ashbyhq.com/posting-api/job-board/{slug}"
                    resp = await client.get(url)
                    if resp.is_error:
                        continue
                    for job in resp.json().get("jobs", []):
                        title = str(job.get("title", ""))
                        loc = str(job.get("location", ""))
                        details = str(job.get("descriptionPlain") or "")
                        if is_senior_or_high_exp(title, details):
                            continue
                        if not self._matches_keywords(title, role_keywords):
                            continue
                        if location_keywords and loc and not self._matches_keywords(
                            loc, location_keywords + ["india", "remote"]
                        ):
                            continue
                        job_url = str(job.get("jobUrl", ""))
                        company = slug.replace("-", " ").title()
                        found.append(
                            {
                                "source": "career_page",
                                "company_name": company,
                                "company_size": "startup",
                                "role_title": title[:140],
                                "location": loc,
                                "job_url": job_url,
                                "post_text": details[:3000] or f"{title} at {company} ({loc})",
                                "dedupe_key": make_dedupe_key(company, title, job_url),
                            }
                        )
                except Exception as exc:
                    logger.warning("Ashby fetch failed for %s: %s", slug, exc)

        return found

