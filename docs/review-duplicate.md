# Duplicate passage hints

The duplicate scorer is an offline, advisory component for the explicitly
requested CLI review workflow. It does not assert that passages are equivalent
or authorize edits; inspect both current evidence references before deciding.
It does not read or write vaults, contact services, or use metadata or links.

`scripts/review_duplicate.py` exposes `suggest(left, right)`: each argument is a
review passage dict with `page` and `text` (the shared passage contract also
carries `readRef`, `metadata`, and `links`). It returns a fixed short reason or
`None` and does not mutate its inputs. The caller constructs candidates and
retains both evidence references.

The heuristic requires distinct pages, at least 12 words and six distinct
substantive words, matching ordered words apart from articles, matching numeric
expressions, and limited repetition. It abstains on recognized negation,
common boilerplate, markup examples, comparison operators, and passages over
4,000 characters. These are lexical safeguards, not semantic analysis:
false positives and missed duplicates remain possible, including boilerplate
not recognized by the fixed list. It deliberately misses paraphrases, short
passages, and even identical negative statements. No suggestion is evidence of
truth or permission to write a wiki page.
