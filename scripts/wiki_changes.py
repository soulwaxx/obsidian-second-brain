"""Explicit content-hash checkpoints of wiki pages and the changes since one; never writes wiki pages."""
from __future__ import annotations

import argparse
from collections import Counter
from datetime import datetime, timezone
import fcntl
import hashlib
import json
import os
from pathlib import Path
import re
import stat
import subprocess
import sys
import uuid

import page_identity
import retrieval_filters
import retrieval_policy
import retrieval_reads
import wiki_catalog
import wiki_lifecycle

VERSION = 1
DIRECTORY = 'checkpoints'
MAX_CHECKPOINTS = 50
# Above the largest file that 1,000 pages with maximum-length paths and IDs can produce.
MAX_BYTES = 8 * 1024 * 1024
MAX_LIMIT = 100
# Lowercase only: a case-insensitive filesystem would merge two names that differ in case.
_NAME = re.compile(r'[a-z0-9][a-z0-9._-]{0,63}\Z', re.ASCII)
_HASH = re.compile(r'[0-9a-f]{64}\Z', re.ASCII)
_CREATED = re.compile(r'\d{4}-\d{2}-\d{2}T\d{2}:\d{2}:\d{2}Z\Z', re.ASCII)
KINDS = ('added', 'modified', 'deleted', 'moved')


class Parser(argparse.ArgumentParser):
    def error(self, message):
        raise ValueError(message)


class PageError(ValueError):
    """A page that cannot be read. ``unnamed`` leaves out its path, which may be that of an excluded page."""

    def __init__(self, path, reason):
        super().__init__(f'{path}: {reason}')
        self.unnamed = f'a page cannot be read: {reason}'


# -- current pages ------------------------------------------------------------

def _require_wiki(vault):
    try:
        info = os.lstat(vault / 'wiki')
    except FileNotFoundError:
        info = None
    if info is None or not stat.S_ISDIR(info.st_mode):
        raise ValueError(f'wiki-unavailable: {vault} has no wiki/ folder (unmounted, not yet synced or not this vault?); '
                         'nothing was compared or created')


def _page_id(maintenance, validator, raw):
    """The valid explicit x-page-id, or None; malformed pages are still hashed."""
    try:
        value = maintenance._metadata(raw.decode('utf-8-sig'), validator).get('x-page-id')
    # PyYAML constructors leak the last five for invalid explicitly tagged scalars.
    except (ValueError, ArithmeticError, AttributeError, IndexError, KeyError, TypeError, RecursionError):
        return None
    return value if page_identity.valid_id(value) else None


def _read_pages(vault, paths, parse):
    """Hash every path, with page IDs when ``parse`` is a (maintenance, validator) pair."""
    import maintenance

    budget = maintenance.Budget()
    listings = retrieval_reads.DirectoryListings(budget)
    pages = {}
    for path in paths:
        try:
            raw, digest = retrieval_reads.read_snapshot(vault, path, budget=budget, listings=listings)
        except retrieval_reads.SourceChanged:
            raise
        except retrieval_reads.ReadError as exc:
            raise PageError(path, exc) from exc
        except ValueError as exc:  # the Budget's size limits
            raise PageError(path, f'{exc} (limits: {maintenance.MAX_FILE_BYTES} bytes per page, '
                                  f'{maintenance.MAX_BYTES} bytes in total)') from exc
        pages[path] = {'hash': digest}
        if parse and (identity := _page_id(*parse, raw)) is not None:
            pages[path]['pageId'] = identity
    listings.verify(vault)
    return pages


def _verify_unchanged(vault, snapshot, pages):
    """Refuse when a page was added, removed or changed since ``pages`` was read."""
    try:
        wiki_catalog.catalog(vault, limit=1, expected_snapshot=snapshot)
        current = _read_pages(vault, pages, None)
        wiki_catalog.catalog(vault, limit=1, expected_snapshot=snapshot)
    except (wiki_catalog.CatalogChanged, retrieval_reads.SourceChanged) as exc:
        raise ValueError('wiki changed during the scan; run the command again') from exc
    if any(current[path]['hash'] != entry['hash'] for path, entry in pages.items()):
        raise ValueError('wiki changed during the scan; run the command again')


