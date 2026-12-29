import assert from "node:assert/strict";
import { execFileSync, spawnSync } from "node:child_process";
import * as fs from "node:fs";
import * as os from "node:os";
import * as path from "node:path";
import { fileURLToPath } from "node:url";
import { test } from "node:test";

const root = path.resolve(path.dirname(fileURLToPath(import.meta.url)), "..");
const steps = JSON.parse(execFileSync("python3", ["-c",
  "import json,sys,yaml; from pathlib import Path; print(json.dumps(yaml.load(Path(sys.argv[1]).read_text(),Loader=yaml.BaseLoader)['jobs']['prepare']['steps']))",
  path.join(root, ".github/workflows/release.yml")], { encoding: "utf8", timeout: 10000 }));

test("trusted preparation reads the exact historical checkout and never requests a publication", () => {
  const work = fs.realpathSync(fs.mkdtempSync(path.join(os.tmpdir(), "obsidian-recovery-checkout-")));
  try {
    const candidate = path.join(work, "candidate"), bin = path.join(work, "bin");
    const orchestration = path.join(work, "orchestration"), output = path.join(work, "release-candidate");
    fs.mkdirSync(candidate);
    fs.mkdirSync(bin);
    fs.mkdirSync(path.join(orchestration, ".github"), { recursive: true });
    fs.cpSync(path.join(root, ".github/release-tools"), path.join(orchestration, ".github/release-tools"),
      { recursive: true, filter: (target) => path.basename(target) !== "node_modules" });
    fs.mkdirSync(path.join(orchestration, "tests"));
    fs.writeFileSync(path.join(orchestration, "tests/install-smoke.sh"),
      'test "$PWD" = "$FIXTURE_ARTIFACT" && test "$OSB_SMOKE_SOURCE" = "$FIXTURE_ARTIFACT" && test -f "$1"\n');
    const log = path.join(work, "calls.jsonl"), outputs = path.join(work, "outputs");
    const repo = "soulwaxx/obsidian-second-brain";
    const env = { ...process.env, HOME: work, XDG_CONFIG_HOME: work, GIT_CONFIG_NOSYSTEM: "1",
      GIT_CONFIG_GLOBAL: path.join(work, "absent-gitconfig"), GIT_CONFIG_COUNT: "0",
      PATH: `${bin}${path.delimiter}${process.env.PATH}`, RUNNER_TEMP: work, GITHUB_OUTPUT: outputs,
      GITHUB_REPOSITORY: repo, RECOVERY_TAG: "v2.0.1", FIXTURE_LOG: log, FIXTURE_ARTIFACT: candidate };
    delete env.GIT_DIR;
    delete env.GIT_WORK_TREE;
    delete env.GIT_INDEX_FILE;
    const git = (...args) => execFileSync("git", args, { cwd: candidate, env, encoding: "utf8", timeout: 10000 }).trim();
    git("init", "-q");
    git("config", "user.email", "fixture@example.test");
    git("config", "user.name", "Fixture");
    git("config", "commit.gpgsign", "false");
    git("config", "tag.gpgsign", "false");
    git("config", "core.hooksPath", path.join(work, "absent-hooks"));
    fs.mkdirSync(path.join(candidate, "scripts"));
    fs.mkdirSync(path.join(candidate, ".claude-plugin"));
    fs.mkdirSync(path.join(candidate, "tests"));
    fs.writeFileSync(path.join(candidate, "package.json"), JSON.stringify({ name: "@soulwaxx/obsidian-second-brain", version: "0.1.0" }));
    fs.writeFileSync(path.join(candidate, ".claude-plugin/plugin.json"), '{"version":"0.1.0"}\n');
    fs.writeFileSync(path.join(candidate, "scripts/release-recovery.mjs"), "throw new Error('historical recovery must not run');\n");
    fs.writeFileSync(path.join(candidate, "tests/install-smoke.sh"), "exit 93\n");
    git("add", ".");
    git("commit", "-qm", "fix: initial fixture");
    git("tag", "v2.0.0");
    fs.writeFileSync(path.join(candidate, "feature.txt"), "historical tagged feature\n");
    git("add", ".");
    git("commit", "-qm", "feat: historical feature");
    env.SOURCE_SHA = git("rev-parse", "HEAD");
    git("tag", env.RECOVERY_TAG);
    git("commit", "-qm", "fix: later commit", "--allow-empty");
    git("tag", "v9.0.0");
    git("checkout", "-q", env.RECOVERY_TAG);
    for (const command of ["npm", "gh", "claude"]) {
      fs.writeFileSync(path.join(bin, command), `#!${process.execPath}
const fs = require('node:fs'), path = require('node:path'), cp = require('node:child_process');
const args = process.argv.slice(2), command = ${JSON.stringify(command)};
if (process.cwd() !== process.env.FIXTURE_ARTIFACT) throw new Error('wrong artifact cwd');
fs.appendFileSync(process.env.FIXTURE_LOG, JSON.stringify([command, ...args]) + '\\n');
const output = (data) => process.stdout.write(JSON.stringify(data));
if (command === 'npm') {
  if (args[0] === 'view' && process.env.FIXTURE_EXISTS === '1') output({version:'2.0.1',gitHead:process.env.SOURCE_SHA});
  else if (args[0] === 'view') { process.stderr.write('npm error code E404'); process.exit(1); }
  else if (args[0] === 'version') {
    for (const file of ['package.json','.claude-plugin/plugin.json']) {
      const data = JSON.parse(fs.readFileSync(file)); data.version = args[1]; fs.writeFileSync(file, JSON.stringify(data));
    }
  } else if (args[0] === 'pack') {
    const dest = args.at(-1), folder = path.join(dest, 'package');
    fs.mkdirSync(path.join(folder, '.claude-plugin'), {recursive:true});
    for (const file of ['package.json','.claude-plugin/plugin.json']) fs.copyFileSync(file, path.join(folder, file));
    cp.execFileSync('tar', ['-czf', path.join(dest, 'fixture.tgz'), '-C', dest, 'package']);
    output([{filename:'fixture.tgz'}]);
  } else if (args.join(' ') !== 'run release:check') throw new Error('unexpected npm call');
} else if (command === 'gh') {
  if (args[2] === 'GET' && args[3]?.includes('/releases/tags/')) {
    if (process.env.FIXTURE_GITHUB === '1') output({tag_name:process.env.RECOVERY_TAG});
    else { process.stderr.write('gh: Not Found (HTTP 404)'); process.exit(1); }
    return;
  }
  if (!args[1].includes('/commits/') || process.env.FIXTURE_GITHUB === '1') throw new Error('unexpected write or metadata request');
  output([[{number:7,merged_at:'2026-01-01',merge_commit_sha:process.env.SOURCE_SHA,
    base:{ref:'main',repo:{full_name:process.env.GITHUB_REPOSITORY}},body:'Historical feature and limitations survive recovery.'}]]);
} else if (args.join(' ') !== 'plugin validate .') throw new Error('unexpected Claude call');
`, { mode: 0o755 });
    }
    const step = steps.find((candidateStep) => candidateStep.id === "candidate");
    const run = () => spawnSync("bash", ["-eo", "pipefail", "-c", step.run],
      { cwd: candidate, env, encoding: "utf8", timeout: 20000 });
    let result = run();
    assert.equal(result.status, 0, result.stderr);
    const notes = fs.readFileSync(path.join(output, "notes.md"), "utf8");
    assert.match(notes, /v2\.0\.0\.\.\.v2\.0\.1/);
    assert.match(notes, /Historical feature and limitations survive recovery/);
    assert.doesNotMatch(notes, /v9\.0\.0/);
    assert.match(fs.readFileSync(outputs, "utf8"), /archive_sha256=[0-9a-f]{64}/);
    assert.ok(fs.existsSync(path.join(output, "package.tgz")));
    const first = fs.readFileSync(log, "utf8").trim().split("\n").map(JSON.parse);
    assert.ok(first.some((call) => call[1] === "pack"));
    assert.ok(first.some((call) => call[0] === "claude"));
    assert.ok(!first.some((call) => call[1] === "publish"));

    fs.rmSync(output, { recursive: true });
    fs.writeFileSync(log, "");
    env.FIXTURE_EXISTS = "1";
    git("restore", "package.json", ".claude-plugin/plugin.json");
    result = run();
    assert.equal(result.status, 0, result.stderr);
    assert.ok(!fs.existsSync(path.join(output, "package.tgz")));
    assert.ok(fs.readFileSync(log, "utf8").trim().split("\n").map(JSON.parse)
      .every((call) => call[1] === "view" || call[0] === "gh"));
    fs.rmSync(output, { recursive: true });
    env.FIXTURE_GITHUB = "1";
    result = run();
    assert.equal(result.status, 0, result.stderr);
    assert.ok(!fs.existsSync(output), "complete recovery does not upload or repack anything");
    assert.match(fs.readFileSync(outputs, "utf8"), /artifact=false\n$/);
    git("checkout", "-q", "v9.0.0");
    result = run();
    assert.notEqual(result.status, 0);
    assert.match(result.stderr, /candidate checkout differs from the verified source/);
  } finally {
    fs.rmSync(work, { recursive: true, force: true });
  }
});
