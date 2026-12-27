// The Pi extension starts the opt-in background semantic refresh without awaiting it (features.semantic.refresh).
// Usage: node tests/semantic-refresh-extension.mjs extensions/wiki.ts hooks/wiki-session.sh skills/wiki/scripts/okf_mw
import assert from "node:assert/strict";
import * as fs from "node:fs";
import * as http from "node:http";
import * as os from "node:os";
import * as path from "node:path";
import { execFileSync } from "node:child_process";
import { pathToFileURL } from "node:url";

const [source, hook, middleware] = process.argv.slice(2);
if (!source || !hook || !middleware) throw new Error("extension, hook, and middleware paths required");
const repo = path.resolve(path.dirname(source), "..");
const sleep = (ms) => new Promise((resolve) => setTimeout(resolve, ms));
const waitFor = async (predicate, timeoutMs = 60000) => {
  const end = Date.now() + timeoutMs;
  while (Date.now() < end) {
    if (predicate()) return true;
    await sleep(50);
  }
  return false;
};

const tmp = fs.mkdtempSync(path.join(os.tmpdir(), "semantic-refresh-extension-"));
const stats = { tags: 0, embeds: 0 };
const server = http.createServer((request, response) => {
  if (request.method === "GET") {
    stats.tags += 1;
    response.end(JSON.stringify({ models: [{ name: "model-a", digest: "digest-a" }] }));
    return;
  }
  let body = "";
  request.on("data", (chunk) => { body += chunk; });
  request.on("end", () => {
    stats.embeds += 1;
    const inputs = JSON.parse(body).input;
    // A slow model: every request takes three seconds.
    setTimeout(() => response.end(JSON.stringify({ embeddings: inputs.map(() => [1, 0]) })), 3000);
  });
});
await new Promise((resolve) => server.listen(0, "127.0.0.1", resolve));
const url = `http://127.0.0.1:${server.address().port}`;

try {
  const vault = path.join(tmp, "vault");
  fs.mkdirSync(path.join(vault, "wiki"), { recursive: true });
  for (const name of ["alpha", "beta"]) fs.writeFileSync(path.join(vault, "wiki", `${name}.md`), `# ${name}\n\n${name} topic paragraph.\n`);
  execFileSync("git", ["init", "-q", vault]);
  fs.writeFileSync(path.join(vault, ".gitignore"), ".vault-meta/\n");
  fs.mkdirSync(path.join(tmp, "extensions"), { recursive: true });
  fs.mkdirSync(path.join(tmp, "hooks"), { recursive: true });
  fs.cpSync(path.join(repo, "scripts"), path.join(tmp, "scripts"), { recursive: true });
  fs.cpSync(path.join(repo, "package.json"), path.join(tmp, "package.json"));
  fs.cpSync(path.resolve(middleware), path.join(tmp, "skills/wiki/scripts/okf_mw"), { recursive: true });
  fs.copyFileSync(hook, path.join(tmp, "hooks", "wiki-session.sh"));
  execFileSync("python3", [path.join(tmp, "scripts/bm25-index.py"), "build", "--vault", vault]);
  const configFile = path.join(tmp, "properties.json");
  const writeConfig = (refresh) => fs.writeFileSync(configFile, JSON.stringify({ vaultPath: vault, features: { retrievalRefresh: true, semantic: { enabled: true, refresh, model: "model-a", ollamaUrl: url, promptProfile: "none" } } }));
  process.env.OBSIDIAN_AGENT_CONFIG = configFile;
  process.env.OBSIDIAN_VAULT_PATH = vault;
  process.env.WIKI_MIDDLEWARE_DIR = path.resolve(middleware);
  process.env.HOME = tmp;
  const pythonLog = path.join(tmp, "python.log");
  const pythonWrapper = path.join(tmp, "python wrapper");
  const realPython = execFileSync("which", ["python3"], { encoding: "utf8" }).trim();
  fs.writeFileSync(pythonWrapper, `#!/bin/sh\nprintf '%s\\n' "$*" >> ${JSON.stringify(pythonLog)}\nexec ${JSON.stringify(realPython)} "$@"\n`, { mode: 0o700 });
  process.env.PYTHON = pythonWrapper;

  const importLine = 'import type { ExtensionAPI } from "@earendil-works/pi-coding-agent";';
  const typeImport = 'import { Type } from "typebox";';
  const typeStub = "const Type = new Proxy({}, { get: () => (...args) => ({ args }) });";
  const text = fs.readFileSync(source, "utf8");
  assert.ok(text.includes(importLine) && text.includes(typeImport));
  fs.writeFileSync(path.join(tmp, "extensions", "wiki.ts"), text.replace(importLine, "type ExtensionAPI = unknown;").replace(typeImport, typeStub));
  const { default: extension } = await import(pathToFileURL(path.join(tmp, "extensions", "wiki.ts")));
  const load = async () => {
    const handlers = new Map();
    await extension({ on: (event, handler) => handlers.set(event, handler), registerTool: () => {}, getAllTools: () => [], getActiveTools: () => [] });
    return handlers;
  };
  const ctx = { cwd: vault, sessionManager: { getSessionId: () => "pi-session" }, ui: { notify: () => {} } };
  const cache = path.join(vault, ".vault-meta/retrieval/chunks.json");

  // Refresh off (the default): nothing starts and the service is never contacted.
  writeConfig(false);
  let handlers = await load();
  await handlers.get("session_start")({}, ctx);
  await sleep(1500);
  assert.deepEqual(stats, { tags: 0, embeds: 0 }, "no background work unless features.semantic.refresh is true");
  assert.equal(fs.existsSync(cache), false);

  // Refresh on: session_start returns long before the build (every embedding request takes 3 s).
  writeConfig(true);
  handlers = await load();
  const started = Date.now();
  await handlers.get("session_start")({}, ctx);
  const elapsed = Date.now() - started;
  assert.ok(elapsed < 3000 * 2, `session_start must not wait for the build (took ${elapsed} ms)`);
  assert.equal(fs.existsSync(cache), false, "the build is still running when session_start returns");
  assert.ok(await waitFor(() => fs.existsSync(cache)), "the detached worker builds the cache");
  assert.match(fs.readFileSync(pythonLog, "utf8"), /semantic_refresh\.py start/, "background refresh uses PYTHON");
  const built = JSON.parse(fs.readFileSync(cache, "utf8"));
  assert.deepEqual(Object.keys(built.coverage).sort(), ["wiki/alpha.md", "wiki/beta.md"]);
  assert.ok(stats.embeds >= 1);

  // A second start inside the throttle window does not spawn another worker.
  const tagsBefore = stats.tags;
  await handlers.get("session_start")({}, { ...ctx, sessionManager: { getSessionId: () => "pi-session-two" } });
  await sleep(1500);
  assert.equal(stats.tags, tagsBefore, "throttled: one refresh start per vault per 30 seconds");
  console.log("semantic refresh extension: ok");
} finally {
  server.close();
  server.closeAllConnections?.();
  await sleep(300);
  fs.rmSync(tmp, { recursive: true, force: true });
}
