import assert from "node:assert/strict";
import { releaseVersion } from "./release-recovery.mjs";

const fullSha = /^[a-f0-9]{40}$/;
const stableTag = /^v(0|[1-9]\d*)\.(0|[1-9]\d*)\.(0|[1-9]\d*)$/;

function nextVersion(previousTag, type) {
  assert.ok(["major", "minor", "patch"].includes(type), `Unexpected stable release type: ${type}`);
  if (!previousTag) return "1.0.0";
  const [major, minor, patch] = releaseVersion(previousTag).split(".").map(BigInt);
  if (type === "major") return `${major + 1n}.0.0`;
  if (type === "minor") return `${major}.${minor + 1n}.0`;
  return `${major}.${minor}.${patch + 1n}`;
}

// Stable main only, after source verification. No GitHub/npm writes, and no
// semantic-release verification hooks that attempt to push during dry runs.
export async function planRelease(source, { git, plugins, context }) {
  assert.match(source, fullSha);
  assert.equal(git("rev-parse", "HEAD").trim(), source, "planner needs the verified source checkout");
  const tag = git("tag", "--merged", source, "--sort=-version:refname").split("\n").find((value) => stableTag.test(value));
  const tagHead = tag && git("rev-parse", `${tag}^{commit}`).trim();
  const range = tag ? `${tagHead}..${source}` : source;
  const raw = git("log", "-z", "--format=%H%x00%B", range).replace(/\0$/, "");
  const values = raw ? raw.split("\0") : [];
  assert.equal(values.length % 2, 0, "unexpected Git commit log");
  const commits = [];
  for (let i = 0; i < values.length; i += 2) {
    assert.match(values[i], fullSha);
    commits.push({ hash: values[i], message: values[i + 1].trim() });
  }
  if (!commits.length) return { source, release: null };
  const lastRelease = tag ? { gitTag: tag, gitHead: tagHead, version: releaseVersion(tag) } : {};
  const releaseContext = { ...context, branch: { name: "main" }, commits, lastRelease };
  const type = await plugins.analyzeCommits(releaseContext);
  if (!type) return { source, release: null };
  const version = nextVersion(tag, type);
  const nextRelease = { type, version, gitTag: `v${version}`, gitHead: source, channel: null };
  const notes = await plugins.generateNotes({ ...releaseContext, nextRelease });
  assert.ok(typeof notes === "string" && notes.trim(), "release notes must not be empty");
  return { source, release: { version, tag: nextRelease.gitTag, notes } };
}
