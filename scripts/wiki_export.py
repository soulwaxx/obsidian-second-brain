"""Previewed, explicitly approved copy of selected wiki pages into a new directory."""
from __future__ import annotations

import argparse
from collections import Counter
import ctypes
import errno
import hashlib
import json
import os
from pathlib import Path, PurePosixPath
import posixpath
import re
import stat
import sys
import uuid

import evidence_dependencies
import evidence_ledger
from module_loading import load_source
import page_identity
import retrieval_filters
import retrieval_policy
import retrieval_reads
import wiki_catalog
import wiki_lifecycle

VERSION = 1
MANIFEST = 'export-manifest.json'
MAX_SHOWN = 200  # dependency warnings listed; the totals and the plan hash cover all of them
MAX_WARNINGS = 20000
MAX_TARGET = 500
MAX_LINK_WORK = 200_000_000
_RESERVED = ('index.md', 'log.md', '_plan.md')
_HASH = re.compile(r'[0-9a-f]{64}\Z', re.ASCII)
# A blank line ends a Markdown link, so link scanning and its work bound are per block.
_BLANK = re.compile(r'(?:\r\n|\r|\n)[ \t]*(?=\r|\n)')
_ASSET = re.compile(r'\.(?=[A-Za-z0-9]*[A-Za-z])(?!md\Z)[A-Za-z0-9]{1,8}\Z', re.IGNORECASE)
_STAGE_FLAGS = os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW

_NOTICE = 'Exports are plain copies: they are not updated or withdrawn later and are not access control.'
_POLICY_NOTICE = 'The copies keep x-osb-retrieval; other tools ignore it.'


class Parser(argparse.ArgumentParser):
    def error(self, message):
        raise ValueError(message)


# -- selection -----------------------------------------------------------------

def _all_pages(vault):
    """Every visible page path, excluded ones included, and the inventory snapshot."""
    paths, offset, snapshot = [], 0, None
    while True:
        result = wiki_catalog.catalog(vault, limit=100, offset=offset, expected_snapshot=snapshot)
        snapshot = result['snapshot']
        paths.extend(result['paths'])
        if not result['continuation']:
            return paths, snapshot
        offset = result['continuation']['offset']


def _budget():
    import maintenance

    class Budget(maintenance.Budget):
        def entry(self):
            self.entries += 1
            if self.entries > maintenance.MAX_SIBLING_ENTRIES:
                raise ValueError('export sibling entry limit exceeded')

        def file_size(self, size):
            if size > maintenance.MAX_FILE_BYTES or size > self.bytes_left:
                raise ValueError('export size limit exceeded (256 KiB per page, 16 MiB in total); nothing is skipped, '
                                 'select fewer pages')

    return Budget()


def _secrets(scan, page, text):
    """Refuse likely secrets, as a write would; report whether the page's opt-out let them through."""
    findings = scan.scan_text(text)
    if findings and not scan.has_opt_out(text):
        raise ValueError(f'secret-scan: refusing export of {page}: likely secret(s) at {scan._summary(findings)}. '
                         'The matched values are not shown.')
    return bool(findings)


