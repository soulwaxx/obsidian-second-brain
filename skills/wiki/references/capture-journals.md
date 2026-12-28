# Capture journal evidence

Identity reuse also checks the retained, validated lifecycle batch journals under
`.vault-meta/lifecycle/batches/` (the vault's external state directory for
`sync.owner` `external` or `none`): known unfinished captures must be recovered or
rolled back through their original batch, and completed captures with missing or
drifted postimages are not recreated. These journals are read-only evidence and
are not created by preview/no-op or removed/migrated by capture. Exact identity
replay and shared reuse rely on retained valid journals; if a journal is deleted
entirely, its former identity cannot be inferred from history alone and the
remaining record/payload is treated as unverified rather than replay authority.
Missing, corrupt, or unsafe journal history cannot authorize capture reuse.

The `changed` submission status and its earlier content hashes come only from
records with intact files and completed publication in this history. It records
which bytes were captured, not when a file was seen; use source observations
for that.
