"""Read-only, hash-bound handoff for independent consolidation review."""
from __future__ import annotations

import argparse
import hashlib
import json
import os
from pathlib import Path
import re
import stat
import unicodedata

import retrieval_policy
from retrieval_reads import read_snapshot, _canonical_page

CHECKS = ('lost_facts', 'qualifications', 'numbers', 'citations',
          'contradictions', 'history', 'links')
_HASH = re.compile(r'[0-9a-f]{64}\Z')
MAX_SOURCES = 32
MAX_SOURCE_BYTES = 256 * 1024
MAX_TOTAL_SOURCE_BYTES = 8 * 1024 * 1024
MAX_SIBLING_ENTRIES = 100000
MAX_DRAFT_BYTES = 1024 * 1024
MAX_JSON_BYTES = 256 * 1024
MAX_JSON_DEPTH = 64
MAX_PATH_CHARS = 1024
MAX_PATH_DEPTH = 32


class _Budget:
    def __init__(self):
        self.bytes_left = MAX_TOTAL_SOURCE_BYTES
        self.entries = 0

    def entry(self):
        self.entries += 1
        if self.entries > MAX_SIBLING_ENTRIES:
            raise ValueError('source sibling scan limit exceeded')

    def file_size(self, size):
        if size > MAX_SOURCE_BYTES or size > self.bytes_left:
            raise ValueError('source size limit exceeded')

    def consume(self, size):
        self.bytes_left -= size


def _source_snapshot(vault, page, budget):
    parts = _canonical_page(page)
    if (len(page) > MAX_PATH_CHARS or len(parts) > MAX_PATH_DEPTH + 1
            or any(unicodedata.category(char) in {'Cc', 'Cs'} for char in page)):
        raise ValueError('invalid visible source path')
    raw, digest = read_snapshot(vault, page, budget=budget)
    _require_readable(raw, 'a source page')
    return digest


def _require_readable(data, what):
    """Refuse withdrawn content with a message that carries nothing from it."""
    if not retrieval_policy.readable(data.decode('utf-8', 'replace')):
        raise ValueError(f'withdrawn: {what} declares x-osb-retrieval: withdrawn (or an unusable value); '
                         'review verify does not accept it')


class _Parser(argparse.ArgumentParser):
    def error(self, message):
        raise ValueError(message)


def _digest(data):
    return hashlib.sha256(data).hexdigest()


def _identity(value):
    if not isinstance(value, str) or not value.strip() or value != value.strip():
        raise ValueError('author and reviewer must be nonempty identities')
    return value


def _external_file(vault, name, limit):
    path = Path(name)
    if not path.is_absolute():
        raise ValueError('file paths must be absolute')
    resolved = path.resolve()
    if resolved.is_relative_to(vault):
        raise ValueError('draft and review files must be outside the vault')
    try:
        fd = os.open(path, os.O_RDONLY | getattr(os, 'O_NOFOLLOW', 0) | getattr(os, 'O_NONBLOCK', 0))
        try:
            before = os.fstat(fd)
            if not stat.S_ISREG(before.st_mode) or before.st_nlink != 1:
                raise ValueError('review input must be a regular file')
            if before.st_size > limit:
                raise ValueError('review input size limit exceeded')
            with os.fdopen(fd, 'rb', closefd=False) as handle:
                data = handle.read(limit + 1)
            if len(data) > limit:
                raise ValueError('review input size limit exceeded')
            after = os.fstat(fd)
            current = os.stat(path, follow_symlinks=False)
            key = lambda s: (s.st_dev, s.st_ino, s.st_size, s.st_mtime_ns, s.st_ctime_ns)
            if key(before) != key(after) or key(after) != key(current) or path.resolve() != resolved:
                raise ValueError('review input changed while reading')
        finally:
            os.close(fd)
    except OSError as exc:
        raise ValueError('cannot safely read review input') from exc
    return data


def _json_file(vault, path):
    def unique(pairs):
        result = {}
        for key, value in pairs:
            if key in result:
                raise ValueError('duplicate JSON key')
            result[key] = value
        return result
    data = _external_file(vault, path, MAX_JSON_BYTES)
    depth = 0
    quoted = escaped = False
    for char in data:
        if quoted:
            if escaped:
                escaped = False
            elif char == 92:
                escaped = True
            elif char == 34:
                quoted = False
        elif char == 34:
            quoted = True
        elif char in (91, 123):
            depth += 1
            if depth > MAX_JSON_DEPTH:
                raise ValueError('invalid review JSON: nesting limit exceeded')
        elif char in (93, 125):
            depth -= 1
    try:
        return json.loads(data, object_pairs_hook=unique)
    except (UnicodeDecodeError, json.JSONDecodeError, RecursionError) as exc:
        raise ValueError('invalid review JSON') from exc


