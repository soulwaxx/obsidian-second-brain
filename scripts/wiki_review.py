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


class Parser(argparse.ArgumentParser):
    def error(self, message):
        raise ValueError(message)


def scan(vault, classifications=None):
    import review_pairs
    import review_inbox
    import review_classify
    import review_duplicate
    import review_contradiction
    import review_outdated
    import review_relationship

    pairs = review_pairs.pairs(vault)
    if not isinstance(pairs, list) or len(pairs) > MAX_PAIRS:
        raise ValueError('review pair limit exceeded or invalid pairs')
    candidates = []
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
    parser.add_argument('command', choices=('scan', 'inbox', 'verify'))
    parser.add_argument('--vault')
    parser.add_argument('--config')
    parser.add_argument('--json', action='store_true')
    parser.add_argument('--classifications')
    try:
        args, remaining = parser.parse_known_args(argv)
        if args.command != 'scan' and args.classifications:
            raise ValueError('--classifications is only valid for scan')
        if args.command == 'scan' and remaining:
            raise ValueError('unrecognized arguments: ' + ' '.join(remaining))
        config, error = load_config(config_path(args.config))
        if error:
            raise ValueError('invalid selected integration config: ' + error)
        vault = resolve_vault(args.vault, config)
        if vault is None:
            raise ValueError('no vault selected; pass --vault')
        vault = Path(vault).resolve()
        if args.command == 'scan':
            labels = _classifications(args.classifications) if args.classifications else None
            output = {'operation': 'review scan', 'advisory': True, 'candidates': scan(vault, labels)}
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
            output = review_inbox.run(vault, remaining, lambda: scan(vault), check_layout=check_layout)
        else:
            import review_verify
            output = review_verify.run(vault, remaining)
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
