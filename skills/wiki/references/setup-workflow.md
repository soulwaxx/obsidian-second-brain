# Setup Workflow

Vault setup is an explicit preview/apply workflow through the package CLI.
Run it with the active package's launcher (see
[Run the package CLI](focused-workflows.md#run-the-package-cli));
preview the scaffold and review its output and `planHash`:

```sh
obsidian-second-brain setup --vault /absolute/path/to/vault --json
```

Apply the reviewed scaffold with `--apply --confirm 'HASH_FROM_PREVIEW'`, using
the exact printed hash; never apply a hash the user has not reviewed. Results
also report doctor readiness and next safe actions; do not run them
implicitly. Setup preserves existing notes, indexes, and logs and does not
initialize Git. Preview integration settings with the same command plus
`--configure` and `--sync-owner <owner>`; a new config requires the flag (an
existing config keeps its stored owner). Review the selected differences before
applying with its own hash. With `obsidian-git` (the default owner), install and
enable Obsidian Git first; configuration then selects the vault and adds ignore
rules, and seeds only a missing Obsidian Git profile ([Git setup](git-setup.md)).
With `external` (another tool, such as a cloud drive, syncs the vault) or `none`
(local only), apply first runs a filesystem probe in the vault, then records a
state marker; package state lives outside the vault and no Git or Obsidian setup
is needed. The same preview with `--sync-owner obsidian-git` switches back; the
vault must be in a Git worktree outside a cloud-synced folder with Obsidian Git
enabled, and unfinished wiki work refuses the switch. Configuration never
authorizes agent commits. See the package doc `docs/setup.md`, sections "Choosing
a sync owner" and "Switching back to `obsidian-git`".

If an existing config has null or missing `vaultPath`, explicitly select the
intended vault; do not guess if ambiguous. A config pointing elsewhere is not
silently retargeted. If the lifecycle reports a config diagnostic, stop the
relevant wiki writes and use the approved repair workflow below; unrelated
coding work remains independent.

**Configuration repair is explicit and narrow.** When a lifecycle diagnostic
reports a malformed or stale integration config, stop wiki writes. Explain the
exact minimal change to the selected config, preserving unrelated fields, and
obtain explicit user approval for those actual changes before editing. That
approval permits editing only the selected integration config as an exception
to the wiki-only write boundary. Never reset the config, edit other settings,
or change plugin sync/push policy without separate direction. An identical repeated
diagnostic is the same pending proposal: do not restart the repair conversation
or ask for approval again. A changed diagnostic is a new proposal and requires
its own exact approval. Revalidate the effective config and vault boundary in
the same session before resuming wiki work. If the vault/config selection is
ambiguous, ask; do not guess.

**Removed 3.x keys are the exception.** When the diagnostic says
`features.autoCommit` or `features.toc` has been removed and names the command to
preview the removal, do not edit the config by hand. Run that preview, show the
user its changes, and apply it with `--apply --confirm <planHash>` only after
they approve. Setup refuses while wiki work is unfinished; a manual edit would
skip that check.
