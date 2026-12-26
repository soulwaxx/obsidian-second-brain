"""Pure, advisory heuristics for pages that may benefit from consolidation."""

import re
from collections import Counter
from datetime import date

from markdown_it import MarkdownIt


_HEADING = re.compile(r'^ {0,3}(#{1,6})[ \t]+(.*)$')
_MARKDOWN = MarkdownIt("commonmark")
_DATE = re.compile(r'(?<!\d)(\d{4}-\d{2}-\d{2})(?!\d)')
_UPDATE = re.compile(r'\b(update[ds]?|revision|revised|change[ds]?)\b', re.I)
_HISTORY = re.compile(r'\b(history|historical|previous|prior|archive[ds]?|superseded|update[ds]?)\b', re.I)


def _mask_examples(body):
    """Return masked text and a byte per original character marking exclusions."""
    # The parser reports half-open line ranges against normalized line endings.
    normalized = body.replace('\r\n', '\n').replace('\r', '\n')
    starts = [0]
    starts.extend(match.end() for match in re.finditer(r'\r\n|\r|\n', body))
    starts.append(len(body))
    excluded = bytearray(len(body))
    tokens = []
    _MARKDOWN.block.parse(normalized, _MARKDOWN, {}, tokens)
    for token in tokens:
        if token.type in {'fence', 'code_block'} and token.map:
            start, end = (starts[index] for index in token.map)
            excluded[start:end] = b'\1' * (end - start)

    def escaped(position):
        start = position
        while start and body[start - 1] == '\\':
            start -= 1
        return (position - start) % 2 == 1

    # Bound inline spans to Markdown inline blocks. Precompute the next
    # equal-length backtick run in each block, so unmatched runs stay linear.
    closing = {}
    for token in tokens:
        if token.type != 'inline' or not token.map:
            continue
        start, end = (starts[index] for index in token.map)
        runs = list(re.finditer(r'`+', body[start:end]))
        next_run = {}
        for run in reversed(runs):
            position = start + run.start()
            length = run.end() - run.start()
            if length in next_run:
                closing[position] = next_run[length] + length
            # An escape consumes only the first tick of an opening run.
            # Closing runs inside code remain their full, literal length.
            if length > 1 and length - 1 in next_run and escaped(position):
                closing[position + 1] = next_run[length - 1] + length - 1
            next_run[length] = position

    # Scan in source order: a comment hides ticks inside it, while a matched
    # code span hides comment delimiters inside it. Block code is already masked.
    pos = 0
    while pos < len(body):
        if excluded[pos]:
            pos += 1
        elif body[pos] == '`' and pos in closing and not escaped(pos):
            end = closing[pos]
            excluded[pos:end] = b'\1' * (end - pos)
            pos = end
        elif body.startswith('<!--', pos):
            if escaped(pos):
                # Prevent a downstream comment scanner interpreting literal text.
                excluded[pos:pos + 4] = b'\1' * 4
                pos += 4
            else:
                end = body.find('-->', pos + 4)
                end = len(body) if end < 0 else end + 3
                excluded[pos:end] = b'\1' * (end - pos)
                pos = end
        else:
            pos += 1
    masked = ''.join(' ' if excluded[i] and ch not in '\r\n' else ch
                     for i, ch in enumerate(body))
    return masked, excluded


def mask_examples(body):
    """Mask code and HTML comments, preserving source offsets and line breaks."""
    return _mask_examples(body)[0]


def _prose_lines(body):
    masked, excluded = _mask_examples(body)
    normalized = masked.replace('\r\n', '\n').replace('\r', '\n')
    starts = [0]
    starts.extend(match.end() for match in re.finditer(r'\r\n|\r|\n', body))
    lines = normalized.split('\n')
    if lines[-1] == '':
        lines.pop()
    for index, line in enumerate(lines):
        start = starts[index]
        # Preserve the existing conservative exclusion of indented prose.
        if body.startswith(('    ', '\t'), start):
            continue
        end = start + len(line)
        count = len(line) - sum(excluded[start:end])
        # Count only a real, unmasked line ending, normalized to one character.
        # A line consisting entirely of masked content contributes nothing.
        if count or not line:
            if end < len(body) and not excluded[end]:
                count += 1
            yield line, count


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
        for line, _ in lines:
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
        if sum(length for _, length in lines) >= 30000:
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
