"""Explicit, offline advisory review of current wiki passages."""
from __future__ import annotations

import argparse
import json
import os
from pathlib import Path
import stat
import sys

MAX_PAIRS = 10000
MAX_CANDIDATES = 10000
KINDS = ('duplicate', 'contradiction', 'outdated', 'relationship')
# Listed only when requested: ``compare`` is never part of a scan without --kind compare.
ALL_KINDS = (*KINDS, 'compare')


class Parser(argparse.ArgumentParser):
    def error(self, message):
        raise ValueError(message)


def scan(vault, classifications=None, *, stats=None, compare=False):
    """Return the advisory candidates, or with ``compare`` only the nearest-page list."""
    import review_pairs
    import review_inbox
    import review_classify
    import review_duplicate
    import review_contradiction
    import review_outdated
    import review_relationship

    candidates, pairs = [], []
    if compare:
        import review_compare
        # At most MAX_PAGES * NEIGHBOURS pairs, so within both limits below.
        candidates = [review_inbox.identify({'kind': 'compare', 'reason': review_compare.REASON,
                                             'evidence': [left['readRef'], right['readRef']]})
                      for left, right in review_compare.pairs(vault, stats=stats)]
    else:
        pairs = review_pairs.pairs(vault) if stats is None else review_pairs.pairs(vault, stats=stats)
    if not isinstance(pairs, list) or len(pairs) > MAX_PAIRS:
        raise ValueError('review pair limit exceeded or invalid pairs')
    for left, right in pairs:
        if left['page'] == right['page']:
            raise ValueError('review pair must contain distinct pages')
        left, right = sorted((left, right), key=lambda page: page['page'])
        for kind, module in zip(KINDS, (review_duplicate, review_contradiction, review_outdated, review_relationship)):
            reason = module.suggest(left, right)
            if reason is None:
                continue
            if not isinstance(reason, str) or not reason.strip() or len(reason) > 500:
                raise ValueError('invalid review reason')
            candidate = {'kind': kind, 'reason': reason, 'evidence': [left['readRef'], right['readRef']]}
            if kind == 'relationship':
                candidate['support'] = sorted(left.get('passageLinks', set()) & right.get('passageLinks', set()))
            candidates.append(review_inbox.identify(candidate))
            if len(candidates) > MAX_CANDIDATES:
                raise ValueError('review candidate limit exceeded')
    candidates.sort(key=lambda item: (item['kind'], item['id']))
    if len({item['id'] for item in candidates}) != len(candidates):
        raise ValueError('duplicate review candidate identity')
    if classifications is not None:
        candidates = review_classify.classify(candidates, classifications)
    return candidates


def select(candidates, stats, *, limit=None, kind=None, page=None, prefix=None):
    """Filter and rank scanned candidates; report what the bound leaves out.

    Specific-signal kinds come first in ``KINDS`` order, so numerous
    relationship suggestions cannot push them out of a bounded list.
    """
    def paths(candidate):
        return tuple(ref['page'] for ref in candidate['evidence'])

    matched = [c for c in candidates
               if (kind is None or c['kind'] == kind)
               and (page is None or page in paths(c))
               and (prefix is None or any(path.startswith(prefix + '/') for path in paths(c)))]
    matched.sort(key=lambda c: (ALL_KINDS.index(c['kind']), -stats['usefulness'][paths(c)], c['id']))
    chosen = matched[:limit]
    return chosen, {'total': len(matched), 'truncated': len(chosen) < len(matched),
                    'pairLimitReached': stats['pairLimitReached']}


def _check_bounds(bounds):
    import retrieval_filters
    import retrieval_reads
    import wiki_catalog

    if not 1 <= bounds.get('limit', 1) <= MAX_CANDIDATES:
        raise ValueError(f'limit must be between 1 and {MAX_CANDIDATES}')
    for name in ('page', 'prefix'):
        value = bounds.get(name)
        if value is None:
            continue
        if name == 'page':
            retrieval_reads._canonical_page(value)
        if len(value) > wiki_catalog.MAX_PATH_CHARS or not retrieval_filters.canonical_wiki_prefix(value):
            raise ValueError('invalid ' + name)


def _classifications(path):
    import review_classify
    fd = os.open(path, os.O_RDONLY | os.O_NONBLOCK | os.O_NOFOLLOW)
    try:
        if not stat.S_ISREG(os.fstat(fd).st_mode):
            raise ValueError('classifications must be a regular file')
        with os.fdopen(fd, 'rb', closefd=False) as handle:
            data = handle.read(review_classify.MAX_BYTES + 1)
    finally:
        os.close(fd)
    if len(data) > review_classify.MAX_BYTES:
        raise ValueError('classifications file too large')
    return data.decode('utf-8')


