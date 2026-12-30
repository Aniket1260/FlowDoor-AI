"""Translate a small set of explicit conversational requests to supported commands."""
import re


def translate_request(text: str) -> str | None:
    raw = text.strip()
    low = raw.lower()
    if re.search(r"\b(?:don't|dont|do not|never|stop|not)\b", low):
        return None
    if re.fullmatch(r"(?:please\s+)?(?:set|change)\s+(?:my\s+)?(?:search\s+)?(?:preference\s+)?(?:to\s+)?remote(?:\s+only)?[.!]?", low):
        return "filter remote on"
    if re.search(r"\b(?:search|find|discover|look)\b", low) and re.search(r"\b(?:jobs|roles|openings|profiles|opportunities)\b", low):
        if re.search(r"\b(?:how|can you|could you|would you|will you|do you)\b", low) and "?" in low:
            return None
        count = re.search(r"\b([1-9]|[12][0-9]|30)\s+(?:jobs|roles|openings|profiles|opportunities)\b", low)
        return "find " + count.group(1) if count else "find"
    match = re.fullmatch(r"(?:please\s+)?(?:set|change|update)\s+(?:my\s+)?(roles|locations|experience)\s+(?:to|as)\s+(.+?)[.!]?", raw, re.IGNORECASE)
    if match:
        return f"filter {match.group(1).lower()} {match.group(2).strip()}"
    return None
