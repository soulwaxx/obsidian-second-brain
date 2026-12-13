# CI/CD maintenance

## Merge checks and automatic releases

GitHub's main ruleset must require **CI passed** and **PR title passed**, keep
branches up to date, and allow squash merges. Set the squash title default to
**PR_TITLE**. Retain existing deletion/force-push protections and deliberately
review any bypass permissions separately. Roll out the workflow changes through
a PR that runs the new CI and metadata workflows before merging; the new title
check will not appear on branches that still use the old workflow files.

- `CI` runs the full macOS/Linux source, release, packed-runtime, and isolated
  install checks on ready PRs and their code changes. Run tests locally while a
  PR is a draft: the matrix starts when the PR is marked ready, and converting
  it back to draft cancels an older run. The cheap required gate stays red when
  the matrix is skipped; a draft produces no release evidence. Merge-group and
  manual diagnostic runs still execute the matrix. After installing the agent
  CLIs, CI requires the real Pi
  SDK runtime contract to pass; missing runtime discovery fails rather than
  silently skipping. It does not repeat the full matrix after a merge.
- `PR metadata` validates Conventional Commit titles. Title/body edits run only
  this inexpensive workflow, without cancelling or restarting the code checks.
  Titles must not contain CI or release skip markers anywhere in the title, in
  any letter case. The title gate also refuses GitHub's CI skip aliases and the
  release analyzer's reversed word order and variants with extra whitespace.
- After both OS jobs pass, PR CI records its repository, run/attempt, PR head,
  base, tested commit, and Git tree in `verified-source-<attempt>`.
- On a main push, `Release` requires a merged PR with successful latest PR CI.
  Its recorded tree must match the merged tree and its base must match the
  main commit's parent. Direct pushes, unverified bypasses, and non-squash
  commits cannot publish. Missing/expired evidence fails closed.
- The privileged publishing job checks out that verified SHA, installs locked
  tooling, and prepares the actual release version. Before creating the tag,
  it checks version agreement, plugin validation, fresh npm installation,
  plugin upgrades, legacy-source migration, and destination protection.
