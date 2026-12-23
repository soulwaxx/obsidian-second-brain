"""Bounded, source-grounded declarations for already-selected search results."""
from datetime import datetime
import os
from pathlib import Path
import posixpath
import re
import unicodedata
from urllib.parse import unquote

import declared_freshness as freshness
import retrieval_reads as reads

MAX_REPLACEMENTS = 8
MAX_COMPONENTS = 64
MAX_PATH = 4096
MAX_FILE_BYTES = 64 * 1024
MAX_FRONTMATTER_CHARS = 64 * 1024
MAX_METADATA_BYTES = 2 * 1024 * 1024
MAX_DIRECTORY_ENTRIES = 20000
_URI = re.compile(r"^[A-Za-z][A-Za-z0-9+.-]*:")


def _key(value):
    return unicodedata.normalize("NFC", value).casefold()


class Budget:
    """One query's optional metadata work; the ordinary source read is unchanged."""
    file_limit = MAX_FILE_BYTES

    def __init__(self):
        self.bytes_left = MAX_METADATA_BYTES
        self.entries_left = MAX_DIRECTORY_ENTRIES
        self.version = None

    def entry(self):
        if self.entries_left <= 0:
            raise reads.ReadLimit("metadata directory budget exhausted")
        self.entries_left -= 1

    def file_size(self, size):
        if size > self.file_limit or size > self.bytes_left:
            raise reads.ReadLimit("metadata byte budget exhausted")

    def consume(self, size):
        if size > self.bytes_left:
            self.bytes_left = 0
            raise reads.ReadLimit("metadata byte budget exhausted")
        self.bytes_left -= size


def _matches(fd, name, budget):
    matches = []
    with os.scandir(fd) as entries:
        for entry in entries:
            budget.entry()
            if _key(entry.name) == _key(name):
                matches.append(entry.name)
                if len(matches) > 1:
                    break
    return matches


def _verify_missing(vault, root, opened, names, budget):
    """An absent result is meaningful only while its pinned directory remains public."""
    current = root[-1]
    verified = []
    try:
        for name, original in zip(names, opened):
            reads._check_siblings(current, name, budget)
            current = reads._open_dir(current, name)
            verified.append(current)
            a, b = os.fstat(current), os.fstat(original)
            if (a.st_dev, a.st_ino) != (b.st_dev, b.st_ino):
                raise reads.SourceChanged("wiki path changed while being read")
        reads._verify_root(vault, root)
    finally:
        for fd in reversed(verified):
            os.close(fd)


def _lookup(vault, relative, budget, *, root_index=False):
    """Resolve by path-component identity, without following directory symlinks."""
    parts = relative.split('/')
    if len(parts) > MAX_COMPONENTS or any(not p or p.startswith('.') for p in parts):
        return 'unsafe', None
    if not parts[-1].casefold().endswith('.md') or (parts[-1].casefold() in {'index.md', 'log.md', '_plan.md'} and not root_index):
        return 'unsafe', None
    root = []
    opened = []
    try:
        vault = Path(os.path.realpath(vault))
        root = reads._open_root(vault)
        reads._check_siblings(root[-1], 'wiki', budget)
        opened.append(reads._open_dir(root[-1], 'wiki'))
        actual = []
        for i, part in enumerate(parts):
            before = os.fstat(opened[-1])
            matches = _matches(opened[-1], part, budget)
            after = os.fstat(opened[-1])
            if (before.st_mtime_ns, before.st_ctime_ns) != (after.st_mtime_ns, after.st_ctime_ns):
                return 'unsafe', None
            if not matches:
                _verify_missing(vault, root, opened, ['wiki'] + actual, budget)
                final = os.fstat(opened[-1])
                if (after.st_mtime_ns, after.st_ctime_ns) != (final.st_mtime_ns, final.st_ctime_ns):
                    return 'unsafe', None
                return 'missing', None
            if len(matches) != 1:
                return 'ambiguous', None
            name = matches[0]
            actual.append(name)
            if i < len(parts) - 1:
                opened.append(reads._open_dir(opened[-1], name))
        page = 'wiki/' + '/'.join(actual)
        raw, _ = reads.read_snapshot(vault, page, budget=budget, allow_root_index=root_index)
        return 'resolved', (page, raw.decode('utf-8', errors='replace'))
    except reads.ReadLimit:
        return 'cap', None
    except (OSError, ValueError) as exc:
        return ('ambiguous' if 'ambiguous' in str(exc) else 'unsafe'), None
    finally:
        for fd in reversed(root + opened):
            os.close(fd)


def _version(vault, budget):
    if budget.version is not None:
        return budget.version
    state, found = _lookup(vault, 'index.md', budget, root_index=True)
    if state == 'missing':
        result = (None, None)
    elif state != 'resolved':
        result = (None, state)
    else:
        text = found[1]
        if not freshness._VALIDATOR._has_frontmatter_delimiters(text):
            result = (None, 'invalid') if text.lstrip('\ufeff').startswith('---') else (None, None)
        else:
            data, error = freshness._VALIDATOR._parse_frontmatter_yaml(text)
            version = data.get('okf_version') if isinstance(data, dict) else None
            result = (version, None) if not error and isinstance(data, dict) and version in (None, '0.1', '0.2', '0.3') else (None, 'invalid')
    budget.version = result
    return result


