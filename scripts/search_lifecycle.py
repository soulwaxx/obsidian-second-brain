"""Bounded, source-grounded declarations for already-selected search results."""
from datetime import datetime
import json
import os
from pathlib import Path
import posixpath
import re
import unicodedata
from urllib.parse import unquote

import declared_freshness as freshness
import retrieval_policy
import retrieval_reads as reads

MAX_REPLACEMENTS = 8
MAX_COMPONENTS = 64
MAX_PATH = 4096
MAX_FILE_BYTES = 64 * 1024
MAX_FRONTMATTER_CHARS = 64 * 1024
# Only inspect a small already-read prefix for an immediately leading heading.
MAX_SUBJECT_PREFIX = 4096
MAX_SUBJECT_HEADING = 512
MAX_METADATA_BYTES = 2 * 1024 * 1024
MAX_DIRECTORY_ENTRIES = 20000
_URI = re.compile(r"^[A-Za-z][A-Za-z0-9+.-]*:")


def _key(value):
    return unicodedata.normalize("NFC", value).casefold()


class Budget:
    """One query's optional metadata work; the ordinary source read is unchanged."""
    file_limit = MAX_FILE_BYTES

    def __init__(self, selected_paths=()):
        self.selected_paths = {}
        for path in selected_paths:
            self.selected_paths.setdefault(_key(path), set()).add(path)
        self.bytes_left = MAX_METADATA_BYTES
        self.entries_left = MAX_DIRECTORY_ENTRIES
        self.version = None
        self.indexed_paths = None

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


def _indexed_alias(page, hashes, budget):
    if budget.indexed_paths is None:
        paths = set()
        for indexed in hashes:
            budget.entry()
            paths.add(_key(indexed))
        budget.indexed_paths = paths
    return _key(page) in budget.indexed_paths


def _lookup(vault, relative, budget, *, root_index=False, snapshot=False, hashes=None):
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
                if hashes is not None:
                    missing = 'wiki/' + '/'.join(actual + parts[i:])
                    if missing in hashes or 'wiki/' + relative in hashes:
                        raise RecallSnapshotStale()
                    if _key(missing) in budget.selected_paths or _indexed_alias(missing, hashes, budget):
                        raise RecallSnapshotStale()
                return 'missing', None
            if len(matches) != 1:
                return 'ambiguous', None
            name = matches[0]
            actual.append(name)
            if i < len(parts) - 1:
                opened.append(reads._open_dir(opened[-1], name))
        page = 'wiki/' + '/'.join(actual)
        if hashes is not None:
            requested = 'wiki/' + relative
            if page != requested and requested in hashes:
                raise RecallSnapshotStale()
            selected = budget.selected_paths.get(_key(page), set())
            if any(path != page for path in selected):
                raise RecallSnapshotStale()
            if page not in hashes and _indexed_alias(page, hashes, budget):
                raise RecallSnapshotStale()
        raw, digest = reads.read_snapshot(vault, page, budget=budget, allow_root_index=root_index)
        text = raw.decode('utf-8', errors='replace')
        return 'resolved', (page, text, digest) if snapshot else (page, text)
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
            if error or not isinstance(data, dict):
                result = (None, 'invalid')
            elif 'okf_version' not in data:
                result = (None, None)
            elif data['okf_version'] in ('0.1', '0.2', '0.3'):
                result = (data['okf_version'], None)
            else:
                result = (None, 'invalid')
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


def _target(vault, page, value, budget, *, snapshot=False, hashes=None):
    if snapshot:
        paths = _recall_paths(page, value)
        if paths is None:
            return 'unsafe', None
        relative, fallback = paths
        result, found = _lookup(vault, relative, budget, snapshot=True, hashes=hashes)
        if result == 'missing' and fallback is not None:
            return _lookup(vault, fallback, budget, snapshot=True, hashes=hashes)
        return result, found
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
    result, found = _lookup(vault, relative, budget, snapshot=snapshot)
    if result == 'missing' and not rooted:
        fallback = posixpath.normpath(target)
        if fallback != relative and fallback != '..' and not fallback.startswith('../'):
            return _lookup(vault, fallback, budget, snapshot=snapshot)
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
        if not retrieval_policy.discoverable(text):
            # Name nothing resolved, not even an earlier visible hop: only the author's own string.
            return {'declared': declared, 'state': 'excluded'}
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