def main(argv, *, config_path, resolve_vault, load_config, state_agreement):
    parser = Parser(prog='obsidian-second-brain review', description=__doc__)
    parser.add_argument('command', choices=('scan', 'inbox', 'verify', 'ideas'))
    parser.add_argument('--vault')
    parser.add_argument('--config')
    parser.add_argument('--json', action='store_true')
    parser.add_argument('--classifications')
    parser.add_argument('--limit', type=int, help='return at most this many ranked candidates')
    parser.add_argument('--kind', choices=ALL_KINDS, help='compare (nearest pages) is listed only when named here')
    parser.add_argument('--page', help='only candidates with this vault-relative page')
    parser.add_argument('--prefix', help='only candidates with a page under this wiki directory')
    try:
        args, remaining = parser.parse_known_args(argv)
        if args.command != 'scan' and args.classifications:
            raise ValueError('--classifications is only valid for scan')
        if args.command == 'scan' and remaining:
            raise ValueError('unrecognized arguments: ' + ' '.join(remaining))
        bounds = {name: value for name in ('limit', 'kind', 'page', 'prefix')
                  if (value := getattr(args, name)) is not None}
        if bounds and not (args.command == 'scan' or args.command == 'inbox' and remaining == ['scan']
                           or args.command == 'ideas' and remaining[:1] == ['scan'] and 'kind' not in bounds):
            raise ValueError('--limit, --kind, --page and --prefix are only valid for scan and inbox scan; '
                             'ideas scan takes all but --kind')
        compare = args.kind == 'compare'
        if compare and args.command == 'inbox':
            # A later inbox scan refreshes from the ordinary candidates and would deactivate these items.
            raise ValueError('--kind compare is not supported by the review inbox; use review scan --kind compare')
        config, error = load_config(config_path(args.config))
        if error:
            raise ValueError('invalid selected integration config: ' + error)
        vault = resolve_vault(args.vault, config)
        if vault is None:
            raise ValueError('no vault selected; pass --vault')
        vault = Path(vault).resolve()
        stats = {} if bounds else None
        if bounds:
            _check_bounds(bounds)
        if args.command == 'scan':
            labels = _classifications(args.classifications) if args.classifications else None
            candidates, summary = scan(vault, labels, stats=stats, compare=compare), {}
            if bounds:
                candidates, summary = select(candidates, stats, **bounds)
            output = {'operation': 'review scan', 'advisory': True, 'candidates': candidates, **summary}
        elif args.command == 'inbox':
            import review_inbox
            import wiki_lifecycle
            if disagreement := state_agreement(config, vault):
                raise ValueError(disagreement)
            agreed_layout = wiki_lifecycle.state_layout(vault)
            if agreed_layout is None:
                raise ValueError('state layout unavailable')

            def check_layout():
                current, error = load_config(config_path(args.config))
                if error:
                    raise ValueError('invalid selected integration config: ' + error)
                selected = resolve_vault(args.vault, current)
                if selected is None or Path(selected).resolve() != vault:
                    raise ValueError('selected vault changed during inbox operation')
                if disagreement := state_agreement(current, vault):
                    raise ValueError(disagreement)
                layout = wiki_lifecycle.state_layout(vault)
                if layout != agreed_layout:
                    raise ValueError('state layout changed during inbox operation')
                return agreed_layout

            check_layout()
            options = {'select': lambda candidates: select(candidates, stats, **bounds)} if bounds else {}
            output = review_inbox.run(vault, remaining, lambda: scan(vault, stats=stats),
                                      check_layout=check_layout, **options)
        elif args.command == 'ideas':
            import review_ideas
            output = review_ideas.run(vault, remaining, bounds)
        else:
            import review_verify
            output = review_verify.run(vault, remaining)
        if args.command == 'inbox' and remaining[:1] == ['draft'] and not args.json:
            # The page itself, ready to be saved outside the vault.
            print(output['draft'], end='')
            print('obsidian-second-brain: ' + output['nextStep'], file=sys.stderr)
            return 0
        print(json.dumps(output, ensure_ascii=False, sort_keys=True, indent=None if args.json else 2))
        return 0
    except ModuleNotFoundError as exc:
        if exc.name not in {'markdown_it', 'mdurl'}:
            raise
        message = 'review requires markdown-it-py; install the package requirements.txt'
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