def _select(vault, named, prefixes, universe, budget, listings):
    """Live bytes of every selected page, the policy of each, and how many prefix matches were left out."""
    import maintenance

    scan = load_source('wiki_export_secret_scan',
                       str(Path(__file__).resolve().parents[1] / 'skills/wiki/scripts/okf_mw/secret_scan.py'))
    matched = set()
    for prefix in prefixes:
        try:
            wiki_catalog.catalog(vault, prefix=prefix, limit=1)  # refuses a missing or unsafe folder
        except wiki_catalog.CatalogError as exc:
            raise ValueError(f'{prefix}: {exc}') from exc
        matched.update(path for path in universe if path.startswith(prefix + '/'))
    selected = matched | set(named)
    if len(selected) > maintenance.MAX_PAGES:
        raise ValueError(f'export page limit exceeded ({maintenance.MAX_PAGES}); select fewer pages')
    files, warnings, left_out = {}, [], 0
    for path in sorted(selected):
        try:
            raw, digest = retrieval_reads.read_snapshot(vault, path, budget=budget, listings=listings)
        except retrieval_reads.ReadError as exc:
            raise ValueError(f'{path}: {exc}' if path in named else str(exc)) from exc
        text = raw.decode('utf-8', 'replace')
        if path in named:
            if not retrieval_policy.readable(text):
                raise ValueError(f'{path}: page is withdrawn from retrieval by its x-osb-retrieval declaration')
        elif not retrieval_policy.discoverable(text):
            left_out += 1
            continue
        try:
            text = raw.decode('utf-8-sig')
        except UnicodeDecodeError:
            raise ValueError(f'{path}: page is not valid UTF-8, so it cannot be checked') from None
        if policy := retrieval_policy.policy(text):
            warnings.append({'code': policy, 'page': path})
        if _secrets(scan, path, text):
            warnings.append({'code': 'secret-scan-allowed', 'page': path})
        files[path] = (raw, digest, text)
    if not files:
        raise ValueError(f'nothing to export: no selected page ({left_out} left out by retrieval policy)')
    return files, warnings, left_out


# -- dependency warnings -------------------------------------------------------

