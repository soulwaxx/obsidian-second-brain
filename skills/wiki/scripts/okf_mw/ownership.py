#!/usr/bin/env python3
"""Verified generated-index ownership journal for OKF lifecycle sync.

The journal lives in Git's private metadata when available, or local
.vault-meta in non-Git vaults. A vault with an external state layout
(state_layout.py: sync.owner external/none) keeps journal and lock in its
state directory instead, runs no Git here and never creates .vault-meta; its
existing indexes must be recorded in the journal exactly like a non-Git vault's.
It records exact pre/post byte fingerprints for
middleware writes. A marker is not ownership evidence: dirty indexes must
match a recorded post fingerprint.
"""

import contextlib
import fcntl
import hashlib
import json
import os
from pathlib import Path
import stat
import subprocess
import sys
import uuid

from okf_paths import path_identity
import state_layout

JOURNAL_NAME = 'okf-index-ownership.json'
LOCK_NAME = 'okf-index-ownership.lock'
SCHEMA = 1


def fingerprint(content):
    return None if content is None else hashlib.sha256(content).hexdigest()


def _git(root, *args):
    return subprocess.run(['git', '-C', str(root), *args],
                          stdout=subprocess.PIPE, stderr=subprocess.DEVNULL,
                          check=False, text=True).stdout.strip()


def _check_residual_metadata(root, git_root, require_exclusion=False):
    """Fail closed if non-Git journal files become visible to Git."""
    residual = [Path(root, '.vault-meta', name)
                for name in (JOURNAL_NAME, LOCK_NAME)]
    visible = []
    for path in residual:
        exists = os.path.lexists(path)
        if not exists and not require_exclusion:
            continue
        rel = os.path.relpath(path, git_root)
        tracked = exists and subprocess.run(
            ['git', '-C', git_root, 'ls-files', '--error-unmatch', '--', rel],
            stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, check=False).returncode == 0
        ignored = subprocess.run(
            ['git', '-C', git_root, 'check-ignore', '-q', '--', rel],
            stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, check=False).returncode == 0
        if tracked or not ignored:
            visible.append((str(path), tracked))
    if visible:
        details = ', '.join(f'{path} ({"tracked ownership metadata" if tracked else "not ignored"})'
                            for path, tracked in visible)
        raise OSError(
            'unignored ownership metadata blocks Git operation: ' + details +
            '; safely preserve the files, then add an exact .vault-meta ignore rule '
            'to the applicable repository .gitignore and untrack any tracked file '
            'before retrying')
    return require_exclusion or any(os.path.lexists(path) for path in residual)


def _vault_metadata_context(root):
    git_dir = os.path.join(root, '.vault-meta')
    try:
        os.mkdir(git_dir, 0o700)
    except FileExistsError:
        pass
    info = os.stat(git_dir, follow_symlinks=False)
    if not stat.S_ISDIR(info.st_mode):
        raise OSError('non-Git ownership metadata path is not a directory')
    return root, git_dir


def _external_context(layout):
    """Journal context in the external state directory; refuses symlinked components, creates nothing in the vault."""
    os.close(state_layout.open_root(layout, create=True))
    return str(layout.vault), str(layout.root)


def _external(root):
    return state_layout.resolve(os.path.realpath(root), tolerate_unsafe_root=True).external


def _git_context(root):
    root = os.path.realpath(root)
    # An unsafe state root reads as no marker: obsidian-git never depends on it, and sync.py / the lifecycle entry
    # points refuse it for external/none through the agreement check before any write.
    layout = state_layout.resolve(root, tolerate_unsafe_root=True)
    if layout.external:
        return _external_context(layout)
    top = _git(root, 'rev-parse', '--show-toplevel')
    if top:
        if os.path.realpath(top) != root:
            residual = _check_residual_metadata(root, top, require_exclusion=True)
            return _vault_metadata_context(root) if residual else None
        git_dir = _git(root, 'rev-parse', '--absolute-git-dir')
        if not git_dir:
            return None
        git_dir = os.path.realpath(git_dir)
        if not os.path.isdir(git_dir):
            raise OSError('Git metadata directory is unavailable')
        residual = _check_residual_metadata(root, top)
        return _vault_metadata_context(root) if residual else (root, git_dir)
    # Non-Git vaults are supported too. Keep the narrowly scoped ownership
    # journal in local vault metadata.
    return _vault_metadata_context(root)


