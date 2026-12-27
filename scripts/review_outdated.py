"""Conservative, read-only signals for a human outdated-content review."""

import posixpath

from retrieval_filters import canonical_wiki_prefix


def successor(source):
    """Return a declared canonical successor path, without checking existence."""
    value = source['metadata'].get('superseded_by')
    if not isinstance(value, str):
        return None
    value = value.strip()
    if (not value or '\\' in value or '\x00' in value or '?' in value
            or '#' in value or '%' in value or ':' in value or value.startswith('//')):
        return None
    if value.startswith('/wiki/'):
        relative = value[6:]
    elif value.startswith('/'):
        relative = value[1:]
    elif value.startswith('wiki/'):
        relative = value[5:]
    else:
        relative = posixpath.join(posixpath.dirname(source['page'][5:]), value)
    if any(part.startswith('.') and part not in {'.', '..'} for part in relative.split('/')):
        return None
    relative = posixpath.normpath(relative)
    if relative == '..' or relative.startswith('../'):
        return None
    path = 'wiki/' + relative
    return path if path.casefold().endswith('.md') and canonical_wiki_prefix(path) else None


def suggest(left, right):
    """Return a fixed advisory reason for a related pair, or None.

    Passage text and dates alone do not establish that a page is outdated.
    """
    if successor(left) == right['page'] or successor(right) == left['page']:
        return 'A page declares the other as its successor; review the passages.'
    if ((left['metadata'].get('status') == 'deprecated' and right['page'] in left['links'])
            or (right['metadata'].get('status') == 'deprecated' and left['page'] in right['links'])):
        return 'A deprecated page links to the other page; review the passages.'
    return None