def _draft_digest(vault, path):
    data = _external_file(vault, path, MAX_DRAFT_BYTES)
    _require_readable(data, 'the draft')
    return _digest(data)


def _manifest_hash(manifest):
    return _digest(json.dumps(manifest, sort_keys=True, ensure_ascii=False,
                              separators=(',', ':')).encode('utf-8'))


def _check_bindings(vault, sources, draft):
    # Each pass uses a fresh, fixed budget: two passes at most per operation.
    budget = _Budget()
    for source in sources:
        if _source_snapshot(vault, source['page'], budget) != source['sha256']:
            raise ValueError('stale source')
    if _draft_digest(vault, draft['path']) != draft['sha256']:
        raise ValueError('stale draft')


def run(vault: Path, args: list[str]) -> dict:
    """Prepare a manifest or check a separately supplied independent verdict."""
    vault = Path(vault).resolve()
    parser = _Parser(prog='review verify', add_help=False)
    sub = parser.add_subparsers(dest='action', required=True, parser_class=_Parser)
    prepare = sub.add_parser('prepare', add_help=False)
    prepare.add_argument('--source', action='append', required=True)
    prepare.add_argument('--draft', required=True)
    prepare.add_argument('--author', required=True)
    check = sub.add_parser('check', add_help=False)
    check.add_argument('--manifest', required=True)
    check.add_argument('--verdict', required=True)
    options = parser.parse_args(args)
    if options.action == 'prepare':
        author = _identity(options.author)
        if len(options.source) > MAX_SOURCES:
            raise ValueError('source count limit exceeded')
        if len(set(options.source)) != len(options.source):
            raise ValueError('duplicate source')
        budget = _Budget()
        sources = [{'page': page, 'sha256': _source_snapshot(vault, page, budget)}
                   for page in sorted(options.source)]
        draft = str(Path(options.draft))
        digest = _draft_digest(vault, draft)
        manifest = {'version': 1, 'vault': str(vault), 'author': author,
                    'sources': sources, 'draft': {'path': draft, 'sha256': digest}}
        _check_bindings(vault, sources, manifest['draft'])
        return {'manifest': manifest, 'manifestHash': _manifest_hash(manifest),
                'checks': list(CHECKS)}

    manifest = _json_file(vault, options.manifest)
    verdict = _json_file(vault, options.verdict)
    if not isinstance(manifest, dict) or set(manifest) != {'version', 'vault', 'author', 'sources', 'draft'} or type(manifest['version']) is not int or manifest['version'] != 1 or manifest['vault'] != str(vault):
        raise ValueError('invalid manifest or selected vault mismatch')
    author = _identity(manifest['author'])
    sources, draft = manifest['sources'], manifest['draft']
    if not isinstance(sources, list) or not sources or len(sources) > MAX_SOURCES or not isinstance(draft, dict) or set(draft) != {'path', 'sha256'}:
        raise ValueError('invalid manifest')
    if not isinstance(draft['path'], str) or not isinstance(draft['sha256'], str) or not _HASH.fullmatch(draft['sha256']):
        raise ValueError('invalid draft binding')
    pages = []
    for source in sources:
        if (not isinstance(source, dict) or set(source) != {'page', 'sha256'}
                or not isinstance(source['page'], str) or not isinstance(source['sha256'], str)
                or not _HASH.fullmatch(source['sha256'])):
            raise ValueError('invalid source binding')
        pages.append(source['page'])
    if pages != sorted(set(pages)):
        raise ValueError('invalid source ordering')
    if not isinstance(verdict, dict) or set(verdict) != {'manifestHash', 'reviewer', 'verdict', 'checks'}:
        raise ValueError('invalid verdict')
    reviewer = _identity(verdict['reviewer'])
    if reviewer.casefold() == author.casefold():
        raise ValueError('reviewer must be independent of author')
    if verdict['manifestHash'] != _manifest_hash(manifest):
        raise ValueError('verdict does not bind this manifest')
    checks = verdict['checks']
    if not isinstance(checks, dict) or set(checks) != set(CHECKS) or any(value not in ('pass', 'fail') for value in checks.values()):
        raise ValueError('explicit pass or fail required for every check')
    if verdict['verdict'] != 'accept' or any(value != 'pass' for value in checks.values()):
        raise ValueError('review rejected')
    _check_bindings(vault, sources, draft)
    _check_bindings(vault, sources, draft)
    return {'status': 'reviewed', 'manifestHash': _manifest_hash(manifest),
            'reviewer': reviewer, 'advisory': True}