def journal_location(root):
    """Where ``_git_context`` keeps this vault's journal in the non-external layouts, or None when it keeps none.

    Read-only (it only asks Git and checks for residual ``.vault-meta`` files) and independent of the external
    layout: setup uses it to find the journal it copies when a vault switches to an external owner. The file
    itself may not exist.
    """
    root = os.path.realpath(root)
    meta = Path(root, '.vault-meta', JOURNAL_NAME)
    top = _git(root, 'rev-parse', '--show-toplevel')
    if not top:
        return meta
    if os.path.realpath(top) != root:
        return meta
    git_dir = _git(root, 'rev-parse', '--absolute-git-dir')
    if not git_dir:
        return None
    if any(os.path.lexists(Path(root, '.vault-meta', name)) for name in (JOURNAL_NAME, LOCK_NAME)):
        return meta
    return Path(os.path.realpath(git_dir), JOURNAL_NAME)


def state_layout_refusal(vault):
    """``<code>: <detail>`` when the selected integration config's ``sync.owner`` disagrees with the vault's state layout.

    The journal falls back to ``<vault>/.vault-meta`` when no external marker exists, which must never happen in a
    vault configured ``external`` or ``none``. The config is selected as the hook selects it
    (a selected profile, else ``OBSIDIAN_AGENT_CONFIG``, else the standard user config) and read by
    ``scripts/config_contract.py``, the one reader of ``sync.owner``. With no config file nothing is compared. When
    this copy of the middleware sits outside the package (no ``scripts/config_contract.py`` to read it with) a
    selected profile or an existing selected config fails closed (``state-layout-unavailable``), because its owner
    cannot be read.
    """
    scripts = Path(__file__).resolve().parents[4] / 'scripts'
    if not (scripts / 'config_contract.py').is_file():
        selected = Path(os.environ.get('OBSIDIAN_AGENT_CONFIG')
                        or Path.home() / '.config/obsidian-second-brain/properties.json').expanduser()
        if os.environ.get('OBSIDIAN_AGENT_PROFILE', '').strip():
            return ('state-layout-unavailable: a profile is selected but scripts/config_contract.py is not next to this '
                    'middleware copy, so its config cannot be read; refusing to write state')
        if not selected.is_file():
            return None
        return (f'state-layout-unavailable: {selected} exists but scripts/config_contract.py is not next to this '
                'middleware copy, so its sync.owner cannot be read; refusing to write state')
    if str(scripts) not in sys.path:
        sys.path.append(str(scripts))
    from config_contract import selected_state_agreement
    return selected_state_agreement(vault)


def ensure_git_metadata_safe(root):
    """Validate any retained non-Git metadata before a sync can proceed."""
    _git_context(root)


