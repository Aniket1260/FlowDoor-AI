from __future__ import annotations

import logging
import re
from typing import Any, Dict, List, Optional
from urllib.parse import urlparse

import httpx

from app.config import Settings, get_settings
from app.db.client import BaseRepository, get_repository

logger = logging.getLogger(__name__)

EMAIL_REGEX = re.compile(r"[a-zA-Z0-9._%+\-]+@[a-zA-Z0-9.\-]+\.[a-zA-Z]{2,}")

# Skip generic/noisy placeholder emails found in web snippets
IGNORED_EMAIL_DOMAINS = {
    "example.com",
    "sentry.io",
    "w3.org",
    "schema.org",
    "wixpress.com",
}
IGNORED_EMAIL_PREFIXES = (
    "noreply@",
    "no-reply@",
    "donotreply@",
    "privacy@",
    "legal@",
    "support@",
    "help@",
    "billing@",
    "sales@",
    "security@",
    "press@",
    "abuse@",
    "contact@",
    "info@",
    "careers@",
    "career@",
    "jobs@",
    "admin@",
    "webmaster@",
    "postmaster@",
    "superman@",
    "test@",
    "demo@",
    "example@",
    "hello@",
    "team@",
)


def is_valid_outreach_email(email: str) -> bool:
    """Reject masked (***), malformed, placeholder, and generic non-personal emails."""
    e = (email or "").strip().lower()
    if not e or "@" not in e or "*" in e or " " in e or ".." in e:
        return False
    local, _, domain = e.partition("@")
    if not local or not domain or "." not in domain:
        return False
    if domain in IGNORED_EMAIL_DOMAINS:
        return False
    if e.startswith(IGNORED_EMAIL_PREFIXES):
        return False
    if re.search(r"(?:^|[._+\-])(secretary|legal|investor|investors|compliance|privacy|billing|press|abuse|support|noreply|postmaster|sales)(?:$|[._+\-])", local):
        return False
    if not re.fullmatch(r"[a-z0-9._%+\-]+@[a-z0-9.\-]+\.[a-z]{2,}", e):
        return False
    return True


def is_relevant_contact_title(title: Optional[str]) -> bool:
    text = (title or "").lower()
    if re.search(r"\b(secretary|legal|counsel|investor|finance|compliance|sales|marketing|accountant)\b", text):
        return False
    return bool(re.search(r"\b(recruit(?:er|ing|ment)?|talent acquisition|hiring manager|engineering manager|software engineer|devops engineer|site reliability|platform engineer|founder|co-founder|chief technology officer|cto)\b", text))

JOB_BOARD_HOSTS = (
    "linkedin.com",
    "naukri.com",
    "foundit.in",
    "x.com",
    "twitter.com",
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
    "indeed.com",
    "glassdoor.com",
    "wellfound.com",
)
BAD_COMPANY_SLUGS = {
    "",
    "x",
    "twitter",
    "linkedin",
    "naukri",
    "foundit",
    "monster",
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
    "unknown",
    "bengaluru",
    "bangalore",
    "hyderabad",
    "pune",
    "noida",
    "delhi",
    "newdelhi",
    "mumbai",
    "chennai",
    "kolkata",
    "gurugram",
    "gurgaon",
    "india",
    "remote",
    "hybrid",
    "onsite",
    "vietnam",
    "singapore",
    "dubai",
    "uae",
    "canada",
    "germany",
    "netherlands",
    "switzerland",
    "japan",
    "ireland",
    "sweden",
    "denmark",
    "australia",
    "newzealand",
    "intern",
    "internship",
}


def extract_emails_from_text(text: str) -> List[str]:
    """Extract clean, non-placeholder email addresses from a post or JD snippet."""
    found: List[str] = []
    for raw in EMAIL_REGEX.findall(text or ""):
        email = raw.strip(".,;:()[]<>\"'").lower()
        domain = email.split("@", 1)[1] if "@" in email else ""
        if domain in IGNORED_EMAIL_DOMAINS:
            continue
        if email.startswith(IGNORED_EMAIL_PREFIXES):
            continue
        if not is_valid_outreach_email(email):
            continue
        if email not in found:
            found.append(email)
    return found


