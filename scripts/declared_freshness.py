"""Shared OKF frontmatter and declared freshness rules for read-only consumers."""
from datetime import date, datetime
from pathlib import Path
import re
import sys
from typing import Any

from module_loading import load_source

_MIDDLEWARE = str(Path(__file__).resolve().parents[1] / "skills/wiki/scripts/okf_mw")
sys.path.insert(0, _MIDDLEWARE)
try:
    _VALIDATOR = load_source("freshness_validator", str(Path(_MIDDLEWARE) / "validate.py"))
finally:
    sys.path.remove(_MIDDLEWARE)


def _frontmatter(text: str, strict: bool = False) -> dict[str, Any]:
    value, error = _VALIDATOR._parse_frontmatter_yaml(text)
    if error is not None or not isinstance(value, dict):
        return {}
    if strict and isinstance(value.get("stale_after"), datetime):
        # Retain timestamp text without changing YAML key equality or merge behavior.
        class TimestampWithText(datetime):
            pass

        class TimestampTextLoader(_VALIDATOR._UniqueKeyLoader):
            pass

        def timestamp_with_text(loader: Any, node: Any) -> date:
            parsed = _VALIDATOR._UniqueKeyLoader.construct_yaml_timestamp(loader, node)
            if not isinstance(parsed, datetime):
                return parsed
            result = TimestampWithText(parsed.year, parsed.month, parsed.day, parsed.hour,
                                       parsed.minute, parsed.second, parsed.microsecond,
                                       tzinfo=parsed.tzinfo, fold=parsed.fold)
            result.source_text = loader.construct_scalar(node)
            return result

        TimestampTextLoader.add_constructor("tag:yaml.org,2002:timestamp", timestamp_with_text)
        span, _ = _VALIDATOR._frontmatter_span(text)
        raw = _VALIDATOR.yaml.load(text[span[0]:span[1]], Loader=TimestampTextLoader)
        value["stale_after"] = raw["stale_after"].source_text
    return value


def _valid_rfc3339(value: str) -> bool:
    if not _VALIDATOR._rfc3339(value):
        return False
    offset = re.search(r"([+-])(\d{2}):(\d{2})$", value)
    return offset is None or (int(offset[2]) <= 23 and int(offset[3]) <= 59)


def _instant_key(value: datetime, text: str | None) -> tuple[int, str]:
    # Integer arithmetic avoids datetime overflow at the calendar boundaries.
    offset = value.utcoffset()
    microseconds = ((value.toordinal() * 86400 + value.hour * 3600 + value.minute * 60
                     + value.second - offset.days * 86400 - offset.seconds) * 1_000_000
                    + value.microsecond - offset.microseconds)
    match = re.search(r"[Tt]\d{2}:\d{2}:\d{2}\.(\d+)", text or "")
    remainder = match[1][6:].rstrip("0") if match else ""
    return microseconds, remainder


def _stale_after(value: Any, strict: bool) -> tuple[date | None, str | None]:
    """Keep offset instants for 0.3; older bundles use the written calendar day."""
    text = value.isoformat() if isinstance(value, date) else value if isinstance(value, str) else None
    if isinstance(value, str):
        if strict and not _valid_rfc3339(value):
            return None, text
        try:
            value = date.fromisoformat(value)
        except ValueError:
            try:
                value = datetime.fromisoformat(value.upper())
            except ValueError:
                return None, text
    if isinstance(value, datetime):
        if not strict:
            return value.date(), text
        if value.utcoffset() is None:
            return None, text
    return (value if isinstance(value, date) else None), text