@contextlib.contextmanager
def locked(root):
    """Serialize journal operations using a no-follow lock in Git metadata."""
    external = _external(root)
    # A disagreement of the default selection that exists already is the caller's to judge: it may use --config.
    refusal = state_layout_refusal(root) if external else None
    context = _git_context(root)
    if context is None:
        yield None
        return
    _, git_dir = context
    before = os.stat(git_dir, follow_symlinks=False)
    dir_fd = os.open(git_dir, os.O_RDONLY | getattr(os, 'O_DIRECTORY', 0) |
                     getattr(os, 'O_NOFOLLOW', 0))
    opened_dir = os.fstat(dir_fd)
    if (not stat.S_ISDIR(opened_dir.st_mode) or
            (before.st_dev, before.st_ino) != (opened_dir.st_dev, opened_dir.st_ino)):
        os.close(dir_fd)
        raise OSError('Git metadata directory changed while being opened')
    try:
        flags = os.O_RDWR | os.O_CREAT | getattr(os, 'O_NOFOLLOW', 0)
        lock_fd = os.open(LOCK_NAME, flags, 0o600, dir_fd=dir_fd)
        try:
            opened_lock = os.fstat(lock_fd)
            if not stat.S_ISREG(opened_lock.st_mode):
                raise OSError('ownership lock is not a regular file')
            fcntl.flock(lock_fd, fcntl.LOCK_EX)
            # A sync.owner switch holds this lock while it moves the journal out of the state directory.
            if _external(root) != external or external and state_layout_refusal(root) not in (None, refusal):
                raise OSError("the vault's state layout or sync.owner changed while this command waited for its "
                              "lock; nothing was written, run it again")
            public_lock = os.stat(LOCK_NAME, dir_fd=dir_fd, follow_symlinks=False)
            if (public_lock.st_dev, public_lock.st_ino) != (opened_lock.st_dev, opened_lock.st_ino):
                raise OSError('ownership lock path changed while being acquired')
            yield (context[0], git_dir, dir_fd,
                   (opened_dir.st_dev, opened_dir.st_ino),
                   (opened_lock.st_dev, opened_lock.st_ino))
        finally:
            os.close(lock_fd)
    finally:
        os.close(dir_fd)


def _assert_lock(context):
    if context is None:
        return
    _, git_dir, dir_fd, directory_identity, lock_identity = context
    public_dir = os.stat(git_dir, follow_symlinks=False)
    if (not stat.S_ISDIR(public_dir.st_mode) or
            (public_dir.st_dev, public_dir.st_ino) != directory_identity):
        raise OSError('Git metadata directory changed during operation')
    current = os.stat(LOCK_NAME, dir_fd=dir_fd, follow_symlinks=False)
    if (not stat.S_ISREG(current.st_mode) or
            (current.st_dev, current.st_ino) != lock_identity):
        raise OSError('ownership lock path changed during operation')


class _JournalState(dict):
    """Loaded journal together with the exact snapshot it represents."""

    def __init__(self, state, snapshot):
        super().__init__(state)
        self.snapshot = snapshot


def _assert_no_orphaned_backup(dir_fd):
    backups = sorted(name for name in os.listdir(dir_fd)
                     if name.startswith(f'.{JOURNAL_NAME}.') and name.endswith('.old'))
    if backups:
        raise OSError(f'ownership journal missing; recover prior journal at {backups[0]}')


def _load_locked(context):
    if context is None:
        return _JournalState({'schema': SCHEMA, 'entries': {}}, snapshot=None)
    _assert_lock(context)
    root, git_dir, dir_fd, _, _ = context
    try:
        fd = os.open(JOURNAL_NAME, os.O_RDONLY | getattr(os, 'O_NOFOLLOW', 0) | getattr(os, 'O_NONBLOCK', 0),
                     dir_fd=dir_fd)
    except FileNotFoundError:
        _assert_no_orphaned_backup(dir_fd)
        return _JournalState({'schema': SCHEMA, 'entries': {}}, snapshot=None)
    try:
        info = os.fstat(fd)
        if not stat.S_ISREG(info.st_mode):
            raise OSError('ownership journal is not a regular file')
        with os.fdopen(fd, 'rb', closefd=False) as stream:
            raw = stream.read()
        state = json.loads(raw)
    finally:
        os.close(fd)
    if (not isinstance(state, dict) or state.get('schema') != SCHEMA or
            not isinstance(state.get('entries'), dict)):
        raise OSError('ownership journal has an invalid schema')
    for key, entry in state['entries'].items():
        if (not isinstance(key, str) or not key.startswith('wiki/') or
                not (key == 'wiki/log.md' or
                     key.endswith('/index.md')) or
                not isinstance(entry, dict) or
                entry.get('path') != key or
                not isinstance(entry.get('after'), (str, type(None))) or
                not isinstance(entry.get('before'), (str, type(None)))):
            raise OSError('ownership journal contains an invalid entry')
    return _JournalState(state, snapshot=((info.st_dev, info.st_ino), raw))


