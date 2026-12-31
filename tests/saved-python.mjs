// The interpreter saved in the integration config (issue #162, BUG-01): PYTHON, then the config's `python`, then
// python3 from PATH. Here python3 on PATH cannot import yaml, as inside a project's virtual environment.
import assert from "node:assert/strict";
import { execFileSync, spawnSync } from "node:child_process";
import * as fs from "node:fs";
import * as os from "node:os";
import * as path from "node:path";
import { after, beforeEach, test } from "node:test";
import { pathToFileURL } from "node:url";
import { defaultLauncher as launcher, startMcp } from "./mcp-client.mjs";

const root = path.resolve(path.dirname(launcher), "..");
const work = fs.realpathSync(fs.mkdtempSync(path.join(os.tmpdir(), "saved-python-")));
const real = execFileSync(process.env.PYTHON || "python3", ["-c", "import sys, yaml; print(sys.executable)"], { encoding: "utf8" }).trim();
const config = path.join(work, "properties.json");
const log = path.join(work, "interpreters.log");
const vault = path.join(work, "vault");
const noyaml = path.join(work, "noyaml/bin/python3");
execFileSync(real, ["-m", "venv", "--without-pip", path.join(work, "noyaml")]);
assert.notEqual(spawnSync(noyaml, ["-c", "import yaml"]).status, 0, "the PATH interpreter must not import yaml");

/** An interpreter that records which one of them ran. */
function interpreter(tag, target = real, directory = tag) {
  const file = path.join(work, directory, "python3");
  fs.mkdirSync(path.dirname(file), { recursive: true });
  fs.writeFileSync(file, `#!/bin/sh\necho ${tag} >> '${log}'\nexec '${target}' "$@"\n`, { mode: 0o755 });
  return file;
}
const saved = interpreter("saved", real, "sav \u00e9d");
const other = interpreter("other");
const explicit = interpreter("explicit");
const onPath = interpreter("path", noyaml);
const missing = path.join(work, "removed venv/bin/python3");
const ran = () => (fs.existsSync(log) ? fs.readFileSync(log, "utf8").split("\n").filter(Boolean) : []);
const forget = () => fs.rmSync(log, { force: true });

Object.assign(process.env, {
  PATH: `${path.dirname(onPath)}${path.delimiter}${process.env.PATH}`,
  HOME: path.join(work, "home"), XDG_STATE_HOME: path.join(work, "state"), OBSIDIAN_AGENT_CONFIG: config, PYTHONDONTWRITEBYTECODE: "1",
});
delete process.env.PYTHON;
delete process.env.OBSIDIAN_VAULT_PATH;
fs.mkdirSync(process.env.HOME);

const page = (name) => path.join(vault, "wiki", name);
const note = (title) => `---\ntype: note\n---\n# ${title}\n\nquokka gateway\n`;
const logged = () => (fs.existsSync(page("log.md")) ? fs.readFileSync(page("log.md"), "utf8") : "");
const writeConfig = (python, extra = {}) =>
  fs.writeFileSync(config, `${JSON.stringify({ vaultPath: vault, ...(python === undefined ? {} : { python }), ...extra }, null, 2)}\n`);

beforeEach(() => {
  fs.rmSync(vault, { recursive: true, force: true });
  fs.mkdirSync(page("topic"), { recursive: true });
  fs.writeFileSync(path.join(vault, ".gitignore"), ".vault-meta/\n");
  fs.writeFileSync(page("topic/existing.md"), note("Existing"));
  writeConfig(saved);
  forget();
});
after(() => fs.rmSync(work, { recursive: true, force: true }));

