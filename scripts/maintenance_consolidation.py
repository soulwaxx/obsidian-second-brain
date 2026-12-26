"""Pure, advisory heuristics for pages that may benefit from consolidation."""

import re
from collections import Counter
from datetime import date


_HEADING = re.compile(r'^ {0,3}(#{1,6})[ \t]+(.*)$')
_FENCE = re.compile(r'^ {0,3}(`{3,}|~{3,})')
_DATE = re.compile(r'(?<!\d)(\d{4}-\d{2}-\d{2})(?!\d)')
_UPDATE = re.compile(r'\b(update[ds]?|revision|revised|change[ds]?)\b', re.I)
_HISTORY = re.compile(r'\b(history|historical|previous|prior|archive[ds]?|superseded|update[ds]?)\b', re.I)


def _prose_lines(body):
    """Exclude fenced and indented code, including unclosed fences."""
    fence_char, fence_length = None, 0
    for line in body.splitlines():
        fence = _FENCE.match(line)
        if fence_char:
            if fence and fence.group(1)[0] == fence_char and len(fence.group(1)) >= fence_length and not line[fence.end():].strip():
                fence_char = None
            continue
        if fence:
            fence_char, fence_length = fence.group(1)[0], len(fence.group(1))
            continue
        if line.startswith(('    ', '\t')):
            continue
        yield line


def _dated_update(heading):
    match = _DATE.search(heading)
    if not match:
        return False
    try:
        date.fromisoformat(match.group(1))
    except ValueError:
        return False
    rest = (heading[:match.start()] + heading[match.end():]).strip(' -–—:()[]')
    return not rest or bool(_UPDATE.search(rest))


def findings(pages):
    """Yield bounded, content-free advisories; never read or modify pages."""
    for path in sorted(pages):
        lines = list(_prose_lines(pages[path]['body']))
        headings = Counter()
        dates = set()
        history_level = None
        history_sections = historical_lines = total_lines = 0
        for line in lines:
            match = _HEADING.match(line)
            if match:
                level = len(match.group(1))
                title = match.group(2).strip()
                without_hashes = title.rstrip('#')
                if without_hashes and without_hashes[-1] in ' \t':
                    title = without_hashes.rstrip()
                if not title:
                    continue
                headings[(level, ' '.join(title.casefold().split()))] += 1
                dated = _dated_update(title)
                if dated:
                    dates.add(_DATE.search(title).group(1))
                if history_level is not None and level <= history_level:
                    history_level = None
                if _HISTORY.search(title) or dated:
                    history_sections += 1
                    if history_level is None:
                        history_level = level
            elif line.strip():
                total_lines += 1
                if history_level is not None:
                    historical_lines += 1

        signals = []
        if sum(len(line) + 1 for line in lines) >= 30000:
            signals.append(('long-page', 'info', 'Long prose page; consider consolidating related material.'))
        if any(count >= 3 for count in headings.values()):
            signals.append(('repeated-headings', 'info', 'Repeated headings may indicate overlapping sections; consider consolidation.'))
        if len(dates) >= 3:
            signals.append(('dated-updates', 'warning', 'Multiple dated update sections may grow without bound; consider consolidating current information and preserving history.'))
        if history_sections >= 3 and total_lines >= 12 and historical_lines * 2 >= total_lines:
            signals.append(('historical-density', 'info', 'Historical sections dominate this page; consider consolidating current information while preserving history.'))
        for code, severity, message in signals:
            yield {'page': path, 'type': 'consolidation', 'severity': severity,
                   'code': code, 'message': message}
