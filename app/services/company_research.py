"""Select relevant research leads without claiming search snippets are verified."""
import re
from urllib.parse import urlparse


def research_query(company: str, role: str, context: str) -> str:
    skills = re.findall(r"\b(?:kubernetes|terraform|opentofu|devops|sre|cloud|aws|gcp|python|golang|go|platform|backend)\b", f"{role} {context}", flags=re.I)
    terms = list(dict.fromkeys(s.lower() for s in skills))[:3]
    safe_company = company.replace('"', '')[:100]
    return f'"{safe_company}" {" ".join(terms) or "engineering"} (engineering blog OR open source OR github) -jobs -careers'


def select_research(company: str, hits: list[dict]) -> list[dict]:
    token = re.sub(r"[^a-z0-9]", "", company.lower())
    selected = []
    for hit in hits:
        url = str(hit.get("link") or "")
        title, snippet = str(hit.get("title") or ""), str(hit.get("snippet") or "")
        parsed = urlparse(url)
        blob = (title + " " + snippet).lower()
        compact = re.sub(r"[^a-z0-9]", "", blob + parsed.netloc.lower())
        if parsed.scheme not in ("http", "https") or len(token) < 3 or token not in compact:
            continue
        if re.search(r"\b(careers|job opening|jobdetails|apply now|capital projects)\b", blob + " " + parsed.path.lower()):
            continue
        if not re.search(r"\b(kubernetes|terraform|opentofu|devops|platform engineering|infrastructure|github|open.source|engineering blog|software engineering)\b", blob):
            continue
        selected.append({"title": title[:200], "url": url[:500], "snippet": snippet[:500]})
    return selected[:3]