const hook = (args, event, env = {}) => spawnSync("bash", [path.join(root, "hooks/wiki-session.sh"), ...args], {
  input: event ? JSON.stringify(event) : "", encoding: "utf8", cwd: work, env: { ...process.env, ...env },
});
const answer = (result) => { try { return JSON.parse(result.stdout).hookSpecificOutput ?? {}; } catch { return {}; } };
const run = (args, env = {}) => spawnSync(process.execPath, [launcher, ...args], { encoding: "utf8", cwd: work, env: { ...process.env, ...env } });
const writeEvent = (file, content, id = "call") => ({ session_id: "s", tool_use_id: id, tool_name: "Write", tool_input: { file_path: file, content } });

let loads = 0;
/** extensions/wiki.ts copied alone, as tests/adapter-contract.mjs loads it, so that no relative import can creep in. */
async function extension() {
  const directory = path.join(work, `pi${loads++}`, "extensions");
  fs.mkdirSync(directory, { recursive: true });
  for (const name of ["hooks", "scripts", "skills"]) fs.symlinkSync(path.join(root, name), path.join(directory, "..", name));
  const source = fs.readFileSync(path.join(root, "extensions/wiki.ts"), "utf8");
  fs.writeFileSync(path.join(directory, "wiki.ts"), source
    .replace('import type { ExtensionAPI } from "@earendil-works/pi-coding-agent";', "type ExtensionAPI = unknown;")
    .replace('import { Type } from "typebox";', "const Type = new Proxy({}, { get: () => (...args: unknown[]) => ({ args }) });")
    + (source.includes("function pythonInterpreter") ? "\nexport { pythonInterpreter };\n" : ""));
  return import(pathToFileURL(path.join(directory, "wiki.ts")).href);
}

async function piWrite(file, content) {
  const handlers = new Map();
  await (await extension()).default({ on: (name, handler) => handlers.set(name, handler), registerTool: () => {} });
  const ctx = { cwd: work, ui: { notify: () => {} }, sessionManager: { getSessionId: () => "pi" } };
  const event = { toolName: "write", toolCallId: "call", input: { path: file, content } };
  const refused = await handlers.get("tool_call")(event, ctx);
  if (refused?.block) return String(refused.reason);
  fs.writeFileSync(file, content);
  await handlers.get("tool_result")({ ...event, content: [], isError: false }, ctx);
  await handlers.get("turn_end")({}, ctx);
  await handlers.get("agent_end")({}, ctx);
}

test("every runtime reads the saved path alike", async () => {
  const { pythonInterpreter } = await extension();
  const { cases } = JSON.parse(fs.readFileSync(path.join(root, "tests/saved-python-cases.json"), "utf8"));
  const inJson = (value) => JSON.stringify(value).slice(1, -1);
  for (const item of cases) {
    fs.writeFileSync(config, item.config.replaceAll("@VAULT@", inJson(vault)).replaceAll("@SAVED@", inJson(saved))
      .replaceAll("@ESCAPED@", inJson(saved).replace("\u00e9", "\\u00e9")).replaceAll("@OTHER@", inJson(other)));
    const value = item.expected === "saved" ? saved : "";
    const python = execFileSync(real, ["-c",
      "import sys; sys.path.insert(0, sys.argv[1]); import config_contract as c; print(c.saved_python(c.load_config(sys.argv[2])[0]))",
      path.join(root, "scripts"), config], { encoding: "utf8" }).trim();
    assert.equal(python, value, `Python: ${item.name}`);
    assert.equal(pythonInterpreter(config).python, value || "python3", `TypeScript: ${item.name}`);
    forget();
    assert.equal(run(["--help"]).status, 0, item.name);
    assert.equal(ran().at(-1), item.expected, `Node: ${item.name}`);
    forget();
    hook(["guard", path.join(work, "code.txt")], undefined, { OBSIDIAN_VAULT_PATH: vault });
    assert.equal(ran().at(-1), item.expected, `bash: ${item.name}`);
  }
});

