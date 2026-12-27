# Review-volume evaluation set

A small labelled wiki for judging whether a bounded, ranked or scoped review proposal list still shows the pairs a maintainer would want to see.

## Provenance and limits

The labels are agent-authored judgments of review usefulness, made from the page texts alone without seeing the implementation, its tests or its documentation, and without running it. They are not human-validated and not representative of real wikis. The wiki is fully synthetic: the four projects (Tidewren, Papercairn, Copperloom, Mossbell) are fictional, and it is small and tidy compared with a real vault. Treat results as a regression signal, not as precision or recall on real data.

## Files

- `pages.json` maps a vault-relative path (`wiki/...`) to the full page text. It has 69 pages: 4 project hubs, 37 concept pages (including 3 cross-project ones), 5 decisions, 9 session notes, 4 archived pages and 10 source notes.
- `labels.json` is a list of `{"pages": [a, b], "kind", "label", "why"}`. `pages` is sorted; a pair appears at most once per kind.

## Label meaning

- `useful`: a maintainer would be glad to be shown this pair for this reason.
- `ambiguous`: reasonable either way. Score it as neither a hit nor a false positive.
- Any pair and kind not listed is not useful.

For `relationship`, useful means the pages clearly should link to each other and neither links the other, in the body or in frontmatter. For `outdated`, one page's content is superseded by the other; pairs that already say so through `superseded_by` are included.

Two rules add many ambiguous relationship entries, so that proposing a link is not penalised where another finding matters more:

- an unlinked pair that is a useful duplicate, contradiction or outdated finding (also some ambiguous ones);
- a pairing with the redundant copy of a duplicated page whose counterpart would be, or could be, linked.

## Tempting pairs that are not useful

Paths are relative to `wiki/`.

| Pair | Kind it might attract | Why it is not useful |
| --- | --- | --- |
| `sessions/2026-03-16-copperloom-capacity.md` + `sessions/2026-03-18-copperloom-oncall-handover.md` | relationship | Same project and week, different events. |
| `sessions/2025-03-03-copperloom-first-workers.md` + `sessions/2025-03-12-mossbell-pilot-house.md` | relationship | Both are early onboarding notes from one month, in unrelated projects. |
| `projects/copperloom.md` + `archive/copperloom-dispatch-polling.md` | relationship | A hub should not send readers to a replaced design. |
| `projects/mossbell.md` + `archive/mossbell-gateway-v1.md` | relationship | A hub and a retired design. |
| `projects/tidewren.md` + `archive/tidewren-form-migration-manual.md` | relationship | A hub and an obsolete procedure. |
| `projects/tidewren.md` + `projects/copperloom.md` | relationship, duplicate | Same hub template, unrelated projects. |
| `concepts/tidewren-sync.md` + `concepts/copperloom-retry-policy.md` | duplicate, contradiction, relationship | Both describe increasing retry delays with different numbers for different systems. |
| `concepts/tidewren-photo-upload.md` + `concepts/mossbell-firmware-updates.md` | duplicate, relationship | Shared chunk and checksum vocabulary only. |
| `concepts/papercairn-build-cache.md` + `concepts/tidewren-offline-storage.md` | relationship, contradiction | Both discard stored data under limits, for unrelated purposes. |
| `concepts/copperloom-dead-letters.md` + `concepts/mossbell-ingest-gateway.md` | relationship | Both set bad input aside, in unrelated systems. |
| `concepts/copperloom-backpressure.md` + `sources/copperloom-load-test-report.md` | contradiction | The report says the ceiling was raised for the test. The relationship is useful. |
| `concepts/mossbell-data-retention.md` + `concepts/tidewren-offline-storage.md` | contradiction, relationship | Different retention periods for different data. |
| `concepts/mossbell-data-retention.md` + `concepts/copperloom-dead-letters.md` | contradiction, relationship | Both delete after a fixed period. |
| `concepts/mossbell-sensor-calibration.md` + `concepts/tidewren-gps-accuracy.md` | relationship | Both are about measurement accuracy, of different instruments. |
| `sources/papercairn-build-timing-report.md` + `sources/copperloom-load-test-report.md` | duplicate, relationship | Both are performance measurement reports. |
| `sources/papercairn-build-timing-report.md` + `concepts/papercairn-full-rebuild.md` | contradiction | "About eleven minutes" agrees with a measured 10 min 30 s. |
| `sources/mossbell-probe-datasheet-summary.md` + `sources/mossbell-battery-measurements.md` | duplicate, contradiction | Tables of electrical figures about different things. |
| `concepts/tidewren-auth.md` + `concepts/papercairn-ci-setup.md` | relationship | Both mention tokens and secrets. |
| `concepts/tidewren-auth.md` + `concepts/copperloom-job-leases.md` | contradiction, relationship | Both describe expiry and renewal of different things. |
| `concepts/papercairn-preview-builds.md` + `concepts/papercairn-search-index.md` | relationship | "Do not index" concerns outside crawlers, not the site's search box. |
| `concepts/tidewren-offline-storage.md` + `concepts/tidewren-form-schema.md` | relationship | Database migration and form migration are different mechanisms. |

## Expected lint findings

Written out to a vault without generated indexes, `skills/wiki/scripts/okf_mw/lint.py` reports 15 orphan pages and nothing else: the 4 hubs, the 9 session notes, `concepts/safe-retries-with-request-tokens.md` and `concepts/utc-timestamps.md`. These are intentional. All relative links, wikilinks and path fields resolve.
