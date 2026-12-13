import assert from "node:assert/strict";
import { execFileSync } from "node:child_process";
import { createHash } from "node:crypto";
import * as fs from "node:fs";
import * as os from "node:os";
import * as path from "node:path";
const hookUrl = new URL("./release-artifact.mjs", import.meta.url).href;

const stableVersion = /^(0|[1-9]\d*)\.(0|[1-9]\d*)\.(0|[1-9]\d*)$/;
const sourceSha = /^[0-9a-f]{40}$/;
const digest = /^[0-9a-f]{64}$/;
const archiveName = "package.tgz";
const manifestName = "manifest.json";
const run = (command, args, cwd, options = {}) => execFileSync(command, args, { cwd, encoding: "utf8", ...options });
const sha256 = (file) => createHash("sha256").update(fs.readFileSync(file)).digest("hex");

// Run in a clean, verified checkout, with a version selected by release orchestration.
// Outputs must be passed separately as trusted job outputs, not read from the download.
export function prepareArtifact({ cwd, outputDir, version, source, smoke = (archive) => {
  run(process.execPath, ["--input-type=module", "-e", `import { prepare } from ${JSON.stringify(hookUrl)}; prepare(process.argv[1]);`,
    "--", archive], cwd, { stdio: "inherit" });
} }) {
  assert.match(version, stableVersion);
  assert.match(source, sourceSha);
  assert.equal(run("git", ["rev-parse", "HEAD"], cwd).trim(), source);
  assert.equal(run("git", ["status", "--porcelain", "--untracked-files=all"], cwd).trim(), "", "source checkout must be clean");
  assert.ok(!fs.existsSync(outputDir), "output directory must not already exist");
  const tmp = fs.mkdtempSync(path.join(os.tmpdir(), "prepared-release-"));
  try {
    run("npm", ["version", version, "--no-git-tag-version", "--allow-same-version"], cwd, { stdio: "inherit" });
    // npm publishes this archive verbatim and cannot infer gitHead from its
    // unpacked manifest. Bind it before the smoke-test and do not repack.
    const packageFile = path.join(cwd, "package.json");
    const manifestData = JSON.parse(fs.readFileSync(packageFile, "utf8"));
    fs.writeFileSync(packageFile, `${JSON.stringify({ ...manifestData, gitHead: source }, null, 2)}\n`);
    const result = JSON.parse(run("npm", ["pack", "--json", "--ignore-scripts", "--pack-destination", tmp], cwd));
    const entries = Array.isArray(result) ? result : Object.values(result);
    assert.equal(entries.length, 1);
    const filename = entries[0].filename;
    assert.equal(path.basename(filename), filename);
    fs.mkdirSync(outputDir, { recursive: false });
    fs.copyFileSync(path.join(tmp, filename), path.join(outputDir, archiveName), fs.constants.COPYFILE_EXCL);
    const manifest = { format: 1, source, version, sha256: sha256(path.join(outputDir, archiveName)) };
    fs.writeFileSync(path.join(outputDir, manifestName), `${JSON.stringify(manifest)}\n`, { flag: "wx" });
    smoke(verifyArtifact({ outputDir, ...manifest }));
    verifyArtifact({ outputDir, ...manifest });
    return manifest;
  } finally {
    fs.rmSync(tmp, { recursive: true, force: true });
  }
}

// The expected values must come from the preparation job, not the artifact itself.
export function verifyArtifact({ outputDir, source, version, sha256: expectedDigest }) {
  assert.match(source, sourceSha);
  assert.match(version, stableVersion);
  assert.match(expectedDigest, digest);
  const manifest = JSON.parse(fs.readFileSync(path.join(outputDir, manifestName), "utf8"));
  assert.deepEqual(manifest, { format: 1, source, version, sha256: expectedDigest });
  const archive = path.join(outputDir, archiveName);
  assert.equal(sha256(archive), expectedDigest, "artifact digest mismatch");
  const packageJson = JSON.parse(run("tar", ["-xOf", archive, "package/package.json"], outputDir));
  const plugin = JSON.parse(run("tar", ["-xOf", archive, "package/.claude-plugin/plugin.json"], outputDir));
  assert.equal(packageJson.version, version);
  assert.equal(packageJson.gitHead, source, "package gitHead mismatch");
  assert.equal(plugin.version, version);
  return archive;
}