def _store_locked(context, state, before_publish=None):
    if context is None:
        return
    _assert_lock(context)
    _, _, dir_fd, _, _ = context
    name = f'.{JOURNAL_NAME}.{uuid.uuid4().hex}.tmp'
    flags = os.O_WRONLY | os.O_CREAT | os.O_EXCL | getattr(os, 'O_NOFOLLOW', 0)
    fd = os.open(name, flags, 0o600, dir_fd=dir_fd)
    try:
        data = (json.dumps(state, sort_keys=True, separators=(',', ':')) + '\n').encode()
        view = memoryview(data)
        while view:
            count = os.write(fd, view)
            view = view[count:]
        os.fsync(fd)
    except BaseException:
        os.close(fd)
        os.unlink(name, dir_fd=dir_fd)
        raise
    os.close(fd)
    quarantine = f'.{JOURNAL_NAME}.{uuid.uuid4().hex}.old'
    moved_old = False
    try:
        _assert_lock(context)
        if before_publish is not None:
            before_publish()
        try:
            expected = os.stat(JOURNAL_NAME, dir_fd=dir_fd, follow_symlinks=False)
        except FileNotFoundError:
            expected = None
        snapshot = state.snapshot
        if ((expected is None) != (snapshot is None) or
                (expected is not None and (expected.st_dev, expected.st_ino) != snapshot[0])):
            raise OSError('ownership journal changed since load')
        if expected is not None:
            if not stat.S_ISREG(expected.st_mode):
                raise OSError('ownership journal path is not a regular file')
            os.rename(JOURNAL_NAME, quarantine,
                      src_dir_fd=dir_fd, dst_dir_fd=dir_fd)
            moved_old = True
            moved = os.stat(quarantine, dir_fd=dir_fd, follow_symlinks=False)
            try:
                moved_fd = os.open(quarantine, os.O_RDONLY | getattr(os, 'O_NOFOLLOW', 0) |
                                   getattr(os, 'O_NONBLOCK', 0), dir_fd=dir_fd)
                try:
                    moved_open = os.fstat(moved_fd)
                    moved_bytes = b''
                    if stat.S_ISREG(moved_open.st_mode):
                        with os.fdopen(moved_fd, 'rb', closefd=False) as stream:
                            moved_bytes = stream.read()
                finally:
                    os.close(moved_fd)
            except OSError as exc:
                raise OSError('ownership journal changed during update') from exc
            if ((moved.st_dev, moved.st_ino) != snapshot[0] or
                    (moved_open.st_dev, moved_open.st_ino) != snapshot[0] or
                    moved_bytes != snapshot[1]):
                raise OSError('ownership journal changed during update')
        if before_publish is not None:
            before_publish()
        _assert_lock(context)
        if snapshot is None:
            _assert_no_orphaned_backup(dir_fd)
        try:
            os.link(name, JOURNAL_NAME, src_dir_fd=dir_fd,
                    dst_dir_fd=dir_fd, follow_symlinks=False)
        except OSError as exc:
            raise OSError('ownership journal arrival prevented update') from exc
        os.unlink(name, dir_fd=dir_fd)
        if moved_old:
            os.unlink(quarantine, dir_fd=dir_fd)
            moved_old = False
        os.fsync(dir_fd)
    except BaseException as exc:
        if moved_old:
            try:
                os.link(quarantine, JOURNAL_NAME, src_dir_fd=dir_fd,
                        dst_dir_fd=dir_fd, follow_symlinks=False)
                os.unlink(quarantine, dir_fd=dir_fd)
            except OSError:
                raise OSError(f'ownership journal conflict; recover prior journal at {quarantine}') from exc
        raise
    finally:
        try:
            os.unlink(name, dir_fd=dir_fd)
        except FileNotFoundError:
            pass


