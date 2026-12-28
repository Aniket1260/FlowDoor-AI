"""Starter public feeds; board availability and openings change over time."""

DEFAULT_BOARDS = {
    "greenhouse": ["cloudflare", "datadog", "grafanalabs", "mongodb", "gitlab", "rubrik"],
    "lever": ["Onehouse"],
    "ashby": [],
    "smartrecruiters": ["Visa", "ServiceNow"],
}


def default_boards_with(configured):
    result = {}
    for kind in set(DEFAULT_BOARDS) | set(configured):
        unique = {}
        for slug in DEFAULT_BOARDS.get(kind, []) + (configured.get(kind) or []):
            unique.setdefault(slug.lower(), slug)
        result[kind] = list(unique.values())
    return result