def _scan(vault):
    """Catalog snapshot and {path: {hash, pageId?}} of every visible page; IDs are kept only when unique."""
    import maintenance

    _require_wiki(vault)
    validator = maintenance.LINT.validator_module()
    if validator.yaml is None:
        raise ValueError('PyYAML is required')
    try:
        paths, offset, snapshot = [], 0, None
        while True:
            result = wiki_catalog.catalog(vault, limit=100, offset=offset, expected_snapshot=snapshot)
            snapshot = result['snapshot']
            paths.extend(result['paths'])
            if len(paths) > maintenance.MAX_PAGES:
                raise ValueError(f'page limit exceeded: a checkpoint covers at most {maintenance.MAX_PAGES} pages')
            if not result['continuation']:
                break
            offset = result['continuation']['offset']
        pages = _read_pages(vault, paths, (maintenance, validator))
    except (wiki_catalog.CatalogChanged, retrieval_reads.SourceChanged) as exc:
        raise ValueError('wiki changed during the scan; run the command again') from exc
    _verify_unchanged(vault, snapshot, pages)
    counts = Counter(entry.get('pageId') for entry in pages.values())
    for entry in pages.values():
        if 'pageId' in entry and counts[entry['pageId']] != 1:
            del entry['pageId']
    return snapshot, pages


# -- comparison ----------------------------------------------------------------

def compare(old, new):
    """Changes from ``old`` to ``new`` pages: moves by unique ID first, then same path, then unambiguous bytes."""
    by_id = {entry['pageId']: path for path, entry in new.items() if 'pageId' in entry}
    moved = {}  # old path -> (new path, evidence)
    for path, entry in old.items():
        target = by_id.get(entry.get('pageId'))
        if target is not None and target != path:
            moved[path] = (target, 'page-id')
    old_left = old.keys() - moved.keys()
    new_left = new.keys() - {target for target, _ in moved.values()}
    removed, added = old_left - new_left, new_left - old_left
    sources, targets = {}, {}
    for path in removed:
        sources.setdefault(old[path]['hash'], []).append(path)
    for path in added:
        targets.setdefault(new[path]['hash'], []).append(path)
    for digest, paths in sources.items():
        if len(paths) == 1 and len(targets.get(digest, ())) == 1:
            source, target = paths[0], targets[digest][0]
            moved[source] = (target, 'content')
            removed.remove(source)
            added.remove(target)
    changes = [{'kind': 'added', 'page': path, 'hash': new[path]['hash']} for path in added]
    changes += [{'kind': 'deleted', 'page': path, 'previousHash': old[path]['hash']} for path in removed]
    changes += [{'kind': 'modified', 'page': path, 'previousHash': old[path]['hash'], 'hash': new[path]['hash']}
                for path in old_left & new_left if old[path]['hash'] != new[path]['hash']]
    changes += [{'kind': 'moved', 'from': source, 'page': target, 'evidence': evidence,
                 'previousHash': old[source]['hash'], 'hash': new[target]['hash'],
                 'contentChanged': old[source]['hash'] != new[target]['hash']}
                for source, (target, evidence) in moved.items()]
    return sorted(changes, key=lambda change: (change['page'], change['kind']))


def _file_names(vault, folder):
    """Exact names of the non-folder entries of a wiki folder; empty when it cannot be reached without a symlink."""
    try:
        fd = wiki_lifecycle.secure_dir(vault)
        try:
            for part in folder.split('/'):
                # The listing is exact where a case-insensitive disk would open another spelling.
                if part not in os.listdir(fd):
                    return set()
                child = os.open(part, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW, dir_fd=fd)
                os.close(fd)
                fd = child
            with os.scandir(fd) as entries:
                return {entry.name for entry in entries if not entry.is_dir(follow_symlinks=False)}
        finally:
            os.close(fd)
    except OSError:
        return set()


def _mark_present(vault, changes, current):
    """Flag each deleted page whose name is still a file or link on disk but not a visible page."""
    names = {}
    for change in changes:
        if change['kind'] != 'deleted' or change['page'] in current:
            continue
        folder, _, name = change['page'].rpartition('/')
        if folder not in names:
            names[folder] = _file_names(vault, folder)
        if name in names[folder]:
            change['stillPresent'] = True


# -- state files ---------------------------------------------------------------

def _unique(pairs):
    result = {}
    for key, value in pairs:
        if key in result:
            raise ValueError('duplicate key')
        result[key] = value
    return result


def _constant(_):
    raise ValueError('invalid number')