class _Dependencies:
    """What the exported pages refer to that the export will not contain."""

    def __init__(self, vault, files, universe, listings):
        import maintenance

        self.vault, self.files, self.listings = vault, files, listings
        self.maintenance, self.lint = maintenance, maintenance.LINT
        self.validator = self.lint.validator_module()
        if self.validator.yaml is None:
            raise ValueError('PyYAML is required')
        self.universe = set(universe) | set(files)
        self.hidden = {}
        self.budget = _budget()
        self.work = 0
        self.found = set()
        self.meta, self.ends, parsed = {}, {}, {}
        for path, (_, _, text) in files.items():
            offsets = self.validator._frontmatter_offsets(text)[0]
            end = self.ends[path] = offsets[2] if offsets else 0
            meta = self._metadata(path, text)
            self.meta[path] = meta
            aliases = []
            for key in ('alias', 'aliases'):
                value = meta.get(key)
                aliases += [value] if isinstance(value, str) else value if isinstance(value, list) else []
            front = self.lint._Frontmatter(bool(end), frozenset(),
                                           tuple(sorted({a for a in aliases if isinstance(a, str)})), end)
            parsed[path] = self.lint._Page(path, vault / path, text, '', front, frozenset(), frozenset(), True)
        self.parsed = parsed
        self.resolver = self.lint._Resolver(
            [self.lint._Target(path, vault / path, parsed.get(path)) for path in sorted(self.universe)], 'wiki')
        self.known = {self.lint.path_identity(path[5:]): path[5:] for path in self.universe}
        self.directories = self.lint._directory_keys(self.known, '.')

    def _metadata(self, path, text):
        try:
            if not self.validator._has_frontmatter_delimiters(text):
                return {}
            meta = self.maintenance._metadata(text, self.validator, strict=True)
        except (ValueError, AttributeError, IndexError, KeyError, TypeError, RecursionError):
            self.add('unchecked', path, 'frontmatter')
            return {}
        return meta

    def add(self, code, page, target, reason='', resolved=''):
        target = str(target).encode('utf-8', 'replace').decode('utf-8')[:MAX_TARGET]
        self.found.add((code, page, target, reason, resolved))
        if len(self.found) > MAX_WARNINGS:
            raise ValueError('export warning limit exceeded; select fewer or less connected pages')

    def _hidden(self, path):
        """Whether a page outside the export must not be described; unreadable counts as hidden."""
        if path not in self.hidden:
            try:
                raw, _ = retrieval_reads.read_snapshot(self.vault, path, budget=self.budget, listings=self.listings)
                self.hidden[path] = not retrieval_policy.discoverable(raw.decode('utf-8', 'replace'))
            except (ValueError, OSError):
                self.hidden[path] = True
        return self.hidden[path]

    def pages(self, code, page, written, candidates):
        """Warn unless ``written`` resolves to exactly one page that is exported."""
        if len(candidates) == 1 and candidates[0] in self.files:
            return
        if not candidates:
            self.add(code, page, written, 'missing')
        elif any(path not in self.files and self._hidden(path) for path in candidates):
            self.add(code, page, written, 'not-included')
        elif len(candidates) == 1:
            self.add(code, page, written, 'not-included', candidates[0])
        else:
            self.add(code, page, written, 'ambiguous')

    @staticmethod
    def _never(file_part):
        """``raw``, ``never-exported`` or None, from the written path alone."""
        parts = [part for part in file_part.replace('\\', '/').split('/') if part]
        if '.raw' in parts:
            return 'raw'
        if not parts:
            return None
        last = parts[-1].casefold()
        if (file_part.endswith('/') or last in _RESERVED or last + '.md' in _RESERVED
                or any(part.startswith('.') and part not in ('.', '..') for part in parts)):
            return 'never-exported'
        return None

    def link(self, page, link):
        written = link.target
        if not link.file_part.strip():
            return  # a heading or block on the same page
        if never := self._never(link.file_part):
            if never == 'raw':
                self.add('raw', page, written, 'not-copied')
            else:
                self.add('link', page, written, never)
            return
        if link.markdown_relative and link.file_part.startswith(('./', '../')):
            relative = posixpath.normpath(posixpath.join(posixpath.dirname(page), link.file_part))
            targets = self.resolver._exact(relative) if relative.startswith('wiki/') else []
        else:
            targets = self.resolver.resolve(link)
        if not targets and _ASSET.search(PurePosixPath(link.file_part).name):
            self.add('asset', page, written, 'not-copied')
        else:
            self.pages('link', page, written, [target.path for target in targets])

    def links(self, page):
        """Authored Markdown links, wikilinks and embeds of one page, outside code and comments."""
        import maintenance_consolidation
        import obsidian_compat

        lint, parsed = self.lint, self.parsed[page]
        text, end = parsed.text, self.ends[page]
        blocks = _BLANK.split(maintenance_consolidation.mask_examples(text[end:]))
        for block in (text[:end], *blocks):
            self.work += len(block) * (block.count('[') + 1)
        if self.work > MAX_LINK_WORK:
            raise ValueError(f'{page}: export link scan work limit exceeded; select fewer pages')
        try:
            markdown = list(obsidian_compat._frontmatter_links(text)[0])
        except (ValueError, AttributeError, IndexError, KeyError, TypeError, RecursionError):
            markdown = []
            self.add('unchecked', page, 'frontmatter')
        for block in blocks:
            markdown += obsidian_compat._markdown_links(block, 1, 0, 'body')
            # The parser above does not look inside a link label, where badges put an image.
            for nested in re.finditer(r'\[(?=!\[)', block):
                if match := lint._MARKDOWN_LINK_RE.match(block, nested.end()):
                    markdown.append((lint._markdown_destination(match.group('destination')), 1, 0, 'body',
                                     'markdown-embed'))
        for destination, line, _, _, syntax in markdown:
            if destination and not lint._URI_SCHEME_RE.match(destination) and not destination.startswith('//'):
                self.link(page, obsidian_compat._markdown_resolver_link(parsed, destination, line, syntax))
        for block in (text[:end], *blocks):
            for match in lint._WIKILINK_RE.finditer(block):
                target = lint._wikilink_target(match.group('body'))
                if target:
                    file_part, fragment, kind = lint._split_fragment(target)
                    self.link(page, lint._Link(page, 1, target, file_part, fragment, kind,
                                               'embed' if match.group('embed') else 'wikilink', False))

    def declared(self, page, exported_ids):
        """x-evidence-dependencies, superseded_by, sources and claims of one page."""
        import review_outdated

        meta = self.meta[page]
        try:
            dependencies = evidence_dependencies.dependencies(meta)
        except ValueError:
            self.add('unchecked', page, 'x-evidence-dependencies')
            dependencies = []
        for item in dependencies:
            if 'source' in item:
                self.add('ledger', page, item['source'], 'not-copied')
                continue
            declared, identity = item['page'], item.get('pageId')
            if identity in exported_ids:
                continue
            candidates = [declared] if declared in self.universe else []
            if (identity and declared in self.files
                    and page_identity.valid_id(self.meta[declared].get('x-page-id'))):
                candidates = []  # another identified page has taken the path over
            self.pages('dependency', page, declared, candidates)

        successor = meta.get('superseded_by')
        if successor not in (None, ''):
            target = review_outdated.successor({'page': page, 'metadata': meta})
            self.pages('supersession', page, successor, [target] if target in self.universe else [])

        sources = meta.get('sources')
        if sources is not None and not isinstance(sources, list):
            self.add('unchecked', page, 'sources')
        for entry in sources if isinstance(sources, list) else ():
            if isinstance(entry, dict):
                identity, resource = entry.get('id'), entry.get('resource')
            else:
                identity = resource = entry
            if isinstance(identity, str) and evidence_ledger._SOURCE_ID.fullmatch(identity):
                self.add('ledger', page, identity, 'not-copied')
                if resource == identity:
                    continue
            if isinstance(resource, str) and not resource.startswith('[['):  # wikilinks are links
                self.source(page, resource.strip())

        claims = meta.get('claims')
        if claims is not None and not isinstance(claims, list):
            self.add('unchecked', page, 'claims')
        for claim in claims if isinstance(claims, list) else ():
            self.add('ledger', page, claim, 'not-copied')

    def source(self, page, resource):
        value = resource.split('#', 1)[0].split('?', 1)[0]
        if not value or self.lint._URI_SCHEME_RE.match(value) or value.startswith('//'):
            return  # an external reference is not a part of the vault
        if never := self._never(value):
            if never == 'raw':
                self.add('raw', page, resource, 'not-copied')
            else:
                self.add('source', page, resource, never)
            return
        if value in self.universe:
            self.pages('source', page, resource, [value])
            return
        outcome, hit = self.lint._resolve_path_field(
            value, True, page[5:], self.known, self.directories, '.', True)
        if outcome == 'descriptor':
            return
        if hit is not None:
            self.pages('source', page, resource, ['wiki/' + hit])
        elif _ASSET.search(PurePosixPath(value).name):
            self.add('source', page, resource, 'not-copied')
        else:
            self.add('source', page, resource, 'missing' if outcome == 'broken' else 'not-included')

    def warnings(self):
        exported_ids = {meta['x-page-id'] for meta in self.meta.values()
                        if page_identity.valid_id(meta.get('x-page-id'))}
        for page in sorted(self.files):
            self.links(page)
            self.declared(page, exported_ids)
        return [{'code': code, 'page': page, 'target': target,
                 **({'reason': reason} if reason else {}), **({'resolved': resolved} if resolved else {})}
                for code, page, target, reason, resolved in sorted(self.found)]


