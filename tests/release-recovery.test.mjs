import assert from "node:assert/strict";
import { createHash } from "node:crypto";
import { test } from "node:test";
import * as fs from "node:fs";
import * as os from "node:os";
import * as path from "node:path";
import { assertNpmRelease, githubCommand, npmCommand, releaseVersion } from "../.github/release-tools/release-recovery.mjs";
import { publishPrepared, registryBytes } from "../.github/release-tools/release-publish.mjs";
import { finishGithub } from "../.github/release-tools/release-github.mjs";

const input = { tag: "v2.0.1", sha: "a".repeat(40), name: "@soulwaxx/obsidian-second-brain", repository: "soulwaxx/obsidian-second-brain" };
const info = { name: input.name, version: "2.0.1", gitHead: input.sha };
const verified = { source: input.sha, version: info.version, archive: "/verified/package.tgz", expected: "f".repeat(64), recovery: true };
const finish = { tag: input.tag, source: input.sha, repo: input.repository };

function fixture(npmExists, githubExists, latest = "2.0.0") {
  const state = { info: npmExists ? info : undefined, release: githubExists ? { tag_name: input.tag } : undefined,
    latestRelease: latest ? { tag_name: `v${latest}`, prerelease: false } : undefined,
    tags: { latest, recovered: "1.2.3" }, calls: [], tarballVisible: true, waits: 0 };
  const deps = {
    npm(command, ...args) {
      state.calls.push(["npm", command, ...args]);
      if (command === "view") return args.includes("dist-tags") ? { ...state.tags } : state.info;
      if (command === "publish") { state.info = info; state.tags[args.at(-1)] = info.version; }
      if (command === "dist-tag" && args[0] === "add") state.tags[args.at(-1)] = info.version;
      if (command === "dist-tag" && args[0] === "rm") delete state.tags[args.at(-1)];
    },
    github(method, route, fields) {
      state.calls.push(["github", method, route, fields]);
      if (method === "GET") return route.endsWith("/releases/latest") ? state.latestRelease : state.release;
      state.release = fields;
      return fields;
    },
    tagHead: () => input.sha,
    readNotes: () => "## Detailed changes",
    verifyBytes: async () => state.tarballVisible,
    pause: async () => { state.waits++; },
  };
  return { state, deps };
}

const withoutArchive = { ...verified, archive: undefined, expected: undefined };
const writes = (state) => state.calls.filter(([, operation]) => !["view", "GET"].includes(operation));

for (const npmExists of [false, true]) for (const githubExists of [false, true]) {
  test(`recover npm=${npmExists}, GitHub=${githubExists} without overwriting outputs`, async () => {
    const { state, deps } = fixture(npmExists, githubExists);
    await publishPrepared(npmExists ? withoutArchive : verified, deps);
    finishGithub(finish, deps);
    assert.equal(writes(state).filter((call) => call[1] === "publish").length, npmExists ? 0 : 1);
    assert.equal(writes(state).filter((call) => call[1] === "POST").length, githubExists ? 0 : 1);
    assert.equal(state.tags.latest, "2.0.1");
    assert.equal(state.tags.recovered, "1.2.3");
    assert.equal(state.tags["recovered-v2.0.1"], undefined);
    state.calls = [];
    await publishPrepared(withoutArchive, deps);
    finishGithub(finish, deps);
    assert.deepEqual(writes(state), [], "repeat recovery must be read-only");
  });
}

test("older recovery never downgrades npm or GitHub Latest and removes only its own tag", async () => {
  const { state, deps } = fixture(false, false, "3.0.0");
  await publishPrepared(verified, deps);
  finishGithub(finish, deps);
  assert.deepEqual(state.tags, { latest: "3.0.0", recovered: "1.2.3" });
  assert.equal(state.release.make_latest, "false");
  assert.deepEqual(writes(state).filter((call) => call[0] === "npm"), [
    ["npm", "publish", verified.archive, "--access", "public", "--provenance", "--ignore-scripts", "--tag", "recovered-v2.0.1"],
    ["npm", "dist-tag", "rm", input.name, "recovered-v2.0.1"],
  ]);
});

test("rerun cleans up a temporary tag left by an interrupted recovery, without republishing", async () => {
  const { state, deps } = fixture(true, false);
  state.tags["recovered-v2.0.1"] = "2.0.1";
  await publishPrepared(withoutArchive, deps);
  assert.deepEqual(writes(state), [
    ["npm", "dist-tag", "add", `${input.name}@2.0.1`, "latest"],
    ["npm", "dist-tag", "rm", input.name, "recovered-v2.0.1"],
  ]);
});

test("absence of a verified archive or ownership of the recovery tag stops publication", async () => {
  const { state, deps } = fixture(false, false);
  await assert.rejects(publishPrepared(withoutArchive, deps), /no checked archive/);
  state.tags["recovered-v2.0.1"] = "2.0.0";
  await assert.rejects(publishPrepared(verified, deps), /already exists/);
  assert.deepEqual(writes(state), []);
});

test("normal publication publishes the exact preparation job archive with scripts ignored", async () => {
  const { state, deps } = fixture(false, false);
  await publishPrepared({ ...verified, recovery: false }, deps);
  assert.deepEqual(writes(state), [
    ["npm", "publish", verified.archive, "--access", "public", "--provenance", "--ignore-scripts", "--tag", "latest"],
  ]);
});

