import assert from "node:assert/strict";
import { execFileSync } from "node:child_process";
import * as fs from "node:fs";
import * as os from "node:os";
import * as path from "node:path";
import { test } from "node:test";
import { planRelease } from "../.github/release-tools/release-plan.mjs";

test("stable release planner sees only the verified range and does not change tags", async () => {
  const cwd = fs.mkdtempSync(path.join(os.tmpdir(), "release-plan-test-"));
  const git = (...args) => execFileSync("git", args, { cwd, encoding: "utf8" });
  const commit = (...args) => git("-c", "user.name=Test", "-c", "user.email=test@example.com", "commit",
    "-q", "--allow-empty", ...args);
  const head = () => git("rev-parse", "HEAD").trim();
  let examined;
  const plugins = {
    analyzeCommits: ({ commits }) => {
      examined = commits;
      return commits.some(({ message }) => message.startsWith("fix:")) ? "patch" : undefined;
    },
    generateNotes: ({ nextRelease }) => `Notes for ${nextRelease.gitTag}`,
  };
  const plan = (source = head()) => planRelease(source, { git, plugins, context: {} });
  try {
    git("init", "-q");
    // The user's signing settings must not make a fixture commit or tag wait for an editor.
    git("config", "commit.gpgsign", "false");
    git("config", "tag.gpgsign", "false");
    commit("-m", "fix: first release");
    assert.equal((await plan()).release.version, "1.0.0");
    git("tag", "v4.0.7");
    assert.deepEqual(await plan(), { source: head(), release: null });
    commit("-m", "ci: update workflow");
    const ci = head();
    assert.deepEqual(await plan(), { source: ci, release: null });
    commit("-m", "fix: verified", "-m", "Release detail\n\nAnother paragraph.");
    await assert.rejects(plan(ci), /verified source checkout/);
    const source = head();
    assert.deepEqual(await plan(), { source, release: { version: "4.0.8", tag: "v4.0.8", notes: "Notes for v4.0.8" } });
    assert.deepEqual(examined.map(({ hash }) => hash), [source, ci]);
    assert.match(examined[0].message, /Release detail\n\nAnother paragraph/);
    assert.equal(git("tag", "-l").trim(), "v4.0.7");
  } finally { fs.rmSync(cwd, { force: true, recursive: true }); }
});