# -- output location -----------------------------------------------------------

def _open_parent(vault, output):
    """Pinned descriptor of the existing, symlink-free folder that will hold a new ``output`` outside the vault."""
    try:
        fd = wiki_lifecycle.secure_dir(output.parent)
    except FileNotFoundError:
        raise ValueError(f'output parent directory does not exist: {output.parent}') from None
    except OSError as exc:
        raise ValueError(f'output parent has a symlinked or non-directory component: {output.parent}') from exc
    try:
        # Identity, not spelling: a case-insensitive disk has many names for one folder.
        root = os.stat(vault)
        if any(os.path.samestat(os.stat(folder), root) for folder in (output.parent, *output.parent.parents)):
            raise ValueError('output must be outside the vault')
        try:
            os.stat(output.name, dir_fd=fd, follow_symlinks=False)
        except FileNotFoundError:
            return fd
        raise ValueError(f'output already exists: {output}; choose a new directory')
    except BaseException:
        os.close(fd)
        raise


# -- plan ----------------------------------------------------------------------

def build(vault, output, named, prefixes):
    """Read and check the selection. Writes nothing; the plan hash binds everything an apply would create."""
    os.close(_open_parent(vault, output))
    named = sorted(set(named))
    prefixes = sorted(set(prefixes))
    if not named and not prefixes:
        raise ValueError('select pages with --page or --prefix')
    for page in named:
        retrieval_reads._canonical_page(page)
        if not retrieval_filters.canonical_wiki_prefix(page):
            raise ValueError('--page must be one canonical, visible wiki Markdown path')
    for prefix in prefixes:
        if not retrieval_filters.canonical_wiki_prefix(prefix):
            raise ValueError('--prefix must be a canonical, visible folder under wiki')
    universe, snapshot = _all_pages(vault)
    budget = _budget()
    listings = retrieval_reads.DirectoryListings(budget)
    files, page_warnings, left_out = _select(vault, set(named), prefixes, universe, budget, listings)
    finder = _Dependencies(vault, files, universe, listings)
    dependencies = finder.warnings()
    listings.verify(vault)
    wiki_catalog.catalog(vault, limit=1, expected_snapshot=snapshot)

    binding = [VERSION, str(vault), str(output), named, prefixes,
               [[path, files[path][1]] for path in sorted(files)], page_warnings, dependencies]
    totals = Counter(item['code'] for item in (*page_warnings, *dependencies))
    notices = [_NOTICE]
    if any(item['code'] in retrieval_policy.POLICIES for item in page_warnings):
        notices.append(_POLICY_NOTICE)
    return {
        'planHash': hashlib.sha256(json.dumps(binding, ensure_ascii=True, sort_keys=True,
                                              separators=(',', ':')).encode()).hexdigest(),
        'files': {path: files[path][0] for path in sorted(files)},
        'pages': [{'page': path, 'bytes': len(files[path][0]), 'sha256': files[path][1]} for path in sorted(files)],
        'leftOut': left_out,
        # Page-level warnings are always listed.
        'warnings': page_warnings + dependencies[:MAX_SHOWN],
        'warningTotals': dict(sorted(totals.items())),
        'omittedWarnings': max(0, len(dependencies) - MAX_SHOWN),
        'notices': notices,
    }


