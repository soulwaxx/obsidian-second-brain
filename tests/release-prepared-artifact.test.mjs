import assert from "node:assert/strict";
import { execFileSync } from "node:child_process";
import * as fs from "node:fs";
import * as os from "node:os";
import * as path from "node:path";
import { test } from "node:test";
import { prepareArtifact, verifyArtifact } from "../.github/release-tools/prepared-artifact.mjs";

test("prepared archive is bound to independently supplied digest, source, and version", () => {
  const root = fs.mkdtempSync(path.join(os.tmpdir(), "release-prepared-test-"));
  const cwd = path.join(root, "source"), outputDir = path.join(root, "artifact");
  fs.mkdirSync(path.join(cwd, ".claude-plugin"), { recursive: true });
  fs.writeFileSync(path.join(cwd, "package.json"), JSON.stringify({ name: "release-fixture", version: "1.0.0", files: [".claude-plugin/plugin.json"], scripts: { version: "node sync.cjs" } }));
  fs.writeFileSync(path.join(cwd, "sync.cjs"), `const fs=require('fs'); fs.writeFileSync('.claude-plugin/plugin.json', JSON.stringify({version:require('./package.json').version}));`);
  fs.writeFileSync(path.join(cwd, ".claude-plugin/plugin.json"), '{"version":"1.0.0"}');
  const git = (...args) => execFileSync("git", args, { cwd, encoding: "utf8" }).trim();
  try {
    git("init", "-q");
    git("config", "commit.gpgsign", "false");
    git("config", "tag.gpgsign", "false");
    git("add", ".");
    git("-c", "user.name=Test", "-c", "user.email=test@example.com", "commit", "-qm", "fixture");
    const source = git("rev-parse", "HEAD");
    let smoked = false;
    const values = prepareArtifact({ cwd, outputDir, source, version: "1.2.3", smoke: (archive) => {
      assert.equal(archive, path.join(outputDir, "package.tgz"));
      const actual = JSON.parse(execFileSync("tar", ["-xOf", archive, "package/package.json"], { encoding: "utf8" }));
      assert.equal(actual.gitHead, source);
      smoked = true;
    } });
    assert.ok(smoked);
    assert.equal(verifyArtifact({ outputDir, ...values }), path.join(outputDir, "package.tgz"));
    for (const change of [{ source: "a".repeat(40) }, { version: "1.2.4" }, { sha256: "b".repeat(64) }]) {
      assert.throws(() => verifyArtifact({ outputDir, ...values, ...change }));
    }
    const forged = { ...values, version: "1.2.4" };
    fs.writeFileSync(path.join(outputDir, "manifest.json"), JSON.stringify(forged));
    assert.throws(() => verifyArtifact({ outputDir, ...forged }), /1.2.3/);
    fs.writeFileSync(path.join(outputDir, "manifest.json"), JSON.stringify(values));
    fs.appendFileSync(path.join(outputDir, "package.tgz"), "tampered");
    assert.throws(() => verifyArtifact({ outputDir, ...values }), /digest mismatch/);
    assert.throws(() => prepareArtifact({ cwd, outputDir: path.join(root, "other"), source, version: "1.2.4", smoke() {} }), /clean/);
  } finally { fs.rmSync(root, { recursive: true, force: true }); }
});
