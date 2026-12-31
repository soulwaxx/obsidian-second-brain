// Runs tests/roam-plugin.test.ts with an installed Pi Roam, against the files that npm would publish.
// Pi Roam is found through PI_ROAM_MODULES (its node_modules directory) or the `pi-roam` on PATH.
// Without it the test is skipped, unless --require-runtime is given (CI).
import { execFileSync, spawnSync } from "node:child_process";
import * as fs from "node:fs";
import * as os from "node:os";
import * as path from "node:path";
import { fileURLToPath } from "node:url";
import { parseNpmArchive } from "./npm-pack.mjs";

const root = path.resolve(path.dirname(fileURLToPath(import.meta.url)), "..");
const name = "@earendil-works/pi-roam";
function modules() {
  const candidates = [process.env.PI_ROAM_MODULES, path.join(os.homedir(), ".local/share/pi-roam/current/node_modules")];
  const bin = spawnSync("sh", ["-c", "command -v pi-roam"], { encoding: "utf8" }).stdout.trim();
  if (bin) {
    for (let dir = path.dirname(fs.realpathSync(bin)); dir !== path.dirname(dir); dir = path.dirname(dir)) if (path.basename(dir) === "node_modules") candidates.push(dir);
  }
  return candidates.find((dir) => dir && fs.existsSync(path.join(dir, name, "package.json")));
}
const found = modules();
if (!found) {
  const message = "Pi Roam is not installed; the Roam plugin was not tested";
  if (process.argv.includes("--require-runtime")) { console.error(message); process.exit(1); }
  console.log(`SKIP: ${message}`);
  process.exit(0);
}
const work = fs.realpathSync(fs.mkdtempSync(path.join(os.tmpdir(), "osb-roam-")));
try {
  const plugin = path.join(work, "plugin");
  const { files } = parseNpmArchive(execFileSync("npm", ["pack", "--dry-run", "--json", "--ignore-scripts"], { cwd: root, encoding: "utf8", stdio: ["ignore", "pipe", "ignore"] }));
  for (const file of files) {
    fs.mkdirSync(path.dirname(path.join(plugin, file.path)), { recursive: true });
    fs.copyFileSync(path.join(root, file.path), path.join(plugin, file.path));
  }
  fs.symlinkSync(fs.realpathSync(found), path.join(work, "node_modules"));
  fs.copyFileSync(path.join(root, "tests/roam-plugin.test.ts"), path.join(work, "roam-plugin.test.ts"));
  fs.copyFileSync(path.join(root, "tests/adapter-contract-cases.json"), path.join(work, "adapter-contract-cases.json"));
  const { version } = JSON.parse(fs.readFileSync(path.join(found, name, "package.json"), "utf8"));
  console.log(`Pi Roam ${version}`);
  // The plugin must not read the user's own configuration or Git settings.
  const home = path.join(work, "home");
  fs.mkdirSync(home);
  // The second time Roam reaches this machine through its own daemon, which looks like a remote machine.
  for (const daemon of ["", "1"]) {
    console.log(daemon ? "With Pi Roam's daemon for this machine:" : "Default:");
    const result = spawnSync(process.execPath, ["--disable-warning=ExperimentalWarning", "--import", `${name}/v1/testing/register`, "--test", "--test-timeout=120000", "--test-force-exit", "roam-plugin.test.ts"],
      { cwd: work, stdio: "inherit", env: { ...process.env, HOME: home, OSB_TEST_WORK: work, OSB_TEST_PLUGIN: plugin, XDG_STATE_HOME: path.join(home, "state"), GIT_CONFIG_GLOBAL: "/dev/null", OBSIDIAN_VAULT_PATH: "", ...(daemon ? { PI_ROAM_LOCAL_PI_ENV: daemon } : {}) } });
    if (result.status !== 0) process.exitCode = 1;
  }
} finally {
  fs.rmSync(work, { recursive: true, force: true });
}
