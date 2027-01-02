"""Conservative vacancy identity and read-time deduplication.

No deletion or application-history migration. Distinct employer requisitions
are retained even when titles are identical.
"""
from __future__ import annotations

import re
from urllib.parse import parse_qsl, urlencode, urlsplit

REFERRAL_SOURCES = {"linkedin_referral", "x_post"}
ATS_HOSTS = ("greenhouse.io", "lever.co", "ashbyhq.com", "myworkdayjobs.com",
             "workable.com", "smartrecruiters.com", "icims.com", "jobvite.com",
             "recruitee.com", "applytojob.com")
BOARD_HOSTS = ("linkedin.com", "naukri.com", "foundit.in", "indeed.com",
               "glassdoor.com", "wellfound.com", "remoterocketship.com")
TRACKING_KEYS = {"gclid", "fbclid", "msclkid", "gsessionid", "trk", "trackingid"}
NOISE_COMPANIES = {"google", "linkedin", "foundit", "naukri", "myworkdayjobscom",
                   "remoterocketship", "unknown", "bengaluru", "bangalore",
                   "hyderabad", "pune", "noida", "remote", "india"}


def _host_matches(host, domains):
    return any(host == domain or host.endswith("." + domain) for domain in domains)


def _parts(url):
    try:
        p = urlsplit(url or "")
        if p.scheme.lower() in {"http", "https"} and p.hostname:
            return p
    except ValueError:
        pass
    return None


def canonical_url(url):
    """Retain identity-bearing query values; strip only known tracking data."""
    p = _parts(url)
    if not p:
        return ""
    host = p.hostname.lower()
    if host.startswith("www."):
        host = host[4:]
    # Greenhouse migrated its public job-board hostname.
    if host in {"boards.greenhouse.io", "job-boards.greenhouse.io"}:
        host = "job-boards.greenhouse.io"
    try:
        port = p.port
    except ValueError:
        return ""
    if port and port not in (80, 443):
        host += f":{port}"
    pairs = [(k, v) for k, v in parse_qsl(p.query, keep_blank_values=True)
             if not k.lower().startswith("utm_") and k.lower() not in TRACKING_KEYS]
    path = p.path.rstrip("/") or "/"
    query = urlencode(pairs)
    return host + path + ("?" + query if query else "")


def opaque_redirect(row):
    p = _parts(row.get("job_url"))
    return bool(p and _host_matches(p.hostname, ("google.com", "google.co.in"))
                and p.path.rstrip("/") in {"/goto", "/url"})


def link_quality(row):
    p = _parts(row.get("job_url"))
    if not p:
        return 0
    if opaque_redirect(row):
        return 1
    if _host_matches(p.hostname, ATS_HOSTS):
        return 4
    if _host_matches(p.hostname, BOARD_HOSTS):
        return 2
    return 3


def _norm(value):
    return " ".join(re.findall(r"[a-z0-9]+", str(value or "").lower()))


def _company(row):
    name = _norm(row.get("company_name"))
    # Company aliases like Field AI / FieldAI are common across domains.
    return name.replace(" ", "")


def _title(row):
    title = _norm(row.get("role_title"))
    company = _norm(row.get("company_name"))
    # Remove an exact employer suffix/prefix, not seniority or team markers.
    if company and title.endswith(" " + company):
        title = title[:-(len(company) + 1)]
    if company and title.startswith(company + " "):
        title = title[len(company) + 1:]
    return title


def _signature(row):
    company, title = _company(row), _title(row)
    if not company or company in NOISE_COMPANIES or not title:
        return None
    return company, title


def _locations_compatible(a, b):
    left, right = _norm(a.get("location")), _norm(b.get("location"))
    # Missing location does not prove equality. Explicit conflicts block a match.
    return not left or not right or left == right


def _kind(row):
    return "referral" if row.get("source") in REFERRAL_SOURCES else "job"


def _requisition(row):
    # Compare an explicit employer requisition, not arbitrary job-board IDs.
    text = f"{row.get('role_title') or ''} {row.get('post_text') or ''}"
    match = re.search(r"\b(?:requisition\s*(?:id|number|no\.?)?\s*[:#]\s*|req\s*(?:id|number)\s*[:#]\s*)([A-Z0-9-]{4,})\b", text, re.I)
    return match.group(1).upper() if match else None


