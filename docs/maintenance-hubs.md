# Hub freshness advisories

`scripts/maintenance_hubs.py` provides a pure `findings(pages)` iterator. The caller supplies a snapshot mapping vault-relative `wiki/...md` paths to records with `text`, `body`, `meta`, sorted unique resolved `links`, and a `missing` unresolved-local-link count. The check reads no files and changes neither the snapshot nor the wiki. It examines authored pages whose metadata `type` is exactly `hub` or `index`. Generated `index.md` files are excluded, case-insensitively, at every directory level. In the maintenance report a [verified generated index](maintenance.md#links-to-generated-indexes) is in neither `links` nor `missing`, so linking it is not a missing reference and is not freshness evidence.

Each finding contains exactly `page`, `type` (`hub`), `severity`, `code` and `message`. Messages are bounded and contain no page content or linked paths. Findings are advisory, not proof of stale content or a request to edit anything:

- `hub-potentially-stale` (info): at least one linked page has a later update day than the hub. Review whether the hub actually needs a change.
- `hub-date-unavailable` (info): the hub or a present linked page lacks a valid update date, so the comparison is incomplete. A known later linked date can still produce a stale advisory.
- `hub-missing-references` (warning): unresolved links were reported, or a resolved target is absent from the supplied snapshot. Review the links; absent targets are not treated as evidence of freshness.

Dates use `last_updated`, or legacy `updated` only when `last_updated` is absent. Accepted values are date/datetime objects and ISO dates or timestamps; comparisons use the written calendar day without timezone conversion, so same-day timestamps are not ordered. Invalid values are unknown, not old. Self-links are ignored for comparison. No date advisory is emitted when no linked targets are present. Results are ordered by hub path and then by check; no clock or file modification time is used.