def _manifest(plan):
    # The manifest travels with the copy: it repeats nothing about pages that are not in it.
    return json.dumps({
        'version': VERSION,
        'pages': plan['pages'],
        'warnings': [{key: item[key] for key in ('code', 'page', 'target') if key in item} for item in plan['warnings']],
        'warningTotals': plan['warningTotals'],
        'omittedWarnings': plan['omittedWarnings'],
        'notices': plan['notices'],
    }, ensure_ascii=False, sort_keys=True, indent=2).encode('utf-8') + b'\n'


# -- apply ---------------------------------------------------------------------

def _rename_new(parent_fd, source, target):
    """Rename within one folder, failing when the target name exists (plain rename replaces an empty folder)."""
    name, flag = ('renameatx_np', 0x4) if sys.platform == 'darwin' else ('renameat2', 0x1)  # RENAME_EXCL, NOREPLACE
    function = getattr(ctypes.CDLL(None, use_errno=True), name, None)
    if function is None:
        raise ValueError('this system has no rename that refuses to replace; nothing was published')
    function.argtypes = [ctypes.c_int, ctypes.c_char_p, ctypes.c_int, ctypes.c_char_p, ctypes.c_uint]
    function.restype = ctypes.c_int
    if function(parent_fd, os.fsencode(source), parent_fd, os.fsencode(target), flag):
        code = ctypes.get_errno()
        if code in (errno.EEXIST, errno.ENOTEMPTY, errno.ENOTDIR, errno.EISDIR):
            raise ValueError('output appeared while exporting; nothing was replaced')
        raise ValueError(f'cannot publish without replacing on this filesystem: {os.strerror(code)}; '
                         'choose another output location')


