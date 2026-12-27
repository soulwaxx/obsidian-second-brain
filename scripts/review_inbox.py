"""Explicit persistent advisory review inbox; never writes wiki pages."""
from __future__ import annotations

import argparse
import fcntl
import hashlib
import json
import os
from pathlib import Path
import stat
import subprocess
import uuid

import maintenance
import retrieval_policy
import retrieval_reads
import wiki_lifecycle

# ``compare`` candidates get identities here; the CLI never adds them to the inbox.
KINDS = {'duplicate', 'contradiction', 'outdated', 'relationship', 'compare'}
MAX_BYTES = 16 * 1024 * 1024
NAME = 'inbox.json'


class _Parser(argparse.ArgumentParser):
    def error(self, message):
        raise ValueError(message)


def _encoded(value):
    return json.dumps(value, ensure_ascii=False, sort_keys=True, separators=(',', ':'), allow_nan=False).encode('utf-8')


def _hash(value):
    return hashlib.sha256(_encoded(value)).hexdigest()


def identify(candidate):
    """Bind identity to kind and pages; bind evidence to references and signal."""
    if not isinstance(candidate, dict) or not isinstance(candidate.get('kind'), str) or candidate['kind'] not in KINDS:
        raise ValueError('invalid review candidate kind')
    if not isinstance(candidate.get('reason'), str) or not candidate['reason'].strip() or len(candidate['reason']) > 500:
        raise ValueError('invalid review candidate reason')
    refs = candidate.get('evidence')
    if not isinstance(refs, list) or len(refs) != 2 or any(not isinstance(ref, dict) for ref in refs):
        raise ValueError('review candidate requires two evidence references')
    for ref in refs:
        retrieval_reads._canonical_page(ref.get('page'))
        if (set(ref) != {'page', 'expectedHash', 'start', 'end', 'view'}
                or not isinstance(ref['expectedHash'], str) or len(ref['expectedHash']) != 64
                or any(c not in '0123456789abcdef' for c in ref['expectedHash'])
                or type(ref['start']) is not int or type(ref['end']) is not int
                or ref['start'] < 0 or ref['end'] <= ref['start'] or ref['view'] != 'current'):
            raise ValueError('invalid current evidence reference')
    refs = sorted(refs, key=lambda ref: ref['page'])
    pages = [ref['page'] for ref in refs]
    if pages[0] == pages[1]:
        raise ValueError('review candidate pages must differ')
    support = candidate.get('support', [])
    if not isinstance(support, list) or len(support) > 10000:
        raise ValueError('invalid review support')
    for page in support:
        retrieval_reads._canonical_page(page)
        if any(ord(char) < 32 or ord(char) == 127 for char in page):
            raise ValueError('invalid review support path')
    if len(set(support)) != len(support):
        raise ValueError('duplicate review support')
    support = sorted(support)
    return {**candidate, 'evidence': refs, **({'support': support} if 'support' in candidate else {}),
            'id': _hash([candidate['kind'], pages]),
            'evidenceHash': _hash({'evidence': refs, 'reason': candidate['reason'], 'support': support})}


def _validate_candidate(candidate, *, legacy=False):
    if not isinstance(candidate, dict) or set(candidate) - {'kind', 'reason', 'evidence', 'id', 'evidenceHash', 'classification', 'support'}:
        raise ValueError('invalid stored candidate')
    calculated = identify(candidate)
    expected_hash = _hash(calculated['evidence']) if legacy else calculated['evidenceHash']
    if legacy and 'support' in candidate:
        raise ValueError('invalid legacy candidate support')
    if calculated['id'] != candidate.get('id') or expected_hash != candidate.get('evidenceHash'):
        raise ValueError('invalid candidate identity')
    if 'classification' in candidate and candidate['classification'] not in ('relevant', 'irrelevant', 'abstain'):
        raise ValueError('invalid candidate classification')
    return candidate


def _unique(pairs):
    result = {}
    for key, value in pairs:
        if key in result:
            raise ValueError('duplicate inbox key')
        result[key] = value
    return result


