"""Idea opportunities, the mechanical proposal check and ideas in the review inbox, on temporary vaults."""
import contextlib
import hashlib
import io
import json
import os
from pathlib import Path
import subprocess
import sys
import tempfile
import unittest
from unittest import mock

sys.dont_write_bytecode = True
ROOT = Path(__file__).resolve().parents[1]
sys.path[:0] = [str(ROOT / 'scripts'), str(ROOT / 'skills/wiki/scripts/okf_mw')]
import evidence_premises
import maintenance
import retrieval_reads
import review_ideas
import review_inbox
import validate
import wiki_review

LENDING = ('# Lending\n\nThe orchard library lends grafting knives for one season. '
           'Borrowers return 12 rootstock cuttings from each pruning, only after the frost ends.\n')
STORAGE = ('# Storage\n\nStored scion wood loses viability after 90 days when the cellar is damp. '
           'Rootstock cuttings are kept in the cellar beside the grafting wax.\n')


class Vault(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.root = Path(temp.name).resolve()
        self.vault = self.root / 'vault'
        (self.vault / 'wiki').mkdir(parents=True)
        env = mock.patch.dict(os.environ, {'HOME': str(self.root), 'XDG_STATE_HOME': str(self.root / 'state')})
        env.start()
        self.addCleanup(env.stop)

    def write(self, name, body, **meta):
        meta = {'type': 'concept', **meta}
        path = self.vault / 'wiki' / (name + '.md')
        path.parent.mkdir(parents=True, exist_ok=True)
        # JSON is a YAML subset, so this is ordinary frontmatter.
        path.write_text('---\n' + ''.join(f'{k.replace("_dash_", "-")}: {json.dumps(v)}\n' for k, v in meta.items())
                        + '---\n' + body)
        return path

    def policy(self, name, value):
        path = self.vault / 'wiki' / (name + '.md')
        path.write_text(path.read_text().replace('---\n', f'---\nx-osb-retrieval: {value}\n', 1))

    def append(self, name, text='\nA later note.\n'):
        path = self.vault / 'wiki' / (name + '.md')
        path.write_text(path.read_text() + text)

    def ref(self, name):
        raw = (self.vault / 'wiki' / (name + '.md')).read_bytes()
        return {'page': f'wiki/{name}.md', 'expectedHash': hashlib.sha256(raw).hexdigest(),
                'start': 0, 'end': len(raw.decode()), 'view': 'current'}

    def premise(self, name, quote):
        return {'readRef': self.ref(name), 'quote': quote}

    def proposal(self, *statements, kind='idea', title='Cuttings may spoil'):
        return {'kind': kind, 'title': title,
                'statements': [{'text': text, 'premises': list(premises)} for text, premises in statements]}

    def standard(self, **kwargs):
        self.write('lending', LENDING)
        self.write('storage', STORAGE)
        return self.proposal(('Returned cuttings could spoil in a damp cellar.',
                              [self.premise('lending', 'Borrowers return 12 rootstock cuttings'),
                               self.premise('storage', 'Rootstock cuttings are kept in the cellar')]), **kwargs)

    def file(self, value, name='proposal.json'):
        path = self.root / name
        path.write_text(value if isinstance(value, str) else json.dumps(value))
        return str(path)

    def evaluate(self, proposal):
        return review_ideas.evaluate(self.vault, review_ideas.parse(proposal))

    def problems(self, proposal):
        return [row.get('problems', []) for row in self.evaluate(proposal)['statements']]

    def cli(self, *args, code=0, raw=False):
        output, errors = io.StringIO(), io.StringIO()
        with contextlib.redirect_stdout(output), contextlib.redirect_stderr(errors):
            result = wiki_review.main([*args, *([] if raw else ['--json'])], config_path=lambda _: None,
                                      load_config=lambda _: ({}, None), resolve_vault=lambda *_: self.vault,
                                      state_agreement=lambda *_: None)
        self.assertEqual(result, code, output.getvalue() + errors.getvalue())
        return output.getvalue() if raw else json.loads(output.getvalue())

    def add(self, proposal, code=0):
        return self.cli('inbox', 'add', '--proposal', self.file(proposal), code=code)

    def decide(self, action, item, code=0, **extra):
        return self.cli('inbox', action, '--id', item['id'], '--evidence-hash', item['evidenceHash'],
                        *[part for key, value in extra.items() for part in ('--' + key, value)], code=code)

    def listed(self):
        return self.cli('inbox', 'list')['items']

    def state(self):
        return self.vault / '.vault-meta/lifecycle/review/inbox.json'

    def pages(self):
        return {str(path.relative_to(self.vault)): path.read_bytes()
                for path in sorted((self.vault / 'wiki').rglob('*')) if path.is_file()}


SHARED = 'Volunteers prune espalier apricots and train quince cordons with willow ties.'


class ScanTests(Vault):
    def scan(self, *args):
        return self.cli('ideas', 'scan', *args)

    def members(self, result):
        return [[ref['page'][5:-3] for ref in item['premises']] for item in result['items']]

    def two(self, **meta):
        self.write('a', f'# Spring\n\n{SHARED} The frost alarm rings early in the lower beds.\n', **meta)
        self.write('b', '# Autumn\n\nThe harvest crew stacks ladders.\n\nWillow ties, quince cordons, espalier '
                        'apricots: all need pruning volunteers before the training weekend.\n')

    def test_opportunity_has_readable_refs_and_states_no_conclusion(self):
        self.two()
        before = self.pages()
        result = self.scan()
        self.assertEqual(self.members(result), [['a', 'b']])
        item, = result['items']
        self.assertEqual(set(item), {'premises', 'sharedTerms', 'commonSupport', 'reason'})
        self.assertEqual(item['reason'], review_ideas.REASON)
        self.assertIn('espalier', item['sharedTerms'])
        for ref in item['premises']:
            text = retrieval_reads.read_page(self.vault, ref['page'], ref['expectedHash'], start=ref['start'],
                                             end=ref['end'], view='current')['text']
            self.assertIn('quince', text)
        self.assertEqual(result['status'], 'opportunities')
        self.assertEqual(result, self.scan())
        self.assertEqual(self.pages(), before)
        self.assertFalse((self.vault / '.vault-meta').exists())

    def test_linked_retired_and_thinly_related_pages_are_not_offered(self):
        self.two()
        self.append('a', '\nSee [autumn](./b.md).\n')
        self.assertEqual(self.scan()['status'], 'insufficient-evidence')
        for meta in ({'status': 'deprecated'}, {'superseded_by': './b.md'}, {'x-osb-recall-role': 'archive'}):
            with self.subTest(meta=meta):
                self.two(**meta)
                self.assertEqual(self.scan()['items'], [])
        self.write('a', 'Espalier apricots grow by the south wall of the garden.\n')
        self.write('b', 'Espalier pears are another matter entirely for the committee.\n')
        self.assertEqual(self.scan()['items'], [])

    def test_common_support_is_named_and_groups_are_bounded(self):
        self.write('hub', '# Index of the walled garden\n')
        extra = ['damson medlar mulberry', 'greengage bullace sloe', 'loquat persimmon pawpaw',
                 'gooseberry jostaberry tayberry', 'hazel filbert cobnut', 'fig olive pomegranate',
                 'elder rowan sorbus']
        for number, words in enumerate(extra[:6]):
            self.write(f'p{number}', f'{SHARED}\n\n{words} {words}.\n\n[hub](./hub.md)\n')
        result = self.scan()
        self.assertEqual(max(map(len, self.members(result))), review_ideas.MAX_GROUP)
        self.assertEqual(result['items'][0]['commonSupport'], ['wiki/hub.md'])
        counts = [page for group in self.members(result) for page in group]
        self.assertLessEqual(max(counts.count(page) for page in counts), review_ideas.MAX_GROUPS_PER_PAGE)
        with mock.patch.object(review_ideas, 'MAX_GROUPS', 0):
            self.assertTrue(self.scan()['groupLimitReached'])
        # A term used on too many pages is not specific.
        self.write('p6', f'{SHARED}\n\n{extra[6]}.\n')
        self.assertEqual(self.scan()['items'], [])

    def test_one_page_is_offered_in_at_most_two_groups(self):
        topics = ['damson medlar mulberry greengage bullace', 'loquat persimmon pawpaw sorbus feijoa',
                  'gooseberry jostaberry tayberry loganberry boysenberry']
        self.write('all', '\n\n'.join(f'{words}.' for words in topics) + '\n')
        for number, words in enumerate(topics):
            self.write(f't{number}', f'{" ".join(reversed(words.split()))} record{number}.\n')
        self.assertEqual(len(self.members(self.scan())), review_ideas.MAX_GROUPS_PER_PAGE)

    def test_dependent_pages_abstain_with_a_reason(self):
        cases = {'near-copy': ({}, {}, True),
                 'declared-dependency': ({'x-evidence-dependencies': [{'page': 'wiki/b.md'}]}, {}, False),
                 'same-single-source': ({'sources': ['https://example.org/report']},
                                        {'sources': [{'resource': 'https://example.org/report'}]}, False)}
        for reason, (left, right, copy) in cases.items():
            with self.subTest(reason=reason):
                first = f'{SHARED} The frost alarm rings early in the lower beds every spring.\n'
                second = first if copy else ('Ladders are stacked first.\n\nQuince cordons, willow ties and '
                                             'espalier apricots wait for volunteers to train and prune them.\n')
                self.write('a', first, **left)
                self.write('b', second, **right)
                result = self.scan()
                self.assertEqual(result['items'], [])
                self.assertEqual(result['status'], 'insufficient-evidence')
                self.assertEqual(result['abstained'], 1)
                row, = result['abstentions']
                self.assertIn(reason, row['reasons'])
                self.assertEqual(row['status'], 'insufficient-evidence')

    def test_unreadable_frontmatter_abstains(self):
        self.two()
        path = self.vault / 'wiki/a.md'
        path.write_text(path.read_text().replace('---\n', '---\ntitle: Lending: spring rules\n', 1))
        result = self.scan()
        self.assertEqual((result['status'], result['items']), ('insufficient-evidence', []))
        self.assertEqual(result['abstentions'][0]['reasons'], ['unreadable-frontmatter'])

    def test_policy_pages_never_appear(self):
        for value, offered in (('no-recall', True), ('no-search', False), ('withdrawn', False), ('Withdrawn', False)):
            with self.subTest(value=value):
                self.two()
                self.policy('b', value)
                result = self.scan()
                self.assertEqual(bool(result['items']), offered)
                if not offered:
                    self.assertNotIn('wiki/b.md', json.dumps(result))
                    self.assertNotIn(self.ref('b')['expectedHash'], json.dumps(result))
                    self.assertEqual(self.scan('--page', 'wiki/b.md')['total'], 0)

    def test_bounds_and_filters(self):
        for directory in ('x', 'y'):
            other = 'damson medlar mulberry greengage bullace' if directory == 'x' else 'loquat persimmon pawpaw sorbus feijoa'
            self.write(f'{directory}/a', f'{other} {directory}1.\n')
            self.write(f'{directory}/b', f'{" ".join(reversed(other.split()))} {directory}2 {directory}3.\n')
        self.assertEqual(self.scan()['total'], 2)
        limited = self.scan('--limit', '1')
        self.assertEqual((len(limited['items']), limited['total'], limited['truncated']), (1, 2, True))
        self.assertEqual(self.members(self.scan('--page', 'wiki/y/a.md')), [['y/a', 'y/b']])
        self.assertEqual(self.members(self.scan('--prefix', 'wiki/x')), [['x/a', 'x/b']])
        for args in (['--kind', 'duplicate'], ['--limit', '0'], ['--page', '../x.md'], ['--classifications', 'x']):
            with self.subTest(args=args):
                self.cli('ideas', 'scan', *args, code=1)
        self.cli('ideas', 'check', '--proposal', 'x', '--limit', '1', code=1)

    def test_change_during_scan_is_refused(self):
        self.two()
        original = review_ideas._links

        def change(*args):
            self.append('a')
            return original(*args)

        with mock.patch.object(review_ideas, '_links', side_effect=change):
            self.assertIn('changed', self.cli('ideas', 'scan', code=1)['error'])


class CheckTests(Vault):
    def test_supported_idea_is_labelled_inference_and_synthesis_is_not(self):
        result = self.evaluate(self.standard())
        self.assertEqual(result['status'], 'checkable')
        self.assertEqual(result['statements'], [{'statement': 1, 'result': 'supported-by-quotes',
                                                 'dropped': {'numbers': ['12'], 'qualifiers': []}}])
        self.assertIs(result['inference'], True)
        self.assertIn('inference', result['label'])
        self.assertIn('does not decide', result['scope'])
        self.assertIs(self.evaluate(self.standard(kind='synthesis'))['inference'], False)
        output = self.cli('ideas', 'check', '--proposal', self.file(self.standard()))
        self.assertEqual((output['status'], output['inference']), ('checkable', True))
        self.assertFalse((self.vault / '.vault-meta').exists())

    def test_quotes_must_be_visible_in_the_referenced_span(self):
        base = self.standard()
        self.append('lending', '\n~~The library also lends a brass budding knife.~~\n'
                               '~~Old rule: fines are charged weekly~~ see [rules](./storage.md).\n'
                               '<!-- Hidden: the lease is cancelled. -->\n<del>Members pay a deposit today.</del>\n'
                               'Deposits are [not](./storage.md) ~~never~~ returned to members.\n')
        other = self.premise('storage', 'Rootstock cuttings are kept in the cellar')
        span = {**self.ref('lending'), 'end': 40}
        cases = {
            'invented': {'readRef': self.ref('lending'), 'quote': 'Borrowers return 40 seedlings'},
            'other page': {'readRef': self.ref('lending'), 'quote': 'Stored scion wood loses viability'},
            'struck': {'readRef': self.ref('lending'), 'quote': 'lends a brass budding knife'},
            'struck beside a link': {'readRef': self.ref('lending'), 'quote': 'fines are charged weekly'},
            'comment': {'readRef': self.ref('lending'), 'quote': 'the lease is cancelled'},
            'deleted element': {'readRef': self.ref('lending'), 'quote': 'Members pay a deposit today'},
            'frontmatter': {'readRef': self.ref('lending'), 'quote': 'type: "concept"'},
            'outside span': {'readRef': span, 'quote': 'Borrowers return 12 rootstock cuttings'},
            'past the end': {'readRef': {**self.ref('lending'), 'end': 100000}, 'quote': 'Borrowers return 12'},
            'part of a word': {'readRef': self.ref('lending'), 'quote': 'orrowers return 12 rootstock'},
        }
        for name, premise in cases.items():
            with self.subTest(name=name):
                base['statements'][0]['premises'] = [premise, other]
                result = self.evaluate(base)
                self.assertEqual(result['statements'][0]['problems'], ['quote-not-found'])
                self.assertEqual(result['statements'][0]['failedPremises'],
                                 [{'premise': 1, 'problem': 'quote-not-found'}])
                self.assertEqual(result['status'], 'insufficient-evidence')
        self.write('lending', '図書館は接ぎ木ナイフを一季節貸し出します。\n')
        base['statements'][0] = {'text': 'ナイフ', 'premises': [self.premise('lending', 'ナイフを一季節貸し出します'), other]}
        self.assertEqual(self.evaluate(base)['status'], 'checkable')
        self.write('lending', LENDING)
        base['statements'][0]['text'] = 'Returned cuttings could spoil.'
        # Line breaks inside a quote are ordinary spaces.
        base['statements'][0]['premises'] = [self.premise('lending', 'Borrowers\nreturn   12 rootstock'), other]
        self.assertEqual(self.evaluate(base)['status'], 'checkable')

    def test_unreadable_frontmatter_is_never_a_verified_premise(self):
        for broken in ('title: Lending: spring rules\nstatus: deprecated\n', 'type: concept\n'):
            proposal = self.standard()
            path = self.vault / 'wiki/lending.md'
            path.write_text(path.read_text().replace('---\n', '---\n' + broken, 1))
            proposal['statements'][0]['premises'][0] = self.premise('lending', 'Borrowers return 12 rootstock cuttings')
            checked = self.evaluate(proposal)
            self.assertEqual(checked['status'], 'insufficient-evidence', broken)
            self.assertEqual(checked['statements'][0]['problems'], ['unreadable-frontmatter'])
            self.assertIn('not added', self.add(proposal, code=1)['error'])

    def test_comments_and_multiline_strikethrough_are_not_quotable(self):
        for hidden in ('%% {}\n%%', '~~{}\nand more~~', '~~see [x](y.md)\n{}~~'):
            self.write('lending', '# Lending\n\n' + hidden.format('Borrowers return 12 rootstock cuttings') + '\n\nVisible words here.\n')
            self.write('storage', STORAGE)
            for quote, expected in (('Borrowers return 12 rootstock', ['quote-not-found']), ('Visible words here.', [])):
                proposal = self.proposal(('A claim.', [self.premise('lending', quote),
                                                       self.premise('storage', 'kept in the cellar')]))
                self.assertEqual(self.problems(proposal), [expected], hidden)

    def test_a_stray_marker_never_exposes_hidden_text(self):
        secret = 'loans last ninety days'
        for text in ('Use `~~` to strike text.\nSee [rules](b.md) (~~{}~~ thirty days).',
                     'Use `~~` here, see [rules](b.md) (~~{}~~ thirty days).',
                     'A ~~note\nsee [rules](b.md) (~~{}~~ thirty days).',
                     'A ~~note, see [rules](b.md) ~~{}~~ thirty days.',
                     'A ~~note (~~{}~~ thirty days).', 'The limit ~~was "~~{}~~" but is thirty.',
                     '~~a\\~~ {}~~',
                     '- a ~~note\n- word~~({})~~ [x](y.md)',
                     'Load reached 100%% here. <!-- limit 50%% {} -->',
                     '<!-- limit 50%% --> and %%{}%%', 'Write `%%` around it: %%{}%%', '%%{}',
                     '```\n# %%\n```\n\n%%{}%%'):
            self.assertNotIn(secret, review_ideas._visible(text.format(secret)), text)
        for text in ('(~~old~~) {} (~~old~~).', '~~old~~, {}, ~~old~~', 'a ~~ b {} ~~ c', 'open ~~a\n\n{} b~~',
                     '%%old%% {} %%old%%', 'a `{}` b', '```\n{}\n```'):
            visible = review_ideas._visible(text.format(secret))
            self.assertIn(secret, visible, text)
            self.assertEqual(len(visible), len(text.format(secret)))

    def test_quote_cannot_cut_a_number(self):
        self.write('lending', 'The cellar holds 1500 bundles of prunings.\n')
        self.write('storage', STORAGE)
        other = self.premise('storage', 'loses viability after 90 days')
        for quote in ('The cellar holds 150', '500 bundles of prunings'):
            with self.subTest(quote=quote):
                proposal = self.proposal(('The cellar is full.', [self.premise('lending', quote), other]))
                self.assertEqual(self.problems(proposal), [['quote-not-found']])

    def test_numbers_and_dates_must_occur_in_the_quotes(self):
        self.write('lending', 'The pruning day is 2026-03-14 and thirty members attend, in March.\n'
                              'The budget is 1,200 crowns.\n')
        self.write('storage', STORAGE)
        premises = [self.premise('lending', 'pruning day is 2026-03-14 and thirty members attend, in March'),
                    self.premise('lending', 'The budget is 1,200 crowns'),
                    self.premise('storage', 'loses viability after 90 days')]
        for text in ('30 members meet on 2026-03-14 with ninety days left.', 'The budget of 1200 is for March.'):
            with self.subTest(text=text):
                self.assertEqual(self.problems(self.proposal((text, premises))), [[]])
        for text in ('31 members attend.', 'Pruning is on 2026-03-15.', 'Pruning is in April.',
                     'Wood lasts sixty days.', 'The cellar is at -90.', 'The budget is 200 crowns.'):
            with self.subTest(text=text):
                proposal = self.proposal((text, premises))
                self.assertEqual(self.problems(proposal), [['number-not-in-premises']])
                self.assertEqual(self.evaluate(proposal)['status'], 'unsupported')
        result = self.evaluate(self.proposal(('Members attend.', premises), title='The 45 day gap'))
        self.assertEqual((result['status'], result['problems']), ('unsupported', ['title-number-not-in-premises']))

    def test_dropped_qualifications_are_reported_not_judged(self):
        self.write('lending', 'Members may borrow ladders only on weekends, unless the warden agrees.\n')
        self.write('storage', STORAGE)
        result = self.evaluate(self.proposal(('Members borrow ladders on weekends.', [
            self.premise('lending', 'Members may borrow ladders only on weekends, unless the warden agrees'),
            self.premise('storage', "Rootstock cuttings are kept in the cellar")])))
        self.assertEqual(result['status'], 'checkable')
        self.assertEqual(result['statements'][0]['dropped']['qualifiers'], ['may', 'only', 'unless'])

    def test_conclusion_that_does_not_follow_is_not_detected(self):
        # A documented limit: real quotes, matching numbers, wrong conclusion.
        self.standard()
        result = self.evaluate(self.proposal(('The library should close permanently.', [
            self.premise('lending', 'lends grafting knives for one season'),
            self.premise('storage', 'kept in the cellar beside the grafting wax')])))
        self.assertEqual(result['status'], 'checkable')

    def test_no_premise_and_one_page_abstain(self):
        self.standard()
        premise = self.premise('lending', 'Borrowers return 12 rootstock cuttings')
        self.assertEqual(self.problems(self.proposal(('Nothing cited.', []))), [['no-premise']])
        result = self.evaluate(self.proposal(('One page only.', [premise]),
                                             ('Same page again.', [premise])))
        self.assertEqual(result['status'], 'insufficient-evidence')
        self.assertEqual(result['premisePages'], ['wiki/lending.md'])

    def test_premises_must_be_independent(self):
        report = 'https://example.org/report'
        cases = {'near-copy': ({}, {}, LENDING),
                 'declared-dependency': ({}, {'x-evidence-dependencies': [{'page': 'wiki/lending.md'}]}, STORAGE),
                 'declared-dependency by ID': ({'x-page-id': 'lend-1'}, {'x-evidence-dependencies': [
                     {'page': 'wiki/old-name.md', 'pageId': 'lend-1'}]}, STORAGE),
                 'declared-dependency by source': ({}, {'sources': ['./lending.md']}, STORAGE),
                 'declared-dependency by wikilink': ({}, {'sources': ['[[Lending|the rules]]']}, STORAGE),
                 'same-single-source': ({'sources': [{'resource': report}]}, {'resource': report}, STORAGE),
                 'invalid-dependency-declaration': ({}, {'x-evidence-dependencies': 'oops'}, STORAGE)}
        for name, (left, right, second) in cases.items():
            with self.subTest(name=name):
                self.write('lending', LENDING, **left)
                self.write('storage', second, **right)
                quote = 'Borrowers return 12 rootstock cuttings'
                statement = ('Cuttings are returned.', [
                    self.premise('lending', quote),
                    self.premise('storage', quote if second is LENDING else 'Rootstock cuttings are kept in the cellar')])
                result = self.evaluate(self.proposal(statement))
                self.assertEqual(result['status'], 'insufficient-evidence', result)
                self.assertEqual(result['statements'][0]['problems'], ['premise-not-independent'])
                self.assertIn(name.split(' by ')[0], result['dependentPremises'][0]['reasons'])
        # Two different sources, or one shared source among several, stay independent.
        self.write('lending', LENDING, sources=[report, 'https://example.org/a'])
        self.write('storage', STORAGE, sources=[report])
        self.assertEqual(self.evaluate(self.standard() and self.proposal(('Kept.', [
            self.premise('lending', 'Borrowers return 12 rootstock'),
            self.premise('storage', 'kept in the cellar')])))['status'], 'checkable')

    def test_copied_pair_is_flagged_even_beside_an_independent_page(self):
        proposal = self.standard()
        self.write('copy', LENDING)
        proposal['statements'][0]['premises'].append(self.premise('copy', 'Borrowers return 12 rootstock cuttings'))
        result = self.evaluate(proposal)
        self.assertEqual(result['status'], 'unsupported')
        self.assertEqual(result['statements'][0]['problems'], ['premise-not-independent'])

    def test_stale_premises(self):
        def deprecate():
            self.write('storage', STORAGE, status='deprecated')

        def supersede():
            self.write('storage', STORAGE, superseded_by='./lending.md')

        for name, change in (('changed', lambda: self.append('storage')),
                             ('missing', lambda: (self.vault / 'wiki/storage.md').unlink())):
            with self.subTest(name=name):
                proposal = self.standard()
                change()
                self.assertEqual(self.problems(proposal), [['stale-premise']])
                self.assertEqual(self.evaluate(proposal)['status'], 'insufficient-evidence')
        for change in (deprecate, supersede):
            with self.subTest(change=change.__name__):
                proposal = self.standard()
                change()
                proposal['statements'][0]['premises'][1]['readRef'] = self.ref('storage')
                self.assertEqual(self.problems(proposal), [['stale-premise']])

    def test_excluded_premise_prints_nothing_from_the_page(self):
        for value in ('no-search', 'withdrawn', 'Withdrawn', '{'):
            with self.subTest(value=value):
                proposal = self.standard()
                self.policy('storage', value)
                for current in (False, True):
                    if current:  # A caller that already knows the new hash learns nothing either.
                        proposal['statements'][0]['premises'][1]['readRef'] = self.ref('storage')
                    result = self.evaluate(proposal)
                    self.assertEqual(result['statements'][0]['problems'], ['premise-excluded'])
                    self.assertEqual(result['premisePages'], ['wiki/lending.md'])
                    text = json.dumps(result)
                    for secret in ('storage', 'cellar', self.ref('storage')['expectedHash']):
                        self.assertNotIn(secret, text)
        proposal = self.standard()
        self.policy('storage', 'no-recall')
        proposal['statements'][0]['premises'][1]['readRef'] = self.ref('storage')
        self.assertEqual(self.evaluate(proposal)['status'], 'checkable')

    def test_change_during_check_is_refused(self):
        proposal = self.standard()
        original = review_ideas.dependence

        def change(*args):
            self.append('storage')
            return original(*args)

        with mock.patch.object(review_ideas, 'dependence', side_effect=change):
            with self.assertRaisesRegex(ValueError, 'changed during the check'):
                self.evaluate(proposal)

    def test_malformed_proposals_are_refused(self):
        good = self.standard()
        statement = good['statements'][0]
        premise = statement['premises'][0]

        def with_premise(**changes):
            return {**good, 'statements': [{**statement, 'premises': [{**premise, **changes}]}]}

        def with_ref(**changes):
            return with_premise(readRef={**premise['readRef'], **changes})

        many = [{**premise, 'readRef': {**premise['readRef'], 'page': f'wiki/p{i}.md'}} for i in range(8)]
        cases = [
            [], 'text', {**good, 'extra': 1}, {k: v for k, v in good.items() if k != 'title'},
            {**good, 'kind': 'duplicate'}, {**good, 'kind': []}, {**good, 'title': ' '}, {**good, 'title': 'x' * 201},
            {**good, 'title': 'two\nlines'}, {**good, 'title': '\ud800'}, {**good, 'statements': []},
            {**good, 'statements': [statement] * 21}, {**good, 'statements': [{'text': 'x'}]},
            {**good, 'statements': [{**statement, 'text': 'x' * 1001}]},
            {**good, 'statements': [{**statement, 'premises': [premise] * 9}]},
            {**good, 'statements': [{**statement, 'premises': many[:8]}, {**statement, 'premises': many[:8]},
                                    {**statement, 'premises': [
                                        {**premise, 'readRef': {**premise['readRef'], 'page': f'wiki/q{i}.md'}}
                                        for i in range(8)]},
                                    {**statement, 'premises': [premise]}]},
            with_premise(quote='short'), with_premise(quote='x' * 501), with_premise(quote=None),
            with_premise(note='extra'), with_ref(view='raw'), with_ref(start=-1), with_ref(end=0),
            with_ref(expectedHash='A' * 64), with_ref(page='wiki/../x.md'), with_ref(page='notes.md'),
        ]
        for number, value in enumerate(cases):
            with self.subTest(number=number), self.assertRaises(ValueError):
                review_ideas.parse(value)
        text = json.dumps(good)
        files = {'duplicate key': text.replace('"kind": "idea"', '"kind": "idea", "kind": "idea"'),
                 'not json': '{', 'deep': '[' * 100 + ']' * 100, 'large': ' ' * (review_ideas.review_verify.MAX_JSON_BYTES + 1)}
        for name, content in files.items():
            with self.subTest(name=name):
                self.cli('ideas', 'check', '--proposal', self.file(content), code=1)
                self.cli('inbox', 'add', '--proposal', self.file(content), code=1)
        inside = self.vault / 'proposal.json'
        inside.write_text(text)
        link = self.root / 'link.json'
        link.symlink_to(self.file(good))
        for path in (str(inside), 'proposal.json', str(link), str(self.root / 'absent.json')):
            with self.subTest(path=path):
                self.cli('ideas', 'check', '--proposal', path, code=1)
        self.assertFalse((self.vault / '.vault-meta').exists())


class InboxTests(Vault):
    def test_add_decide_and_reopen_on_every_premise_change(self):
        def deprecate():
            self.write('storage', STORAGE, status='deprecated')

        def supersede():
            self.write('storage', STORAGE, superseded_by='./lending.md')

        changes = {'changed': lambda: self.append('storage'), 'missing': (self.vault / 'wiki/storage.md').unlink,
                   'deprecated': deprecate, 'superseded': supersede}
        item = self.add(self.standard())
        self.assertEqual((item['published'], item['status'], item['inference']), (False, 'recorded', True))
        for action in ('defer', 'dismiss', 'accept'):
            result = self.decide(action, item)
            self.assertEqual((result['published'], result['inference']), (False, True))
            self.assertEqual(self.listed()[0]['decision'], action)
        self.assertIn('separate approval', result['nextStep'])
        self.decide('comment', item, comment='kept for the spring')
        original = (self.vault / 'wiki/storage.md').read_bytes()
        for state, change in changes.items():
            with self.subTest(state=state):
                change()
                listed, = self.listed()
                self.assertEqual((listed['stale'], listed['decision'], len(listed['history'])), (True, None, 4))
                self.assertIn(state, listed['premises'][1]['states'])
                self.assertEqual(listed['inference'], True)
                for action in ('accept', 'dismiss', 'defer'):
                    self.assertIn('stale idea', self.decide(action, item, code=1)['error'])
                self.decide('comment', item, code=1, comment='late')
                (self.vault / 'wiki/storage.md').write_bytes(original)
        self.assertEqual(self.listed()[0]['decision'], 'accept')

    def test_revision_keeps_identity_and_history(self):
        first = self.add(self.standard())
        self.decide('accept', first)
        self.append('storage')
        proposal = self.standard()  # Rewrites both pages and takes fresh references.
        self.append('storage')
        proposal['statements'][0]['premises'][1]['readRef'] = self.ref('storage')
        proposal['title'] = '  cuttings MAY spoil '
        second = self.add(proposal)
        self.assertEqual(second['id'], first['id'])
        self.assertNotEqual(second['evidenceHash'], first['evidenceHash'])
        listed, = self.listed()
        self.assertEqual((listed['stale'], listed['decision'], len(listed['history'])), (False, None, 1))
        self.decide('accept', first, code=1)
        self.decide('dismiss', second)
        self.assertEqual(self.listed()[0]['decision'], 'dismiss')
        # Same pages, another statement: only the exact revision keeps its decision.
        proposal['statements'][0]['text'] = 'Cuttings in the cellar could spoil.'
        third = self.add(proposal)
        self.assertEqual(third['id'], first['id'])
        self.assertIsNone(self.listed()[0]['decision'])
        self.assertEqual(self.add({**proposal, 'kind': 'synthesis'})['items'], 2)

    def test_only_checkable_proposals_are_stored(self):
        unsupported = self.standard()
        unsupported['statements'][0]['text'] = 'Exactly 99 cuttings spoil.'
        self.assertIn('unsupported (number-not-in-premises)', self.add(unsupported, code=1)['error'])
        one = self.standard()
        del one['statements'][0]['premises'][1]
        self.assertIn('insufficient-evidence', self.add(one, code=1)['error'])
        self.assertFalse((self.vault / '.vault-meta').exists())

    def test_change_between_check_and_publication_is_refused(self):
        proposal = self.standard()
        original = os.fsync

        def change(*args):
            # After the staged file is written and before the last premise check.
            self.append('storage')
            return original(*args)

        with mock.patch.object(review_inbox.os, 'fsync', side_effect=change):
            self.assertIn('stale idea', self.add(proposal, code=1)['error'])
        self.assertFalse(self.state().exists())
        item = self.add(self.standard())
        before = self.state().read_bytes()
        with mock.patch.object(review_inbox.os, 'fsync', side_effect=change):
            self.decide('accept', item, code=1)
        self.assertEqual(self.state().read_bytes(), before)

    def test_excluded_premise_withholds_the_item(self):
        item = self.add(self.standard())
        self.decide('accept', item)
        original = (self.vault / 'wiki/storage.md').read_bytes()
        for value in ('no-search', 'withdrawn', 'Withdrawn'):
            with self.subTest(value=value):
                self.policy('storage', value)
                result = self.cli('inbox', 'list')
                self.assertEqual((result['items'], result['withheld']), ([], 1))
                for action in ('accept', 'dismiss', 'defer'):
                    self.decide(action, item, code=1)
                self.cli('inbox', 'draft', '--id', item['id'], '--evidence-hash', item['evidenceHash'], code=1)
                (self.vault / 'wiki/storage.md').write_bytes(original)
        self.assertEqual(self.listed()[0]['decision'], 'accept')
        self.policy('storage', 'no-recall')
        listed, = self.listed()
        self.assertEqual((listed['stale'], listed['decision']), (True, None))

    def test_missing_premise_shows_no_stored_quote(self):
        self.add(self.standard())
        (self.vault / 'wiki/storage.md').rename(self.vault / 'wiki/moved.md')
        self.policy('moved', 'withdrawn')
        listed, = self.listed()
        self.assertEqual(listed['premises'][1]['states'], ['missing'])
        premises = listed['candidate']['statements'][0]['premises']
        self.assertIn('quote', premises[0])
        self.assertEqual(set(premises[1]), {'readRef'})
        self.assertNotIn('Rootstock cuttings are kept', json.dumps(listed))

    def pair_vault(self):
        text = 'Orchard gardeners preserve heritage apple varieties using careful grafting methods across seasons.'
        self.write('dup-a', text)
        self.write('dup-b', text)

    def test_scan_leaves_ideas_alone_and_ideas_leave_other_kinds_alone(self):
        self.pair_vault()
        proposal = self.standard()
        self.cli('inbox', 'scan')
        plain = self.listed()
        candidates = self.cli('scan')
        idea = self.add(proposal)
        self.decide('accept', idea)
        self.assertEqual(self.cli('scan'), candidates)
        stored = json.loads(self.state().read_text())['items'][idea['id']]
        self.cli('inbox', 'scan')
        self.cli('inbox', 'scan', '--limit', '1')
        self.assertEqual(json.loads(self.state().read_text())['items'][idea['id']], stored)
        self.assertEqual([item for item in self.listed() if item['candidate']['kind'] != 'idea'], plain)
        self.append('storage')
        self.cli('inbox', 'scan')
        self.assertEqual(json.loads(self.state().read_text())['items'][idea['id']], stored)
        # Existing kinds keep their decisions beside ideas.
        item = plain[0]['candidate']
        self.decide('dismiss', item)
        self.assertEqual({row['candidate']['id']: row['decision'] for row in self.listed()}[item['id']], 'dismiss')

    def test_many_ideas_read_each_premise_page_once(self):
        self.add(self.standard())
        self.add({**self.standard(), 'title': 'Another idea'})
        size = sum(len(path.read_bytes()) for path in (self.vault / 'wiki').glob('*.md'))
        with mock.patch.object(maintenance, 'MAX_BYTES', size):
            self.assertEqual(len(self.listed()), 2)

    def test_idea_only_inbox_needs_no_pair_scan(self):
        idea = self.add(self.standard())
        with mock.patch.object(wiki_review, 'scan', side_effect=AssertionError('scanned')):
            self.assertEqual(len(self.listed()), 1)
            self.decide('accept', idea)
            self.add(self.standard())

    def test_version_two_until_an_idea_is_stored(self):
        self.pair_vault()
        self.cli('inbox', 'scan')
        data = json.loads(self.state().read_text())
        self.assertEqual(data['version'], 2)
        item = next(iter(data['items'].values()))['candidate']
        # A version 2 file as the earlier release wrote it: compact sorted JSON and a newline.
        before = review_inbox._encoded(data) + b'\n'
        self.assertEqual(self.state().read_bytes(), before)
        self.decide('comment', item, comment='seen')
        data['items'][item['id']]['history'].append(
            {'action': 'comment', 'evidenceHash': item['evidenceHash'], 'comment': 'seen'})
        self.assertEqual(self.state().read_bytes(), review_inbox._encoded(data) + b'\n')
        idea = self.add(self.standard())
        stored = json.loads(self.state().read_text())
        self.assertEqual(stored['version'], 3)
        self.assertEqual(stored['items'][item['id']], data['items'][item['id']])
        self.cli('inbox', 'scan')
        self.assertEqual(json.loads(self.state().read_text())['version'], 3)

        def refused(change):
            broken = json.loads(json.dumps(stored))
            change(broken)
            self.state().write_text(json.dumps(broken))
            content = self.state().read_bytes()
            self.cli('inbox', 'list', code=1)
            self.cli('inbox', 'scan', code=1)
            self.assertEqual(self.state().read_bytes(), content)

        refused(lambda value: value.update(version=2))
        refused(lambda value: value['items'][idea['id']]['candidate'].update(title='Other'))
        refused(lambda value: value['items'][idea['id']]['candidate']['statements'][0].update(text='Edited.'))
        refused(lambda value: value['items'][idea['id']]['candidate'].update(classification='relevant'))

    def test_draft_needs_acceptance_and_nothing_publishes(self):
        self.write('index', '# Home\n')
        proposal = self.standard()
        proposal['statements'][0]['text'] = 'Cuttings [[could]] spoil <!-- in a damp cellar %% now.'
        proposal['statements'][0]['premises'][1]['quote'] = 'loses viability after 90 days'
        self.write('lending', LENDING, **{'x-page-id': 'lend-1'})
        proposal['statements'][0]['premises'][0]['readRef'] = self.ref('lending')
        before = self.pages()
        self.cli('ideas', 'scan')
        self.cli('ideas', 'check', '--proposal', self.file(proposal))
        item = self.add(proposal)

        def draft(code=0, **extra):
            return self.cli('inbox', 'draft', '--id', item['id'], '--evidence-hash', item['evidenceHash'],
                            *[part for key, value in extra.items() for part in ('--' + key, value)], code=code)

        self.assertIn('accepted', draft(1)['error'])
        for action in ('dismiss', 'defer'):
            self.decide(action, item)
            draft(1)
        self.decide('accept', item)
        state = self.state().read_bytes()
        result = draft()
        self.assertEqual((result['published'], result['inference']), (False, True))
        self.assertIn('review verify', result['nextStep'])
        text = result['draft']
        self.assertEqual(self.state().read_bytes(), state)
        self.assertEqual(self.pages(), before)
        self.assertEqual(self.cli('inbox', 'draft', '--id', item['id'], '--evidence-hash', item['evidenceHash'],
                                  raw=True), text)
        self.assertIn('status: draft', text)
        self.assertIn('**Inference.**', text)
        self.assertIn('- Inference: Cuttings \\[\\[could\\]\\] spoil \\<!-- in a damp cellar %\\% now.', text)
        self.assertIn('[lending](/lending.md), [storage](/storage.md)', text)
        self.assertIn('pageId: "lend-1"', text)
        self.assertIn('(../lending.md)', draft(target='wiki/syntheses/cuttings.md')['draft'])
        draft(1, target='../outside.md')

        external = self.root / 'draft.md'
        external.write_text(text)
        prepared = self.cli('verify', 'prepare', '--source', 'wiki/lending.md', '--source', 'wiki/storage.md',
                            '--draft', str(external), '--author', 'agent')
        self.assertEqual(self.pages(), before)
        self.assertTrue(prepared['manifestHash'])

        # Publishing is the user's separate batch; simulate its result to check the draft as a page.
        page = self.vault / 'wiki/syntheses/cuttings.md'
        page.parent.mkdir()
        page.write_text(draft(target='wiki/syntheses/cuttings.md')['draft'])
        self.assertEqual(validate.validate_file(str(page), str(self.vault / 'wiki'))['errors'], [])
        (self.vault / 'wiki/index.md').write_text('---\nokf_version: "0.3"\n---\n# Home\n')
        self.assertEqual(validate.validate_file(str(page), str(self.vault / 'wiki'))['errors'], [])

        def premises():
            pages, hashes = maintenance.scan(self.vault, include_links=False, strict_metadata=True)
            return [row['page'] for row in evidence_premises.premises({}, pages, dict(hashes))['items']]

        self.assertEqual(premises(), [])
        self.append('storage')
        self.assertEqual(premises(), ['wiki/syntheses/cuttings.md'])
        self.assertIn('stale idea', draft(1)['error'])

    def test_draft_text_cannot_become_a_code_block_or_break_the_yaml(self):
        proposal = self.standard(kind='synthesis')
        proposal['statements'][0]['text'] = '     Indented words.'
        item = self.add(proposal)
        self.decide('accept', item)
        draft = self.cli('inbox', 'draft', '--id', item['id'], '--evidence-hash', item['evidenceHash'])['draft']
        self.assertIn('\n- Indented words. (Premises: [', draft)
        for char in '\ufffe\uffff':
            with self.assertRaisesRegex(ValueError, 'invalid proposal title'):
                review_ideas.parse(self.standard(title='Cuttings ' + char))

    def test_duplicated_page_id_is_not_recorded(self):
        self.write('other', 'Unrelated.\n', **{'x-page-id': 'lend-1'})
        proposal = self.standard()
        self.write('lending', LENDING, **{'x-page-id': 'lend-1'})
        proposal['statements'][0]['premises'][0]['readRef'] = self.ref('lending')
        item = self.add(proposal)
        self.decide('accept', item)
        result = self.cli('inbox', 'draft', '--id', item['id'], '--evidence-hash', item['evidenceHash'])
        self.assertNotIn('pageId', result['draft'])

    def test_real_cli(self):
        proposal = self.file(self.standard())
        env = {**os.environ, 'OBSIDIAN_AGENT_CONFIG': str(self.root / 'none.json'), 'PYTHONDONTWRITEBYTECODE': '1'}
        env.pop('OBSIDIAN_VAULT_PATH', None)

        def run(*args):
            return subprocess.run([sys.executable, str(ROOT / 'scripts/obsidian-second-brain.py'), 'review', *args,
                                   '--vault', str(self.vault), '--json'], env=env, capture_output=True, text=True)

        for args in (('ideas', 'scan'), ('ideas', 'check', '--proposal', proposal),
                     ('inbox', 'add', '--proposal', proposal)):
            with self.subTest(args=args):
                result = run(*args)
                self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
        self.assertEqual(json.loads(result.stdout)['published'], False)
        result = run('ideas', 'publish')
        self.assertEqual(result.returncode, 1)
        self.assertIn('error', json.loads(result.stdout))


if __name__ == '__main__':
    unittest.main()
