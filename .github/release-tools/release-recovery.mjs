import assert from "node:assert/strict";
import { execFileSync } from "node:child_process";
import * as path from "node:path";
import { fileURLToPath } from "node:url";

export function releaseVersion(tag) {
  assert.match(tag, /^v(0|[1-9]\d*)\.(0|[1-9]\d*)\.(0|[1-9]\d*)$/, "recovery requires an exact stable vX.Y.Z tag");
  return tag.slice(1);
}

export function assertNpmRelease(info, version, sha) {
  assert.equal(info.version, version);
  assert.equal(info.gitHead, sha, "existing npm version belongs to a different source; never overwrite it");
}

export function compareStable(a, b) {
  const values = (version) => releaseVersion(`v${version}`).split(".").map(BigInt);
  const x = values(a), y = values(b);
  for (let i = 0; i < 3; i++) if (x[i] !== y[i]) return x[i] > y[i] ? 1 : -1;
  return 0;
}

export function npmCommand(...args) {
  try {
    const output = execFileSync("npm", args, { encoding: "utf8", timeout: 120000,
      stdio: ["ignore", "pipe", "pipe"], env: { ...process.env, NPM_CONFIG_PROVENANCE: "true" } });
    if (!args.includes("--json")) return;
    const result = JSON.parse(output);
    if (args[0] !== "view" || !Array.isArray(result)) return result;
    // npm 12 wraps even an exact-version metadata/dist-tags query in an array.
    assert.equal(result.length, 1, "Expected exactly one npm view result");
    assert.ok(result[0] && typeof result[0] === "object" && !Array.isArray(result[0]),
      "Expected npm view metadata");
    return result[0];
  } catch (error) {
    // Only an explicit registry 404 means missing. Auth, network, and other failures stop recovery.
    if (args[0] === "view" && /\bE404\b/.test(String(error.stderr))) return undefined;
    throw error;
  }
}

export function githubCommand(method, route, fields) {
  const args = ["api", "--method", method, route];
  if (fields) args.push("--input", "-");
  try {
    return JSON.parse(execFileSync("gh", args, { input: fields ? JSON.stringify(fields) : undefined,
      encoding: "utf8", timeout: 60000, stdio: ["pipe", "pipe", "pipe"] }));
  } catch (error) {
    if (method === "GET" && /HTTP 404\)/.test(String(error.stderr))) return undefined;
    throw error;
  }
}

if (process.argv[1] && path.resolve(process.argv[1]) === fileURLToPath(import.meta.url)) {
  const [command, tag] = process.argv.slice(2);
  assert.equal(command, "resolve", "usage: node .github/release-tools/release-recovery.mjs resolve <tag>");
  releaseVersion(tag);
  const sha = execFileSync("git", ["rev-parse", `${tag}^{commit}`], { encoding: "utf8" }).trim();
  assert.match(sha, /^[0-9a-f]{40}$/);
  console.log(sha);
}