def _read(fd, vault):
    try:
        file = os.open(NAME, os.O_RDONLY | getattr(os, 'O_NOFOLLOW', 0) | getattr(os, 'O_NONBLOCK', 0), dir_fd=fd)
    except FileNotFoundError:
        return None, {'version': 2, 'vault': str(vault), 'items': {}}
    try:
        info = os.fstat(file)
        if not stat.S_ISREG(info.st_mode) or info.st_nlink != 1 or info.st_size > MAX_BYTES:
            raise ValueError('unsafe or oversized inbox')
        with os.fdopen(file, 'rb', closefd=False) as handle:
            raw = handle.read(MAX_BYTES + 1)
        if len(raw) > MAX_BYTES:
            raise ValueError('oversized inbox')
    finally:
        os.close(file)
    try:
        data = json.loads(raw, object_pairs_hook=_unique, parse_constant=lambda _: (_ for _ in ()).throw(ValueError('invalid number')))
    except (UnicodeError, ValueError, RecursionError) as exc:
        raise ValueError('invalid inbox JSON') from exc
    if (not isinstance(data, dict) or set(data) != {'version', 'vault', 'items'} or type(data['version']) is not int
            or data['version'] not in (1, 2) or data['vault'] != str(vault) or not isinstance(data['items'], dict)):
        raise ValueError('unsupported or invalid inbox schema; refusing to overwrite')
    for identity, item in data['items'].items():
        if not isinstance(item, dict) or set(item) != {'candidate', 'active', 'history'} or type(item['active']) is not bool or not isinstance(item['history'], list):
            raise ValueError('invalid inbox item')
        candidate = _validate_candidate(item['candidate'], legacy=data['version'] == 1)
        if identity != candidate['id']:
            raise ValueError('invalid inbox item identity')
        for entry in item['history']:
            if (not isinstance(entry, dict) or set(entry) != {'action', 'evidenceHash', 'comment'}
                    or entry['action'] not in ('accept', 'dismiss', 'defer', 'comment')
                    or not isinstance(entry['evidenceHash'], str) or len(entry['evidenceHash']) != 64
                    or any(c not in '0123456789abcdef' for c in entry['evidenceHash'])
                    or not isinstance(entry['comment'], str) or len(entry['comment']) > 4000):
                raise ValueError('invalid inbox history')
    if data['version'] == 1:
        # Old hashes did not bind the reason or graph; never carry their labels forward.
        for item in data['items'].values():
            candidate = dict(item['candidate'])
            candidate.pop('classification', None)
            item['candidate'] = identify(candidate)
        data['version'] = 2
    return raw, data


def _directory(vault):
    layout = wiki_lifecycle.state_layout(vault)
    if layout is None:
        raise ValueError('state layout unavailable')
    return layout, layout.lifecycle / 'review'


def _ignored(vault, layout, names):
    if layout.external:
        return
    warnings = wiki_lifecycle.exclusion_diagnostic(vault, ('lifecycle',))
    if warnings:
        raise ValueError('; '.join(warnings))
    if wiki_lifecycle.git_worktree(vault) is None:
        return
    paths = [f'.vault-meta/lifecycle/review/{name}' for name in names]
    result = subprocess.run(['git', '-C', str(vault), 'check-ignore', '--no-index', '-z', '--stdin'],
                            input=b''.join(os.fsencode(path) + b'\0' for path in paths), capture_output=True)
    if result.returncode not in (0, 1) or set(result.stdout.split(b'\0')) - {b''} != {os.fsencode(p) for p in paths}:
        raise ValueError('review inbox files are not effectively Git-ignored')


def _identity(fd, name):
    try:
        info = os.stat(name, dir_fd=fd, follow_symlinks=False)
    except FileNotFoundError:
        return None
    return (info.st_dev, info.st_ino, info.st_size, info.st_mtime_ns, info.st_ctime_ns)


def _same_directory(path, fd):
    check = wiki_lifecycle.secure_dir(path)
    try:
        a, b = os.fstat(fd), os.fstat(check)
        if (a.st_dev, a.st_ino) != (b.st_dev, b.st_ino):
            raise ValueError('inbox directory changed')
    finally:
        os.close(check)


def _fresh(vault, candidates):
    seen = {}
    for candidate in candidates:
        _validate_candidate(candidate)
        if candidate['id'] in seen:
            raise ValueError('duplicate candidate identity')
        seen[candidate['id']] = candidate
    return seen


def _check_sources(vault, candidates):
    checked = {}
    budget = maintenance.Budget()
    for candidate in candidates:
        for ref in candidate['evidence']:
            page = ref['page']
            if page not in checked:
                checked[page] = retrieval_reads.read_snapshot(vault, page, budget=budget)[1]
            if checked[page] != ref['expectedHash']:
                raise ValueError('stale candidate evidence')