def _identity(info):
    return info.st_dev, info.st_ino


class _Stage:
    """A private folder next to the output; remembers what it created so a failure removes only that."""

    def __init__(self, parent_fd):
        self.parent_fd = parent_fd
        self.name = f'.osb-export-{uuid.uuid4().hex}.tmp'
        self.created = {}  # relative path -> (identity, is a folder), parents before children
        os.mkdir(self.name, 0o700, dir_fd=parent_fd)
        try:
            self.identity = _identity(os.stat(self.name, dir_fd=parent_fd, follow_symlinks=False))
            self.fd = os.open(self.name, _STAGE_FLAGS, dir_fd=parent_fd)
            os.fchmod(self.fd, 0o700)  # whatever the umask removed
        except BaseException:
            os.rmdir(self.name, dir_fd=parent_fd)
            raise

    def folder(self, path):
        if path in ('', '.') or path in self.created:
            return
        self.folder(posixpath.dirname(path))
        os.mkdir(path, 0o700, dir_fd=self.fd)
        self.created[path] = (_identity(os.stat(path, dir_fd=self.fd, follow_symlinks=False)), True)
        fd = os.open(path, _STAGE_FLAGS, dir_fd=self.fd)
        try:
            os.fchmod(fd, 0o700)
        finally:
            os.close(fd)

    def write(self, path, content):
        self.folder(posixpath.dirname(path))
        fd = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW, 0o600, dir_fd=self.fd)
        with os.fdopen(fd, 'wb') as handle:
            self.created[path] = (_identity(os.fstat(fd)), False)
            os.fchmod(fd, 0o600)
            handle.write(content)
            handle.flush()
            os.fsync(fd)

    def verify(self, contents):
        """The folder holds exactly what was written, byte for byte."""
        present = set()
        for root, folders, names, root_fd in os.fwalk('.', dir_fd=self.fd):
            for name in (*folders, *names):
                path = posixpath.normpath(posixpath.join(root, name))
                present.add(path)
                if path not in contents:
                    continue
                fd = os.open(name, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK, dir_fd=root_fd)
                with os.fdopen(fd, 'rb') as handle:
                    info = os.fstat(fd)
                    if (not stat.S_ISREG(info.st_mode) or info.st_nlink != 1
                            or handle.read(len(contents[path]) + 1) != contents[path]):
                        raise ValueError(f'staged file does not match its source: {path}')
        if present != set(self.created):
            raise ValueError('staging directory changed while exporting')

    def sync(self):
        for path in [*(path for path, (_, folder) in self.created.items() if folder), '.']:
            fd = os.open(path, _STAGE_FLAGS, dir_fd=self.fd)
            try:
                os.fsync(fd)
            finally:
                os.close(fd)

    def discard(self):
        """Remove what this run created; report whether the whole staging folder is gone."""
        for path, (identity, folder) in reversed(self.created.items()):
            try:
                if _identity(os.stat(path, dir_fd=self.fd, follow_symlinks=False)) == identity:
                    (os.rmdir if folder else os.unlink)(path, dir_fd=self.fd)
            except OSError:
                pass
        try:
            if _identity(os.stat(self.name, dir_fd=self.parent_fd, follow_symlinks=False)) == self.identity:
                os.rmdir(self.name, dir_fd=self.parent_fd)
                return True
        except OSError:
            pass
        return False


