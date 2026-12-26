# Reviewed frontmatter autofix

The CLI-only `okf-upgrade` planner can propose a conservative frontmatter
correction independently of a version migration. It is separate from maintenance
reports and never runs on sync, finalize, or a read-only report. No facts are
inferred and no unknown fields are removed.

```sh
obsidian-second-brain okf-upgrade --vault "$V" --to 0.3 --plan --steps legacy-updated
obsidian-second-brain okf-upgrade --vault "$V" --to 0.3 --steps legacy-updated --apply --confirm <planHash>
obsidian-second-brain okf-upgrade --vault "$V" --to 0.3 --recover --confirm <planHash>
```

Review every before/after line and manual finding before applying. The opt-in
step renames a literal top-level `updated` key to `last_updated`, preserving
its value, quoting, comments, other fields and body. If `last_updated` exists,
even with the same value, the page is listed for manual resolution. Unsafe or
unparseable YAML and edits that fail validation are not rewritten. Pages without
concept frontmatter are outside the upgrade scan. The default migration steps
are unchanged; selecting additional steps opts into those edits too.

The preview writes nothing; apply recomputes and binds the plan to source bytes,
options and configuration and refuses a stale confirmation. Apply uses the
existing `okf-upgrade` batch and may update navigation, the log, and retrieval
state during finalization. If interrupted after journaling, use the recovery
command and the same reviewed hash; recovery checks for conflicting changes.
See [the upgrade guide](setup.md#upgrade-a-vault-to-okf-v03-okf-upgrade) for
the batch's operational details and limitations.
