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
initialize Git. After installing and enabling Obsidian Git, preview
integration settings with the same command plus `--configure`; review its
selected differences before applying with its own hash. Configuration selects
the vault and adds ignore rules; it seeds only a missing Obsidian Git profile.
It never authorizes agent commits. See the package doc `docs/setup.md` and
[Git setup](git-setup.md).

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