test("the CLI and the MCP server use the saved Python", async () => {
  const doctor = run(["doctor", "--quick", "--json"]);
  assert.equal(doctor.status, 0, doctor.stderr);
  assert.equal(JSON.parse(doctor.stdout).dependencies.pyyaml, true);
  const client = startMcp({ cwd: work, args: ["mcp", "--tools", "all"] });
  try {
    await client.initialize();
    const operations = [{ path: "wiki/topic/mcp.md", expectedHash: null, content: note("Mcp") }];
    const inspected = (await client.callTool("wiki_batch_inspect", { operations })).result.structuredContent;
    assert.equal(inspected.ok, true, JSON.stringify(inspected));
    const applied = (await client.callTool("wiki_batch_apply", { operations, planHash: inspected.payload.planHash })).result.structuredContent;
    assert.equal(applied.ok, true, JSON.stringify(applied));
  } finally {
    await client.close();
  }
  assert.ok(ran().includes("saved") && !ran().includes("path"), ran().join(" "));
});

test("the Claude hook writes and finalizes a page with the saved Python", () => {
  const file = page("topic/claude.md");
  const event = writeEvent(file, note("Claude"));
  assert.notEqual(answer(hook(["prewrite"], event)).permissionDecision, "deny");
  fs.writeFileSync(file, note("Claude"));
  assert.equal(hook(["postwrite"], event).stdout, "");
  const stop = hook(["stop"], { session_id: "s", hook_event_name: "Stop" });
  assert.equal(stop.status, 0, stop.stderr);
  assert.match(logged(), /claude\.md/);
  assert.ok(!ran().includes("path"), ran().join(" "));
});

test("Pi writes and finalizes a page with the saved Python", async () => {
  assert.equal(await piWrite(page("topic/pi.md"), note("Pi")), undefined);
  assert.match(logged(), /pi\.md/);
  assert.ok(!ran().includes("path"), ran().join(" "));
});

test("an explicit PYTHON wins, and a blank one does not count", async () => {
  const env = { PYTHON: explicit };
  run(["--help"], env);
  hook(["guard", page("topic/new.md")], undefined, env);
  assert.deepEqual([...new Set(ran())], ["explicit"]);
  process.env.PYTHON = explicit;
  try {
    forget();
    assert.equal(await piWrite(page("topic/pi.md"), note("Pi")), undefined);
    assert.deepEqual([...new Set(ran())], ["explicit"]);
  } finally {
    delete process.env.PYTHON;
  }
  for (const blank of ["", "  "]) {
    forget();
    hook(["guard", page("topic/new.md")], undefined, { PYTHON: blank });
    assert.equal(ran().at(-1), "saved", JSON.stringify(blank));
    forget();
    run(["--help"], { PYTHON: blank });
    assert.equal(ran().at(-1), "saved", JSON.stringify(blank));
  }
});

