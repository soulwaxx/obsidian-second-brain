import assert from "node:assert/strict";
import { execFileSync } from "node:child_process";
import * as fs from "node:fs";
import { fileURLToPath } from "node:url";
import { assertNpmRelease, githubCommand, npmCommand } from "./release-recovery.mjs";

export function verifyConditions() {
  const tags = execFileSync("git", ["tag", "--merged", "HEAD", "--sort=-v:refname"], { encoding: "utf8" });
  const tag = tags.split("\n").find((value) => /^v\d+\.\d+\.\d+$/.test(value));
  if (!tag) return;
  const { name } = JSON.parse(fs.readFileSync("package.json", "utf8"));
  const sha = execFileSync("git", ["rev-parse", `${tag}^{commit}`], { encoding: "utf8" }).trim();
  const info = npmCommand("view", `${name}@${tag.slice(1)}`, "--json");
  const release = githubCommand("GET", `repos/${process.env.GITHUB_REPOSITORY}/releases/tags/${tag}`);
  assert.ok(info && release, `Incomplete ${tag}: run the Release workflow's tag recovery before publishing again`);
  assertNpmRelease(info, tag.slice(1), sha);
}

// Run artifact checks in the read-only preparation job, before reserving a tag.
export function prepare(archive) {
  execFileSync("npm", ["run", "release:check"], { stdio: "inherit" });
  execFileSync("claude", ["plugin", "validate", "."], { stdio: "inherit" });
  const smoke = fileURLToPath(new URL("../../tests/install-smoke.sh", import.meta.url));
  execFileSync("bash", [smoke, ...(typeof archive === "string" ? [archive] : [])],
    { stdio: "inherit", env: { ...process.env, OSB_SMOKE_SOURCE: process.cwd() } });
}