def _validate(data, name):
    if (not isinstance(data, dict) or set(data) != {'version', 'vault', 'name', 'created', 'pages'}
            or type(data['version']) is not int or data['version'] != VERSION or data['name'] != name
            or not isinstance(data['vault'], str) or not isinstance(data['created'], str)
            or not _CREATED.match(data['created']) or not isinstance(data['pages'], dict)):
        raise ValueError('schema')
    identities = []
    for path, entry in data['pages'].items():
        retrieval_reads._canonical_page(path)
        if len(path) > wiki_catalog.MAX_PATH_CHARS or not retrieval_filters.canonical_wiki_prefix(path):
            raise ValueError('page path')
        if (not isinstance(entry, dict) or set(entry) - {'hash', 'pageId'} or not isinstance(entry.get('hash'), str)
                or not _HASH.match(entry['hash'])
                or 'pageId' in entry and not page_identity.valid_id(entry['pageId'])):
            raise ValueError('page entry')
        if 'pageId' in entry:
            identities.append(entry['pageId'])
    if len(set(identities)) != len(identities):
        raise ValueError('duplicate page ID')


def _load(fd, name):
    """Raw bytes and validated data of one checkpoint; unsafe or unknown content is refused, never repaired."""
    try:
        file = os.open(name + '.json', os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK, dir_fd=fd)
    except OSError as exc:
        raise ValueError(f'checkpoint-invalid: cannot open {name!r} safely: {exc}') from exc
    try:
        info = os.fstat(file)
        if not stat.S_ISREG(info.st_mode) or info.st_nlink != 1 or info.st_size > MAX_BYTES:
            raise ValueError(f'checkpoint-invalid: unsafe or oversized checkpoint file for {name!r}')
        with os.fdopen(file, 'rb', closefd=False) as handle:
            raw = handle.read(MAX_BYTES + 1)
    finally:
        os.close(file)
    if len(raw) > MAX_BYTES:
        raise ValueError(f'checkpoint-invalid: oversized checkpoint file for {name!r}')
    try:
        data = json.loads(raw, object_pairs_hook=_unique, parse_constant=_constant)
        _validate(data, name)
    except (ValueError, RecursionError) as exc:
        raise ValueError(f'checkpoint-invalid: {name!r} is corrupt or has an unsupported schema; it was not changed') from exc
    return raw, data


def _open_directory(directory):
    """Pinned descriptor of the checkpoint folder, or None when it does not exist."""
    try:
        return wiki_lifecycle.secure_dir(directory)
    except FileNotFoundError:
        return None
    except OSError as exc:
        raise ValueError(f'unsafe checkpoint directory {directory}: {exc}') from exc


def _same_directory(path, fd):
    check = wiki_lifecycle.secure_dir(path)
    try:
        a, b = os.fstat(fd), os.fstat(check)
        if (a.st_dev, a.st_ino) != (b.st_dev, b.st_ino):
            raise ValueError('checkpoint directory changed')
    finally:
        os.close(check)


def _info(fd, filename):
    try:
        return os.stat(filename, dir_fd=fd, follow_symlinks=False)
    except FileNotFoundError:
        return None


def _names(fd):
    return sorted(entry[:-5] for entry in os.listdir(fd) if entry.endswith('.json') and _NAME.match(entry[:-5]))


def _ignored(vault, layout, filenames):
    """In obsidian-git mode, refuse to change state that Git would see."""
    if layout.external:
        return
    warnings = wiki_lifecycle.exclusion_diagnostic(vault, ('lifecycle',))
    if warnings:
        raise ValueError('; '.join(warnings))
    if wiki_lifecycle.git_worktree(vault) is None:
        return
    paths = {os.fsencode(f'.vault-meta/lifecycle/{DIRECTORY}/{name}') for name in filenames}
    result = subprocess.run(['git', '-C', str(vault), 'check-ignore', '--no-index', '-z', '--stdin'],
                            input=b''.join(path + b'\0' for path in sorted(paths)), capture_output=True)
    if result.returncode not in (0, 1) or set(result.stdout.split(b'\0')) - {b''} != paths:
        raise ValueError('checkpoint files are not effectively Git-ignored')


def _verify_stage(fd, name, staged_info, payload):
    stage = os.open(name, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK, dir_fd=fd)
    try:
        info = os.fstat(stage)
        if (not stat.S_ISREG(info.st_mode) or info.st_nlink != 1
                or (info.st_dev, info.st_ino) != (staged_info.st_dev, staged_info.st_ino)):
            raise ValueError('checkpoint staging file changed')
        with os.fdopen(stage, 'rb', closefd=False) as handle:
            if handle.read(len(payload) + 1) != payload:
                raise ValueError('checkpoint staging file changed')
    finally:
        os.close(stage)


