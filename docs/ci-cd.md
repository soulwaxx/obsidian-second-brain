# CI/CD maintenance

## Merge checks and automatic releases

GitHub's main ruleset must require **CI passed** and **PR title passed**, keep
branches up to date, and allow squash merges. Set the squash title default to
**PR_TITLE**. Retain existing deletion/force-push protections and deliberately
review any bypass permissions separately. Roll out the workflow changes through
a PR that runs the new CI and metadata workflows before merging; the new title
check will not appear on branches that still use the old workflow files.

- `CI` runs the full source, release, packed-runtime, and isolated install
  checks on Linux and macOS, with Python 3.14, on ready PRs and their code changes. Run tests locally while a
  PR is a draft: the matrix starts when the PR is marked ready, and converting
  it back to draft cancels an older run. The cheap required gate stays red when
  the matrix is skipped; a draft produces no release evidence. Merge groups and
  manual runs use the same matrix. Manual runs have a separate
  `Manual platform checks` gate and concurrency group. They cannot provide PR evidence or cancel PR CI. After installing the agent
  CLIs, CI requires the real Pi
  SDK runtime contract to pass; missing runtime discovery fails rather than
  silently skipping. It does not repeat the full matrix after a merge.
- Each platform runs in two shards.
  `tests/run-shard.mjs` splits the `test` script of `package.json`, plus the
  packed-runtime checks, so that every entry runs in exactly one shard;
  `tests/test_release_workflows.py` verifies this. Add a test to the `test`
  script and it is sharded automatically. After a shard passes, the test step
  prints the time per entry. The Linux shards run in parallel. The macOS shards run one after the
  other: GitHub cancels a job that waits 15 minutes for a runner, and on
  2026-12-28 it granted only one macOS runner at a time.
- `PR metadata` validates Conventional Commit titles. Title/body edits run only
  this inexpensive workflow, without cancelling or restarting the code checks.
  Titles must not contain CI or release skip markers anywhere in the title, in
  any letter case. The title gate also refuses GitHub's CI skip aliases and the
  release analyzer's reversed word order and variants with extra whitespace.
- After every Linux and macOS job passes, PR CI records its repository, run/attempt, PR head,
  base, tested commit, and Git tree in `verified-source-<attempt>`.
- On a main push, `Release` requires a merged PR with successful latest PR CI.
  Its recorded tree must match the merged tree and its base must match the
  main commit's parent. Direct pushes, unverified bypasses, and non-squash
  commits cannot publish. Missing/expired evidence fails closed.
- With read-only permissions, `prepare` plans the stable version, installs
  locked tools, embeds the verified `gitHead`, and packs once. Claude plugin
  validation and the isolated install/upgrade smoke run before any tag exists
  and test the exact archive that will be published. A no-release plan starts
  no write-enabled job.
- `reserve_tag` has GitHub contents write but no npm OIDC. It refuses a
  superseded main update and never moves a tag. `publish` alone has OIDC; it
  uses the immutable artifact ID and checks the independent SHA-256, versions,
  source and package identity before publishing the archive with scripts
  disabled. It installs no release dependencies or Python packages and never
  runs candidate source code. `github_release` creates the GitHub Release only
  after the registry's canonical tarball passes verification.
