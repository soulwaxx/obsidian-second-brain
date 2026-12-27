"""Bounded, source-grounded predicates shared by search and page discovery."""
from datetime import date, datetime
import re
import unicodedata

import retrieval_reads as reads
import search_lifecycle

MAX_VALUE_CHARS = 256
MAX_PATH_CHARS = 4096
MAX_CANDIDATES = 1000
_RESERVED = {'index.md', 'log.md', '_plan.md'}


def visible_component(name):
    """Whether one canonical path component is eligible for wiki discovery."""
    return (bool(name) and not name.startswith('.') and '\\' not in name
            and name.casefold() not in _RESERVED
            and all(unicodedata.category(char) not in {'Cc', 'Cs'} for char in name))


def canonical_wiki_prefix(path):
    return (isinstance(path, str) and path.split('/')[0] == 'wiki'
            and all(visible_component(part) for part in path.split('/')))


def _in_prefix(page, prefix):
    return not prefix or page == prefix or page.startswith(prefix + '/')


def _date(value):
    if not isinstance(value, str) or not re.fullmatch(r'\d{4}-\d{2}-\d{2}', value):
        raise ValueError('filter dates must be YYYY-MM-DD')
    try:
        return date.fromisoformat(value)
    except ValueError:
        raise ValueError('filter dates must be valid YYYY-MM-DD dates') from None


def validate(filters):
    """Normalize a filter mapping; AND across fields. None/{} means no filters."""
    if filters is None:
        return {}
    if not isinstance(filters, dict):
        raise ValueError('filters must be an object')
    unknown = set(filters) - {'type', 'path', 'status', 'project', 'date_from', 'date_to'}
    if unknown:
        raise ValueError('unknown filter field')
    result = {}
    for key, value in filters.items():
        if key in {'date_from', 'date_to'}:
            result[key] = _date(value)
        elif not isinstance(value, str) or not value or value != value.strip() or len(value) > (MAX_PATH_CHARS if key == 'path' else MAX_VALUE_CHARS) or any(ord(c) < 32 for c in value):
            raise ValueError(f'invalid {key} filter')
        elif key == 'path':
            if not canonical_wiki_prefix(value):
                raise ValueError('path filter must be a canonical visible wiki path prefix')
            result[key] = value
        else:
            result[key] = value
    if result.get('status') not in (None, 'draft', 'stable', 'deprecated'):
        raise ValueError('invalid status filter')
    if 'date_from' in result and 'date_to' in result and result['date_from'] > result['date_to']:
        raise ValueError('date_from must not be later than date_to')
    return result


def matches(filters, page, source):
    """Match one verified source. Date bounds apply inclusively to last_updated."""
    path = filters.get('path')
    if not _in_prefix(page, path):
        return False
    if not (set(filters) - {'path'}):
        return True
    budget = search_lifecycle.Budget()
    block = search_lifecycle._frontmatter_source(source, budget)
    if block is None:
        return False
    try:
        metadata, error = search_lifecycle.freshness._VALIDATOR._parse_frontmatter_yaml(block)
    except RecursionError:
        raise FilterError('filter frontmatter nesting limit exceeded') from None
    if error or not isinstance(metadata, dict):
        return False
    for key in ('type', 'status', 'project'):
        if key in filters:
            value = metadata.get(key)
            if not (value == filters[key] or (key == 'project' and isinstance(value, list) and filters[key] in value)):
                return False
    if 'date_from' in filters or 'date_to' in filters:
        value = metadata.get('last_updated')
        if isinstance(value, datetime):
            value = value.date()
        elif isinstance(value, str):
            if not search_lifecycle.freshness._VALIDATOR._ISO8601_RE.fullmatch(value):
                return False
            try:
                value = datetime.fromisoformat(value).date() if 'T' in value else date.fromisoformat(value)
            except ValueError:
                return False
        if not isinstance(value, date):
            return False
        if ('date_from' in filters and value < filters['date_from']) or ('date_to' in filters and value > filters['date_to']):
            return False
    return True


class FilterError(ValueError):
    """A filter could not be verified; do not return partial results."""


class VerifiedPredicate:
    """Bounded per-query snapshots; optional hashes bind to an indexed generation."""
    def __init__(self, vault, filters, hashes=None):
        self.vault, self.filters, self.hashes = vault, filters, hashes
        self.budget = search_lifecycle.Budget()
        self.listings = reads.DirectoryListings(self.budget)
        self.cache = {}

    def __call__(self, page):
        if (not _in_prefix(page, self.filters.get('path'))
                or not canonical_wiki_prefix(page) or not page.casefold().endswith('.md')):
            return False
        if page not in self.cache:
            if len(self.cache) >= MAX_CANDIDATES:
                raise FilterError('filter candidate budget exhausted')
            try:
                raw, digest = reads.read_snapshot(self.vault, page, budget=self.budget, listings=self.listings)
            except reads.ReadLimit as exc:
                kind = 'directory entry' if 'directory' in str(exc) else 'byte'
                raise FilterError(f'filter {kind} budget exhausted') from None
            except (OSError, ValueError):
                raise FilterError('filter source unavailable') from None
            if self.hashes is not None and self.hashes.get(page) != digest:
                raise FilterError('filtered source differs from index')
            self.cache[page] = (matches(self.filters, page, raw.decode('utf-8', errors='replace')), digest)
        return self.cache[page][0]

    def verify_listings(self):
        """Call after the last predicate use; reused listings must still match the directories."""
        try:
            self.listings.verify(self.vault)
        except reads.ReadLimit:
            raise FilterError('filter directory entry budget exhausted') from None
        except (OSError, ValueError):
            raise FilterError('filtered directory changed during search') from None