def _withheld(vault, items):
    """IDs of stored items naming a page that is no longer discoverable; they stay stored, unshown."""
    budget, hidden = maintenance.Budget(), {}

    def excluded(page):
        if page not in hidden:
            try:
                raw = retrieval_reads.read_snapshot(vault, page, budget=budget)[0]
            except retrieval_reads.ReadError:
                hidden[page] = False  # No readable page declares anything: the ordinary stale rules apply.
            else:
                hidden[page] = not retrieval_policy.discoverable(raw.decode('utf-8', 'replace'))
        return hidden[page]

    return {identity for identity, item in items.items()
            if any(excluded(page) for page in [*(ref['page'] for ref in item['candidate']['evidence']),
                                               *item['candidate'].get('support', [])])}


def _verify_stage(fd, name, staged_info, payload):
    stage = os.open(name, os.O_RDONLY | getattr(os, 'O_NOFOLLOW', 0) | getattr(os, 'O_NONBLOCK', 0), dir_fd=fd)
    try:
        info = os.fstat(stage)
        if (not stat.S_ISREG(info.st_mode) or info.st_nlink != 1
                or (info.st_dev, info.st_ino) != (staged_info.st_dev, staged_info.st_ino)
                or info.st_size != len(payload)):
            raise ValueError('inbox staging file changed')
        with os.fdopen(stage, 'rb', closefd=False) as handle:
            contents = handle.read(len(payload) + 1)
        after = os.fstat(stage)
        public = os.stat(name, dir_fd=fd, follow_symlinks=False)
        key = lambda s: (s.st_dev, s.st_ino, s.st_size, s.st_mtime_ns, s.st_ctime_ns)
        if contents != payload or key(info) != key(after) or key(after) != key(public):
            raise ValueError('inbox staging file changed')
    finally:
        os.close(stage)


