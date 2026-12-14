"""Local format primitives for the two-slot BM25 history sidecar."""

import hashlib
import json
import os
import re
import stat

SLOTS = (0, 1)
MAX_HEADER = 512
# Probe both generation slots and the staging names used by automatic builds.
GIT_PROBES = tuple(
    f".vault-meta/retrieval/bm25.json.history-{slot}{suffix}"
    for slot in SLOTS for suffix in ("", ".123-0123456789abcdef.tmp")
)


def encode(data) -> bytes:
    return (json.dumps(data, ensure_ascii=False, sort_keys=True,
                       separators=(',', ':')) + '\n').encode('utf-8')


def _index_name(index_name):
    if (not isinstance(index_name, str) or not index_name
            or index_name in ('.', '..') or '/' in index_name or '\x00' in index_name):
        raise ValueError('index name must be a single filename')
    return index_name


def sidecar_name(index_name: str, slot: int) -> str:
    if type(slot) is not int or slot not in SLOTS:
        raise ValueError('invalid history slot')
    return _index_name(index_name) + '.history-' + str(slot)


def pointer(slot: int, payload: bytes) -> dict:
    if type(slot) is not int or slot not in SLOTS or not isinstance(payload, bytes) or not payload:
        raise ValueError('invalid history payload or slot')
    return {'slot': slot, 'bytes': len(payload), 'sha256': hashlib.sha256(payload).hexdigest()}


def validate_pointer(value) -> dict:
    if (not isinstance(value, dict) or set(value) != {'slot', 'bytes', 'sha256'}
            or type(value['slot']) is not int or value['slot'] not in SLOTS
            or type(value['bytes']) is not int or value['bytes'] <= 0
            or not isinstance(value['sha256'], str)
            or re.fullmatch(r'[0-9a-f]{64}', value['sha256']) is None):
        raise ValueError('invalid history pointer')
    return value


def encode_primary(data: dict, history: dict) -> bytes:
    if not isinstance(data, dict):
        raise ValueError('primary must be an object')
    history = validate_pointer(history)
    other = {key: value for key, value in data.items() if key != 'history'}
    if not other:
        raise ValueError('primary must have fields besides history')
    header = b'{"history":' + encode(history).rstrip(b'\n') + b',\n'
    if len(header) > MAX_HEADER:
        raise ValueError('history header too long')
    return header + encode(other)[1:]


def _open_regular(directory_fd, name):
    fd = os.open(name, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK, dir_fd=directory_fd)
    try:
        info = os.fstat(fd)
        if not stat.S_ISREG(info.st_mode):
            raise ValueError('not a regular file')
        return fd, info
    except BaseException:
        os.close(fd)
        raise


def read_pointer(directory_fd: int, index_name: str) -> dict:
    fd, _ = _open_regular(directory_fd, _index_name(index_name))
    try:
        line = bytearray()
        while len(line) < MAX_HEADER:
            byte = os.read(fd, 1)
            if not byte:
                break
            line += byte
            if byte == b'\n':
                break
    finally:
        os.close(fd)
    if not line.startswith(b'{"history":') or not line.endswith(b',\n'):
        raise ValueError('invalid or oversized history header')
    try:
        value = validate_pointer(json.loads(bytes(line[len(b'{"history":'):-2]).decode('utf-8')))
    except (UnicodeError, json.JSONDecodeError, RecursionError) as exc:
        raise ValueError('invalid history header') from exc
    if bytes(line) != b'{"history":' + encode(value).rstrip(b'\n') + b',\n':
        raise ValueError('noncanonical history header')
    return value


def load_sidecar(directory_fd: int, index_name: str, history: dict) -> dict:
    history = validate_pointer(history)
    fd, info = _open_regular(directory_fd, sidecar_name(index_name, history['slot']))
    try:
        if info.st_size != history['bytes']:
            raise ValueError('history size mismatch')
        chunks = []
        remaining = history['bytes'] + 1
        while remaining:
            chunk = os.read(fd, min(remaining, 1024 * 1024))
            if not chunk:
                break
            chunks.append(chunk)
            remaining -= len(chunk)
        payload = b''.join(chunks)
        if len(payload) != history['bytes'] or hashlib.sha256(payload).hexdigest() != history['sha256']:
            raise ValueError('history digest or size mismatch')
    finally:
        os.close(fd)
    try:
        data = json.loads(payload.decode('utf-8'))
    except (UnicodeError, json.JSONDecodeError, RecursionError) as exc:
        raise ValueError('invalid history JSON') from exc
    if not isinstance(data, dict):
        raise ValueError('history must be an object')
    return data


def sidecar_verified(directory_fd, index_name, history) -> bool:
    """Stream the active history checksum for readiness without decoding postings."""
    history = validate_pointer(history)
    fd, info = _open_regular(directory_fd, sidecar_name(index_name, history['slot']))
    try:
        if info.st_size != history['bytes']:
            return False
        digest = hashlib.sha256()
        for block in iter(lambda: os.read(fd, 1024 * 1024), b''):
            digest.update(block)
        return digest.hexdigest() == history['sha256']
    finally:
        os.close(fd)