def declarations(vault, page, source, *, now=None, budget=None, replacements=True):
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
        strict = version == '0.3' and error is None
        if not (strict and freshness._VALIDATOR._blank(value)):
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
    if replacements and 'superseded_by' in metadata and metadata['superseded_by'] not in (None, ''):
        value = metadata['superseded_by']
        result['replacement'] = (_replacement(vault, page, value, budget) if isinstance(value, str) and len(value) <= MAX_PATH
                                 else {'declared': None, 'state': 'unsafe'})
    # PyYAML can decode escapes into lone surrogates even from valid UTF-8.
    # Reject the optional annotation before CLI/bridge output is encoded.
    json.dumps(result, ensure_ascii=False).encode('utf-8')
    return result


def _recall_paths(page, value):
    """Interpret local recall links without opening files; each hop uses this screen."""
    if not isinstance(value, str) or not value.strip() or len(value) > MAX_PATH:
        return None
    value = value.strip()
    if _URI.match(value) or value.startswith('//') or re.search(r'%(?![0-9a-fA-F]{2})', value):
        return None
    try:
        target = unquote(value.split('#', 1)[0], errors='strict').replace('\\', '/')
    except UnicodeError:
        return None
    if not target or target.endswith('/') or '\x00' in target or _URI.match(target) or target.startswith('//'):
        return None
    if any(p.startswith('.') and p not in {'.', '..'} for p in target.split('/')):
        return None
    rooted = target.startswith('/')
    source = page.removeprefix('wiki/')
    relative = posixpath.normpath(target.lstrip('/') if rooted else posixpath.join(posixpath.dirname(source), target))
    parts = relative.split('/')
    if (len(parts) > MAX_COMPONENTS or relative == '..' or relative.startswith('../')
            or any(not p or p.startswith('.') for p in parts)
            or not parts[-1].casefold().endswith('.md')
            or parts[-1].casefold() in {'index.md', 'log.md', '_plan.md'}):
        return None
    fallback = posixpath.normpath(target) if not rooted else None
    if fallback == relative or fallback == '..' or (fallback and fallback.startswith('../')):
        fallback = None
    return relative, fallback


def _recall_candidate(page, value):
    """Cheap syntax screen only; guarded hash-bound traversal is authoritative."""
    return _recall_paths(page, value) is not None


def _recall_subject_heading(source, start):
    """A complete, simple first body heading, never a later or fenced heading."""
    prefix = source[start:start + MAX_SUBJECT_PREFIX + 1]
    match = re.match(r"\A(?:[ \t]*\r?\n)*# +([^\r\n]+)(?:\r?\n|\Z)", prefix)
    if not match or match.end() > MAX_SUBJECT_PREFIX:
        return None
    title = match.group(1).strip()
    if not title or len(title) > MAX_SUBJECT_HEADING or any(char in title for char in "[]<>`\\"):
        return None
    return title


def _authored_archive(block, metadata):
    """Recognize only a direct top-level string declaration, not a YAML merge or alias."""
    if metadata.get('x-osb-recall-role') != 'archive':
        return False
    validator = freshness._VALIDATOR
    span, error = validator._frontmatter_span(block)
    if error or span is None:
        return False
    try:
        node = validator.yaml.compose(block[span[0]:span[1]], Loader=validator.yaml.SafeLoader)
        if not isinstance(node, validator.yaml.MappingNode):
            return False
        previous_end = -1
        for key, value in node.value:
            if (key.start_mark.index >= previous_end
                    and isinstance(key, validator.yaml.ScalarNode) and key.value == 'x-osb-recall-role'
                    and isinstance(value, validator.yaml.ScalarNode)
                    and value.tag == 'tag:yaml.org,2002:str' and value.value == 'archive'
                    and value.start_mark.index > key.end_mark.index):
                return True
            previous_end = max(previous_end, key.end_mark.index, value.end_mark.index)
    except validator.yaml.YAMLError:
        pass
    return False