def infer_domain(company_name: str, job_url: Optional[str] = None) -> Optional[str]:
    """Extract company domain from a direct career page URL, else slugify a real company name."""
    if job_url:
        host = urlparse(job_url).netloc.lower().removeprefix("www.")
        if host and not any(host.endswith(jb) for jb in JOB_BOARD_HOSTS):
            return host
    slug = re.sub(r"[^a-z0-9]", "", (company_name or "").lower())
    if slug and len(slug) > 2 and slug not in BAD_COMPANY_SLUGS and "monster" not in slug:
        candidate = f"{slug}.com"
        if not any(candidate.endswith(jb) for jb in JOB_BOARD_HOSTS):
            return candidate
    return None


def domain_has_mx(domain: str) -> bool:
    """Check whether a domain has live MX records using dnspython."""
    try:
        import dns.resolver

        answers = dns.resolver.resolve(domain, "MX", lifetime=5.0)
        return len(answers) > 0
    except Exception:
        return False


class EnrichmentService:
    """Legitimate multi-source waterfall email enrichment:
    1. Direct email inside post/JD text (0 credits)
    2. Public search via Serper.dev (0 enrichment credits)
    3. Single Hunter.io API key (free tier: 50 credits/mo)
    4. Single Apollo.io API key (free tier: 75 credits/mo)
    5. Company domain pattern + MX record verification (flagged lower confidence)
    """

    def __init__(
        self,
        settings: Optional[Settings] = None,
        repo: Optional[BaseRepository] = None,
    ) -> None:
        self.settings = settings or get_settings()
        self.repo = repo or get_repository(self.settings)
        # Cache domain -> contact dict so multiple openings at the same company cost only 1 credit
        self._domain_cache: Dict[str, Optional[Dict[str, Any]]] = {}

    async def enrich_opportunity(
        self, opportunity: Dict[str, Any], check_mx: bool = True
    ) -> Optional[Dict[str, Any]]:
        text = opportunity.get("post_text") or ""
        company = opportunity.get("company_name") or ""
        job_url = opportunity.get("job_url") or ""

        # Step 1: Direct email inside the discovered post/JD (0 credits)
        direct_emails = extract_emails_from_text(text)
        if direct_emails and re.search(r"\b(refer(?:ral|ring)?|recruit(?:er|ing|ment)?|hiring|send (?:your )?(?:resume|cv))\b", text, re.I):
            return {
                "email": direct_emails[0],
                "full_name": None,
                "title": "Post Contact",
                "email_source": "direct",
                "email_confidence": 95,
                "verified": False,
            }

        # Step 2: Public Serper search for recruiter/referral emails (0 enrichment credits)
        if self.settings.serper_configured and company:
            found = await self._search_public_email(company)
            if found and is_relevant_contact_title(found.get("title")) and found.get("verified"):
                return found

        domain = infer_domain(company, job_url)
        if not domain:
            return None

        if domain in self._domain_cache:
            return self._domain_cache[domain]

        # Step 3: Single Hunter.io key (domain search — 50 free/mo)
        if self.settings.hunter_configured:
            found = await self._lookup_hunter(domain)
            if found and is_valid_outreach_email(found.get("email", "")) and is_relevant_contact_title(found.get("title")) and found.get("verified"):
                self.repo.increment_daily_usage(hunter_credits=1)
                self._domain_cache[domain] = found
                return found

        # Step 4: Single Prospeo key (person search by domain — 75 free/mo)
        if self.settings.prospeo_configured:
            found = await self._lookup_prospeo(domain)
            if found and is_valid_outreach_email(found.get("email", "")) and is_relevant_contact_title(found.get("title")) and found.get("verified"):
                self._domain_cache[domain] = found
                return found

        # Step 5: Single Snov.io key (domain search — 50 free/mo)
        if self.settings.snov_configured:
            found = await self._lookup_snov(domain)
            if found and is_valid_outreach_email(found.get("email", "")) and is_relevant_contact_title(found.get("title")) and found.get("verified"):
                self._domain_cache[domain] = found
                return found

        # Step 5: Single Apollo.io key (paid plans)
        if self.settings.apollo_configured:
            found = await self._lookup_apollo(domain)
            if found and is_valid_outreach_email(found.get("email", "")) and is_relevant_contact_title(found.get("title")) and found.get("verified"):
                self.repo.increment_daily_usage(apollo_credits=1)
                self._domain_cache[domain] = found
                return found

        # Step 6: Domain pattern fallback + MX check (marked unverified / lower confidence)
        if check_mx and domain_has_mx(domain):
            fallback_prefix = (
                "founders"
                if opportunity.get("company_size") == "startup"
                else "careers"
            )
            found = {
                "email": f"{fallback_prefix}@{domain}",
                "full_name": f"{company} Hiring Team",
                "title": "Founders / Hiring" if fallback_prefix == "founders" else "Careers Inbox",
                "email_source": "pattern",
                "email_confidence": 45,
                "verified": False,
            }
            self._domain_cache[domain] = found
            return found

        self._domain_cache[domain] = None
        return None

    async def _search_public_email(self, company: str) -> Optional[Dict[str, Any]]:
        url = "https://google.serper.dev/search"
        headers = {
            "X-API-KEY": self.settings.serper_api_key,
            "Content-Type": "application/json",
        }
        query = f'"{company}" ("recruiter" OR "talent" OR "careers" OR "refer") "@"'
        try:
            async with httpx.AsyncClient(timeout=15.0) as client:
                resp = await client.post(
                    url, headers=headers, json={"q": query, "num": 5, "gl": "in"}
                )
                if resp.is_error:
                    return None
                for item in resp.json().get("organic", []):
                    blob = f"{item.get('title', '')} {item.get('snippet', '')}"
                    emails = extract_emails_from_text(blob)
                    if emails:
                        return {
                            "email": emails[0],
                            "full_name": None,
                            "title": "Public Listing",
                            "email_source": "serper",
                            "email_confidence": 75,
                            "verified": False,
                        }
        except Exception as exc:
            logger.warning("Serper enrichment failed for %s: %s", company, exc)
        return None

    async def _lookup_hunter(self, domain: str) -> Optional[Dict[str, Any]]:
        url = "https://api.hunter.io/v2/domain-search"
        params = {"domain": domain, "api_key": self.settings.hunter_api_key, "limit": 5}
        try:
            async with httpx.AsyncClient(timeout=15.0) as client:
                resp = await client.get(url, params=params)
                if resp.is_error:
                    return None
                emails = (resp.json().get("data") or {}).get("emails") or []
                if not emails:
                    return None
                for best in emails:
                    addr = best.get("value")
                    if not addr or not is_valid_outreach_email(addr) or not is_relevant_contact_title(best.get("position")) or (best.get("verification") or {}).get("status") != "valid":
                        continue
                    full_name = " ".join(
                        p for p in (best.get("first_name"), best.get("last_name")) if p
                    ).strip() or None
                    return {
                        "email": addr,
                        "full_name": full_name,
                        "title": best.get("position"),
                        "email_source": "hunter",
                        "email_confidence": int(best.get("confidence", 80)),
                        "verified": best.get("verification", {}).get("status") == "valid",
                    }
                return None
        except Exception as exc:
            logger.warning("Hunter lookup failed for %s: %s", domain, exc)
        return None

    async def _lookup_prospeo(self, domain: str) -> Optional[Dict[str, Any]]:
        url = "https://api.prospeo.io/search-person"
        headers = {
            "Content-Type": "application/json",
            "X-KEY": self.settings.prospeo_api_key,
        }
        payload = {
            "page": 1,
            "filters": {
                "company": {
                    "websites": {"include": [domain]}
                }
            },
        }
        try:
            async with httpx.AsyncClient(timeout=15.0) as client:
                resp = await client.post(url, headers=headers, json=payload)
                if resp.is_error:
                    logger.warning("Prospeo returned %s for %s", resp.status_code, domain)
                    return None
                data = resp.json()
                people = data.get("results") or data.get("response", {}).get("results") or []
                for item in people:
                    person = item.get("person") if isinstance(item, dict) else None
                    if not isinstance(person, dict):
                        person = item if isinstance(item, dict) else {}
                    email_obj = person.get("email")
                    email = (
                        email_obj.get("email")
                        if isinstance(email_obj, dict)
                        else (email_obj if isinstance(email_obj, str) else None)
                    )
                    if email and is_valid_outreach_email(email):
                        return {
                            "email": email,
                            "full_name": person.get("full_name") or person.get("name"),
                            "title": person.get("current_job_title") or person.get("title"),
                            "email_source": "prospeo",
                            "email_confidence": 85,
                            "verified": False,
                        }
        except Exception as exc:
            logger.warning("Prospeo lookup failed for %s: %s", domain, exc)
        return None

    async def _lookup_snov(self, domain: str) -> Optional[Dict[str, Any]]:
        try:
            async with httpx.AsyncClient(timeout=15.0) as client:
                tok_resp = await client.post(
                    "https://api.snov.io/v1/oauth/access_token",
                    data={
                        "grant_type": "client_credentials",
                        "client_id": self.settings.snov_client_id,
                        "client_secret": self.settings.snov_client_secret,
                    },
                )
                if tok_resp.is_error:
                    logger.warning("Snov OAuth failed (%s)", tok_resp.status_code)
                    return None
                token = tok_resp.json().get("access_token")
                if not token:
                    return None

                resp = await client.get(
                    "https://api.snov.io/v2/domain-emails-with-info",
                    params={
                        "domain": domain,
                        "type": "all",
                        "limit": 5,
                        "access_token": token,
                    },
                )
                if resp.is_error:
                    return None
                emails = resp.json().get("emails") or []
                for e in emails:
                    addr = e.get("email")
                    if addr and is_valid_outreach_email(addr):
                        full_name = " ".join(
                            p for p in (e.get("firstName"), e.get("lastName")) if p
                        ).strip() or None
                        return {
                            "email": addr,
                            "full_name": full_name,
                            "title": e.get("position"),
                            "email_source": "snov",
                            "email_confidence": 80,
                            "verified": e.get("status") == "verified",
                        }
        except Exception as exc:
            logger.warning("Snov lookup failed for %s: %s", domain, exc)
        return None

    async def _lookup_apollo(self, domain: str) -> Optional[Dict[str, Any]]:
        url = "https://api.apollo.io/v1/mixed_people/search"
        headers = {
            "X-Api-Key": self.settings.apollo_api_key,
            "Content-Type": "application/json",
        }
        payload = {
            "q_organization_domains": domain,
            "person_titles": ["Recruiter", "Talent Acquisition", "Engineering Manager", "Founder"],
            "page": 1,
            "per_page": 3,
        }
        try:
            async with httpx.AsyncClient(timeout=15.0) as client:
                resp = await client.post(url, headers=headers, json=payload)
                if resp.is_error:
                    return None
                people = resp.json().get("people") or []
                for p in people:
                    email = p.get("email")
                    if email and "email_not_unlocked" not in email:
                        return {
                            "email": email,
                            "full_name": p.get("name"),
                            "title": p.get("title"),
                            "email_source": "apollo",
                            "email_confidence": 85,
                            "verified": False,
                        }
        except Exception as exc:
            logger.warning("Apollo lookup failed for %s: %s", domain, exc)
        return None