# -- commands ------------------------------------------------------------------

def create(vault, name, check_layout):
    layout = check_layout()
    directory = layout.lifecycle / DIRECTORY
    target, temp = name + '.json', '.checkpoint-' + uuid.uuid4().hex + '.tmp'
    _require_wiki(vault)
    _ignored(vault, layout, [target, temp])

    def refuse(fd):
        if _info(fd, target) is not None:
            raise ValueError(f'checkpoint-exists: {name!r} already exists; delete it first or choose another name')
        if len(_names(fd)) >= MAX_CHECKPOINTS:
            raise ValueError(f'checkpoint limit reached ({MAX_CHECKPOINTS}); delete one first')

    # Refuse early, and scan before creating anything, so a refusal leaves no folder behind.
    if (fd := _open_directory(directory)) is not None:
        try:
            refuse(fd)
        finally:
            os.close(fd)
    snapshot, pages = _scan(vault)
    created = datetime.now(timezone.utc).strftime('%Y-%m-%dT%H:%M:%SZ')
    payload = json.dumps({'version': VERSION, 'vault': str(vault), 'name': name, 'created': created, 'pages': pages},
                         ensure_ascii=False, sort_keys=True, separators=(',', ':')).encode('utf-8') + b'\n'
    if len(payload) > MAX_BYTES:
        raise ValueError('checkpoint exceeds size limit')
    check_layout()
    fd = wiki_lifecycle.secure_dir(directory, create=True)
    try:
        # Locking the pinned directory itself avoids a replaceable lock-file inode.
        fcntl.flock(fd, fcntl.LOCK_EX)
        _same_directory(directory, fd)
        refuse(fd)
        stage = os.open(temp, os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW, 0o600, dir_fd=fd)
        staged_info, published, status = None, False, 'published'
        try:
            staged_info = os.fstat(stage)
            with os.fdopen(stage, 'wb', closefd=False) as handle:
                handle.write(payload)
                handle.flush()
                os.fsync(handle.fileno())
            _verify_unchanged(vault, snapshot, pages)
            _same_directory(directory, fd)
            check_layout()
            _ignored(vault, layout, [target, temp])
            _verify_stage(fd, temp, staged_info, payload)
            refuse(fd)
            os.replace(temp, target, src_dir_fd=fd, dst_dir_fd=fd)
            published = True
            try:
                os.fsync(fd)
            except OSError:
                status = 'published-durability-unconfirmed'
        finally:
            try:
                if not published and staged_info is not None:
                    info = _info(fd, temp)
                    if info is not None and (info.st_dev, info.st_ino) == (staged_info.st_dev, staged_info.st_ino):
                        os.unlink(temp, dir_fd=fd)
            finally:
                os.close(stage)
    finally:
        os.close(fd)
    return {'operation': 'changes create', 'name': name, 'created': created, 'pages': len(pages),
            'pageIds': sum('pageId' in entry for entry in pages.values()), 'status': status}


def _missing(name, layout):
    hint = ('; checkpoints made before the vault was moved or renamed stay with the old path\'s state '
            '(doctor reports orphaned-state)' if layout.external else '')
    return ValueError(f'checkpoint-missing: no checkpoint named {name!r} for this vault{hint}')


def _visible(vault, changes, current):
    """Changes an agent may see: those whose live page is discoverable, plus how many deletions are not named.

    A checkpoint records no policy, so a deleted page, or the old path of a move, may have been an excluded one. An
    old path is safe only when nothing is there now and the visible page still has its exact bytes, policy included."""
    shown, omitted, deleted = [], False, 0
    for change in changes:
        if change['kind'] == 'deleted':
            deleted += 1
            continue
        raw, digest = retrieval_reads.read_snapshot(vault, change['page'])
        if digest != change['hash']:
            raise ValueError('wiki changed during the scan; run the command again')
        if retrieval_policy.discoverable(raw.decode('utf-8-sig', 'replace')):
            if change['kind'] == 'moved' and (change['contentChanged'] or change['from'] in current):
                change = {key: value for key, value in change.items() if key != 'from'} | {'fromOmitted': True}
            shown.append(change)
        else:
            omitted = True
    return shown, omitted, deleted


