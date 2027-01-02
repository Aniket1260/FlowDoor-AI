"""Opt-in, bounded high-volume application campaign; no outbound email changes."""
import re

ROLE_GROUPS = {
    "DevOps / SRE / Platform": ("DevOps Engineer", "Site Reliability Engineer", "Platform Engineer", "Build Engineer", "Release Engineer"),
    "Cloud / Infrastructure": ("Cloud Engineer", "Infrastructure Engineer", "CloudOps Engineer", "Cloud Support Engineer", "Systems Engineer"),
    "Data Engineering": ("Data Engineer", "ETL Engineer", "Analytics Engineer", "Data Platform Engineer"),
    "Software / Backend": ("Software Engineer", "Backend Engineer", "Backend Developer", "Python Developer", "Golang Developer"),
    "AI / MLOps": ("AI Engineer", "Agentic AI Engineer", "MLOps Engineer", "Machine Learning Engineer", "LLM Engineer"),
}
LOCATIONS = ["India", "Bengaluru", "Hyderabad", "Pune", "Mumbai", "Delhi", "Noida", "Gurugram", "Chennai",
             "Remote", "Germany", "Netherlands", "Ireland", "United Kingdom", "UAE", "Singapore",
             "Japan", "Canada", "Australia", "United States", "Sweden", "Poland", "Portugal"]


def campaign_targeting():
    return {"roles": [r for group in ROLE_GROUPS.values() for r in group],
            "preferred_locations": list(LOCATIONS), "experience_years": "0-3 years",
            "experience_keywords": ["junior", "associate", "entry level", "1 year", "2 years", "3 years"],
            "visa_sponsorship": True, "visa_keywords": ["visa sponsorship", "relocation support", "work visa"],
            "relocation_countries": LOCATIONS[10:], "remote_only": False}


def campaign_queries(roles, locations, targeting):
    """Separate role families; keep each query small, and every global search eligibility-aware."""
    def quote(items):
        return " OR ".join('"' + str(s).replace('"', '') + '"' for s in items)
    groups = []
    remaining = list(roles)
    for family in ROLE_GROUPS.values():
        group = [r for r in remaining if r in family]
        if group:
            groups.append(group)
            remaining = [r for r in remaining if r not in group]
    groups.extend(remaining[i:i+5] for i in range(0, len(remaining), 5))
    domestic = [l for l in locations if l in LOCATIONS[:10] or l not in LOCATIONS[10:]]
    loc = quote(domestic[:10] or locations[:5])
    remote = targeting.get("remote_only", False)
    ats = "(site:job-boards.greenhouse.io OR site:boards.greenhouse.io OR site:jobs.lever.co OR site:jobs.ashbyhq.com OR site:myworkdayjobs.com OR site:jobs.smartrecruiters.com)"
    queries = []
    for group in groups:
        role = "(" + quote(group) + ")"
        base = f'{role} ({loc})'
        queries.append(("linkedin_job", f"site:linkedin.com/jobs {base}", "mid"))
        queries.append(("career_page", f"{ats} {base}", "mid"))
        queries.append(("career_page", f'("careers" OR "jobs") {base} -site:linkedin.com', "mid"))
        if targeting.get("visa_sponsorship") and not remote:
            visa = quote(targeting.get("visa_keywords") or ["visa sponsorship", "relocation"])
            # No hard-coded country exclusion: sponsorship results may come from anywhere.
            queries.append(("career_page", f"{ats} {role} ({visa})", "mid"))
        if "India" in domestic:
            queries.append(("naukri", f"(site:naukri.com/job-listings OR site:foundit.in) {role} ({loc})", "mid"))
    return queries


def resume_variant(title):
    """Conservative title-based suggestion; the user still checks the full listing."""
    title = title.lower()
    if re.search(r"\b(ai|mlops|llm|machine learning|agentic)\b", title):
        return "AI / MLOps"
    if re.search(r"\b(data engineer|etl|analytics engineer|data platform)\b", title):
        return "Data Engineering"
    if re.search(r"\b(devops|sre|site reliability|platform engineer|build engineer|release engineer)\b", title):
        return "DevOps / SRE / Platform"
    if re.search(r"\b(cloud|infrastructure|cloudops|systems engineer)\b", title):
        return "Cloud / Infrastructure"
    return "Software / Backend (check fit)"

def balanced_scoring_order(items):
    """Round-robin role families so early search results cannot monopolize scoring."""
    from collections import deque
    buckets = {}
    for item in items:
        label = resume_variant(item["role_title"])
        buckets.setdefault(label, deque()).append(item)
    while any(buckets.values()):
        for bucket in buckets.values():
            if bucket:
                yield bucket.popleft()
