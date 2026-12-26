"""Pure, advisory checks for hubs and their resolved links."""
from datetime import date, datetime
import re

_DATE = re.compile(r"\d{4}-\d{2}-\d{2}(?:T\d{2}:\d{2}:\d{2}(?:\.\d+)?(?:Z|[+-]\d{2}:\d{2})?)?\Z")


def _day(meta):
    # Prefer the current spelling even when invalid; do not mask bad metadata.
    value = meta.get("last_updated") if "last_updated" in meta else meta.get("updated")
    if isinstance(value, datetime):
        return value.date()
    if isinstance(value, date):
        return value
    if not isinstance(value, str) or not _DATE.fullmatch(value):
        return None
    try:
        return datetime.fromisoformat(value.replace("Z", "+00:00")).date() if "T" in value else date.fromisoformat(value)
    except ValueError:
        return None


def _finding(page, severity, code, message):
    return {"page": page, "type": "hub", "severity": severity, "code": code, "message": message}


def findings(pages):
    """Yield bounded advisories, without reading files or exposing page content."""
    for path in sorted(pages):
        page = pages[path]
        if (path.rsplit("/", 1)[-1].casefold() == "index.md"
                or page["meta"].get("type") not in ("hub", "index")):
            continue
        links = [link for link in page["links"] if link != path]
        if page["missing"] or any(link not in pages for link in links):
            yield _finding(path, "warning", "hub-missing-references",
                           "Advisory: this hub has references that could not be checked; review its links.")
        linked = [pages[link] for link in links if link in pages]
        if not linked:
            continue
        hub_day = _day(page["meta"])
        days = [_day(target["meta"]) for target in linked]
        if hub_day is None or any(day is None for day in days):
            yield _finding(path, "info", "hub-date-unavailable",
                           "Advisory: some update dates are unavailable or invalid; freshness cannot be fully assessed.")
        if hub_day is not None and any(day is not None and day > hub_day for day in days):
            yield _finding(path, "info", "hub-potentially-stale",
                           "Advisory: a linked page has a later update date; review whether this hub needs updating.")