def since(vault, name, check_layout, *, limit=10, offset=0, expected_snapshot=None, visible_only=False):
    layout = check_layout()
    _require_wiki(vault)
    directory = layout.lifecycle / DIRECTORY
    fd = _open_directory(directory)
    if fd is None:
        raise _missing(name, layout)
    try:
        if _info(fd, name + '.json') is None:
            raise _missing(name, layout)
        raw, data = _load(fd, name)
        _same_directory(directory, fd)
    finally:
        os.close(fd)
    if data['vault'] != str(vault):
        raise ValueError(f'checkpoint-other-vault: {name!r} was created for {data["vault"]!r}, not {str(vault)!r} '
                         '(vault moved, renamed or copied?); it was not compared or changed')
    _, current = _scan(vault)
    if data['pages'] and not current:
        raise ValueError(f'wiki-empty: wiki/ has no pages but the checkpoint has {len(data["pages"])}; refusing to '
                         'report every page as deleted. Check that the vault is mounted and fully synced')
    check_layout()
    changes = compare(data['pages'], current)
    _mark_present(vault, changes, current)
    counts = Counter(change['kind'] for change in changes)
    warnings = []
    if data['pages'] and counts['deleted'] == len(data['pages']):
        warnings.append('no-recorded-page-remains: no recorded page is visible by path, ID or content; '
                        'check that this is the same vault before treating them as deleted')
    pages = {'pages': {'checkpoint': len(data['pages']), 'current': len(current)}}
    if visible_only:
        changes, omitted, deleted = _visible(vault, changes, current)
        counts = Counter(change['kind'] for change in changes)
        counts['deleted'] = deleted
        # Page totals would reveal how many pages are excluded.
        pages = {'deletedPathsOmitted': bool(deleted), **({'policyOmitted': True} if omitted else {})}
    snapshot = hashlib.sha256(json.dumps([VERSION, str(vault), hashlib.sha256(raw).hexdigest(), changes],
                                         ensure_ascii=True, sort_keys=True, separators=(',', ':')).encode()).hexdigest()
    if expected_snapshot is not None and snapshot != expected_snapshot:
        raise ValueError('stale continuation; run changes since again')
    if offset > len(changes):
        raise ValueError('invalid offset')
    end = min(offset + limit, len(changes))
    return {'operation': 'changes since', 'warnings': warnings, 'advisory': True, 'name': name, 'created': data['created'],
            **pages,
            'counts': {kind: counts[kind] for kind in KINDS}, 'total': len(changes), 'changes': changes[offset:end],
            'snapshot': snapshot,
            'continuation': {'offset': end, 'expectedSnapshot': snapshot} if end < len(changes) else None}


def listing(vault, check_layout, *, visible_only=False):
    directory = check_layout().lifecycle / DIRECTORY
    items = []
    fd = _open_directory(directory)
    if fd is not None:
        try:
            names = _names(fd)
            if len(names) > MAX_CHECKPOINTS:
                raise ValueError(f'more than {MAX_CHECKPOINTS} checkpoint files; delete some by name')
            for name in names:
                try:
                    _, data = _load(fd, name)
                except (OSError, ValueError) as exc:
                    items.append({'name': name, 'error': str(exc)})
                    continue
                items.append({'name': name, 'created': data['created'],
                              **({} if visible_only else {'pages': len(data['pages'])}),
                              'recordedVault': data['vault'], 'vaultMatches': data['vault'] == str(vault)})
            _same_directory(directory, fd)
        finally:
            os.close(fd)
    check_layout()
    return {'operation': 'changes list', 'checkpoints': items}


def delete(vault, name, check_layout):
    layout = check_layout()
    directory = layout.lifecycle / DIRECTORY
    target = name + '.json'
    _ignored(vault, layout, [target])
    fd = _open_directory(directory)
    if fd is None:
        raise _missing(name, layout)
    try:
        fcntl.flock(fd, fcntl.LOCK_EX)
        _same_directory(directory, fd)
        info = _info(fd, target)
        if info is None:
            raise _missing(name, layout)
        if not stat.S_ISREG(info.st_mode):
            raise ValueError(f'checkpoint-invalid: {name!r} is not a regular file; it was not removed')
        # A corrupt checkpoint can be deleted; a readable one names its vault in the result.
        try:
            recorded = _load(fd, name)[1]['vault']
        except ValueError:
            recorded = None
        check_layout()
        _same_directory(directory, fd)
        os.unlink(target, dir_fd=fd)
        status = 'deleted'
        try:
            os.fsync(fd)
        except OSError:
            status = 'deleted-durability-unconfirmed'
    finally:
        os.close(fd)
    return {'operation': 'changes delete', 'name': name, 'recordedVault': recorded,
            'vaultMatches': None if recorded is None else recorded == str(vault), 'status': status}


