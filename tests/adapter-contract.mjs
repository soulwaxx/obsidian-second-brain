// Every adapter gives the same answer for the same page write and the same search (issue #157). The Claude hook, the Pi
// extension and the MCP server run here; the Roam plugin runs the same cases in tests/roam-plugin.test.ts.
import assert from "node:assert/strict";
import { spawnSync } from "node:child_process";
import { createHash } from "node:crypto";
import * as fs from "node:fs";
import * as os from "node:os";
import * as path from "node:path";
import { pathToFileURL } from "node:url";
import { defaultLauncher as launcher, startMcp } from "./mcp-client.mjs";

const root = path.resolve(path.dirname(launcher), "..");
const python = process.env.PYTHON || "python3";
const secret = ["gh", "p_", "x9Kq2Lm8Zr4Tv7Bn3Wc6Hd1Fs5Jg0Ya8Pu2Q"].join("");
const cases = JSON.parse(fs.readFileSync(path.join(root, "tests/adapter-contract-cases.json"), "utf8")).cases
  .map((item) => ({ ...item, content: item.content.replace("SECRET", secret) }));
const work = fs.realpathSync(fs.mkdtempSync(path.join(os.tmpdir(), "adapter-contract-")));
const config = path.join(work, "properties.json");
Object.assign(process.env, { HOME: path.join(work, "home"), OBSIDIAN_AGENT_CONFIG: config, XDG_STATE_HOME: path.join(work, "state") });
delete process.env.OBSIDIAN_VAULT_PATH;
fs.mkdirSync(process.env.HOME);

function freshVault(name) {
  const vault = path.join(work, name);
  fs.mkdirSync(path.join(vault, "wiki/contract"), { recursive: true });
  fs.writeFileSync(path.join(vault, ".gitignore"), ".vault-meta/\n");
  fs.writeFileSync(path.join(vault, "wiki/contract/existing.md"), "---\ntype: note\n---\n# Existing\n\nquokka gateway\n");
  fs.writeFileSync(config, JSON.stringify({ vaultPath: vault }));
  assert.equal(spawnSync(python, [path.join(root, "scripts/obsidian-second-brain.py"), "build", "--vault", vault]).status, 0);
  return vault;
}

// Each adapter writes one page as its client would, and says whether the write was refused before any byte changed.
const hook = (sub, event) => {
  const result = spawnSync("bash", [path.join(root, "hooks/wiki-session.sh"), sub], { input: JSON.stringify(event), encoding: "utf8", cwd: work });
  try { return JSON.parse(result.stdout).hookSpecificOutput ?? {}; } catch { return {}; }
};
async function claude(vault, { path: page, content }, id) {
  const event = { session_id: "contract", tool_use_id: id, tool_name: "Write", tool_input: { file_path: path.join(vault, page), content } };
  if (hook("prewrite", event).permissionDecision === "deny") return "refused";
  fs.writeFileSync(path.join(vault, page), content);
  hook("postwrite", event);
  hook("stop", { session_id: "contract", hook_event_name: "Stop" });
}

async function piAdapter() {
  const { Type } = await import("typebox");
  globalThis.__contractType = Type;
  const directory = path.join(work, "pi/extensions");
  fs.mkdirSync(directory, { recursive: true });
  for (const name of ["hooks", "scripts", "skills"]) fs.symlinkSync(path.join(root, name), path.join(work, "pi", name));
  fs.writeFileSync(path.join(directory, "wiki.ts"), fs.readFileSync(path.join(root, "extensions/wiki.ts"), "utf8")
    .replace('import type { ExtensionAPI } from "@earendil-works/pi-coding-agent";', "type ExtensionAPI = unknown;")
    .replace('import { Type } from "typebox";', "const Type = (globalThis as any).__contractType;"));
  const handlers = new Map();
  await (await import(pathToFileURL(path.join(directory, "wiki.ts")).href)).default({ on: (name, run) => handlers.set(name, run), registerTool: () => {} });
  const ctx = { cwd: work, ui: { notify: () => {} }, sessionManager: { getSessionId: () => "contract" } };
  return async (vault, { path: page, content }, id) => {
    const event = { toolName: "write", toolCallId: id, input: { path: path.join(vault, page), content } };
    if ((await handlers.get("tool_call")(event, ctx))?.block) return "refused";
    fs.writeFileSync(path.join(vault, page), content);
    await handlers.get("tool_result")({ ...event, content: [], isError: false }, ctx);
    await handlers.get("turn_end")({}, ctx);
    await handlers.get("agent_end")({}, ctx);
  };
}

const sha = (file) => (fs.existsSync(file) ? createHash("sha256").update(fs.readFileSync(file)).digest("hex") : null);
const client = startMcp({ cwd: work, args: ["mcp", "--tools", "all"], env: {} });
async function mcp(vault, { path: page, content }) {
  const operations = [{ path: page, expectedHash: sha(path.join(vault, page)), content }];
  const call = async (name, input) => (await client.callTool(name, input)).result.structuredContent;
  const inspected = await call("wiki_batch_inspect", { operations });
  // An unapproved or stale apply is refused; a batch validates before it writes, so an invalid page is refused too.
  assert.equal((await call("wiki_batch_apply", { operations, planHash: "0".repeat(64) })).ok, false);
  if (!inspected.ok) return "refused";
  const applied = await call("wiki_batch_apply", { operations, planHash: inspected.payload.planHash });
  assert.equal(applied.ok, true, JSON.stringify(applied));
}

try {
  await client.initialize();
  const read = (file) => (fs.existsSync(file) ? fs.readFileSync(file, "utf8") : null);
  const adapters = { claude, pi: await piAdapter(), mcp };
  for (const [name, write] of Object.entries(adapters)) {
    for (const [index, item] of cases.entries()) {
      const vault = freshVault(`${name}-${index}`);
      const target = path.join(vault, item.path);
      const before = read(target);
      const answer = await write(vault, item, `call-${index}`);
      const label = `${name}: ${item.name}`;
      const logged = (read(path.join(vault, "wiki/log.md")) ?? "").includes(path.basename(item.path));
      assert.equal(logged, item.outcome === "finalized", `${label}: in the log`);
      if (item.outcome === "refused" || (name === "mcp" && item.outcome === "not-finalized")) {
        assert.equal(answer, "refused", label);
        assert.equal(read(target), before, `${label}: nothing was written`);
      } else {
        assert.equal(answer, undefined, label);
        assert.equal(read(target), item.content, label);
      }
    }
  }
  console.log(`Adapter contract PASS: ${cases.length} writes each through ${Object.keys(adapters).join(", ")}`);
} finally {
  await client.close();
  fs.rmSync(work, { recursive: true, force: true });
}