test("revision mismatch and network errors are not treated as missing outputs", async () => {
  const { state, deps } = fixture(true, false);
  state.info = { ...info, gitHead: "b".repeat(40) };
  await assert.rejects(publishPrepared(verified, deps), /different source/);
  assert.deepEqual(writes(state), []);
  await assert.rejects(publishPrepared(verified, { ...deps, npm() { throw new Error("registry unavailable"); } }), /registry unavailable/);
  assert.throws(() => finishGithub(finish, { ...deps, tagHead: () => "b".repeat(40) }), /no longer matches/);
  assert.deepEqual(writes(state), []);
});

test("metadata visibility never triggers a republish while the canonical tarball is still 404", async (t) => {
  t.mock.method(console, "log", () => {});
  const { state, deps } = fixture(true, false);
  deps.verifyBytes = async () => state.waits === 32;
  await publishPrepared(withoutArchive, deps);
  assert.equal(state.waits, 32);
  assert.equal(writes(state).filter((call) => call[1] === "publish").length, 0);
});

test("visibility retries stop at fifteen minutes with no additional write or final sleep", async (t) => {
  t.mock.method(console, "log", () => {});
  const { state, deps } = fixture(true, false);
  state.tarballVisible = false;
  await assert.rejects(publishPrepared(withoutArchive, deps), /did not become visible/);
  assert.equal(state.waits, 90);
  assert.deepEqual(writes(state), []);
});

test("registry integrity, canonical destination and independently checked archive bytes are required", async () => {
  const data = Buffer.from("verified fixture");
  const metadata = { ...info, dist: {
    tarball: `https://registry.npmjs.org/${input.name}/-/obsidian-second-brain-2.0.1.tgz`,
    integrity: `sha512-${createHash("sha512").update(data).digest("base64")}`,
  } };
  const checked = createHash("sha256").update(data).digest("hex");
  const fetcher = async () => new Response(data);
  assert.equal(await registryBytes(metadata, "2.0.1", checked, fetcher), true);
  assert.equal(await registryBytes(metadata, "2.0.1", checked, async () => new Response(null, { status: 404 })), false);
  await assert.rejects(registryBytes(metadata, "2.0.1", "f".repeat(64), fetcher), /differs from the prepared bytes/);
  await assert.rejects(registryBytes({ ...metadata, dist: { ...metadata.dist, tarball: "https://example.test/t" } },
    "2.0.1", checked, fetcher), /not canonical/);
  await assert.rejects(registryBytes({ ...metadata, dist: { ...metadata.dist, integrity: "sha512-wrong" } },
    "2.0.1", checked, fetcher));
});

test("existing GitHub Release is left untouched; absent releases require reviewed notes", () => {
  const existing = fixture(true, true);
  existing.deps.readNotes = () => { throw new Error("do not read notes for an existing release"); };
  assert.equal(finishGithub(finish, existing.deps), existing.state.release);
  const missing = fixture(true, false);
  missing.deps.readNotes = () => "";
  assert.throws(() => finishGithub(finish, missing.deps));
  assert.deepEqual(writes(missing.state), []);
  missing.deps.readNotes = () => "Detailed notes";
  assert.equal(finishGithub(finish, missing.deps).make_latest, "true");
});

test("CLI adapters treat only explicit 404s as missing outputs", (t) => {
  const work = fs.mkdtempSync(path.join(os.tmpdir(), "obsidian-recovery-cli-"));
  const originalPath = process.env.PATH;
  const originalFailure = process.env.RECOVERY_TEST_FAILURE;
  t.after(() => {
    process.env.PATH = originalPath;
    if (originalFailure === undefined) delete process.env.RECOVERY_TEST_FAILURE;
    else process.env.RECOVERY_TEST_FAILURE = originalFailure;
    fs.rmSync(work, { recursive: true, force: true });
  });
  for (const command of ["npm", "gh"]) {
    fs.writeFileSync(path.join(work, command), `#!${process.execPath}\nprocess.stderr.write(process.env.RECOVERY_TEST_FAILURE); process.exit(1);\n`, { mode: 0o755 });
  }
  process.env.PATH = `${work}${path.delimiter}${originalPath}`;
  process.env.RECOVERY_TEST_FAILURE = "npm error code E404";
  assert.equal(npmCommand("view", "fixture@1.0.0", "--json"), undefined);
  assert.throws(() => npmCommand("publish", "--json"));
  for (const failure of ["npm error code E401", "npm error code ECONNRESET"]) {
    process.env.RECOVERY_TEST_FAILURE = failure;
    assert.throws(() => npmCommand("view", "fixture@1.0.0", "--json"));
  }
  process.env.RECOVERY_TEST_FAILURE = "gh: Not Found (HTTP 404)";
  assert.equal(githubCommand("GET", "fixture"), undefined);
  assert.throws(() => githubCommand("POST", "fixture", {}));
  process.env.RECOVERY_TEST_FAILURE = "gh: Forbidden (HTTP 403)";
  assert.throws(() => githubCommand("GET", "fixture"));
});

test("exact stable tags and source identities are mandatory", () => {
  for (const tag of ["main", "--help", "v01.0.0", "v2.0.1-beta.1", "v2.0.1;touch injected"]) {
    assert.throws(() => releaseVersion(tag));
  }
  assert.equal(releaseVersion("v2.0.1"), "2.0.1");
  assert.throws(() => assertNpmRelease({ version: "2.0.2", gitHead: input.sha }, "2.0.1", input.sha));
});
