"""Compact, rebuildable BM25 posting lists for JSON caches.

The caller supplies the same validated, deterministically ordered page names to
pack and load. Each directory entry is a [start, count] range in records (not
bytes); records are little-endian uint32 page ID and frequency pairs, encoded
as base64. Ranges cover the record stream exactly. Loading validates the
container and ranges, while page IDs and frequencies are validated lazily when
a term is accessed. A malformed cache raises ValueError and should be rebuilt.
"""

import base64
import binascii
from collections.abc import Mapping
from struct import Struct


_RECORD = Struct('<II')
_MAX_FREQUENCY = 2**31 - 1
_MAX_PAGE_ID = 2**32 - 1


def pack(postings: dict[str, dict[str, int]], pages: list[str]) -> dict:
    """Pack nonempty term lists in token and page-ID order, deterministically."""
    if len(pages) > _MAX_PAGE_ID + 1:
        raise ValueError('too many pages')
    page_ids = {page: index for index, page in enumerate(pages)}
    if len(page_ids) != len(pages):
        raise ValueError('duplicate pages')
    if not isinstance(postings, dict) or any(not isinstance(word, str) or not word for word in postings):
        raise ValueError('malformed postings')
    directory = {}
    records = bytearray()
    append_record = _RECORD.pack
    for word in sorted(postings):
        entries = postings[word]
        if not isinstance(entries, dict) or not entries:
            raise ValueError('malformed postings')
        start = len(records) // _RECORD.size
        try:
            ids = sorted(page_ids[page] for page in entries)
        except (KeyError, TypeError) as exc:
            raise ValueError('unknown posting page') from exc
        for page_id in ids:
            frequency = entries[pages[page_id]]
            if type(frequency) is not int or not 0 < frequency <= _MAX_FREQUENCY:
                raise ValueError('malformed posting frequency')
            records.extend(append_record(page_id, frequency))
        directory[word] = [start, len(ids)]
    return {'directory': directory, 'records': base64.b64encode(records).decode('ascii')}


class PackedPostings(Mapping[str, dict[str, int]]):
    """Read-only term mapping that materializes only the requested posting list."""

    def __init__(self, directory, records, pages):
        self._directory = directory
        self._records = records
        self._pages = tuple(pages)

    def __getitem__(self, word):
        start, count = self._directory[word]
        result = {}
        previous = -1
        end = (start + count) * _RECORD.size
        for offset in range(start * _RECORD.size, end, _RECORD.size):
            page_id, frequency = _RECORD.unpack_from(self._records, offset)
            if (page_id >= len(self._pages) or page_id <= previous
                    or not 0 < frequency <= _MAX_FREQUENCY):
                raise ValueError('malformed posting record')
            result[self._pages[page_id]] = frequency
            previous = page_id
        return result

    def __iter__(self):
        return iter(self._directory)

    def __len__(self):
        return len(self._directory)


def load(packed, pages: list[str]) -> PackedPostings:
    """Validate the container and ranges without expanding posting records."""
    if not isinstance(packed, dict) or set(packed) != {'directory', 'records'}:
        raise ValueError('malformed packed postings')
    directory, encoded = packed['directory'], packed['records']
    if not isinstance(directory, dict) or not isinstance(encoded, str):
        raise ValueError('malformed packed postings')
    try:
        records = base64.b64decode(encoded, validate=True)
    except (ValueError, binascii.Error) as exc:
        raise ValueError('malformed posting base64') from exc
    if len(records) % _RECORD.size:
        raise ValueError('malformed posting record count')
    total = len(records) // _RECORD.size
    checked = {}
    for word, span in directory.items():
        if (not isinstance(word, str) or not word or not isinstance(span, list)
                or len(span) != 2 or type(span[0]) is not int or type(span[1]) is not int
                or span[0] < 0 or span[1] <= 0 or span[0] + span[1] > total):
            raise ValueError('malformed posting directory')
        checked[word] = (span[0], span[1])
    end = 0
    for start, count in sorted(checked.values()):
        if start != end:
            raise ValueError('noncontiguous posting ranges')
        end += count
    if end != total:
        raise ValueError('noncontiguous posting ranges')
    return PackedPostings(checked, records, pages)
