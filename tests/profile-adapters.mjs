// Runs the Pi extension or the Pi Roam adapter under the caller's environment and prints what it selects: the text
// it gives the model, the wiki pages its catalog tool lists, and its answer to a write of each target. With "remove",
// that file is deleted after the session has started. With "content", each allowed target is written. "change"
// ({file, content}, null content deletes) happens after the writes; "end" names the events that then end the run
// (Pi: tool_result for each write, agent_end, session_shutdown; Roam: its stop, whatever is named).
// tests/test_profiles.py drives it; the runtime packages of both are replaced by stubs.
import * as fs from "node:fs";
import * as os from "node:os";
import * as path from "node:path";
import { pathToFileURL } from "node:url";

const root = path.resolve(path.dirname(new URL(import.meta.url).pathname), "..");
const { targets, cwd, remove, content, change, end = [], clients = ["pi", "roam"] } = JSON.parse(process.argv[2]);
const temp = fs.realpathSync(fs.mkdtempSync(path.join(os.tmpdir(), "profile-adapters-")));

function written(target, answer) {
  if (content !== undefined && answer === "allowed") fs.writeFileSync(target, content);
}

function changeFile() {
  if (!change) return;
  if (change.content === null) fs.rmSync(change.file, { force: true });
  else fs.writeFileSync(change.file, change.content);
}

function load(source, replace) {
  // The copy must find the package's scripts and hooks where the original does.
  const copy = path.join(temp, source);
  fs.mkdirSync(path.dirname(copy), { recursive: true });
  fs.writeFileSync(copy, replace(fs.readFileSync(path.join(root, source), "utf8")));
  for (const name of ["scripts", "hooks", "skills"]) {
    if (!fs.existsSync(path.join(temp, name))) fs.symlinkSync(path.join(root, name), path.join(temp, name));
  }
  return import(pathToFileURL(copy));
}

async function pi() {
  const { default: extension } = await load("extensions/wiki.ts", (text) => text
    .replace('import type { ExtensionAPI } from "@earendil-works/pi-coding-agent";', "type ExtensionAPI = any;")
    .replace('import { Type } from "typebox";', "const Type = new Proxy({}, { get: () => (...args) => ({ args }) });"));
  const handlers = {};
  const tools = {};
  const api = new Proxy({
    on: (name, handler) => { handlers[name] = handler; },
    registerTool: (tool) => { tools[tool.name] = tool; },
    getAllTools: () => [],
    getActiveTools: () => [],
  }, { get: (target, key) => (key === "then" ? undefined : target[key] ?? (() => undefined)) });
  await extension(api);
  const notes = [];
  const ctx = { cwd, ui: { notify: (message) => notes.push(message) }, sessionManager: { getSessionId: () => "profiles" } };
  await handlers.session_start({}, ctx);
  const started = await handlers.before_agent_start({ prompt: "marker", systemPrompt: "", systemPromptOptions: {} }, ctx);
  if (remove) fs.rmSync(remove);
  const writes = [];
  for (const [index, target] of targets.entries()) {
    const result = await handlers.tool_call({ toolName: "write", toolCallId: `write-${index}`, input: { path: target, content: content ?? "x\n" } }, ctx);
    writes.push(result?.block ? result.reason : "allowed");
    written(target, writes.at(-1));
  }
  changeFile();
  for (const event of end) {
    if (event !== "tool_result") { await handlers[event]({}, ctx); continue; }
    for (const [index, target] of targets.entries()) {
      await handlers.tool_result({ toolName: "write", toolCallId: `write-${index}`, input: { path: target, content }, content: [] }, ctx);
    }
  }
  const catalog = await tools.wiki_catalog.execute("catalog", {}, undefined, undefined, ctx).catch((error) => ({ error: error.message }));
  return { context: started?.message?.content ?? "", notes, writes, catalog: JSON.stringify(catalog) };
}

async function roam() {
  const stubs = `const pluginFile = (file) => ${JSON.stringify(temp)} + "/" + file; const defineFacet = (facet) => facet;
const surface = { tools: [] }; class NodeExecutionEnv {}\n`;
  const { lifecycle, run, configStamp, LAUNCHER } = await load("src/worker.ts", (text) => stubs
    + text.replace(/^import (?:[^;]*?) from "(?!node:)[^"]+"(?: with \{[^}]*\})?;$/gm, "")
    + "\nexport { lifecycle, run, configStamp, LAUNCHER };\n");
  if (configStamp() === undefined) return { context: "", writes: targets.map(() => "allowed"), catalog: "", off: true };
  const start = await lifecycle("start", { session_id: "roam-profiles", source: "compact" });
  if (remove) fs.rmSync(remove);
  const writes = [];
  for (const [index, target] of targets.entries()) {
    const { specific, error } = await lifecycle("prewrite", {
      session_id: "roam-profiles", tool_use_id: `write-${index}`, cwd, hook_event_name: "PreToolUse",
      tool_name: "Write", tool_input: { file_path: target, content: content ?? "x\n" },
    }, cwd);
    writes.push(specific.permissionDecision === "deny" ? specific.permissionDecisionReason : error ?? "allowed");
    written(target, writes.at(-1));
  }
  changeFile();
  let ended;
  if (end.length) {
    const { answer, error } = await lifecycle("stop", { session_id: "roam-profiles", hook_event_name: "Stop", stop_hook_active: false });
    ended = { answer, error };
  }
  const read = await run(process.execPath, [LAUNCHER, "--pi-tool", "catalog", "{}"], "", 30, os.homedir());
  return { context: start.output, writes, catalog: read.output + (read.error ?? ""), ended };
}

try {
  const seen = {};
  for (const client of clients) seen[client] = await { pi, roam }[client]();
  console.log(JSON.stringify(seen));
} finally {
  fs.rmSync(temp, { recursive: true, force: true });
}