def _working_tree_clean(root, rel):
    if _external(root):
        return False
    result = subprocess.run(
        ['git', '-C', root, 'status', '--porcelain=v1', '-z',
         '--untracked-files=all', '--', rel],
        stdout=subprocess.PIPE, stderr=subprocess.DEVNULL, check=False)
    return result.returncode == 0 and result.stdout == b''


def _matches_committed_baseline(root, rel, content):
    """Trust a Git-clean baseline only for tracked bytes equal to HEAD."""
    if _external(root):
        return False
    tracked = subprocess.run(
        ['git', '-C', root, 'ls-files', '--error-unmatch', '--', rel],
        stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, check=False)
    if tracked.returncode != 0:
        return False
    committed = subprocess.run(
        ['git', '-C', root, 'show', f'HEAD:{rel}'],
        stdout=subprocess.PIPE, stderr=subprocess.DEVNULL, check=False)
    return committed.returncode == 0 and committed.stdout == content


def _journal_path(root, rel):
    if (not isinstance(rel, str) or not rel.startswith('wiki/') or
            rel.startswith('/') or any(part in ('', '.', '..') for part in rel.split('/')) or
            not (rel == 'wiki/log.md' or rel.endswith('/index.md'))):
        raise OSError('invalid managed wiki path')
    return Path(root, *rel.split('/'))


def _read_public_file(root, rel, with_identity=False, expected_parent=None, unaliased=False):
    """Read a managed public file relative to pinned no-follow directory fds."""
    target = _journal_path(os.path.realpath(root), rel)
    parts = target.relative_to(os.path.realpath(root)).parts
    flags = os.O_RDONLY | getattr(os, 'O_DIRECTORY', 0) | getattr(os, 'O_NOFOLLOW', 0)
    root_path = os.path.realpath(root)
    before_root = os.stat(root_path, follow_symlinks=False)
    directory_fd = os.open(root_path, flags)
    opened_root = os.fstat(directory_fd)
    if (not stat.S_ISDIR(opened_root.st_mode) or
            (before_root.st_dev, before_root.st_ino) != (opened_root.st_dev, opened_root.st_ino)):
        os.close(directory_fd)
        raise OSError('vault root changed while being opened')
    root_identity = (opened_root.st_dev, opened_root.st_ino)

    def public_parent_is_pinned(expected):
        current_fd = os.open(root_path, flags)
        try:
            current_root = os.fstat(current_fd)
            if (current_root.st_dev, current_root.st_ino) != root_identity:
                return False
            for part in parts[:-1]:
                child = os.open(part, flags, dir_fd=current_fd)
                os.close(current_fd)
                current_fd = child
            current = os.fstat(current_fd)
            return (current.st_dev, current.st_ino) == expected
        except OSError:
            return False
        finally:
            os.close(current_fd)

    try:
        for part in parts[:-1]:
            child_fd = os.open(part, flags, dir_fd=directory_fd)
            os.close(directory_fd)
            directory_fd = child_fd
        parent = os.fstat(directory_fd)
        if expected_parent is not None and (parent.st_dev, parent.st_ino) != tuple(expected_parent):
            raise OSError(f'{rel} directory changed before ownership adoption')
        try:
            before = os.stat(parts[-1], dir_fd=directory_fd, follow_symlinks=False)
        except FileNotFoundError:
            pinned_parent = os.fstat(directory_fd)
            expected_parent = (pinned_parent.st_dev, pinned_parent.st_ino)
            if not public_parent_is_pinned(expected_parent):
                raise OSError(f'{rel} public directory path changed while being inspected')
            return (None, None) if with_identity else None
        if not stat.S_ISREG(before.st_mode):
            raise OSError(f'{rel} is not a regular file')
        fd = os.open(parts[-1], os.O_RDONLY | getattr(os, 'O_NOFOLLOW', 0) | getattr(os, 'O_NONBLOCK', 0),
                     dir_fd=directory_fd)
        try:
            opened = os.fstat(fd)
            if (not stat.S_ISREG(opened.st_mode) or
                    (unaliased and opened.st_nlink != 1) or
                    (before.st_dev, before.st_ino) != (opened.st_dev, opened.st_ino)):
                raise OSError(f'{rel} changed while being inspected')
            chunks = []
            while True:
                chunk = os.read(fd, 65536)
                if not chunk:
                    break
                chunks.append(chunk)
            data = b''.join(chunks)
            if unaliased and os.fstat(fd).st_nlink != 1:
                raise OSError(f'{rel} acquired a hardlink while being inspected')
        finally:
            os.close(fd)
        after = os.stat(parts[-1], dir_fd=directory_fd, follow_symlinks=False)
        if (after.st_dev, after.st_ino) != (before.st_dev, before.st_ino):
            raise OSError(f'{rel} public path changed while being inspected')
        pinned_parent = os.fstat(directory_fd)
        if not public_parent_is_pinned((pinned_parent.st_dev, pinned_parent.st_ino)):
            raise OSError(f'{rel} public directory path changed while being inspected')
        identity = (opened.st_dev, opened.st_ino)
        return (data, identity) if with_identity else data
    finally:
        os.close(directory_fd)


