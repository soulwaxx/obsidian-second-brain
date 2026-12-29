import assert from "node:assert/strict";
import * as fs from "node:fs";
import * as path from "node:path";
import { fileURLToPath } from "node:url";

const root = path.resolve(path.dirname(fileURLToPath(import.meta.url)), "..", "..");
const [command] = process.argv.slice(2);

function manifests() {
  return ["package.json", ".claude-plugin/plugin.json", ".claude-plugin/marketplace.json", "plugin.json"]
    .map((file) => ({ file: path.join(root, file), data: JSON.parse(fs.readFileSync(path.join(root, file), "utf8")) }));
}

function checkVersions() {
  const [npm, plugin, marketplace, roam] = manifests();
  assert.match(npm.data.version, /^(0|[1-9]\d*)\.(0|[1-9]\d*)\.(0|[1-9]\d*)$/, "releases require a stable X.Y.Z version");
  const entry = marketplace.data.plugins.find((item) => item.name === plugin.data.name);
  assert.ok(entry, "Claude marketplace must contain the plugin");
  assert.equal(plugin.data.version, npm.data.version, "Claude plugin and npm versions differ");
  assert.equal(roam.data.version, npm.data.version, "Pi Roam plugin and npm versions differ");
  assert.ok(!Object.hasOwn(entry, "version"), "Claude catalog must not pin a stale plugin version");
  assert.deepEqual(entry.source, { source: "npm", package: npm.data.name }, "Claude must use the published npm artifact");
  return npm.data.version;
}

function syncVersions() {
  const [npm, plugin, , roam] = manifests();
  assert.match(npm.data.version, /^(0|[1-9]\d*)\.(0|[1-9]\d*)\.(0|[1-9]\d*)$/, "releases require a stable X.Y.Z version");
  for (const { file } of [plugin, roam]) {
    const text = fs.readFileSync(file, "utf8");
    assert.equal([...text.matchAll(/"version"\s*:\s*"[^"]*"/g)].length, 1, `expected one version field in ${file}`);
    fs.writeFileSync(file, text.replace(/("version"\s*:\s*")[^"]*(")/, (_match, prefix, suffix) => prefix + npm.data.version + suffix));
  }
}

switch (command) {
  case "check":
    console.log(`Release versions verified: ${checkVersions()}`);
    break;
  case "sync":
    syncVersions();
    console.log(`Release versions synchronized: ${checkVersions()}`);
    break;
  default:
    throw new Error("usage: node .github/release-tools/release.mjs check | sync");
}
