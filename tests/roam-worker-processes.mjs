// A stopped Roam read tool must leave no process behind: src/worker.ts with the real launcher and a Python that never
// answers. Pi Roam is replaced by stubs that only hand over the tools, so this runs without it; the plugin itself is
// tested in a real Pi Roam by tests/roam-plugin.mjs.
import assert from "node:assert/strict";
import { getEventListeners } from "node:events";
import * as fs from "node:fs";
import * as os from "node:os";
import * as path from "node:path";
import { mock } from "node:test";
import { fileURLToPath, pathToFileURL } from "node:url";

const root = path.resolve(path.dirname(fileURLToPath(import.meta.url)), "..");
const work = fs.realpathSync(fs.mkdtempSync(path.join(os.tmpdir(), "osb-roam-processes-")));
const plugin = path.join(work, "plugin");
const launcher = path.join(plugin, "scripts/obsidian-second-brain.mjs");
const realLauncher = pathToFileURL(path.join(root, "scripts/obsidian-second-brain.mjs")).href;
const realSetTimeout = globalThis.setTimeout; // the waits below go on while the tool's timers are mocked
let pids; // where the processes of one case write their IDs

function stub(name, entries) {
  const directory = path.join(work, "node_modules", name);
  fs.mkdirSync(directory, { recursive: true });
  const exports = Object.fromEntries(Object.keys(entries).map((entry, n) => [entry, `./${n}.mjs`]));
  fs.writeFileSync(path.join(directory, "package.json"), JSON.stringify({ name, type: "module", exports }));
  Object.values(entries).forEach((source, n) => fs.writeFileSync(path.join(directory, `${n}.mjs`), source));
}

const alive = (pid) => {
  try {
    return process.kill(pid, 0);
  } catch {
    return false;
  }
};
const pidOf = (name) => (fs.existsSync(path.join(pids, name)) ? Number(fs.readFileSync(path.join(pids, name), "utf8")) : 0);

async function until(condition, what, milliseconds = 10_000) {
  for (const deadline = Date.now() + milliseconds; !condition(); ) {
    assert.ok(Date.now() < deadline, `timed out waiting for ${what}`);
    await new Promise((resolve) => realSetTimeout(resolve, 20));
  }
}

async function started(name) {
  await until(() => pidOf(name) > 0, `the ${name} process`);
  return pidOf(name);
}

/** The tool's result; it must arrive, and with it the last of the tool's timers and abort listeners must be gone. */
async function finished(call, controller) {
  let result;
  call.then((value) => (result = value));
  await until(() => result, "the tool's result");
  assert.equal(getEventListeners(controller.signal, "abort").length, 0, "abort listener");
  assert.deepEqual(process.getActiveResourcesInfo().filter((kind) => kind === "Timeout"), [], "timers");
  return result.structuredOutput;
}

const failed = (result, message) => assert.deepEqual(result, { operation: "doctor", ok: false, code: "process-failed", message });