def _validate_locked(context, state, rel, current_bytes):
    if context is None:
        if current_bytes is not None:
            raise OSError(f'{rel} has unowned dirty bytes in a non-Git vault; preserve and review before sync')
        return None, True
    entry = state['entries'].get(rel)
    current_hash = fingerprint(current_bytes)
    if current_bytes is None:
        return None, True
    if (_working_tree_clean(context[0], rel) and
            _matches_committed_baseline(context[0], rel, current_bytes)):
        return current_hash, True
    if entry and entry.get('after') == current_hash:
        return entry.get('before'), False
    raise OSError(f'{rel} has unowned dirty bytes; preserve and review before sync')


def validate_before_sync(root, rel, current_bytes):
    """Reject dirty pre-sync bytes unless their exact postimage is journaled."""
    _journal_path(os.path.realpath(root), rel)
    with locked(root) as context:
        return _validate_locked(context, _load_locked(context), rel, current_bytes)


def _reconcile_alias(root, entries, rel, identity, current, parent):
    """Stage a rekey only for a native alias of this exact pinned postimage."""
    key = path_identity(rel)
    aliases = [name for name in entries if name != rel and path_identity(name) == key]
    if not aliases:
        return False
    if len(aliases) != 1 or rel in entries or current is None:
        raise OSError(f'{rel} has conflicting ownership paths')
    alias = aliases[0]
    entry = entries[alias]
    data, actual = _read_public_file(root, alias, with_identity=True,
                                     expected_parent=parent, unaliased=True)
    if actual != identity or data != current or entry['after'] != fingerprint(current):
        raise OSError(f'{rel} does not match the recorded ownership alias')
    entries[rel] = dict(entries.pop(alias), path=rel)
    return True


@contextlib.contextmanager
def index_sync(root, rel, identity, parent, current, replacement, dry_run):
    """Hold ownership stable through the pinned write; never publish a failed rekey."""
    _journal_path(os.path.realpath(root), rel)
    with locked(root) as context:
        state = _load_locked(context)
        entries = state['entries']
        if _reconcile_alias(root, entries, rel, identity, current, parent):
            origin = entries[rel]['before']
        else:
            try:
                origin, _ = _validate_locked(context, state, rel, current)
            except OSError as exc:
                raise OSError(f'{exc}; review obsidian-second-brain index-adopt') from exc
        yield
        if not dry_run and context is not None:
            entries[rel] = {'path': rel, 'before': origin, 'after': fingerprint(replacement)}
            _store_locked(context, state)