const broken = [["a removed interpreter", missing, /is missing or is not executable/], ["an interpreter without PyYAML", noyaml, /cannot import yaml/]];
for (const [label, python, problem] of broken) {
  test(`${label}: page writes are refused and code writes go on`, async () => {
    writeConfig(python);
    const file = page("topic/refused.md");
    const names = (reason) => {
      assert.ok(reason.includes(python), reason);
      assert.match(reason, problem);
      assert.match(reason, /obsidian-second-brain\.mjs setup --vault .*--configure --python/);
    };
    const refused = answer(hook(["prewrite"], writeEvent(file, note("Refused"))));
    assert.equal(refused.permissionDecision, "deny");
    names(refused.permissionDecisionReason);
    for (const args of [["guard", file], ["prewrite-capture", file, "--owner", "o", "--tool", "t"]]) {
      const result = hook(args);
      assert.equal(result.status, 1, args[0]);
      names(result.stderr);
    }
    fs.writeFileSync(file, note("Refused"));
    const written = answer(hook(["postwrite"], writeEvent(file, note("Refused"))));
    names(written.additionalContext);
    assert.doesNotMatch(written.additionalContext, /invalid changed page/);
    fs.rmSync(file);

    const code = writeEvent(path.join(work, "code.py"), "x = 1\n");
    for (const sub of ["prewrite", "postwrite"]) {
      const result = hook([sub], code);
      assert.equal(result.status, 0, result.stderr);
      assert.equal(result.stdout, "", sub);
    }
    assert.equal(hook(["guard", code.tool_input.file_path]).status, 0);
    const stop = hook(["stop"], { session_id: "s", hook_event_name: "Stop" });
    assert.deepEqual([stop.status, stop.stdout], [0, ""], "nothing is pending");
    assert.equal(hook(["finalize", "--owner", "pi:s"]).stdout, "clean\n");

    names(await piWrite(file, note("Refused")));
    assert.equal(fs.existsSync(file), false);
    assert.equal(await piWrite(path.join(work, "pi.py"), "x = 1\n"), undefined);
  });

  test(`${label}: doctor and the repairing setup still run`, () => {
    writeConfig(python);
    const build = run(["build", vault]);
    assert.equal(build.status, 1, build.stdout);
    assert.ok(build.stderr.includes(python), build.stderr);
    assert.match(build.stderr, /--configure --python/);
    const bridge = JSON.parse(run(["--pi-tool", "search", JSON.stringify({ query: "quokka" })]).stdout);
    assert.equal(bridge.ok, false);
    assert.ok(bridge.message.includes(python), bridge.message);
    // python3 from PATH has no yaml here, so these two run and say so; an explicit PYTHON serves them too.
    for (const env of [{}, { PYTHON: real }]) {
      const doctor = run(["doctor", "--quick", "--json"], env);
      assert.equal(doctor.status, 0, doctor.stderr);
      const report = JSON.parse(doctor.stdout);
      assert.equal(report.dependencies.savedPython.path, python);
      assert.match(report.dependencies.savedPython.problem, problem);
      assert.equal(report.readiness.stage, "package");
      assert.equal(report.readiness.reason, "saved-python-unusable");
      assert.equal(report.readiness.nextActions[0].code, "repair-saved-python");
    }
    const tool = JSON.parse(run(["--pi-tool", "doctor", "{}"]).stdout);
    assert.equal(tool.ok, true, JSON.stringify(tool));

    fs.mkdirSync(path.join(vault, ".obsidian/plugins/obsidian-git"), { recursive: true });
    fs.writeFileSync(path.join(vault, ".obsidian/plugins/obsidian-git/manifest.json"), JSON.stringify({ id: "obsidian-git", version: "2.39.0" }));
    fs.writeFileSync(path.join(vault, ".obsidian/community-plugins.json"), '["obsidian-git"]');
    const args = ["setup", "--vault", vault, "--configure", "--python", saved, "--json"];
    const preview = run(args);
    assert.equal(preview.status, 0, preview.stderr);
    const applied = run([...args, "--apply", "--confirm", JSON.parse(preview.stdout).planHash]);
    assert.equal(applied.status, 0, applied.stderr);
    assert.equal(JSON.parse(fs.readFileSync(config, "utf8")).python, saved);
  });
}

