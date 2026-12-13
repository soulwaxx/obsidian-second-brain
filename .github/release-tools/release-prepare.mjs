import assert from "node:assert/strict";
import { execFileSync } from "node:child_process";
import * as fs from "node:fs";
import * as path from "node:path";
import { verifyConditions } from "./release-artifact.mjs";
import { prepareArtifact } from "./prepared-artifact.mjs";
import { planRelease } from "./release-plan.mjs";
import { releaseDescriptions, releaseRange } from "./release-description.mjs";
import { assertNpmRelease, githubCommand, npmCommand, releaseVersion } from "./release-recovery.mjs";

const { SOURCE_SHA: source, RECOVERY_TAG: recoveryTag, ARTIFACT_DIR: outputDir,
  GITHUB_REPOSITORY: repository, GITHUB_OUTPUT: outputs } = process.env;
assert.match(source, /^[0-9a-f]{40}$/);
const cwd = process.cwd();
const git = (...args) => execFileSync("git", args, { encoding: "utf8" }).trim();
assert.equal(git("rev-parse", "HEAD"), source, "candidate checkout differs from the verified source");
const manifest = JSON.parse(fs.readFileSync("package.json", "utf8"));
assert.equal(manifest.name, "@soulwaxx/obsidian-second-brain");

let release;
let existing;
if (recoveryTag) {
  const version = releaseVersion(recoveryTag);
  assert.equal(git("rev-parse", `${recoveryTag}^{commit}`), source);
  existing = npmCommand("view", `${manifest.name}@${version}`, "--json");
  if (existing) assertNpmRelease(existing, version, source);
  release = { version, tag: recoveryTag };
  const existingRelease = githubCommand("GET", `repos/${repository}/releases/tags/${recoveryTag}`);
  if (existingRelease) assert.equal(existingRelease.tag_name, recoveryTag);
  else {
    const { previousTag, commits } = releaseRange(source, git);
    const notes = await releaseDescriptions({ repository, sourceSha: source, commits });
    const compare = previousTag ? `[Full changelog](https://github.com/${repository}/compare/${previousTag}...${recoveryTag})\n\n` : "";
    release.notes = compare + notes;
  }
} else {
  const { resolveConfig } = await import("./node_modules/@semantic-release/core/index.js");
  const context = { cwd, env: process.env, logger: {
    log() {}, success() {}, warn() {}, error() {}, scope() { return this; },
  } };
  const { options, plugins } = await resolveConfig(context, {}, { buildPlugins: true });
  verifyConditions();
  ({ release } = await planRelease(source, { git: (...args) => execFileSync("git", args, { encoding: "utf8" }),
    plugins, context: { ...context, options } }));
}

if (!release) {
  console.log("No releasable commits; no artifact or write-enabled job.");
} else {
  const archive = existing ? undefined : prepareArtifact({ cwd, outputDir, source, version: release.version });
  if (release.notes) {
    if (!archive) fs.mkdirSync(outputDir);
    fs.writeFileSync(path.join(outputDir, "notes.md"), release.notes + "\n", { flag: "wx" });
  }
  fs.appendFileSync(outputs, `version=${release.version}\ntag=${release.tag}\narchive_sha256=${archive?.sha256 || ""}\nartifact=${Boolean(archive || release.notes)}\n`);
}