def adopt_unchanged(root, rel, expected_identity, expected_bytes, expected_directory_identity=None,
                    *, verify_approval=None, reject_existing=False, reconcile_alias=False):
    """Record an exact generated index without changing its bytes or prior state."""
    root = os.path.abspath(root)
    # macOS exposes /var as a system alias for /private/var.
    if sys.platform == 'darwin' and root.startswith('/var/'):
        root = '/private' + root
    if root != os.path.realpath(root):
        raise OSError('vault root is not a canonical path')
    _journal_path(root, rel)
    if (not rel.endswith('/index.md') or
            b'<!-- Generated by OKF middleware; do not edit. -->\n' not in expected_bytes):
        raise OSError('only marked generated indexes can be adopted')

    def verify():
        flags = os.O_RDONLY | getattr(os, 'O_DIRECTORY', 0) | getattr(os, 'O_NOFOLLOW', 0)
        fd = os.open(root, flags)
        try:
            parts = rel.split('/')
            for i, part in enumerate(parts):
                matches = [name for name in os.listdir(fd)
                           if path_identity(name) == path_identity(part)]
                if matches != [part]:
                    raise OSError(f'{rel} has an ambiguous or non-canonical path')
                if i < len(parts) - 1:
                    child = os.open(part, flags, dir_fd=fd)
                    os.close(fd)
                    fd = child
                else:
                    parent = os.fstat(fd)
                    if (expected_directory_identity is not None and
                            (parent.st_dev, parent.st_ino) != tuple(expected_directory_identity)):
                        raise OSError(f'{rel} directory changed before ownership adoption')
                    info = os.stat(part, dir_fd=fd, follow_symlinks=False)
                    if not stat.S_ISREG(info.st_mode) or info.st_nlink != 1:
                        raise OSError(f'{rel} is not an unaliased regular file')
        finally:
            os.close(fd)
        current, identity = _read_public_file(root, rel, with_identity=True,
                                              expected_parent=expected_directory_identity, unaliased=True)
        info = os.stat(os.path.join(root, rel), follow_symlinks=False)
        if (current != expected_bytes or identity != tuple(expected_identity) or
                (info.st_dev, info.st_ino) != identity or info.st_nlink != 1):
            raise OSError(f'{rel} changed before ownership adoption')

    verify()
    with locked(root) as context:
        if context is None:
            raise OSError('ownership journal is unavailable')
        verify()
        state = _load_locked(context)
        if reconcile_alias and _reconcile_alias(root, state['entries'], rel, expected_identity,
                                                expected_bytes, expected_directory_identity):
            _store_locked(context, state, before_publish=verify)
            return
        if rel in state['entries']:
            if reject_existing:
                raise OSError(f'{rel} already has an ownership entry')
            return
        verify()
        current_hash = fingerprint(expected_bytes)
        state['entries'][rel] = {'path': rel, 'before': current_hash, 'after': current_hash}
        def verify_before_publish():
            verify()
            if verify_approval is not None:
                verify_approval()
            verify()
        _store_locked(context, state, before_publish=verify_before_publish)


def record_created(root, rel, expected_identity, expected_bytes):
    """Attribute only a verified index created by the current bootstrap apply."""
    _journal_path(os.path.realpath(root), rel)
    with locked(root) as context:
        current, identity = _read_public_file(root, rel, with_identity=True)
        if (current != expected_bytes or identity != tuple(expected_identity) or
                b'<!-- Generated by OKF middleware; do not edit. -->\n' not in current):
            raise OSError(f'{rel} no longer matches the index created by this bootstrap apply')
        state = _load_locked(context)
        state['entries'][rel] = {
            'path': rel, 'before': None, 'after': fingerprint(current),
        }
        _store_locked(context, state)