def apply(vault, output, named, prefixes, confirm):
    plan = build(vault, output, named, prefixes)
    if plan['planHash'] != confirm:
        raise ValueError('stale or unconfirmed plan: the selection, pages or warnings changed; preview again')
    contents = {**plan['files'], MANIFEST: _manifest(plan)}
    parent_fd = _open_parent(vault, output)
    try:
        stage = _Stage(parent_fd)
        published = False
        try:
            for path, content in contents.items():
                stage.write(path, content)
            stage.sync()
            # Read the sources again: every staged byte was current between the two reads.
            if build(vault, output, named, prefixes)['planHash'] != confirm:
                raise ValueError('sources changed while exporting; nothing was published, preview again')
            stage.verify(contents)
            check = _open_parent(vault, output)
            try:
                if not os.path.samestat(os.fstat(check), os.fstat(parent_fd)):
                    raise ValueError('output parent changed while exporting')
            finally:
                os.close(check)
            _rename_new(parent_fd, stage.name, output.name)
            published = True
        except BaseException as exc:
            if not published and not stage.discard():
                raise ValueError(f'{exc}; the staging directory {output.parent / stage.name} could not be removed '
                                 'completely') from exc
            raise
        finally:
            os.close(stage.fd)
        status = 'published'
        try:
            os.fsync(parent_fd)
        except OSError:
            status = 'published-durability-unconfirmed'
    finally:
        os.close(parent_fd)
    return {**plan, 'status': status}


# -- command line --------------------------------------------------------------

def main(argv, *, config_path, resolve_vault, load_config):
    parser = Parser(prog='obsidian-second-brain export', description=__doc__)
    parser.add_argument('--vault')
    parser.add_argument('--config')
    parser.add_argument('--json', action='store_true')
    parser.add_argument('--page', action='append', default=[], help='vault-relative page; repeatable')
    parser.add_argument('--prefix', action='append', default=[], help='folder under wiki; repeatable')
    parser.add_argument('--output', required=True, help='absolute path of a new directory outside the vault')
    parser.add_argument('--apply', action='store_true', help='write the export confirmed by --confirm')
    parser.add_argument('--confirm', help='planHash shown by the preview')
    try:
        args = parser.parse_args(argv)
        if args.apply != (args.confirm is not None):
            raise ValueError('--apply requires --confirm <planHash>, and --confirm requires --apply')
        if args.confirm is not None and not _HASH.match(args.confirm):
            raise ValueError('invalid plan hash')
        output = Path(args.output)
        if not output.is_absolute() or '..' in output.parts or not output.name:
            raise ValueError('--output must be an absolute path to a new directory, without ".."')
        config, error = load_config(config_path(args.config))
        if error:
            raise ValueError('invalid selected integration config: ' + error)
        vault = resolve_vault(args.vault, config)
        if vault is None:
            raise ValueError('no vault selected; pass --vault')
        vault = Path(vault).resolve(strict=True)
        if args.apply:
            plan = apply(vault, output, args.page, args.prefix, args.confirm)
        else:
            plan = build(vault, output, args.page, args.prefix)
        plan.pop('files')
        result = {'operation': 'export', 'mode': 'apply' if args.apply else 'preview', 'output': str(output), **plan}
        print(json.dumps(result, ensure_ascii=False, sort_keys=True, indent=None if args.json else 2))
        return 0
    except ModuleNotFoundError as exc:
        if exc.name not in {'markdown_it', 'mdurl'}:
            raise
        message = 'export requires markdown-it-py; install the package requirements.txt'
        if '--json' in argv:
            print(json.dumps({'code': 'dependency-missing', 'error': message}))
        else:
            print(f'obsidian-second-brain: {message}', file=sys.stderr)
        return 1
    except (ValueError, OSError, UnicodeError, RecursionError) as exc:
        if '--json' in argv:
            print(json.dumps({'error': str(exc)}, ensure_ascii=False))
        else:
            print(f'obsidian-second-brain: {exc}', file=sys.stderr)
        return 1