- npm trusted publishing uses OIDC with provenance. There is no `NPM_TOKEN`
  dependency, main-branch release commit, approval environment, or manual
  client-verification gate. Confirm npm's trusted publisher authorizes
  `soulwaxx/obsidian-second-brain` and `release.yml`, permits direct `npm publish`,
  and has **Allow npm dist-tag** enabled before rollout. Dist-tag permission is
  independent of publish permission and is required when recovery promotes
  `latest` or removes its temporary tag; see
  [npm trusted publishing](https://docs.npmjs.com/trusted-publishers/).
  The owner can revoke an unused old token after confirming OIDC publication.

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
authority. Description-only edits do not rerun the code matrix. Preparation
needs read access to PR metadata; the OIDC publishing job does not.

## Recover a partial publication

The workflow reserves the verified tag before publishing, so a registry/API
failure can leave a tag with missing npm or GitHub outputs. Normal preparation
detects an incomplete latest tag and requires recovery rather than silently
skipping it.

npm can make version metadata visible before serving the tarball. Publication
checks both with up to 90 ten-second waits, plus request time; the publishing
job is capped at thirty minutes. Source mismatches, integrity failures, auth
and unrelated network errors stop immediately. A
visibility timeout is not proof of missing publication. Check exact version,
`gitHead`, canonical tarball and GitHub Release before dispatching recovery.
Never overwrite an existing version.

Run the **Release** workflow on **main**, providing its existing stable tag:

```sh
gh workflow run release.yml --ref main -f tag=vX.Y.Z
```

Replace `vX.Y.Z` with the exact existing tag. Recovery requires the same
verified PR evidence. The read-only job checks out current orchestration and
the verified historical source separately; only the current orchestrator and
smoke harness drive recovery. If the GitHub Release is missing, it derives
notes from the tagged source range, not from later main updates.

- When npm is absent, prepare and test a fresh archive from the verified tag;
  this proves those bytes, not identity to an unavailable historical archive.
  npm provenance describes the dispatch workflow's SHA; the embedded and
  registry `gitHead` describe the historical package source.
- When npm already exists, refuse a mismatched `gitHead` and verify the
  canonical archive against registry integrity without rebuilding or republishing.
- Publish a missing version under the recovery-owned `recovered-vX.Y.Z` tag
  first, advance `latest` only if appropriate, then remove that temporary tag
  only while it points to this exact version. A retry completes interrupted tag
  cleanup without republishing. The old shared `recovered` tag is not owned by
  this workflow and requires separate cleanup approval.
- Leave existing GitHub Releases untouched. Create a missing Release only after
  npm verification, and never move GitHub Latest backwards.

If the exact source's PR evidence expired or the current smoke harness cannot
verify the historical package, use an independently reviewed recovery plan.
Do not bypass the verifier, delete a published tag, or republish a version.
If a normal run fails before reserving a tag, rerun it rather than dispatching
tag recovery.

## Release tooling and security policy

All release tooling lives in `.github/release-tools/`: version synchronization,
source verification, prepared-artifact checks, description generation, and
partial-publication recovery. `scripts/` is reserved for vault/package runtime
tools. Release dependencies use a committed lockfile in the tooling directory,
separate from the dependency-free shipped package. PR CI and the read-only
release preparation job run:

```sh
npm ci --prefix .github/release-tools --ignore-scripts --no-fund
node .github/release-tools/check.mjs
npm audit --prefix .github/release-tools --audit-level=critical
```

The tool check loads the actual semantic-release plugins, tests version
selection and release notes, and exercises npm preparation against disposable
manifests without publishing. Dependency lifecycle scripts are disabled during
installation; the owned package's version hook still runs during preparation.

CI and release use the same pinned npm 12 CLI (`NPM_VERSION` in both workflows).
Update the publishing job's `NPM_CLI_SHA256` from the exact npm CLI tarball
when changing that pin; a mismatch fails before extracting or executing it.
The latest compatible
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

CI tests Node 26 with Python 3.14, the supported minimum, on Linux and macOS.
Release uses the same Python version. Python 3.15 is tested only by the local
container run below, so a failure that needs 3.15 can reach `main` if that run
is skipped.

Before marking a PR ready, run the [local checks](../README.md#verify-the-package)
and report the OS, versions, results and any untested checks in the PR.

### Test on the other platform

**Linux, on any host with Docker or Podman.** Run this before you push:

```sh
bash tests/container.sh          # Python 3.14, then 3.15
bash tests/container.sh 3.14     # one version
```

It copies tracked and new files into a container and runs the checks there as an
ordinary user. It never changes the checkout. Node, npm, agent CLI and minimum
Python versions come from the CI workflow; the newest Python version is set in
the script. `CONTAINER_ENGINE=podman` selects Podman.
The container uses the host's processor type, so on an Apple silicon Mac it
tests ARM Linux, while CI tests x86-64. It uses Debian instead of Ubuntu and
installs the agent CLIs before the tests, not after them. It leaves out the workflow lint and the
dependency audit, which stay in CI. A local pass is not release evidence:
publishing accepts only a successful PR run on GitHub.

**macOS, without a Mac.** macOS cannot run in a container: containers share the
Linux kernel, and Apple licenses macOS only for Apple hardware. Use the hosted
runners instead. Push the branch, then run:

```sh
gh workflow run test.yml --ref <branch>
gh run list --workflow test.yml --branch <branch> --event workflow_dispatch
gh run watch <run-id> --exit-status
```

This works before a PR exists or while it is a draft. Check that the run SHA is
your commit. A ready PR runs the same macOS jobs as a required check.

When GitHub has no free macOS runner, it cancels a job after 15 minutes in the
queue with "The job was not acquired by Runner of type hosted", and the gate
fails. No test ran and nothing is wrong with the change. Repeat only those jobs;
the passed ones keep their result:

```sh
gh run rerun <run-id> --failed
```

The merge waits until they pass. Do not bypass the check.

The workflow guards preserve minimum-version coverage and require the release
runtime to match the Python version that CI tested. Renovate keeps that 3.14
version. The newest Python version is `newest_python` in `tests/container.sh`;
raise it by hand.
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

The pinned GitHub Action appends `renovate-version` to its default
`ghcr.io/renovatebot/renovate` image name. The input includes both the version
and an OCI index digest; the regex manager captures both for reviewed version
and digest updates. When changing the action or image, verify the action still
uses that input and check the digest against the registry for the same tag.

Keep credentials out of the repository. Major updates and all merges remain
reviewed. Inspect the workflow log after token configuration to confirm
repository discovery and authorization; a stored secret alone is not proof of
a working maintenance loop.

## Experimental checks and performance audits

`npm test` and required CI cover shipped behavior (including opt-in features), safety, packaging and deterministic performance contracts, not experiment-only comparisons or benchmark runs. Run `npm run test:experiments` explicitly from the checkout for the retained offline experiment contracts, including the Wave 2 prototype, scale, retrieval-evaluation and knowledge-maintenance suites, secret-scan and semantic-cache throughput, and the 300-page lifecycle throughput check. The Pi-dependent experiment tests report their own runtime availability; install the Pi CLI/SDK to exercise their runtime paths. They are not release evidence. `npm run test:knowledge-maintenance-runtime` and `npm run test:knowledge-maintenance-live` remain available separately. No credentials or live model are required for these test commands.

For manual performance audits, use `python3 tests/bench_scale.py` (options, isolation and measurement limitations: `docs/bench-scale.md`); other `tests/bench_*.py` scripts and `scripts/benchmark-semantic-retrieval.py --json` provide their own offline comparisons. Select relevant benchmarks rather than treating synthetic quality as live model evidence. For performance-sensitive features, indexing, retrieval or storage changes, and experimental comparisons, run relevant benchmarks before and after on identical fixtures under comparable conditions. Report baseline and candidate revisions, reproduction command, environment, latency, memory, storage and retrieval-quality deltas as applicable; explain regressions, limitations and missing measurements. Never gate on machine-dependent timing or benchmark scores. When an experiment graduates, add its functional regressions to required CI in the same PR.