def _run(vault: Path, args: list[str], candidates, check_layout=None, select=None) -> dict:
    parser = _Parser(prog='review inbox', add_help=False)
    sub = parser.add_subparsers(dest='action', required=True, parser_class=_Parser)
    sub.add_parser('scan', add_help=False)
    sub.add_parser('list', add_help=False)
    for action in ('accept', 'dismiss', 'defer', 'comment'):
        command = sub.add_parser(action, add_help=False)
        command.add_argument('--id', required=True)
        command.add_argument('--evidence-hash', required=True)
        command.add_argument('--comment', default='', required=action == 'comment')
    options = parser.parse_args(args)
    vault = Path(vault).resolve(strict=True)
    layout = check_layout() if check_layout else _directory(vault)[0]
    if layout is None:
        raise ValueError('state layout unavailable')
    directory = layout.lifecycle / 'review'

    def recheck_layout():
        observed = check_layout() if check_layout else _directory(vault)[0]
        if observed != layout:
            raise ValueError('state layout changed during inbox operation')

    if options.action == 'list':
        current = _fresh(vault, candidates() if callable(candidates) else candidates)
        try:
            fd = wiki_lifecycle.secure_dir(directory)
        except FileNotFoundError:
            return {'operation': 'review inbox list', 'advisory': True, 'items': []}
        try:
            _, data = _read(fd, vault)
            _same_directory(directory, fd)
        finally:
            os.close(fd)
        items = []
        withheld = _withheld(vault, data['items'])
        for identity, item in sorted(data['items'].items()):
            if identity in withheld:
                continue
            stale = identity not in current or current[identity]['evidenceHash'] != item['candidate']['evidenceHash']
            decisions = [entry for entry in item['history'] if entry['action'] != 'comment'
                         and entry['evidenceHash'] == item['candidate']['evidenceHash']]
            items.append({**item, 'stale': stale, 'decision': decisions[-1]['action'] if decisions and not stale and item['active'] else None})
        return {'operation': 'review inbox list', 'advisory': True, 'items': items,
                **({'withheld': len(withheld)} if withheld else {})}
    if options.action != 'scan' and (len(options.comment) > 4000 or (options.action == 'comment' and not options.comment.strip())):
        raise ValueError('invalid comment')
    temp = '.inbox-' + uuid.uuid4().hex + '.tmp'
    _ignored(vault, layout, [NAME, temp])
    recheck_layout()
    try:
        fd = wiki_lifecycle.secure_dir(directory, create=True)
    except OSError as exc:
        raise ValueError(f'unsafe inbox directory: {exc}') from exc
    try:
        # Locking the pinned directory itself avoids a replaceable lock-file inode.
        fcntl.flock(fd, fcntl.LOCK_EX)
        _same_directory(directory, fd)
        recheck_layout()
        current = _fresh(vault, candidates() if callable(candidates) else candidates)
        current_snapshot = _encoded(current)
        summary = {}
        added = current.keys()
        if options.action == 'scan' and select is not None:
            chosen, summary = select(list(current.values()))
            added = {candidate['id'] for candidate in chosen}
        recheck_layout()
        before_identity = _identity(fd, NAME)
        raw, data = _read(fd, vault)
        if _identity(fd, NAME) != before_identity:
            raise ValueError('inbox changed concurrently')
        if options.action == 'scan':
            _check_sources(vault, current.values())
            withheld = _withheld(vault, data['items'])
            for identity, item in data['items'].items():
                # A withheld item is left as it is, so that it returns when the policy is removed.
                if identity not in withheld:
                    item['active'] = False
            for identity, candidate in current.items():
                # A bound limits new proposals only; stored items are refreshed from every candidate.
                if identity not in added and identity not in data['items']:
                    continue
                item = data['items'].setdefault(identity, {'candidate': candidate, 'active': True, 'history': []})
                item['candidate'], item['active'] = candidate, True
        else:
            item = data['items'].get(options.id)
            fresh = current.get(options.id)
            if (item is None or not item['active'] or fresh is None
                    or item['candidate']['evidenceHash'] != options.evidence_hash
                    or fresh['evidenceHash'] != options.evidence_hash):
                raise ValueError('unknown or stale candidate; scan again before deciding')
            _check_sources(vault, [fresh])
            item['history'].append({'action': options.action, 'evidenceHash': options.evidence_hash, 'comment': options.comment})
        payload = _encoded(data) + b'\n'
        if len(payload) > MAX_BYTES:
            raise ValueError('inbox exceeds size limit')
        _same_directory(directory, fd)
        recheck_layout()
        _ignored(vault, layout, [NAME, temp])
        stage = os.open(temp, os.O_WRONLY | os.O_CREAT | os.O_EXCL | getattr(os, 'O_NOFOLLOW', 0), 0o600, dir_fd=fd)
        staged_info = None
        published = False
        try:
            staged_info = os.fstat(stage)
            with os.fdopen(stage, 'wb', closefd=False) as handle:
                handle.write(payload)
                handle.flush()
                os.fsync(handle.fileno())
            if callable(candidates):
                refreshed = _fresh(vault, candidates())
                if _encoded(refreshed) != current_snapshot:
                    raise ValueError('review candidates changed during inbox operation')
            _same_directory(directory, fd)
            recheck_layout()
            old, _ = _read(fd, vault)
            if old != raw or _identity(fd, NAME) != before_identity:
                raise ValueError('inbox changed concurrently')
            _check_sources(vault, current.values() if options.action == 'scan' else [fresh])
            _ignored(vault, layout, [NAME, temp])
            _same_directory(directory, fd)
            _verify_stage(fd, temp, staged_info, payload)
            recheck_layout()
            if _identity(fd, NAME) != before_identity:
                raise ValueError('inbox changed concurrently')
            os.replace(temp, NAME, src_dir_fd=fd, dst_dir_fd=fd)
            published = True
            try:
                os.fsync(fd)
            except OSError:
                return {'operation': 'review inbox ' + options.action, 'advisory': True,
                        'items': len(data['items']), 'status': 'published-durability-unconfirmed', **summary}
        finally:
            try:
                if not published and staged_info is not None:
                    try:
                        info = os.stat(temp, dir_fd=fd, follow_symlinks=False)
                        if (info.st_dev, info.st_ino) == (staged_info.st_dev, staged_info.st_ino):
                            os.unlink(temp, dir_fd=fd)
                    except FileNotFoundError:
                        pass
            finally:
                os.close(stage)
        return {'operation': 'review inbox ' + options.action, 'advisory': True, 'items': len(data['items']), 'status': 'published',
                **summary}
    finally:
        os.close(fd)


def run(vault: Path, args: list[str], candidates, *, check_layout=None, select=None) -> dict:
    """Run an explicit inbox action; unsafe I/O is reported as a refusal.

    ``select`` maps every current candidate to the bounded ones a scan may add,
    plus summary keys for the result.
    """
    try:
        return _run(vault, args, candidates, check_layout, select)
    except (OSError, wiki_lifecycle.LifecycleError) as exc:
        raise ValueError(f'inbox unavailable or unsafe: {exc}') from exc