- npm trusted publishing uses OIDC with provenance. There is no `NPM_TOKEN`
  dependency, main-branch release commit, approval environment, or manual
  client-verification gate. Confirm npm's trusted publisher authorizes
  `soulwaxx/obsidian-second-brain` and `release.yml`, permits direct `npm publish`,
  and has **Allow npm dist-tag** enabled before rollout. Dist-tag permission is
  independent of publish permission and is required when recovery promotes
  `latest`; see [npm trusted publishing](https://docs.npmjs.com/trusted-publishers/).
  An unused
  old token should be revoked by its owner after confirming OIDC publication.

The GitHub marketplace fetches the plugin from npm `latest`; its entry has no
version pin. Only the npm package and its embedded plugin manifest need version
synchronization. Git source manifests can retain their development version:
Claude no longer installs those files through the hosted catalog.

The current proof format certifies ordinary squash-merged PRs, not a multi-PR
merge queue. Keep merge-queue enforcement disabled unless proof verification is
extended for that topology. The `merge_group` trigger remains available for
pre-merge testing, but does not authorize publication by itself.

Evidence is retained for 30 days. Rerun stale PR checks before merging. Normal
release concurrency coalesces pending updates and does not cancel an active
publish; a superseded main update is refused, and the newest verified update
can release all accumulated commits. There is no guarantee of a separate npm
version for every rapidly merged PR.

## Release version policy

Squash titles drive version selection. Breaking changes release a major version,
including breaking changes of normally non-releasing types; `feat` releases a
minor version. Non-breaking `ci`, `test`, `build`, `chore`, and `style` changes
alone do not release. `fix`, `docs`, `refactor`, `perf`, `revert`, and other
non-breaking types release a patch. When changes accumulate, the highest
applicable release type wins; non-releasing commits do not prevent a release
for other commits.

## Complete GitHub release descriptions

The GitHub Release description is the changelog; there is no repository
`CHANGELOG.md` or changelog/release commit. Conventional Commit notes still
supply the versioned summary. A second package-owned notes generator appends
the full descriptions of associated squash-merged PRs in the release range,
including coalesced updates. This does not depend on the squash commit retaining
the original commit list or PR body.

Write PR descriptions for publication: include every delivered feature and fix,
compatibility/safety changes, verification, and applicable limitations. These
public descriptions are copied verbatim into releases; do not include personal
vault contents, machine-specific private paths, credentials, or private review
artifacts. The release fails closed if the verified source PR is missing or has
an empty description, or metadata cannot be fetched. A nonempty description is
not an automated proof of completeness: the author and reviewer must check its
coverage. Older PRs without descriptions retain only ordinary summary coverage;
no historical details are fabricated.

Descriptions are mutable GitHub metadata, not extra CI evidence or proof of
factual truth. The existing exact-tree/base verifier remains the publishing
authority. Description-only edits do not rerun the code matrix. Publishing needs
read access to PR metadata in addition to its existing release/OIDC permissions.

## Recover a partial publication

semantic-release creates its tag before publishing, so a registry/API failure
can leave a tag with missing npm or GitHub outputs. Normal publishing detects
an incomplete latest tag and requires recovery rather than silently skipping it.

npm can acknowledge a successful publish before its registry metadata becomes
visible. Post-publication verification checks every ten seconds for up to fifteen
minutes of propagation, while still refusing source mismatches and auth/network
errors immediately. The release job allows thirty minutes to accommodate this
wait and the surrounding publication steps. A visibility timeout does not prove
publication is missing: check the exact npm version, its `gitHead`, and the
GitHub Release first. If both outputs are complete, rerun the failed job; there
is nothing to republish.

Run the **Release** workflow on **main**, providing its existing stable tag:

```sh
gh workflow run release.yml --ref main -f tag=vX.Y.Z
```

Replace `vX.Y.Z` with the exact existing tag. Recovery verifies the tagged source
against the same PR evidence, then checks out that source. The workflow preserves
trusted orchestration from its current main commit separately before the tagged
checkout, verifies those locked tools in the preserved directory, and runs the
current recovery implementation with artifact operations rooted in the exact
verified tag. Pre-relocation tags therefore do not need the newer tooling paths
or silently fall back to an older notes-less recovery implementation. It:

1. Refuses an existing npm version whose `gitHead` does not match the tag.
2. Rebuilds and smoke-tests only if npm publication is missing.
3. Creates a GitHub Release only if missing, combining summary notes with the
   same full PR descriptions. It preflights details before missing-output writes
   and binds the range to the tagged source and its preceding stable ancestor
   tag, not later main changes. A first release has no preceding comparison.
4. Preserves existing outputs and never downgrades GitHub's Latest release or
   npm `latest`. Before creating a missing GitHub Release, recovery reads the
   current `/releases/latest` stable release and explicitly sets `make_latest`
   to `false` unless the recovered version is newer (or no stable release
   exists). Prereleases do not become Latest.

A missing npm package is initially published under `recovered`; npm `latest` is
advanced only when appropriate. A repeat run with complete outputs is read-only.
Authentication/network failures are not interpreted as missing outputs.

This automated recovery requires retained PR evidence and the new release
scripts in the tagged source. Legacy tags or evidence older than 30 days need
an independently reviewed recovery plan; do not bypass the verifier, delete a
published tag, or try to overwrite an npm version. Fix failures before a tag is
created by rerunning the automatic release, not tag recovery.

## Release tooling and security policy

All release tooling lives in `.github/release-tools/`: version synchronization,
source verification, prepared-artifact checks, description generation, and
partial-publication recovery. `scripts/` is reserved for vault/package runtime
tools. Release dependencies use a committed lockfile in the tooling directory,
separate from the dependency-free shipped package. Both PR CI and
publishing run:

```sh
npm ci --prefix .github/release-tools --ignore-scripts --no-fund
node .github/release-tools/check.mjs
npm audit --prefix .github/release-tools --audit-level=critical
```

The tool check loads the actual semantic-release plugins, tests version
selection and release notes, and exercises npm preparation against disposable
manifests without publishing. Dependency lifecycle scripts are disabled during
installation; the owned package's version hook still runs during preparation.

CI and release use the same pinned npm 12 CLI (`NPM_VERSION` in both workflows). The latest compatible
`@semantic-release/npm` plugin (14.0.0-beta.2, pulled in by semantic-release 26)
requires npm 12 and keeps its own locked 12.2.3 copy; do not force an incompatible
major override to hide audit findings.
Release metadata and dist-tag reads normalize npm 11's object output and npm 12's
single-result arrays, rejecting empty or ambiguous arrays before publication or
latest-tag decisions. Exact version/source checks and explicit-404-only missing
output handling remain unchanged. Archive-result parsing accepts both
npm 11's array output and npm 12's package-name-keyed output; release, packed-runtime,
and isolated plugin-install checks all use the same tested parser. The disposable
loopback registry fixture explicitly permits its tarball downloads for npm 12;
`allow-remote=root` still fails because npm pack treats its second fetch as non-root.
The fixture's temporary environment/npmrc uses `allow-remote=all`, with all tarball
URLs supplied by the loopback server. This permission never changes user settings
or the workflow's script allow-list; revisit it when npm pack propagates root status.
Agent CLI installation uses
`--strict-allow-scripts` with a command-scoped allow-list for Claude Code's
native-binary placement, `@google/genai`'s no-op preinstall, and `protobufjs`'s
version-scheme check. New dependency install scripts fail the job until reviewed;
do not replace the allow-list with blanket approval. The pinned Pi package no
longer requires the previous `esbuild` postinstall. A transitive
`node-domexception` deprecation can still appear during CLI installation; keep
it visible until the upstream dependency is replaced.

CI tests Node 26 with both Python 3.14 (the supported minimum) and Python 3.15
on macOS and Linux. Release uses the newest Python version in that tested matrix.
The workflow guards preserve minimum-version coverage and require the release
runtime to match the newest matrix entry, rather than rejecting every Python
upgrade. Renovate preserves the 3.14 minimum entry while updating newer runtimes.
Setup checks for the latest matching patch rather than using an older
runner-cached version. This can add a download to the job. Release also disables
pip's version-update notice, matching PR CI.

**Deferred high-severity gate (owner-approved):** print the full audit report
and retain the critical threshold while the upstream npm bundle remains
vulnerable. High/moderate findings remain visible and unresolved; a passing gate
is not a vulnerability-free claim. Authentication or audit-service failures
still fail the job. Do not run `npm audit fix --force` just to make the report
green.

The shipped package has no npm runtime dependencies or bundled dependencies;
release tooling is excluded from the npm artifact. The locked release toolset
keeps `handlebars` at 4.7.10 to resolve its earlier critical advisories. The
compatible `undici` copies now use 6.29.1 under `@actions/http-client` and 7.30.1
under `@semantic-release/github`, addressing the current TLS-validation,
redirect-disclosure, and denial-of-service advisories without major upgrades.

With semantic-release 26 (locked npm 12.2.3), the installed release-tool tree
reports **18 moderate and no high affected package entries**, including
dependent packages (PR CI audit, 2026-11-28). npm 12.2.3 bundles the patched
`undici` 6.29.1 and `ip-address` 10.7.5, which cleared the earlier high
[TLS certificate-validation bypass](https://github.com/advisories/GHSA-2m5v-pch6-74hx)
and moderate [IPv6 zone parsing](https://github.com/advisories/GHSA-rxp7-6hxx-x8q5)
findings of npm 11.21.1. The remaining advisory-bearing copies are bundled
inside npm 12.2.3:

- `glob` 13.0.6: moderate,
  [cancellation bypass permitting post-timeout filesystem traversal](https://github.com/advisories/GHSA-3g3m-2fjr-6pw4).
- `minimatch` 10.2.5: moderate,
  [denial of service via globparts amplification](https://github.com/advisories/GHSA-g3hv-75wg-m249).
  The patched release is 11.0.1 or newer.

These bundled copies cannot be replaced by an ordinary transitive update or
root npm override; adopting a newer CLI is not a remediation unless its bundle
ships patched copies.
An `npm audit` suggestion that a fix is available is not proof that `npm ci`
installs a repaired bundle. Updating the global CLI alone
also does not update the locked release tool's npm.

The earlier [`braces` advisory GHSA-vfj7-8cjw-p6xm](https://github.com/advisories/GHSA-vfj7-8cjw-p6xm)
was withdrawn upstream on 2026-10-23 and is no longer an active audit finding;
no local advisory suppression is used.

Revisit the threshold when an upstream npm release ships patched bundled
copies. Update the publishing CLI and locked npm together, verify the actual
installed tree with `npm ci`, and require both the release-plugin check and
`npm audit --prefix .github/release-tools --audit-level=high` to pass before
switching all three audit invocations (PR CI, publishing, and recovery) to high.
Do not suppress findings, adopt unreviewed forks, patch installed files ad hoc,
or declare the remaining issues harmless. Renovate maintains direct tool pins
and the lockfile through reviewed PRs. The preset remains below v10 until the
changelog writer is compatible.

Renovate regenerates the release-tool lockfile with npm 11 (`constraints.npm`
is `<12` in `.github/renovate.json`). npm 12 refuses the registry tarball of
any package that declares `bundleDependencies`, such as `npm` itself, while
resolving a new tree ([npm/cli#9800](https://github.com/npm/cli/issues/9800)),
so Renovate opened PR #84 with an updated `package.json` and a stale lockfile.
Installing a committed lockfile with `npm ci` under npm 12 is unaffected.
CI reports such drift: `npm run test:release` runs before `npm ci` and names
the regeneration command. Remove the constraint once npm 12 resolves those
tarballs again.

## Local real-vault check

`tests/real-vault-check.sh` validates a package revision against the owner's
real vault. It is local-only: CI, the npm scripts and the published package
(`files` in `package.json`) do not include or run it. Run it on `main` and on
each PR branch, then compare the two summaries:

```sh
bash tests/real-vault-check.sh --vault "$VAULT" --summary-out "$TMPDIR/main.json"   # on main
bash tests/real-vault-check.sh --vault "$VAULT" --summary-out "$TMPDIR/pr.json" \
  --compare "$TMPDIR/main.json"                                                      # on the branch
```

The vault path comes only from `--vault` or `REAL_VAULT_PATH`. `--queries-file`
(one query per line, kept outside the repository) fixes the search queries;
otherwise they derive from the first sorted pages' titles. `PYTHON` selects the
interpreter (PyYAML and markdown-it-py required; the hook checks need `jq`).
The default summary goes under `${TMPDIR:-/tmp}`, never into the repository or
the vault. Use the same queries file for both runs; `--compare` warns when the
query sets differ.

Guarantees:

- **The vault is only read.** A content snapshot (relative path, kind, SHA-256,
  mode; `.vault-meta/` included) is taken before the run, after the read-only
  phase and at the end. Any difference fails the run and lists the changed
  relative paths on stderr only. The root `.git/` internals and
  `.obsidian/workspace*.json` (rewritten by the Obsidian app) are excluded, so
  close Obsidian or pause Obsidian Git during the run.
- **Your settings are not used.** A temporary `OBSIDIAN_AGENT_CONFIG` names the
  vault; `~/.config/obsidian-second-brain/properties.json` is never read or
  written.
- **Read-only phase:** CLI `doctor`, `search` per query, `outline` and `read` of
  the first sorted pages, the link lint, and the auto-recall hook with a
  synthetic prompt. It never builds the index, syncs or writes. `source-check`
  is skipped because it needs owner-specific `--root-id` and `--source-root`.
- **Write phase on a clone only:** an APFS clone (`cp -c`, plain copy with a
  warning elsewhere) of the whole vault including `.git` and `.vault-meta`
  in a temporary directory that a trap removes. Existing batch journals are
  bound to the original vault and config; the script moves them out of the
  clone only if source doctor reports no unfinished or unreadable batches.
  The original journals are never moved or rewritten. It exercises the hook-guarded
  write path (prewrite, postwrite, finalize, denied `wiki/index.md`), a batch
  inspect, apply and recover of one new page, an index rebuild, then doctor and
  lint. The script runs no Git write command.
- **The summary holds no content.** The JSON has counts, pass/fail/skip per
  check, error codes, timings, and SHA-256 digests (queries, result path lists,
  read text), never page text, titles or paths, so it can go into a PR
  description. Terminal output can include vault paths; do not paste it.

The exit status is non-zero when a check fails or the vault changed.
`--compare` prints per-check status, error-code and result-hash changes and
timing ratios of 1.5x or more against the baseline.

## Renovate credentials

The scheduled self-hosted workflow needs `RENOVATE_TOKEN` with access to this
repository and permission to update workflow files and open PRs. A dedicated
identity lets its PRs trigger CI; the ordinary `GITHUB_TOKEN` is not a drop-in
replacement. The workflow owns the weekly schedule; the repository config has
no second time window that could block branch creation when GitHub starts a
scheduled run late. Manual workflow runs can also create update branches.

Keep credentials out of the repository. Major updates and all merges remain
reviewed. Inspect the workflow log after token configuration to confirm
repository discovery and authorization; a stored secret alone is not proof of
a working maintenance loop.

### Prepared artifact boundary (not wired yet)

`.github/release-tools/prepared-artifact.mjs` provides `prepareArtifact` and
`verifyArtifact` for a future split release workflow. Preparation requires a
clean verified checkout, an independently selected stable version and source
SHA; it versions the checkout, embeds the verified `gitHead`, packs once,
records the archive SHA-256, and gives that archive to the Claude install smoke.
Verification compares the manifest against independent job outputs and checks
the archive digest, both embedded versions, and the embedded source SHA. These helpers do not themselves establish trusted job
outputs or prove that a source SHA describes the archive: that binding depends
on the trusted preparation job and artifact transfer.

The current release workflow is unchanged and **does not yet use this
boundary**. The read-only `release-plan.mjs` helper selects the version and
notes using the locked plugins without running semantic-release dry-run. An
empty plan is not a release. Follow-up wiring must transfer the manifest and archive with
source/version/digest as separate job outputs, recheck stale main in the
publishing job, and publish the verified archive rather than repacking. It must
also preserve semantic-release notes/tag/GitHub metadata, recovery of tagged
sources and npm provenance. Publishing a tarball does not infer `gitHead`
from a checkout; recovery on a manual dispatch can also have different
package-source and signed workflow SHAs. npm 12.2.3 can manage dist-tags via
OIDC only when the package's trusted publisher grants **Allow npm dist-tag**
as well as direct publish. Confirm those grants before wiring recovery cleanup;
do not remove a pre-existing, unrelated `recovered` tag. Until the split is
wired, the release job still has OIDC while installing and testing agent CLIs.

The OIDC permission is job-wide, not scoped to the final publish step. Both
push and dispatch currently install npm and the agent CLIs, including their
allowed lifecycle scripts, and run Python/system prerequisites in that job.
Push also installs and executes semantic-release dependencies and runs package
versioning and smoke checks there. Dispatch installs trusted recovery tools and
runs the tagged package's versioning and smoke checks when npm is missing; its
recovery orchestration also performs npm publication, dist-tag changes, and
GitHub release creation there. These are existing privileged paths, not a
completed privilege separation.