def recall_assessment(source, *, budget, page=None, vault=None):
    """Assess bounded frontmatter and leading subject from an already hash-bound source."""
    try:
        # A plain legacy page is different from an authored but incomplete or
        # malformed frontmatter block. Check only the opening, before any cap.
        if not source.lstrip("\ufeff").startswith("---"):
            result = {"status": None, "hasStaleAfter": False}
            heading = _recall_subject_heading(source, len(source) - len(source.lstrip("\ufeff")))
            if heading:
                result['subjectHeading'] = heading
            return result
        block = _frontmatter_source(source, budget)
        if block is None:
            return None
        metadata, error = freshness._VALIDATOR._parse_frontmatter_yaml(block)
        if error or not isinstance(metadata, dict):
            return None
        status = metadata.get('status')
        if 'status' in metadata and (not isinstance(status, str) or status not in {'draft', 'stable', 'deprecated'}):
            return None
        has_stale = 'stale_after' in metadata
        if has_stale and freshness._VALIDATOR._blank(metadata['stale_after']) and vault is not None:
            version, error = _version(vault, budget)
            if version == '0.3' and error is None:
                has_stale = False
        result = {'status': status, 'hasStaleAfter': has_stale}
        if _authored_archive(block, metadata):
            result['archive'] = True
        heading = _recall_subject_heading(source, len(block))
        if heading:
            result['subjectHeading'] = heading
        if page is not None and status == 'deprecated' and _recall_candidate(page, metadata.get('superseded_by')):
            result['replacementCandidate'] = True
        return result
    except (OSError, ValueError, UnicodeError, OverflowError, RecursionError):
        return None


class RecallUnavailable(Exception):
    """Optional guarded work could not be completed."""


class RecallSnapshotStale(Exception):
    """A guarded indexed source demonstrably differs from the search snapshot."""


def recall_terminal(vault, page, expected_hash, hashes, *, budget):
    """Resolve a chain only from guarded snapshots bound to this index generation."""
    state, found = _lookup(vault, page.removeprefix('wiki/'), budget, snapshot=True, hashes=hashes)
    if state in {'cap', 'unsafe', 'ambiguous'}:
        raise RecallUnavailable()
    if state != 'resolved' or found[0] != page or page not in hashes:
        return None
    if found[2] != expected_hash or hashes[page] != expected_hash:
        raise RecallSnapshotStale()
    seen = set()
    for hop in range(MAX_REPLACEMENTS + 1):
        page, source, digest = found
        if _key(page) in seen or page not in hashes:
            return None
        if hashes[page] != digest:
            raise RecallSnapshotStale()
        if not retrieval_policy.recallable(source):
            return None
        seen.add(_key(page))
        assessment = recall_assessment(source, budget=budget, vault=vault)
        if assessment is None:
            raise RecallUnavailable()
        if hop == 0 and assessment['status'] != 'deprecated':
            return None
        block = _frontmatter_source(source, budget)
        metadata, error = freshness._VALIDATOR._parse_frontmatter_yaml(block or '')
        if error or not isinstance(metadata, dict):
            raise RecallUnavailable()
        value = metadata.get('superseded_by')
        if value is None or value == '':
            if hop == 0 or assessment['status'] != 'stable':
                return None
            declared = declarations(vault, page, source, budget=budget, replacements=False)
            if assessment['hasStaleAfter'] and budget.version in {(None, 'cap'), (None, 'unsafe'), (None, 'ambiguous')}:
                raise RecallUnavailable()
            if assessment['hasStaleAfter'] and declared.get('staleAfter', {}).get('state') != 'current-through-as-of':
                return None
            return page, source, digest, assessment
        if _recall_paths(page, value) is None:
            return None
        state, found = _target(vault, page, value, budget, snapshot=True, hashes=hashes)
        if state in {'cap', 'unsafe', 'ambiguous'}:
            raise RecallUnavailable()
        if state != 'resolved':
            return None
        if hop == MAX_REPLACEMENTS:
            next_page, _, next_digest = found
            if _key(next_page) in seen or next_page not in hashes:
                return None
            if hashes[next_page] != next_digest:
                raise RecallSnapshotStale()
            raise RecallUnavailable()
    return None
