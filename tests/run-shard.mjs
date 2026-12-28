// Runs one part of the required test entries: `node tests/run-shard.mjs 1/2`.
// The `test` script in package.json stays the only list; every entry is in exactly one shard.
import { spawnSync } from "node:child_process";
import * as fs from "node:fs";
import * as path from "node:path";
import { fileURLToPath } from "node:url";

const root = path.resolve(path.dirname(fileURLToPath(import.meta.url)), "..");

export function entries() {
  const { scripts } = JSON.parse(fs.readFileSync(path.join(root, "package.json"), "utf8"));
  // Packed-runtime checks are one long entry; first place keeps it from extending a shard's tail.
  return ["npm run test:package", ...scripts.test.split(" && ")];
}

export function shard(list, index, total) {
  return list.filter((_, position) => position % total === index - 1);
}

if (process.argv[1] && fs.realpathSync(process.argv[1]) === fileURLToPath(import.meta.url)) {
  const match = /^([1-9]\d*)\/([1-9]\d*)$/.exec(process.argv[2] ?? "");
  const [index, total] = match ? [Number(match[1]), Number(match[2])] : [];
  if (!match || index > total || process.argv.length !== 3) {
    console.error("usage: node tests/run-shard.mjs <index>/<total>");
    process.exit(2);
  }
  const selected = shard(entries(), index, total);
  const times = [];
  for (const command of selected) {
    console.log(`\n=== ${command}`);
    const start = Date.now();
    const result = spawnSync(command, { cwd: root, shell: true, stdio: "inherit" });
    times.push([(Date.now() - start) / 1000, command]);
    if (result.status !== 0) {
      console.error(`FAILED (${result.signal ?? result.status}): ${command}`);
      process.exit(1);
    }
  }
  times.sort((a, b) => b[0] - a[0]);
  console.log(`\nShard ${index}/${total}: ${selected.length} entries passed in ${times.reduce((sum, [t]) => sum + t, 0).toFixed(0)} s. Slowest:`);
  for (const [seconds, command] of times) console.log(`${seconds.toFixed(1).padStart(7)} s  ${command}`);
}