test("setup previews, saves and keeps the interpreter as given", () => {
  fs.mkdirSync(path.join(vault, ".obsidian/plugins/obsidian-git"), { recursive: true });
  fs.writeFileSync(path.join(vault, ".obsidian/plugins/obsidian-git/manifest.json"), JSON.stringify({ id: "obsidian-git", version: "2.39.0" }));
  fs.writeFileSync(path.join(vault, ".obsidian/community-plugins.json"), '["obsidian-git"]');
  const link = path.join(work, "linked-python");
  fs.rmSync(link, { force: true });
  fs.symlinkSync(saved, link);
  fs.writeFileSync(config, `${JSON.stringify({ vaultPath: vault, custom: { kept: true } }, null, 2)}\n`);
  const preview = (extra, env) => {
    const result = run(["setup", "--vault", vault, ...extra, "--json"], env);
    assert.equal(result.status, 0, result.stderr);
    const output = JSON.parse(result.stdout);
    return { ...output.plan, planHash: output.planHash };
  };
  const apply = (extra, plan, env) => {
    const result = run(["setup", "--vault", vault, ...extra, "--apply", "--confirm", plan.planHash, "--json"], env);
    assert.equal(result.status, 0, result.stderr);
  };
  const stored = () => JSON.parse(fs.readFileSync(config, "utf8"));

  const scaffold = preview([], { PYTHON: real });
  apply([], scaffold, { PYTHON: real });
  assert.equal("python" in stored(), false, "scaffold-only setup never adds the key");

  const chosen = preview(["--configure", "--python", link]);
  assert.equal(chosen.python, link);
  assert.deepEqual(chosen.configDifferences.python, { from: "<missing>", to: link });
  const text = run(["setup", "--vault", vault, "--configure", "--python", link]).stdout;
  assert.ok(text.includes(`Python interpreter: ${link}`), text);
  assert.ok(text.includes(`--python ${link} --apply --confirm`) || text.includes(`--python '${link}' --apply --confirm`), text);
  assert.notEqual(preview(["--configure"], { PYTHON: real }).planHash, chosen.planHash, "the path is part of the plan");
  const stale = run(["setup", "--vault", vault, "--configure", "--apply", "--confirm", chosen.planHash], { PYTHON: real });
  assert.notEqual(stale.status, 0, "another interpreter needs its own preview");
  apply(["--configure", "--python", link], chosen);
  assert.equal(stored().python, link);
  assert.deepEqual(stored().custom, { kept: true });

  const before = fs.readFileSync(config, "utf8");
  const again = preview(["--configure"]);
  assert.equal(again.python, link, "the saved path is the default");
  assert.deepEqual(again.configDifferences, {});
  apply(["--configure"], again);
  assert.equal(fs.readFileSync(config, "utf8"), before);

  fs.writeFileSync(config, `${JSON.stringify({ vaultPath: vault }, null, 2)}\n`);
  assert.equal(preview(["--configure"], { PYTHON: explicit }).python, real, "the interpreter running setup is the default");
  const unusable = run(["setup", "--vault", vault, "--configure", "--python", noyaml, "--json"]);
  assert.notEqual(unusable.status, 0);
  assert.match(unusable.stdout + unusable.stderr, /cannot import yaml/);
  assert.notEqual(run(["setup", "--vault", vault, "--python", link]).status, 0, "--python needs --configure");
});

test("connect pins the saved Python unless --python names another", () => {
  const preview = (extra) => {
    const result = run(["connect", "cursor", ...extra, "--json"]);
    assert.equal(result.status, 0, result.stderr || result.stdout);
    return result.stdout;
  };
  assert.ok(preview([]).includes(JSON.stringify(saved).slice(1, -1)) || preview([]).includes(saved));
  assert.ok(preview(["--python", other]).includes(other));
});

test("without a saved path a missing PyYAML is a Python environment problem, not an invalid page", async () => {
  writeConfig(undefined);
  const file = page("topic/plain.md");
  const event = writeEvent(file, note("Plain"));
  assert.notEqual(answer(hook(["prewrite"], event)).permissionDecision, "deny");
  fs.writeFileSync(file, note("Plain"));
  const written = answer(hook(["postwrite"], event)).additionalContext;
  assert.match(written, /Python environment problem: .* cannot import yaml/);
  assert.doesNotMatch(written, /invalid changed page|repair the page/);
  const batch = JSON.parse(spawnSync(process.execPath, [launcher, "--pi-tool", "batch-inspect"], {
    encoding: "utf8", cwd: work, input: JSON.stringify({ operations: [{ path: "wiki/topic/b.md", expectedHash: null, content: note("B") }] }),
  }).stdout);
  assert.equal(batch.ok, false);
  assert.match(JSON.stringify(batch), /Python environment problem/);
  assert.ok(ran().every((tag) => tag === "path"), ran().join(" "));
});
