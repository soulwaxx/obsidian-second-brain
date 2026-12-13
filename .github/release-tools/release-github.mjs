import assert from "node:assert/strict";
import { execFileSync } from "node:child_process";
import { readFileSync } from "node:fs";
import { pathToFileURL } from "node:url";
import { compareStable, githubCommand, releaseVersion } from "./release-recovery.mjs";

export function finishGithub({ tag, source, repo }, { github, readNotes, tagHead }) {
  assert.equal(repo, "soulwaxx/obsidian-second-brain");
  const version = releaseVersion(tag);
  assert.match(source, /^[0-9a-f]{40}$/);
  assert.equal(tagHead(tag), source, "GitHub tag no longer matches the verified release");
  const route = `repos/${repo}/releases`;
  const existing = github("GET", `${route}/tags/${tag}`);
  if (existing) {
    assert.equal(existing.tag_name, tag);
    return existing;
  }
  const latest = github("GET", `${route}/latest`);
  let isLatest = !latest;
  if (latest && !latest.prerelease) {
    try { isLatest = compareStable(version, releaseVersion(latest.tag_name)) > 0; }
    catch { /* an unrecognized existing tag is not a reason to move Latest */ }
  }
  const body = readNotes();
  assert.ok(body.trim());
  const created = github("POST", route, { tag_name: tag, target_commitish: source, name: tag, body,
    make_latest: isLatest ? "true" : "false" });
  assert.equal(created.tag_name, tag);
  return created;
}

if (process.argv[1] && pathToFileURL(process.argv[1]).href === import.meta.url) {
  const { RELEASE_TAG: tag, SOURCE_SHA: source, RELEASE_NOTES: notes, GITHUB_REPOSITORY: repo } = process.env;
  const tagHead = (name) => {
    const refs = execFileSync("git", ["ls-remote", "--exit-code", "origin", `refs/tags/${name}`, `refs/tags/${name}^{}`],
      { encoding: "utf8", timeout: 30_000 }).trim().split("\n");
    return refs.at(-1).split("\t")[0];
  };
  finishGithub({ tag, source, repo }, { github: githubCommand, tagHead, readNotes: () => readFileSync(notes, "utf8") });
}