def capture_before(root, rel):
    """Read a managed file without following a public symlink and validate provenance."""
    _journal_path(os.path.realpath(root), rel)
    data = _read_public_file(root, rel)
    before, clean = validate_before_sync(root, rel, data)
    return data, before, clean


def record_sync(root, rel, before_hash, after_bytes, baseline_clean=True):
    """Persist verified attribution immediately after a successful write/removal."""
    if _git_context(root) is None:
        return None
    after_hash = fingerprint(after_bytes)
    with locked(root) as context:
        state = _load_locked(context)
        prior = state['entries'].get(rel)
        if not baseline_clean and prior and prior.get('after') == before_hash:
            origin = prior.get('before')
        else:
            origin = before_hash
        state['entries'][rel] = {'path': rel, 'before': origin, 'after': after_hash}
        _store_locked(context, state)
    return {'path': rel, 'before': origin, 'after': after_hash}


def verified_entries(root, rels=None, dirty_only=False):
    """Return only journal entries whose current public bytes still match."""
    root = os.path.realpath(root)
    selected = set(rels) if rels is not None else None
    results = []
    with locked(root) as context:
        if context is None:
            return results
        state = _load_locked(context)
        for rel, entry in sorted(state['entries'].items()):
            if selected is not None and rel not in selected:
                continue
            try:
                current = _read_public_file(root, rel)
            except FileNotFoundError:
                current = None
            if fingerprint(current) != entry['after']:
                continue
            if dirty_only and _working_tree_clean(root, rel):
                continue
            results.append(dict(entry))
    return results


def forget(root, rels):
    """Drop committed/settled ownership records; never touches worktree bytes."""
    with locked(root) as context:
        if context is None:
            return
        state = _load_locked(context)
        for rel in rels:
            state['entries'].pop(rel, None)
        _store_locked(context, state)


def cli():
    import argparse
    parser = argparse.ArgumentParser()
    parser.add_argument('command', choices=('list', 'forget', 'capture', 'record-file'))
    parser.add_argument('root')
    parser.add_argument('paths', nargs='*')
    args = parser.parse_args()
    # Every command opens the journal context, which can create .vault-meta or the lock file.
    try:
        refusal = state_layout_refusal(args.root)
    except OSError as exc:
        refusal = str(exc)
    if refusal:
        parser.error(refusal)
    if args.command == 'list':
        print(json.dumps(verified_entries(args.root, args.paths or None, dirty_only=True)))
    elif args.command == 'forget':
        forget(args.root, args.paths)
    elif args.command == 'capture':
        if len(args.paths) != 1:
            parser.error('capture requires one managed path')
        data, before, clean = capture_before(args.root, args.paths[0])
        print(json.dumps({'before': before, 'clean': clean,
                          'current': fingerprint(data)}))
    else:
        if len(args.paths) != 4:
            parser.error('record-file requires path, clean flag, before hash, and postimage file')
        rel, clean, before, post_path = args.paths
        try:
            baseline_clean = clean == 'true'
            before_hash = None if before == 'null' else before
            fd = os.open(post_path, os.O_RDONLY | getattr(os, 'O_NOFOLLOW', 0))
            try:
                if not stat.S_ISREG(os.fstat(fd).st_mode):
                    raise OSError('postimage is not a regular file')
                chunks = []
                while True:
                    chunk = os.read(fd, 65536)
                    if not chunk:
                        break
                    chunks.append(chunk)
            finally:
                os.close(fd)
            record_sync(args.root, rel, before_hash, b''.join(chunks),
                        baseline_clean=baseline_clean)
        except OSError as exc:
            parser.error(str(exc))


if __name__ == '__main__':
    cli()