try {
  stub("@earendil-works/chord", { "./plugins": `export const pluginFile = (file) => ${JSON.stringify(`${plugin}/`)} + file;` });
  stub("@earendil-works/pi-roam", {
    "./v1": `export const plugin = () => ({ id: (part) => part });
export const contribute = (host, id, setup) => host.contribute(setup);
export const defineFacet = (facet) => facet;`,
    "./v1/worker": `export const defineExtension = (extension) => extension;
export const defineTool = (tool) => tool;
export const hook = () => ({});
export const GenerationTask = {}, ToolTask = {}, WorkerRuntime = {};
export class NodeExecutionEnv {}`,
    "./v1/harness": "export const conversationKey = String;",
    "./v1/worker/harness": "export const HarnessPlugins = {}, SessionHarness = {};",
  });
  for (const file of ["src/worker.ts", "src/plugin.ts", "scripts/wiki-tools.json"]) {
    fs.mkdirSync(path.dirname(path.join(plugin, file)), { recursive: true });
    fs.copyFileSync(path.join(root, file), path.join(plugin, file));
  }
  const python = path.join(work, "python");
  // Ends by itself after a minute, should a failing test not reach its cleanup.
  fs.writeFileSync(python, '#!/bin/sh\necho $$ > "$OSB_PIDS/python.tmp" && mv "$OSB_PIDS/python.tmp" "$OSB_PIDS/python"\nexec sleep 60\n', { mode: 0o755 });
  Object.assign(process.env, { HOME: work, OBSIDIAN_AGENT_CONFIG: path.join(work, "properties.json"), OBSIDIAN_VAULT_PATH: "", PYTHON: python });
  delete process.env.OSB_CHOSEN_PYTHON;

  const { default: facet } = await import(pathToFileURL(path.join(plugin, "src/worker.ts")).href);
  let tools;
  facet({ contribute: (setup) => setup({ registry: () => ({ value: { session: "test" } }), contribute: (_, [extension]) => (tools = extension.tools) }) });
  const doctor = tools.find((tool) => tool.name === "wiki_doctor");

  /** One case: the launcher it runs, and what happens to a call of a read tool. */
  async function check(name, source, run) {
    pids = fs.mkdtempSync(path.join(work, "pids-"));
    process.env.OSB_PIDS = pids;
    fs.writeFileSync(launcher, source);
    const controller = new AbortController();
    try {
      await run(() => doctor.execute({}, {}, { abortSignal: controller.signal }), controller);
      console.log(`ok - ${name}`);
    } finally {
      mock.timers.reset();
      controller.abort();
      for (const file of fs.readdirSync(pids)) if (pidOf(file) && alive(pidOf(file))) process.kill(pidOf(file), "SIGKILL");
    }
  }

  const real = `import ${JSON.stringify(realLauncher)};`;

  await check("cancel ends the launcher's Python", real, async (execute, controller) => {
    const call = execute();
    const child = await started("python");
    controller.abort();
    failed(await finished(call, controller), "cancelled");
    await until(() => !alive(child), "Python to end after cancel");
  });

  await check("the deadline ends the launcher's Python", real, async (execute, controller) => {
    mock.timers.enable({ apis: ["setTimeout"] });
    const call = execute();
    const child = await started("python");
    mock.timers.tick(31_999);
    assert.ok(alive(child));
    mock.timers.tick(1);
    failed(await finished(call, controller), "timed out after 32 seconds");
    await until(() => !alive(child), "Python to end after the timeout");
  });

  // The real launcher bounds Python's output itself, so what is too much is written beside it.
  const noisy = `${real}
import { existsSync } from "node:fs";
const wait = setInterval(() => {
  if (!existsSync(process.env.OSB_PIDS + "/python")) return;
  clearInterval(wait);
  process.stdout.write("x".repeat(2 * 1024 * 1024));
}, 20);`;
  await check("too much output ends the launcher's Python", noisy, async (execute, controller) => {
    const call = execute();
    const child = await started("python");
    failed(await finished(call, controller), "too much output");
    await until(() => !alive(child), "Python to end after the output limit");
  });

  const deaf = `import { renameSync, writeFileSync } from "node:fs";
process.on("SIGTERM", () => {});
writeFileSync(process.env.OSB_PIDS + "/launcher.tmp", String(process.pid));
renameSync(process.env.OSB_PIDS + "/launcher.tmp", process.env.OSB_PIDS + "/launcher");
setTimeout(() => {}, 60_000);`;
  await check("a launcher that ignores SIGTERM is killed after the grace", deaf, async (execute, controller) => {
    const call = execute();
    const child = await started("launcher");
    const stopped = performance.now();
    controller.abort();
    failed(await finished(call, controller), "cancelled");
    const waited = performance.now() - stopped;
    assert.ok(waited > 1400 && waited < 10_000, `ended after ${waited} ms`);
    await until(() => !alive(child), "the launcher to end");
  });

  const leaver = `import { spawn } from "node:child_process";
spawn("sh", ["-c", 'trap "" TERM; echo $$ > "$OSB_PIDS/left.tmp" && mv "$OSB_PIDS/left.tmp" "$OSB_PIDS/left"; exec sleep 60'], { stdio: "ignore" });
setTimeout(() => {}, 60_000);`;
  await check("what is left of the launcher's group is killed", leaver, async (execute, controller) => {
    const call = execute();
    const child = await started("left");
    controller.abort();
    failed(await finished(call, controller), "cancelled");
    await until(() => !alive(child), "the rest of the group to end");
  });

  await check("a call cancelled before it starts runs no Python", real, async (execute, controller) => {
    controller.abort();
    failed(await finished(execute(), controller), "cancelled");
    assert.equal(pidOf("python"), 0);
  });
} finally {
  fs.rmSync(work, { recursive: true, force: true });
}