def job_groups(rows):
    """Group exact canonical links, then attach an opaque Google alias only
    when employer/title agree and exactly one non-redirect candidate exists.
    Never combine distinct direct requisitions just because names match.
    """
    groups = {}
    for i, row in enumerate(rows):
        url = canonical_url(row.get("job_url"))
        key = (_kind(row), url or row.get("dedupe_key") or f"row:{i}")
        groups.setdefault(key, []).append(row)
    # Different platforms may expose the same explicit employer requisition.
    # Only merge groups with one shared employer/title/id and no location conflict.
    by_req = {}
    for key, group in list(groups.items()):
        if key[0] != "job":
            continue
        evidence = {(_signature(r), _requisition(r)) for r in group
                    if _signature(r) and _requisition(r)}
        if len(evidence) != 1:
            continue
        signature = next(iter(evidence))
        by_req.setdefault(signature, []).append(key)
    for keys in by_req.values():
        if len(keys) < 2:
            continue
        members = [r for key in keys for r in groups[key]]
        if not all(_locations_compatible(a, b) for a in members for b in members):
            continue
        first = keys[0]
        for key in keys[1:]:
            groups[first].extend(groups.pop(key))
    direct = {}
    for key, group in groups.items():
        if key[0] != "job" or all(opaque_redirect(r) for r in group):
            continue
        for sig in {_signature(r) for r in group} - {None}:
            direct.setdefault(sig, []).append(key)
    for key, group in list(groups.items()):
        if key[0] != "job" or not all(opaque_redirect(r) for r in group):
            continue
        candidates = set()
        for row in group:
            for other in direct.get(_signature(row), []):
                if all(_locations_compatible(row, r) and (not _requisition(row) or not _requisition(r) or _requisition(row) == _requisition(r)) for r in groups[other]):
                    candidates.add(other)
        if len(candidates) == 1:
            target = candidates.pop()
            groups[target].extend(group)
            del groups[key]
    return list(groups.values())


def best_link(group):
    return max(group, key=lambda r: (link_quality(r), r.get("match_score", 0) or 0,
                                    len(r.get("post_text") or "")))


def unique_saved_jobs(rows, min_score=0):
    """Use one row per confident vacancy; hide aliases of tracked/skipped jobs."""
    result = []
    for group in job_groups(r for r in rows if r.get("job_url") and _kind(r) == "job"):
        if any(r.get("application_status", "saved") != "saved" for r in group):
            continue
        eligible = [r for r in group if (r.get("match_score", 0) or 0) >= min_score
                    or r.get("match_reason") == "Manually saved"]
        if not eligible:
            continue
        chosen = best_link(eligible)
        # Better application URL is safe to show even if its alias hasn't
        # been scored. Keep the original scored record ID and status.
        preferred = best_link(group)
        result.append({**chosen, "job_url": preferred.get("job_url")})
    return sorted(result, key=lambda r: (r.get("match_score", 0) or 0), reverse=True)


def save_discoveries(repo, items, existing):
    """Reuse existing IDs; prefer better application links for saved records.
    Existing outreach/application status and dedupe key remain untouched.
    """
    groups = job_groups([*existing, *items])
    saved = []
    for group in groups:
        fresh = [r for r in group if not r.get("id")]
        if not fresh:
            continue
        persisted = [r for r in group if r.get("id")]
        preferred = best_link(group)
        if not persisted:
            saved.append(repo.upsert_opportunity(preferred))
            continue
        # Anchor to existing history rather than creating or overwriting it.
        anchor = max(persisted, key=lambda r: (
            r.get("application_status", "saved") != "saved",
            r.get("status", "new") != "new", link_quality(r),
            r.get("match_score", 0) or 0))
        if (anchor.get("application_status", "saved") == "saved"
                and link_quality(preferred) > link_quality(anchor)):
            fields = {"job_url": preferred["job_url"]}
            updated = repo.update_opportunity(anchor["id"], fields)
            anchor = updated or {**anchor, **fields}
        saved.append(anchor)
    return saved


def unique_outreach_candidates(rows, existing):
    """Do not draft for aliases of an opportunity already handled.
    Referral posts stay separate; email deduplication is performed downstream.
    """
    ids = {r["id"] for r in rows}
    result = []
    # All rows are in existing at normal call sites; use ID map defensively.
    by_id = {r["id"]: r for r in [*existing, *rows]}
    for group in job_groups(by_id.values()):
        if any(r.get("status", "new") != "new" for r in group):
            continue
        eligible = [r for r in group if r["id"] in ids]
        if eligible:
            result.append(best_link(eligible))
    return sorted(result, key=lambda r: r.get("match_score", 0) or 0, reverse=True)