def _parser():
    common = Parser(add_help=False)
    common.add_argument('--vault')
    common.add_argument('--config')
    common.add_argument('--json', action='store_true')
    named = Parser(add_help=False)
    named.add_argument('--name', required=True, help='1-64 characters: a-z, 0-9, then also . _ -')
    parser = Parser(prog='obsidian-second-brain changes', description=__doc__)
    sub = parser.add_subparsers(dest='command', required=True, parser_class=Parser)
    sub.add_parser('create', parents=[common, named], help='record the current page hashes')
    command = sub.add_parser('since', parents=[common, named], help='compare the current pages with a checkpoint')
    command.add_argument('--limit', type=int, default=10, help='1-100 changes per result')
    command.add_argument('--offset', type=int, default=0)
    command.add_argument('--expected-snapshot')
    sub.add_parser('list', parents=[common], help='list checkpoints')
    sub.add_parser('delete', parents=[common, named], help='delete one checkpoint')
    return parser


def _check_arguments(args):
    if args.command != 'list' and not _NAME.match(args.name):
        raise ValueError('invalid name: use 1-64 characters a-z, 0-9, ".", "_" or "-", starting with a letter or digit')
    if args.command != 'since':
        return
    if not 1 <= args.limit <= MAX_LIMIT:
        raise ValueError(f'limit must be between 1 and {MAX_LIMIT}')
    if args.offset < 0:
        raise ValueError('invalid offset')
    if args.expected_snapshot is not None and not _HASH.match(args.expected_snapshot):
        raise ValueError('invalid snapshot')
    if args.offset and args.expected_snapshot is None:
        raise ValueError('continuation requires expected snapshot')


def main(argv, *, config_path, resolve_vault, load_config, state_agreement, visible_only=False):
    try:
        args = _parser().parse_args(argv)
        _check_arguments(args)

        def selection():
            config, error = load_config(config_path(args.config))
            if error:
                raise ValueError('invalid selected integration config: ' + error)
            selected = resolve_vault(args.vault, config)
            if selected is None:
                raise ValueError('no vault selected; pass --vault')
            try:
                vault = Path(selected).resolve(strict=True)
            except OSError:
                vault = None
            if vault is None or not vault.is_dir():
                raise ValueError(f'vault-unavailable: {selected} is missing or not a directory (moved, renamed or '
                                 'unmounted?); nothing was compared or changed')
            return config, vault

        config, vault = selection()
        agreed = []

        def check_layout():
            current, selected = selection()
            if selected != vault:
                raise ValueError('selected vault changed during the operation')
            if disagreement := state_agreement(current, vault):
                raise ValueError(disagreement)
            layout = wiki_lifecycle.state_layout(vault)
            if layout is None:
                raise ValueError('state layout unavailable')
            if agreed and layout != agreed[0]:
                raise ValueError('state layout changed during the operation')
            agreed[:] = [layout]
            return layout

        if args.command == 'create':
            output = create(vault, args.name, check_layout)
        elif args.command == 'since':
            output = since(vault, args.name, check_layout, limit=args.limit, offset=args.offset,
                           expected_snapshot=args.expected_snapshot, visible_only=visible_only)
        elif args.command == 'list':
            output = listing(vault, check_layout, visible_only=visible_only)
        else:
            output = delete(vault, args.name, check_layout)
        print(json.dumps(output, ensure_ascii=False, sort_keys=True, indent=None if args.json else 2))
        return 0
    except ModuleNotFoundError as exc:
        if exc.name not in {'markdown_it', 'mdurl'}:
            raise
        message = 'changes requires markdown-it-py; install the package requirements.txt'
        if '--json' in argv:
            print(json.dumps({'code': 'dependency-missing', 'error': message}))
        else:
            print(f'obsidian-second-brain: {message}', file=sys.stderr)
        return 1
    except (ValueError, OSError, UnicodeError, RecursionError, wiki_lifecycle.LifecycleError) as exc:
        if '--json' in argv:
            message = exc.unnamed if visible_only and isinstance(exc, PageError) else str(exc)
            print(json.dumps({'error': message}, ensure_ascii=False))
        else:
            print(f'obsidian-second-brain: {exc}', file=sys.stderr)
        return 1
