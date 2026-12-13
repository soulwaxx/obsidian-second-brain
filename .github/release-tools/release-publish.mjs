import assert from "node:assert/strict";
import { createHash } from "node:crypto";
import { execFileSync } from "node:child_process";
import { pathToFileURL } from "node:url";
import { setTimeout as sleep } from "node:timers/promises";
import { verifyArtifact } from "./prepared-artifact.mjs";
import { assertNpmRelease, compareStable, npmCommand, releaseVersion } from "./release-recovery.mjs";

const name = "@soulwaxx/obsidian-second-brain";
const shaPattern = /^[0-9a-f]{40}$/;
const digest = (algorithm, bytes, encoding) => createHash(algorithm).update(bytes).digest(encoding);

export async function registryBytes(info, version, expected, fetcher = fetch) {
  const url = `https://registry.npmjs.org/${name}/-/obsidian-second-brain-${version}.tgz`;
  assert.equal(info.name, name);
  assert.equal(info.dist?.tarball, url, "registry tarball URL is not canonical");
  const response = await fetcher(url, { signal: AbortSignal.timeout(20_000), redirect: "error", cache: "no-store" });
  if (response.status === 404) return false;
  assert.ok(response.ok, `registry tarball HTTP ${response.status}`);
  const chunks = [];
  let length = 0;
  for await (const chunk of response.body) {
    length += chunk.byteLength;
    assert.ok(length <= 10 * 1024 * 1024, "registry archive exceeds the release limit");
    chunks.push(chunk);
  }
  const bytes = Buffer.concat(chunks, length);
  assert.equal(info.dist.integrity, `sha512-${digest("sha512", bytes, "base64")}`);
  if (expected) assert.equal(digest("sha256", bytes, "hex"), expected, "registry archive differs from the prepared bytes");
  return true;
}

export async function publishPrepared({ source, version, archive, expected, recovery }, { npm, verifyBytes, pause = sleep }) {
  assert.match(source, shaPattern);
  releaseVersion(`v${version}`);
  assert.equal(Boolean(archive), Boolean(expected));
  const spec = `${name}@${version}`;
  const temporary = `recovered-v${version}`;
  const tag = recovery ? temporary : "latest";
  let info = npm("view", spec, "--json");
  if (info) assertNpmRelease(info, version, source);
  else {
    assert.ok(archive, "npm version is absent and no checked archive was prepared");
    if (recovery) {
      const tags = npm("view", name, "dist-tags", "--json") || {};
      assert.ok(!tags[temporary], "recovery tag already exists; refusing to overwrite it");
    }
    npm("publish", archive, "--access", "public", "--provenance", "--ignore-scripts", "--tag", tag);
  }
  let visible = false;
  for (let attempt = 0; attempt <= 90; attempt++) {
    if (info) {
      assertNpmRelease(info, version, source);
      if (await verifyBytes(info, version, expected)) { visible = true; break; }
    }
    if (attempt === 90) break;
    console.log(`Waiting for npm metadata and tarball visibility (${attempt + 1}/90)`);
    await pause(10_000);
    info = npm("view", spec, "--json");
  }
  assert.ok(visible, "npm metadata or canonical archive did not become visible; do not republish a visible version");
  if (recovery) {
    let tags = npm("view", name, "dist-tags", "--json") || {};
    if (!tags.latest || compareStable(version, tags.latest) > 0) npm("dist-tag", "add", spec, "latest");
    tags = npm("view", name, "dist-tags", "--json") || {};
    if (tags[temporary] === version) npm("dist-tag", "rm", name, temporary);
  }
}

if (process.argv[1] && pathToFileURL(process.argv[1]).href === import.meta.url) {
  const { SOURCE_SHA: source, VERSION: version, ARCHIVE_SHA256: expected, ARTIFACT_DIR: outputDir,
    RECOVERY, GITHUB_REPOSITORY: repository } = process.env;
  assert.equal(repository, "soulwaxx/obsidian-second-brain");
  assert.ok(RECOVERY === "true" || RECOVERY === "false");
  assert.ok(expected || RECOVERY === "true", "normal release requires the prepared archive");
  const archive = expected ? verifyArtifact({ outputDir, source, version, sha256: expected }) : undefined;
  if (archive) {
    const readManifest = () => execFileSync("tar", ["-xOf", archive, "package/package.json"], { encoding: "utf8" });
    const data = JSON.parse(readManifest());
    assert.equal(data.name, name);
    assert.equal(data.repository?.url, `git+https://github.com/${repository}.git`);
    assert.deepEqual(data.publishConfig, { access: "public" });
  }
  await publishPrepared({ source, version, archive, expected: expected || undefined, recovery: RECOVERY === "true" },
    { npm: npmCommand, verifyBytes: registryBytes });
}