def _frontmatter_source(source, budget):
    """Limit parsing to a bounded complete frontmatter block, never the page body."""
    if budget.bytes_left <= 0:
        raise reads.ReadLimit("metadata byte budget exhausted")
    prefix = source[:min(MAX_FRONTMATTER_CHARS + 1, budget.bytes_left + 1)]
    offsets, _ = freshness._VALIDATOR._frontmatter_offsets(prefix)
    if offsets is None or offsets[2] > MAX_FRONTMATTER_CHARS:
        budget.consume(len(prefix.encode('utf-8')))
        return None
    block = prefix[:offsets[2]]
    budget.consume(len(block.encode('utf-8')))
    return block


def _target(vault, page, value, budget):
    if not isinstance(value, str) or not value.strip() or len(value) > MAX_PATH:
        return 'unsafe', None
    value = value.strip()
    if _URI.match(value) or value.startswith('//'):
        return 'external', None
    target = unquote(value.split('#', 1)[0]).replace('\\', '/')
    if not target or target.endswith('/') or '\x00' in target:
        return 'unsafe', None
    if any(p.startswith('.') and p not in {'.', '..'} for p in target.split('/')):
        return 'unsafe', None
    rooted = target.startswith('/')
    source = page.removeprefix('wiki/')
    relative = posixpath.normpath(target.lstrip('/') if rooted else posixpath.join(posixpath.dirname(source), target))
    if relative == '..' or relative.startswith('../'):
        return 'external', None
    result, found = _lookup(vault, relative, budget)
    if result == 'missing' and not rooted:
        fallback = posixpath.normpath(target)
        if fallback != relative and fallback != '..' and not fallback.startswith('../'):
            return _lookup(vault, fallback, budget)
    return result, found


def _replacement(vault, page, declared, budget):
    result = {'declared': declared, 'state': 'unsafe'}
    seen = {_key(page)}
    current, value = page, declared
    for _ in range(MAX_REPLACEMENTS):
        state, target = _target(vault, current, value, budget)
        if state != 'resolved':
            result['state'] = state
            return result
        current, text = target
        if 'target' not in result:
            result['target'] = current
        if _key(current) in seen:
            result['state'] = 'cycle'
            return result
        seen.add(_key(current))
        try:
            frontmatter = _frontmatter_source(text, budget)
        except reads.ReadLimit:
            result['state'] = 'cap'
            return result
        if frontmatter is None and len(text) > MAX_FRONTMATTER_CHARS:
            result['state'] = 'cap'
            return result
        metadata, error = freshness._VALIDATOR._parse_frontmatter_yaml(frontmatter or '')
        if error or not isinstance(metadata, dict):
            result['state'] = 'unsafe'
            return result
        value = metadata.get('superseded_by')
        if value is None or value == '':
            result['state'] = 'resolved'
            return result
    result['state'] = 'cap'
    return result


def declarations(vault, page, source, *, now=None, budget=None):
    """The caller must first bind source to the search result's safely read hash."""
    budget = budget or Budget()
    frontmatter = _frontmatter_source(source, budget)
    if frontmatter is None:
        return {}
    metadata = freshness._frontmatter(frontmatter)
    result = {}
    if 'status' in metadata:
        value = metadata['status']
        result['status'] = value if isinstance(value, str) and len(value) <= 1024 else None
    if 'stale_after' in metadata:
        version, error = _version(vault, budget)
        value = metadata['stale_after']
        strict = version == '0.3'
        if strict:
            value = freshness._frontmatter(frontmatter, strict=True)['stale_after']
        expiry, text = freshness._stale_after(value, strict)
        state = 'unknown'
        if not error and expiry is not None:
            instant = now or datetime.now().astimezone()
            if isinstance(expiry, datetime):
                stale = freshness._instant_key(expiry, text) < freshness._instant_key(instant, None)
            else:
                stale = expiry < instant.date()
            state = 'stale' if stale else 'current-through-as-of'
        result['staleAfter'] = {'declared': text if text is None or len(text) <= 1024 else None, 'state': state}
    if 'superseded_by' in metadata and metadata['superseded_by'] not in (None, ''):
        value = metadata['superseded_by']
        result['replacement'] = (_replacement(vault, page, value, budget) if isinstance(value, str) and len(value) <= MAX_PATH
                                 else {'declared': None, 'state': 'unsafe'})
    return result


def recall_assessment(source, *, budget):
    """Assess only bounded authored frontmatter from an already hash-bound source."""
    try:
        # A plain legacy page is different from an authored but incomplete or
        # malformed frontmatter block. Check only the opening, before any cap.
        if not source.lstrip("\ufeff").startswith("---"):
            return {"status": None, "hasStaleAfter": False}
        block = _frontmatter_source(source, budget)
        if block is None:
            return None
        metadata, error = freshness._VALIDATOR._parse_frontmatter_yaml(block)
        if error or not isinstance(metadata, dict):
            return None
        status = metadata.get('status')
        if 'status' in metadata and (not isinstance(status, str) or status not in {'draft', 'stable', 'deprecated'}):
            return None
        return {'status': status, 'hasStaleAfter': 'stale_after' in metadata}
    except (OSError, ValueError, UnicodeError, OverflowError, RecursionError):
        return None
