"""Bounded, offline trace of recorded claim relationships, not a fact check."""
from __future__ import annotations

import hashlib
import json
from urllib.parse import quote
from pathlib import Path

import evidence_ledger as ledger
import maintenance
import page_identity
import retrieval_projection

MAX_RECORDS = 10000
MAX_PAGES = 1000
MAX_PASSAGE = 2000
MAX_RESULT_BYTES = 512 * 1024


def trace(vault: Path, records: dict, *, claim: str, pages: dict, hashes: dict, limit: int = 50,
          visible_only: bool = False) -> dict:
    """Trace explicit ledger edges and current claim-linked page passages.

    ``records`` is an already-read ledger snapshot keyed by record id. Its
    acquisition and revalidation belong to the caller. ``pages`` and ``hashes``
    are the validated snapshot from maintenance.scan for the same vault. ``visible_only`` also leaves out
    reconciliations of pages that are no longer there: the old path may be that of an excluded page.
    """
    if not isinstance(vault, Path) or not all(isinstance(x, dict) for x in (records, pages, hashes)):
        raise ValueError('vault must be a Path and records, pages and hashes must be dicts')
    if not isinstance(claim, str) or not claim.startswith('claim-') or not ledger._identifier(claim):
        raise ValueError('invalid claim id')
    if type(limit) is not int or not 1 <= limit <= 100:
        raise ValueError('limit must be between 1 and 100')
    if len(records) > MAX_RECORDS:
        raise ValueError('ledger record limit exceeded')
    selected = records.get(claim)
    if selected is None or selected['kind'] != 'claim':
        raise ValueError('claim record not found')
    if len(pages) > MAX_PAGES or len(hashes) != len(pages):
        raise ValueError('invalid maintenance snapshot')
    passages = []
    policy_omitted = False
    for path in sorted(pages):
        page = pages[path]
        metadata = page['meta']
        if isinstance(metadata.get('claims'), list) and claim in metadata['claims']:
            if page_identity.hidden(page):
                policy_omitted = True
                continue
            digest = hashes.get(path)
            if not isinstance(digest, str):
                raise ValueError('invalid maintenance snapshot hash')
            text = page['text']
            encoded = text.encode('utf-8')
            if hashlib.sha256(encoded).hexdigest() != digest:
                if hashlib.sha256(b'\xef\xbb\xbf' + encoded).hexdigest() != digest:
                    raise ValueError('maintenance snapshot text and hash mismatch')
                text = '\ufeff' + text
            projected = retrieval_projection.current(text)
            fm = maintenance.LINT._parse_frontmatter(text)
            start = fm.end_offset
            while start < len(projected) and projected[start].isspace():
                start += 1
            if start == len(projected):
                continue
            occurrence = projected.find(selected['statement'], start)
            if occurrence >= 0:
                start = max(start, occurrence - max(0, (MAX_PASSAGE - len(selected['statement'])) // 2))
                selection = ('literal-claim-occurrence' if len(selected['statement']) <= MAX_PASSAGE
                             else 'literal-claim-prefix')
            else:
                selection = 'first-body-context'
            end = min(len(projected), start + MAX_PASSAGE)
            passages.append({'page': path, 'text': projected[start:end],
                             'selection': selection, 'role': 'page-context-not-source-proof',
                             'readRef': {'page': path, 'expectedHash': digest, 'start': start,
                                         'end': end, 'view': 'current'}})

    linked = set(selected['support'] + selected['contradictions'])
    observations = [r for r in records.values() if r['kind'] == 'observation' and r['sourceId'] in linked]
    obs_by_id = {r['id']: r for r in observations}
    evidence = []
    for relation in ('support', 'contradictions'):
        # Limit each relation separately so supports cannot hide contradictions.
        for source_id in selected[relation][:limit]:
            source = records.get(source_id)
            row = {'id': source_id, 'relation': relation, 'issues': []}
            if source is None or source['kind'] != 'source':
                row['issues'].append('missing-source-record')
            else:
                row.update({k: source[k] for k in ('locator', 'contentHash', 'freshness')})
                if ledger.source_identity(source['locator'], source['contentHash']) != source_id:
                    row['issues'].append('source-identity-mismatch')
            evidence.append(row)
    observation_rows = []
    for r in sorted(observations, key=lambda x: x['id']):
        item = {k: r[k] for k in ('id', 'assetId', 'rootId', 'locator', 'sourceId', 'contentHash', 'observedAt')}
        if 'gitContext' in r:
            item['gitContext'] = {k: r['gitContext'][k] for k in ('head', 'repositoryLocator', 'selectedBytes', 'limitation') if k in r['gitContext']}
        item['issues'] = []
        source = records.get(r['sourceId'])
        if not source or source['kind'] != 'source':
            item['issues'].append('missing-source-record')
        elif source['contentHash'] != r['contentHash']:
            item['issues'].append('source-hash-mismatch')
        asset = records.get(r['assetId'])
        if not asset or asset['kind'] != 'asset':
            item['issues'].append('missing-asset-record')
        elif (asset['rootId'], asset['locator']) != (r['rootId'], r['locator']):
            item['issues'].append('asset-locator-mismatch')
        if source and source['kind'] == 'source':
            expected = 'local:' + r['rootId'] + '/' + '/'.join(quote(part, safe='-._~') for part in r['locator'].split('/'))
            if source['locator'] != expected:
                item['issues'].append('source-locator-mismatch')
        observation_rows.append(item)
    baselines = []
    for record in sorted(records.values(), key=lambda x: x['id']):
        if record['kind'] != 'baseline':
            continue
        if page_identity.hidden(pages[record['page']]) if record['page'] in pages else visible_only:
            # The ledger record names an excluded page, so none of its reconciliations are shown.
            policy_omitted = policy_omitted or any(entry['sourceId'] in linked for entry in record['history'])
            continue
        for entry in record['history']:
            if entry['sourceId'] not in linked:
                continue
            item = {'id': record['id'], 'page': record['page'], 'assetId': record['assetId'],
                    **{k: entry[k] for k in ('observationId', 'sourceId', 'contentHash', 'pageHash', 'pageBatchId', 'reconciledAt', 'outcome')}, 'issues': []}
            obs = obs_by_id.get(entry['observationId'])
            if obs is None:
                item['issues'].append('missing-or-unlinked-observation')
            elif (obs['assetId'], obs['sourceId'], obs['contentHash']) != (record['assetId'], entry['sourceId'], entry['contentHash']):
                item['issues'].append('observation-mismatch')
            if record['page'] not in hashes:
                item['issues'].append('page-missing-or-unavailable')
            elif 'sha256:' + hashes[record['page']] != entry['pageHash']:
                item['issues'].append('page-hash-mismatch')
            baselines.append(item)
    result = {'schema': 'okf-evidence-trace-v1',
              'scope': 'recorded relationships and current page context; not factual verification',
              'claim': {k: selected[k] for k in ('id', 'statement', 'evidenceState')},
              'relationCounts': {k: len(selected[k]) for k in ('support', 'contradictions')},
              'evidence': evidence, 'observations': observation_rows[:limit],
              'reconciliations': baselines[:limit], 'passages': passages[:limit],
              'truncated': {k: len(v) > limit for k, v in [('observations', observation_rows), ('reconciliations', baselines), ('passages', passages)]}}
    if policy_omitted:
        result['policyOmitted'] = True
    result['truncated']['evidence'] = any(count > limit for count in result['relationCounts'].values())
    result['claim']['recordHash'] = 'sha256:' + hashlib.sha256(json.dumps(selected, ensure_ascii=False, allow_nan=False, sort_keys=True, separators=(',', ':')).encode('utf-8')).hexdigest()
    if 'uncertainty' in selected:
        result['claim']['uncertainty'] = selected['uncertainty']
    if len(json.dumps(result, ensure_ascii=True)) > MAX_RESULT_BYTES:
        raise ValueError('trace output size limit exceeded')
    return result
