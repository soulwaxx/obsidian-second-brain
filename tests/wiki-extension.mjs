import assert from "node:assert/strict";
import * as fs from "node:fs";
import * as os from "node:os";
import * as path from "node:path";
import { fileURLToPath, pathToFileURL } from "node:url";
import { execFileSync } from "node:child_process";
import { installedPackage } from "./pi-runtime-paths.mjs";

const [source, hook, middleware] = process.argv.slice(2);
if (!source || !hook || !middleware) throw new Error("extension, hook, and middleware paths required");

const tmp = fs.mkdtempSync(path.join(os.tmpdir(), "wiki-extension-"));
try {
  const vault = path.join(tmp, "vault");
  fs.mkdirSync(path.join(vault, "wiki", "topic"), { recursive: true });
  fs.mkdirSync(path.join(vault, "wiki", ".raw"));
  fs.mkdirSync(path.join(tmp, "extensions"), { recursive: true });
  fs.mkdirSync(path.join(tmp, "hooks"), { recursive: true });
  fs.mkdirSync(path.join(tmp, "scripts"), { recursive: true });
  fs.copyFileSync(hook, path.join(tmp, "hooks", "wiki-session.sh"));
  for (const script of ["config_contract.py", "hook_json.py", "module_loading.py", "retrieval_projection.py", "retrieval_policy.py", "retrieval_tokenizer.py", "semantic_profiles.py", "loopback_url.py", "wiki_lifecycle.py", "bm25-index.py", "bm25_history.py", "bm25_postings.py", "bm25_sources.py", "drive_hygiene.py", "auto_recall.py", "obsidian-second-brain.py", "retrieval.py", "retrieval_reads.py", "retrieval_filters.py", "search_lifecycle.py", "declared_freshness.py", "bash_wiki_warning.py", "connect.py", "save_handoff.py", "python_probe.py"]) {
    fs.copyFileSync(path.resolve(path.dirname(source), `../scripts/${script}`), path.join(tmp, "scripts", script));
  }
  // Search loads the validator from the package-relative middleware layout.
  fs.mkdirSync(path.join(tmp, "skills/wiki/scripts"), { recursive: true });
  fs.cpSync(path.resolve(middleware), path.join(tmp, "skills/wiki/scripts/okf_mw"), {
    recursive: true, filter: (entry) => path.basename(entry) !== "__pycache__",
  });
  // doctor (the not-ready recall notice) loads the connect adapters.
  fs.cpSync(path.resolve(path.dirname(source), "../scripts/connect_adapters"), path.join(tmp, "scripts/connect_adapters"), { recursive: true });
  fs.copyFileSync(path.resolve(path.dirname(source), "../scripts/wiki-tools.json"), path.join(tmp, "scripts/wiki-tools.json"));
  process.env.OBSIDIAN_AGENT_CONFIG = path.join(tmp, "properties.json");
  fs.writeFileSync(process.env.OBSIDIAN_AGENT_CONFIG, JSON.stringify({ vaultPath: path.join(tmp, "other-vault") }));
  process.env.OBSIDIAN_VAULT_PATH = vault;
  const importLine = 'import type { ExtensionAPI } from "@earendil-works/pi-coding-agent";';
  const typeImport = 'import { Type } from "typebox";';
  const typeStub = `const Type = { Object: (properties, options) => ({ kind: "object", properties, options }), String: (options) => ({ kind: "string", options }), Boolean: () => ({ kind: "boolean" }), Record: (key, value) => ({ kind: "record", key, value }), Unknown: () => ({ kind: "unknown" }), Optional: (schema) => ({ kind: "optional", schema }), Integer: (options) => ({ kind: "integer", options }), Number: (options) => ({ kind: "number", options }), Union: (schemas) => ({ kind: "union", schemas }), Null: () => ({ kind: "null" }), Literal: (value) => ({ kind: "literal", value }), Unsafe: (schema) => schema };`;
  const text = fs.readFileSync(source, "utf8");
  assert.ok(text.includes(importLine));
  assert.ok(text.includes(typeImport));
  const runtime = installedPackage();
  const version = runtime ? JSON.parse(fs.readFileSync(path.join(runtime, "package.json"))).version : "1.11.0";
  const [major, minor] = version.split(".").map(Number);
  const literal = major > 1 || (major === 1 && minor >= 11);
  const fixtureSource = text.replace(importLine, 'type ExtensionAPI = unknown;').replace(typeImport, typeStub)
    .replace('import("@earendil-works/pi-coding-agent")', `Promise.resolve({ VERSION: ${JSON.stringify(version)} })`)
    + "\nexport { HOOK_TIMEOUTS, toolPath };\n";
  const register = (handlers, tools = []) => ({ on: (event, handler) => handlers.set(event, handler), registerTool: (tool) => tools.push(tool) });
  fs.writeFileSync(path.join(tmp, "extensions", "wiki.ts"), fixtureSource);
  process.env.WIKI_MIDDLEWARE_DIR = path.resolve(middleware);
  const handlers = new Map();
  const registeredTools = [];
  const { default: extension, HOOK_TIMEOUTS } = await import(pathToFileURL(path.join(tmp, "extensions", "wiki.ts")));
  const claudeHooks = JSON.parse(fs.readFileSync(path.join(path.dirname(hook), "hooks.json"), "utf8")).hooks;
  for (const [event, index, sub] of [["SessionStart", 0, "start"], ["UserPromptSubmit", 0, "recall"], ["PreToolUse", 0, "guard"], ["PreToolUse", 0, "prewrite-capture"], ["PreToolUse", 1, "finalize"], ["PreToolUse", 2, "bash-pre"], ["PostToolUse", 0, "postwrite"], ["Stop", 0, "stop"], ["Stop", 0, "detect"]]) {
    assert.equal(HOOK_TIMEOUTS[sub], claudeHooks[event][index].hooks[0].timeout * 1000, `${sub} uses Claude's timeout`);
  }
  await extension(register(handlers, registeredTools));
  assert.deepEqual(registeredTools.map((tool) => tool.name), ["wiki_search", "wiki_catalog", "wiki_outline", "wiki_read", "wiki_doctor"]);
  for (const tool of registeredTools) {
    assert.equal(tool.exposure, undefined, "default direct exposure leaves user's other selection alone");
    assert.deepEqual(tool.annotations, { readOnlyHint: true, destructiveHint: false, idempotentHint: true, openWorldHint: false });
    assert.equal(tool.outputSchema.options.additionalProperties, false);
    assert.equal(tool.parameters.additionalProperties, false);
    assert.equal(typeof tool.execute, "function");
  }
  for (const tool of registeredTools) assert.ok(tool.parameters.properties.vault && !tool.parameters.required?.includes("vault"), `${tool.name} vault is optional`);
  const nativeSearch = registeredTools.find((tool) => tool.name === "wiki_search");
  assert.deepEqual(nativeSearch.parameters.required, ["query"], "filters are optional");
  assert.deepEqual(Object.keys(nativeSearch.parameters.properties.filters.properties), ["type", "path", "status", "project", "date_from", "date_to"]);
  const alreadyAborted = new AbortController();
  alreadyAborted.abort();
  const preAbortedResult = await nativeSearch.execute("pre-aborted", { query: "fixture" }, alreadyAborted.signal, undefined, { cwd: vault });
  assert.equal(preAbortedResult.structuredContent.code, "aborted");
  const failedLauncherResult = await nativeSearch.execute("missing-launcher", { query: "fixture" }, undefined, undefined, { cwd: vault });
  assert.equal(failedLauncherResult.structuredContent.code, "invalid-process-output", "launcher startup failure closes the tool without leaking a child");
  // A standalone Bun host reports the Pi binary as execPath, not an interpreter.
  const launcher = path.join(tmp, "scripts", "obsidian-second-brain.mjs");
  fs.writeFileSync(launcher, 'console.log(JSON.stringify({ operation: process.argv[3], ok: true }));\n');
  const node = process.execPath;
  const savedNode = process.env.OSB_NODE;
  const savedPath = process.env.PATH;
  const host = path.join(tmp, "compiled-pi");
  fs.writeFileSync(host, "#!/bin/sh\nexit 0\n", { mode: 0o700 });
  const bin = path.join(tmp, "bin");
  fs.mkdirSync(bin);
  fs.symlinkSync(node, path.join(bin, "node"));
  const runSearch = async () => (await nativeSearch.execute("runner", { query: "fixture" }, undefined, undefined, { cwd: vault })).structuredContent;
  try {
    delete process.env.OSB_NODE;
    process.env.PATH = bin;
    Object.defineProperty(process.versions, "bun", { value: "1.0.0", configurable: true });
    process.execPath = host;
    assert.deepEqual(await runSearch(), { operation: "search", ok: true }, "compiled Pi uses Node from PATH, not its own executable");
    process.env.OSB_NODE = node;
    process.env.PATH = "";
    assert.deepEqual(await runSearch(), { operation: "search", ok: true }, "explicit Node works without Node on PATH");
    process.env.OSB_NODE = path.join(tmp, "missing-node");
    assert.equal((await runSearch()).code, "process-start", "unavailable interpreter reports a structured startup error");
    delete process.env.OSB_NODE;
    delete process.versions.bun;
    process.execPath = node;
    assert.deepEqual(await runSearch(), { operation: "search", ok: true }, "Node-hosted Pi keeps its interpreter without Node on PATH");
  } finally {
    process.execPath = node;
    delete process.versions.bun;
    if (savedNode === undefined) delete process.env.OSB_NODE;
    else process.env.OSB_NODE = savedNode;
    if (savedPath === undefined) delete process.env.PATH;
    else process.env.PATH = savedPath;
    fs.rmSync(launcher);
  }
  // The launcher cap excludes its one protocol newline.
  for (const [size, suffix, expected] of [[65536, "\n", true], [65537, "\n", false], [65537, "", false]]) {
    fs.writeFileSync(launcher, `const prefix = JSON.stringify({operation: "search", ok: true, payload: {text: ""}}); const n = ${size} - Buffer.byteLength(prefix); process.stdout.write(JSON.stringify({operation: "search", ok: true, payload: {text: "x".repeat(n)}}) + ${JSON.stringify(suffix)});`);
    const result = await runSearch();
    assert.equal(result.ok, expected, `transport size ${size} suffix ${JSON.stringify(suffix)}`);
    if (!expected) assert.equal(result.code, "output-limit");
  }
  fs.rmSync(launcher);
  const ctx = { cwd: vault, sessionManager: { getSessionId: () => "pi-writer-session" }, ui: { notify: () => {} } };
  const call = (p, toolName = "write") => handlers.get("tool_call")({ toolName, input: { path: p } }, ctx);
  assert.equal(await call("wiki/topic/attachment.bin"), undefined);
  assert.equal(await call("outside.md"), undefined);
  for (const p of ["wiki/index.md", "wiki/topic/index.md", "wiki/log.md", "wiki/.raw/secret.env"]) {
    assert.equal((await call(p))?.block, true, `expected block: ${p}`);
  }
  // Likely secrets are refused before the tool runs; values are assembled at runtime and never echoed.
  const fakeToken = "gh" + "p_aB3dE5gH7jK9mN1pQ3sT5vW7yZ9bD1fH3jK5";
  const secretPage = path.join(vault, "wiki/topic/secret-page.md");
  const secretCalls = [
    { toolCallId: "secret-write", toolName: "write", input: { path: secretPage, content: `---\ntype: note\n---\nkey ${fakeToken}\n` } },
    { toolCallId: "secret-edit", toolName: "edit", input: { path: secretPage, edits: [{ oldText: "a", newText: `key ${fakeToken}` }] } },
    { toolCallId: "secret-legacy-edit", toolName: "edit", input: { path: secretPage, oldText: "a", newText: `key ${fakeToken}` } },
    { toolCallId: "secret-ledger", toolName: "write", input: { path: path.join(vault, "wiki/meta/evidence/asset.json"), content: JSON.stringify({ note: fakeToken }) } },
  ];
  for (const event of secretCalls) {
    const refusal = await handlers.get("tool_call")(event, ctx);
    assert.equal(refusal?.block, true, `secret write must be refused: ${event.toolCallId}`);
    assert.match(refusal.reason, /GitHub token/);
    assert.ok(!refusal.reason.includes(fakeToken), "refusal must not echo the secret");
  }
  assert.equal(fs.existsSync(secretPage), false, "refused write must not create bytes");
  assert.equal(await handlers.get("tool_call")({ toolCallId: "clean-ledger", toolName: "write", input: { path: path.join(vault, "wiki/meta/evidence/asset.json"), content: JSON.stringify({ note: "api_key=<your-key>" }) } }, ctx), undefined);
  assert.equal(await handlers.get("tool_call")({ toolCallId: "outside-secret", toolName: "write", input: { path: path.join(tmp, "outside-secret.txt"), content: fakeToken } }, ctx), undefined, "non-wiki writes are not scanned");
  // Pi matches every oldText against the original file and falls back to normalized matching, so the
  // scanner must too: neither a later edit that rewrites the new value nor a lookalike hyphen hides it.
  const piRealValue = "Q7abcdefgh12345";
  const piPage = path.join(vault, "wiki/topic/pi-edit-page.md");
  for (const [stored, edits] of [
    ["api_key = <your-key>\nsee Q7 report\n", [{ oldText: "<your-key>", newText: piRealValue }, { oldText: "Q7", newText: "<" }]],
    ["api_key = <your\u2011key>\n", [{ oldText: "<your-key>", newText: piRealValue }]],
  ]) {
    fs.writeFileSync(piPage, `---\ntype: note\n---\n${stored}`);
    const refusal = await handlers.get("tool_call")({ toolCallId: "pi-edit-semantics", toolName: "edit", input: { path: piPage, edits } }, ctx);
    assert.equal(refusal?.block, true, "Pi edit semantics must not hide a new credential value");
    assert.match(refusal.reason, /credential assignment/);
    assert.ok(!refusal.reason.includes(piRealValue));
  }
  fs.rmSync(piPage);
  const savedHome = process.env.HOME;
  const initialConfig = fs.readFileSync(process.env.OBSIDIAN_AGENT_CONFIG, "utf8");
  process.env.HOME = tmp;
  try {
    const hostWrite = runtime
      ? (await import(pathToFileURL(path.join(runtime, "dist/core/tools/write.js")))).createWriteTool(vault)
      : null;
    const { toolPath } = await import(pathToFileURL(path.join(tmp, "extensions", "wiki.ts")));
    // Both contracts stay covered even when only one host is installed.
    assert.equal(toolPath("@file:///tmp/with%20space", vault, false, false), "/tmp/with space");
    assert.equal(toolPath("@file:///tmp/with%20space", vault, false, true), "@file:///tmp/with%20space");
    assert.equal(toolPath("with\u202Fspace", vault, false, false), "with space");
    assert.equal(toolPath("with\u202Fspace", vault, false, true), "with\u202Fspace");
    const spellings = literal ? [
      (p) => p,
      (p) => pathToFileURL(p).href,
      (p) => `~/${path.relative(tmp, p)}`,
      (p) => path.relative(vault, p),
      (p) => p.replace("with space", "with\u202Fspace"),
    ] : [
      (p) => `@${p}`,
      (p) => pathToFileURL(p).href,
      (p) => `~/${path.relative(tmp, p)}`,
      (p) => `@${pathToFileURL(p).href}`,
      (p) => p.replace("with space", "with\u202Fspace"),
    ];
    fs.mkdirSync(path.join(vault, "wiki/with space"));
    if (literal) {
      fs.mkdirSync(path.join(vault, "wiki/with\u202Fspace"));
      const wikiCtx = { ...ctx, cwd: path.join(vault, "wiki") };
      const protectedCall = { toolName: "write", input: { path: "@folder/index.md" } };
      assert.equal((await handlers.get("tool_call")(protectedCall, wikiCtx))?.block, true);
      assert.equal(await call("@" + path.join(vault, "wiki/index.md")), undefined,
        "an @-prefixed absolute-looking path is a literal ordinary relative path");
      const plain = path.join(vault, "wiki/with space/only-here.md");
      const alternate = plain.replace("with space", "with\u202Fspace");
      fs.writeFileSync(plain, "---\ntype: note\n---\nOriginal.\n");
      for (const name of [alternate, pathToFileURL(alternate).href]) {
        assert.equal(toolPath(name, vault, true, true), plain, "edit finds the existing alternate");
        assert.equal(toolPath(name, vault, false, true), alternate, "write never falls back");
      }
      const edit = { toolName: "edit", toolCallId: "variant-edit", input: {
        path: alternate, edits: [{ oldText: "Original.", newText: "Updated." }],
      } };
      assert.equal(await handlers.get("tool_call")(edit, ctx), undefined);
      const state = JSON.parse(fs.readFileSync(path.join(vault, ".vault-meta/lifecycle/state.json")));
      assert.ok(state.pending[fs.realpathSync(plain)], "edit capture follows the existing alternate");
      if (runtime) {
        const { createEditTool } = await import(pathToFileURL(path.join(runtime, "dist/core/tools/edit.js")));
        await createEditTool(vault).execute(edit.toolCallId, edit.input);
      } else fs.writeFileSync(plain, "---\ntype: note\n---\nUpdated.\n");
      assert.match(fs.readFileSync(plain, "utf8"), /Updated/);
      await handlers.get("tool_result")({ ...edit, isError: false }, ctx);
      await handlers.get("turn_end")({}, ctx);
      fs.writeFileSync(alternate, "---\ntype: note\n---\nLiteral.\n");
      assert.equal(toolPath(alternate, vault, true, true), alternate, "literal wins when both exist");
    }
    for (const [i, spelling] of spellings.entries()) {
      for (const target of ["wiki/index.md", "wiki/with space/log.md", ".obsidian/app.json", ".raw/secret.txt"]) {
        assert.equal((await call(spelling(path.join(vault, target))))?.block, true, `alternate path must be guarded: ${target}, spelling ${i}`);
      }
      const folder = literal && i === 4 ? "with\u202Fspace" : "with space";
      const target = path.join(vault, "wiki", folder, `alias-${i}.md`);
      const event = { toolCallId: `path-alias-${i}`, toolName: "write", input: { path: spelling(target), content: "---\ntype: note\n---\nAlias page.\n" } };
      assert.equal(await handlers.get("tool_call")(event, ctx), undefined);
      const pending = JSON.parse(fs.readFileSync(path.join(vault, ".vault-meta/lifecycle/state.json"), "utf8"));
      assert.ok(pending.pending[path.join(fs.realpathSync(path.dirname(target)), path.basename(target))], "alternate path must capture the actual destination");
      if (hostWrite) await hostWrite.execute(event.toolCallId, event.input);
      else fs.writeFileSync(target, event.input.content);
      await handlers.get("tool_result")({ ...event, isError: false }, ctx);
      await handlers.get("turn_end")({}, ctx);
      const navigation = path.join(vault, "wiki", folder, "index.md");
      assert.ok(fs.readFileSync(navigation, "utf8").includes(`alias-${i}.md`));
      assert.equal(await handlers.get("tool_call")({ toolName: "read", input: { path: spelling(navigation) } }, ctx), undefined);
      if (runtime) {
        const hostRead = (await import(pathToFileURL(path.join(runtime, "dist/core/tools/read.js")))).createReadTool(vault);
        const read = await hostRead.execute(`path-read-${i}`, { path: spelling(navigation) });
        assert.ok(JSON.stringify(read).includes(`alias-${i}.md`), "installed Pi read must resolve the same navigation destination");
      }
    }
    fs.writeFileSync(process.env.OBSIDIAN_AGENT_CONFIG, JSON.stringify({ vaultPath: vault }));
    const tildeCopy = path.join(tmp, "extensions/obsidian-tilde.ts");
    fs.writeFileSync(tildeCopy, fixtureSource);
    process.env.OBSIDIAN_AGENT_CONFIG = "~/properties.json";
    delete process.env.OBSIDIAN_VAULT_PATH;
    const tildeHandlers = new Map();
    await (await import(pathToFileURL(tildeCopy))).default(register(tildeHandlers));
    assert.match((await tildeHandlers.get("before_agent_start")({}, ctx)).message.content, /Configured Obsidian wiki:/);
    assert.match(execFileSync("bash", [hook, "start"], { cwd: tmp, encoding: "utf8", env: process.env }), /Configured Obsidian wiki:/);
    // A literal `~/` in the invocation override (quoted export, env file) must select and guard the vault.
    fs.writeFileSync(path.join(tmp, "properties.json"), JSON.stringify({ vaultPath: null }));
    process.env.OBSIDIAN_VAULT_PATH = `~/${path.relative(process.env.HOME, vault)}`;
    const overrideCopy = path.join(tmp, "extensions/obsidian-tilde-override.ts");
    fs.writeFileSync(overrideCopy, fixtureSource);
    const overrideHandlers = new Map();
    await (await import(pathToFileURL(overrideCopy))).default(register(overrideHandlers));
    assert.match((await overrideHandlers.get("before_agent_start")({}, ctx)).message.content, /Configured Obsidian wiki:/);
    assert.equal((await overrideHandlers.get("tool_call")({ toolName: "write", input: { path: path.join(vault, "wiki/index.md"), content: "x" } }, ctx))?.block, true,
      "a ~/ override must keep the reserved-file guard active");
  } finally {
    if (savedHome === undefined) delete process.env.HOME;
    else process.env.HOME = savedHome;
    process.env.OBSIDIAN_AGENT_CONFIG = path.join(tmp, "properties.json");
    fs.writeFileSync(process.env.OBSIDIAN_AGENT_CONFIG, initialConfig);
    process.env.OBSIDIAN_VAULT_PATH = vault;
  }
  fs.symlinkSync(path.join(vault, "wiki", "topic"), path.join(vault, "wiki", "alias"));
  assert.equal((await call("wiki/alias/page.md", "edit"))?.block, true);
  assert.equal((await call("wiki/topic/page.md", "bash")), undefined);
  let injected;
  await handlers.get("session_start")({}, { ...ctx, ui: { notify: () => {} } });
  injected = await handlers.get("before_agent_start")({}, ctx);
  assert.match(injected.message.content, /wiki locator/);
  assert.doesNotMatch(injected.message.content, /# Test TOC/);
  const resumedLocator = await handlers.get("before_agent_start")({}, { ...ctx, sessionManager: { getSessionId: () => "pi-resumed-session" } });
  assert.match(resumedLocator.message.content, /wiki locator/, "new/resumed session identity receives its own locator");
  await handlers.get("session_compact")({}, ctx);
  assert.match((await handlers.get("before_agent_start")({}, ctx)).message.content, /wiki locator/,
    "compaction re-injects the locator after its prior context may have been discarded");
  const locatorRetargetVault = path.join(tmp, "locator-retarget-vault");
  fs.mkdirSync(path.join(locatorRetargetVault, "wiki"), { recursive: true });
  fs.writeFileSync(path.join(locatorRetargetVault, "wiki", "Unique Locator.md"), "---\\ntype: note\\ntitle: Unique Retarget Locator\\n---\\n# Unique Retarget Locator\\n");
  process.env.OBSIDIAN_VAULT_PATH = locatorRetargetVault;
  const retargetedLocator = await handlers.get("before_agent_start")({}, ctx);
  assert.match(retargetedLocator.message.content, /locator-retarget-vault/,
    "same session reloads and injects the locator for a newly selected vault");
  process.env.OBSIDIAN_VAULT_PATH = vault;
  const returnedLocator = await handlers.get("before_agent_start")({}, ctx);
  assert.match(returnedLocator.message.content, /Configured Obsidian wiki: .*\/vault\/wiki/,
    "same session reinjects the current locator when configuration returns from B to previously visited A");
  assert.equal(await handlers.get("before_agent_start")({}, ctx), undefined,
    "same selected session/vault pair remains deduplicated after A-B-A reselection");

  // Broken-config repair is limited to the exact selected regular config file.
  fs.writeFileSync(process.env.OBSIDIAN_AGENT_CONFIG, JSON.stringify({ vaultPath: vault, features: { guard: "bad" }, custom: { preserve: true } }));
  const repairCopy = path.join(tmp, "extensions", "obsidian-repair.ts");
  fs.writeFileSync(repairCopy, fixtureSource);
  const repairHandlers = new Map();
  const { default: repairExtension } = await import(pathToFileURL(repairCopy));
  await repairExtension(register(repairHandlers));
  const otherCwd = path.join(tmp, "outside");
  fs.mkdirSync(otherCwd);
  const outsideDiagnostic = await repairHandlers.get("before_agent_start")({}, { cwd: otherCwd });
  assert.match(outsideDiagnostic.message.content, /integration is fail-closed/);
  assert.equal(await repairHandlers.get("tool_call")({ toolName: "write", input: { path: path.join(otherCwd, "ordinary.ts") } }, { cwd: otherCwd }), undefined,
    "invalid vault configuration must not block unrelated repository writes");
  // One diagnostic is sufficient across cwd changes; repeat prompts are suppressed.
  assert.equal(await repairHandlers.get("before_agent_start")({}, ctx), undefined,
    "unchanged config diagnostics must not renew an already proposed repair");
  const changedInvalidConfig = JSON.parse(fs.readFileSync(process.env.OBSIDIAN_AGENT_CONFIG, "utf8"));
  changedInvalidConfig.custom.repairRevision = 2;
  fs.writeFileSync(process.env.OBSIDIAN_AGENT_CONFIG, JSON.stringify(changedInvalidConfig));
  const changedRepairDiagnostic = await repairHandlers.get("before_agent_start")({}, ctx);
  assert.match(changedRepairDiagnostic.message.content, /exact minimal changes/,
    "a changed invalid config must present a new exact repair proposal");
  const alternateVault = path.join(tmp, "alternate-vault");
  fs.mkdirSync(alternateVault);
  process.env.OBSIDIAN_VAULT_PATH = alternateVault;
  const changedVaultDiagnostic = await repairHandlers.get("before_agent_start")({}, { cwd: alternateVault });
  assert.match(changedVaultDiagnostic.message.content, /exact minimal changes/,
    "a changed configured vault must present a new repair proposal");
  process.env.OBSIDIAN_VAULT_PATH = vault;
  assert.match((await repairHandlers.get("before_agent_start")({}, ctx)).message.content, /exact minimal changes/,
    "returning to the original vault must not reuse another vault's proposal");
  fs.writeFileSync(process.env.OBSIDIAN_AGENT_CONFIG, JSON.stringify({ vaultPath: vault, features: { toc: false } }));
  const removedKeyDiagnostic = (await repairHandlers.get("before_agent_start")({}, ctx)).message.content;
  assert.match(removedKeyDiagnostic, /features\.toc has been removed.* setup --vault .* --configure`.*Do not edit .* by hand/,
    "a removed 3.x key must lead to the reviewed setup, not to a manual edit");
  assert.doesNotMatch(removedKeyDiagnostic, /exact minimal changes/);
  fs.writeFileSync(process.env.OBSIDIAN_AGENT_CONFIG, JSON.stringify(changedInvalidConfig));
  assert.equal((await repairHandlers.get("tool_call")({ toolName: "write", input: { path: "wiki/topic/page.md" } }, ctx))?.block, true,
    "wiki writes remain blocked while config is invalid");
  const invalidConfigPage = path.join(vault, "wiki/topic/config-result.md");
  fs.writeFileSync(invalidConfigPage, "fixture");
  const invalidConfigResult = await repairHandlers.get("tool_result")({ toolCallId: "bad-config-result", toolName: "write", input: { path: invalidConfigPage }, isError: false, content: [] }, ctx);
  assert.equal(invalidConfigResult.isError, true, "postwrite config failure marks the tool result as an error");
  fs.rmSync(invalidConfigPage);
  assert.equal(await repairHandlers.get("tool_call")({ toolName: "write", input: { path: path.join(tmp, "other-settings.json") } }, ctx), undefined,
    "unrelated files remain writable while the selected vault config is invalid");
  assert.equal(await repairHandlers.get("tool_call")({ toolName: "write", input: { path: process.env.OBSIDIAN_AGENT_CONFIG } }, ctx), undefined,
    "the selected fixture config can be repaired");
  const configAlias = path.join(tmp, "config-alias.json");
  fs.symlinkSync(process.env.OBSIDIAN_AGENT_CONFIG, configAlias);
  assert.equal(await repairHandlers.get("tool_call")({ toolName: "write", input: { path: configAlias } }, ctx), undefined,
    "unrelated settings remain writable; config repair authority is not granted through aliases");
  const selectedConfig = JSON.parse(fs.readFileSync(process.env.OBSIDIAN_AGENT_CONFIG, "utf8"));
  selectedConfig.features.guard = true;
  fs.writeFileSync(process.env.OBSIDIAN_AGENT_CONFIG, JSON.stringify(selectedConfig));
  assert.deepEqual(JSON.parse(fs.readFileSync(process.env.OBSIDIAN_AGENT_CONFIG, "utf8")).custom, { preserve: true, repairRevision: 2 });
  const revalidatedPage = path.join(vault, "wiki/topic/revalidated.md");
  assert.equal(await repairHandlers.get("tool_call")({ toolCallId: "revalidated-write", toolName: "write", input: { path: revalidatedPage } }, ctx), undefined,
    "the same loaded session accepts page writes after config revalidation");
  fs.writeFileSync(revalidatedPage, "---\ntype: note\ntitle: Revalidated\n---\n# Revalidated\n");
  await repairHandlers.get("tool_result")({ toolCallId: "revalidated-write", toolName: "write", input: { path: revalidatedPage }, isError: false }, ctx);
  await repairHandlers.get("turn_end")({}, ctx);

  // Invalid configs must not crash loading or silently disable the integration.
  delete process.env.OBSIDIAN_VAULT_PATH;
  for (const config of ["{invalid", "null", "[]", JSON.stringify({ vaultPath: 42 })]) {
    fs.writeFileSync(process.env.OBSIDIAN_AGENT_CONFIG, config);
    const copy = path.join(tmp, "extensions", `obsidian-${Math.random()}.ts`);
    fs.writeFileSync(copy, fixtureSource);
    const { default: invalidExtension } = await import(pathToFileURL(copy));
    const invalidHandlers = new Map();
    await invalidExtension(register(invalidHandlers));
    const warnings = [];
    await invalidHandlers.get("session_start")({}, { ...ctx, ui: { notify: (message) => warnings.push(message) } });
    assert.match(warnings.join(" "), /(?:cannot load|invalid) .*properties\.json/);
    const diagnostic = await invalidHandlers.get("before_agent_start")({}, ctx);
    assert.equal(diagnostic, undefined, "do not direct outside/ambiguous work to repair another vault config");
  }
  process.env.OBSIDIAN_VAULT_PATH = vault;

  // An invalid config without a usable vaultPath leaves the vault unknown: the shared check (config_contract.py)
  // refuses pages and evidence ledgers under the wiki/ of anything that looks like a vault.
  {
    const savedState = process.env.XDG_STATE_HOME;
    const savedVault = process.env.OBSIDIAN_VAULT_PATH;
    delete process.env.OBSIDIAN_VAULT_PATH;
    process.env.XDG_STATE_HOME = path.join(tmp, "unknown-state");
    const unknown = path.join(tmp, "unknown");
    const found = path.join(unknown, "vault");
    fs.mkdirSync(path.join(found, ".obsidian"), { recursive: true });
    fs.mkdirSync(path.join(unknown, "plain", "wiki"), { recursive: true });
    fs.writeFileSync(process.env.OBSIDIAN_AGENT_CONFIG, "{invalid");
    const copy = path.join(tmp, "extensions", "obsidian-unknown.ts");
    fs.writeFileSync(copy, fixtureSource);
    const unknownHandlers = new Map();
    await (await import(pathToFileURL(copy))).default(register(unknownHandlers));
    let calls = 0;
    const attempt = (toolName, target, cwd = found) => unknownHandlers.get("tool_call")({ toolCallId: `unknown-${calls++}`, toolName, input: { path: target } }, { ...ctx, cwd });
    for (const bad of ["{invalid", "[]", JSON.stringify({ vaultPath: 42 })]) {
      fs.writeFileSync(process.env.OBSIDIAN_AGENT_CONFIG, bad);
      for (const toolName of ["write", "edit"]) {
        for (const target of [path.join(found, "wiki/index.md"), "wiki/topic/page.md", path.join(found, "wiki/meta/evidence/claim.json")]) {
          const refusal = await attempt(toolName, target);
          assert.equal(refusal?.block, true, `${bad}: ${toolName} ${target}`);
          assert.match(refusal.reason, /Obsidian configuration needs repair: (?:cannot load|invalid) .*properties\.json/);
        }
        for (const target of [path.join(found, "code.py"), path.join(unknown, "plain/wiki/page.md"), process.env.OBSIDIAN_AGENT_CONFIG]) {
          assert.equal(await attempt(toolName, target), undefined, `${bad}: ${toolName} ${target}`);
        }
      }
    }
    for (const bad of ["[".repeat(200000), `{"n":${"9".repeat(5000)}}`, '{"vaultPath":42,"n":NaN}', '{"vaultPath":null,"n":1e999}', '{"vaultPath":"/a\\u0000b"}', JSON.stringify({ vaultPath: path.join(unknown, "file"), features: 3 }), JSON.stringify({ vaultPath: 42, large: "x".repeat(2 ** 21) })]) {
      fs.writeFileSync(path.join(unknown, "file"), "not a directory");
      fs.writeFileSync(process.env.OBSIDIAN_AGENT_CONFIG, bad);
      assert.equal((await attempt("write", path.join(found, "wiki/index.md")))?.block, true, bad.slice(0, 60));
      for (const target of [path.join(found, "code.py"), process.env.OBSIDIAN_AGENT_CONFIG]) assert.equal(await attempt("write", target), undefined, `${bad.slice(0, 60)}: ${target}`);
    }
    // A config that breaks during a session keeps the remembered vault protected and may by now mean another one.
    const remembered = path.join(unknown, "remembered");
    fs.mkdirSync(path.join(remembered, "wiki"), { recursive: true });
    for (const bad of ["{invalid", JSON.stringify({ vaultPath: 42 }), "[".repeat(200000)]) {
      fs.writeFileSync(process.env.OBSIDIAN_AGENT_CONFIG, JSON.stringify({ vaultPath: remembered }));
      assert.equal(await attempt("write", path.join(found, "code.py")), undefined);
      fs.writeFileSync(process.env.OBSIDIAN_AGENT_CONFIG, bad);
      for (const target of [path.join(found, "wiki/index.md"), path.join(remembered, "wiki/page.md")]) assert.equal((await attempt("write", target))?.block, true, `${bad.slice(0, 60)}: ${target}`);
      for (const target of [path.join(found, "code.py"), process.env.OBSIDIAN_AGENT_CONFIG]) assert.equal(await attempt("write", target), undefined, `${bad.slice(0, 60)}: ${target}`);
    }
    // A check that cannot run refuses.
    fs.writeFileSync(process.env.OBSIDIAN_AGENT_CONFIG, "{invalid");
    const helper = path.join(tmp, "scripts/config_contract.py");
    const helperSource = fs.readFileSync(helper);
    fs.renameSync(helper, `${helper}.real`);
    fs.writeFileSync(helper, `import runpy, sys\nif any(a.startswith("--unknown-vault-write") for a in sys.argv):\n    raise SystemExit(3)\nrunpy.run_path(__file__ + ".real", run_name="__main__")\n`);
    assert.equal((await attempt("write", path.join(found, "code.py")))?.block, true, "a check that cannot run refuses");
    // Neither does a config read that fails before any vault is known, unless there is no config at all.
    fs.writeFileSync(helper, "raise SystemExit(3)\n");
    const failing = path.join(tmp, "extensions", "obsidian-failing.ts");
    fs.writeFileSync(failing, fixtureSource);
    const failingHandlers = new Map();
    await (await import(pathToFileURL(failing))).default(register(failingHandlers));
    const failingWrite = () => failingHandlers.get("tool_call")({ toolCallId: `failing-${calls++}`, toolName: "write", input: { path: path.join(found, "wiki/index.md") } }, { ...ctx, cwd: found });
    assert.equal((await failingWrite())?.block, true, "a config read that fails refuses");
    fs.rmSync(process.env.OBSIDIAN_AGENT_CONFIG);
    assert.equal(await failingWrite(), undefined, "a failing helper without a config stays off");
    fs.writeFileSync(helper, helperSource);
    fs.rmSync(`${helper}.real`);
    fs.writeFileSync(process.env.OBSIDIAN_AGENT_CONFIG, JSON.stringify({ vaultPath: null }));
    assert.equal(await attempt("write", path.join(found, "wiki/index.md")), undefined, "a valid config without a vault stays off");
    fs.writeFileSync(process.env.OBSIDIAN_AGENT_CONFIG, JSON.stringify({ vaultPath: "/nonexistent", sync: { owner: "external" } }));
    assert.equal(await attempt("write", path.join(found, "wiki/index.md")), undefined, "a valid config whose external vault is missing stays off");
    fs.rmSync(process.env.OBSIDIAN_AGENT_CONFIG);
    assert.equal(await attempt("write", path.join(found, "wiki/index.md")), undefined, "a missing config stays off");
    if (savedState === undefined) delete process.env.XDG_STATE_HOME; else process.env.XDG_STATE_HOME = savedState;
    if (savedVault === undefined) delete process.env.OBSIDIAN_VAULT_PATH; else process.env.OBSIDIAN_VAULT_PATH = savedVault;
  }

  // Same-session config changes are reloaded before guarded operations; an empty
  // invocation override is consistently treated as unset.
  process.env.OBSIDIAN_VAULT_PATH = "";
  fs.writeFileSync(process.env.OBSIDIAN_AGENT_CONFIG, JSON.stringify({ vaultPath: vault, features: { guard: false } }));
  const reloadCopy = path.join(tmp, "extensions", "obsidian-reload.ts");
  fs.writeFileSync(reloadCopy, fixtureSource);
  const reloadHandlers = new Map();
  const { default: reloadExtension } = await import(pathToFileURL(reloadCopy));
  await reloadExtension(register(reloadHandlers));
  assert.equal(await reloadHandlers.get("tool_call")({ toolName: "write", input: { path: "wiki/index.md" } }, ctx), undefined);
  fs.writeFileSync(process.env.OBSIDIAN_AGENT_CONFIG, JSON.stringify({ vaultPath: vault, features: { guard: true } }));
  assert.equal((await reloadHandlers.get("tool_call")({ toolName: "write", input: { path: "wiki/index.md" } }, ctx))?.block, true);

  fs.writeFileSync(process.env.OBSIDIAN_AGENT_CONFIG, JSON.stringify({ vaultPath: vault, features: { guard: false } }));
  const featureCopy = path.join(tmp, "extensions", "obsidian-features.ts");
  fs.writeFileSync(featureCopy, fixtureSource);
  const featureHandlers = new Map();
  const { default: featureExtension } = await import(pathToFileURL(featureCopy));
  await featureExtension(register(featureHandlers));
  assert.equal(await featureHandlers.get("tool_call")({ toolName: "write", input: { path: "wiki/index.md" } }, ctx), undefined);
  assert.equal((await featureHandlers.get("tool_call")({ toolCallId: "guard-off-secret", toolName: "write", input: { path: secretPage, content: `key ${fakeToken}` } }, ctx))?.block, true,
    "the secret check does not depend on the guard feature");
  assert.equal((await featureHandlers.get("tool_call")({ toolCallId: "guard-off-alias", toolName: "write", input: { path: path.join(vault, "WIKI/topic/alias.md"), content: `key ${fakeToken}` } }, ctx))?.block, true,
    "a case-different wiki/ spelling is scanned with the guard feature off");
  const simulateWrite = async (event, context) => {
    const result = await featureHandlers.get("tool_call")(event, context);
    if (!result?.block && typeof event.input.path === "string") {
      const target = path.resolve(context.cwd, event.input.path);
      if (fs.existsSync(target)) fs.appendFileSync(target, "\n");
    }
    return result;
  };
  const notifications = [];
  fs.unlinkSync(path.join(vault, "wiki/index.md")); // Replace the unmarked TOC fixture with middleware-owned output.
  const disabledPage = path.join(vault, "wiki/topic/disabled.md");
  fs.writeFileSync(disabledPage, "---\ntype: note\ntitle: Disabled Page\nlast_updated: 2026-01-09\n---\n# Disabled Page\n");
  await simulateWrite({ toolCallId: "write-1", toolName: "write", input: { path: disabledPage } }, ctx);
  let siblingReadFinished = false;
  let readDelayFiredResolve;
  const readDelayFired = new Promise((resolve) => { readDelayFiredResolve = resolve; });
  const originalSetTimeout = globalThis.setTimeout;
  let observedReadDelay = false;
  globalThis.setTimeout = (callback, delay, ...args) => {
    if (delay === 0 && !observedReadDelay) {
      observedReadDelay = true;
      return originalSetTimeout((...timerArgs) => {
        callback(...timerArgs);
        readDelayFiredResolve();
      }, delay, ...args);
    }
    return originalSetTimeout(callback, delay, ...args);
  };
  let siblingReadResult;
  const siblingRead = featureHandlers.get("tool_call")(
    { toolCallId: "read-1", toolName: "read", input: { path: "wiki/topic/index.md" } }, ctx,
  ).then((result) => { siblingReadFinished = true; siblingReadResult = result; });
  await readDelayFired;
  globalThis.setTimeout = originalSetTimeout;
  await new Promise((resolve) => setImmediate(resolve));
  assert.equal(siblingReadFinished, true, "in-flight wiki read must return a bounded block instead of waiting forever for a missing callback");
  assert.equal(siblingReadResult?.block, true, "sibling navigation must be blocked while the writer tool is still active");
  const alternateVaultCase = path.join(path.dirname(fs.realpathSync(vault)), path.basename(vault).replace(/[a-z]/gi, (c) => c === c.toLowerCase() ? c.toUpperCase() : c.toLowerCase()));
  if (fs.existsSync(alternateVaultCase) && fs.realpathSync(alternateVaultCase) === fs.realpathSync(vault)) {
    assert.equal((await featureHandlers.get("tool_call")({ toolName: "read", input: { path: path.join(alternateVaultCase, "wiki/topic/index.md") } }, ctx))?.block, true,
      "case-equivalent navigation reads must remain blocked during a foreign active writer");
  }
  await featureHandlers.get("tool_result")({ toolCallId: "write-1", toolName: "write", input: { path: disabledPage }, isError: false }, ctx);
  await siblingRead;
  assert.equal(await featureHandlers.get("tool_call")({ toolName: "read", input: { path: "wiki/topic/index.md" } }, ctx), undefined,
    "navigation becomes available after the writer result is settled and synchronized");

  // Missing generated indexes are still navigation barriers and trigger first-page reconciliation.
  const freshDir = path.join(vault, "wiki/fresh");
  fs.mkdirSync(freshDir);
  const freshPage = path.join(freshDir, "first-page.md");
  const freshWrite = { toolCallId: "fresh-first-page", toolName: "write", input: { path: freshPage } };
  await featureHandlers.get("tool_call")(freshWrite, ctx);
  fs.writeFileSync(freshPage, "---\ntype: note\ntitle: First Page\n---\n# First Page\n");
  await featureHandlers.get("tool_result")({ ...freshWrite, isError: false }, ctx);
  const freshIndex = path.join(freshDir, "index.md");
  assert.equal(fs.existsSync(freshIndex), false, "postwrite alone must leave first-page navigation pending");
  assert.equal(await featureHandlers.get("tool_call")({ toolName: "read", input: { path: freshIndex } }, ctx), undefined,
    "a missing canonical index read must finalize the first page before Pi attempts the read");
  assert.match(fs.readFileSync(freshIndex, "utf8"), /First Page/);

  // Foreign ownership blocks a reader of a not-yet-generated index, then the same reader retries.
  const foreignDir = path.join(vault, "wiki/foreign-fresh");
  fs.mkdirSync(foreignDir);
  const foreignPage = path.join(foreignDir, "first-page.md");
  const foreignCtx = { ...ctx, sessionManager: { getSessionId: () => "pi-foreign-writer" } };
  const freshReaderCtx = { ...ctx, sessionManager: { getSessionId: () => "pi-fresh-reader" } };
  const foreignWrite = { toolCallId: "foreign-fresh-page", toolName: "write", input: { path: foreignPage } };
  await featureHandlers.get("tool_call")(foreignWrite, foreignCtx);
  fs.writeFileSync(foreignPage, "---\ntype: note\ntitle: Foreign First Page\n---\n# Foreign First Page\n");
  await featureHandlers.get("tool_result")({ ...foreignWrite, isError: false }, foreignCtx);
  const foreignIndex = path.join(foreignDir, "index.md");
  assert.equal((await featureHandlers.get("tool_call")({ toolName: "read", input: { path: foreignIndex } }, freshReaderCtx))?.block, true,
    "reader must not bypass foreign pending ownership when the generated index is absent");
  await featureHandlers.get("turn_end")({}, foreignCtx);
  assert.equal(await featureHandlers.get("tool_call")({ toolName: "read", input: { path: foreignIndex } }, freshReaderCtx), undefined,
    "the same reader must retry missing-index finalization after the foreign writer settles");
  assert.match(fs.readFileSync(foreignIndex, "utf8"), /Foreign First Page/);

  const canonicalVaultForAlias = fs.realpathSync(vault);
  const caseAliasVault = path.join(path.dirname(canonicalVaultForAlias), path.basename(canonicalVaultForAlias).swapCase?.() ?? path.basename(canonicalVaultForAlias).replace(/[a-z]/gi, (c) => c === c.toLowerCase() ? c.toUpperCase() : c.toLowerCase()));
  if (fs.existsSync(caseAliasVault) && fs.realpathSync(caseAliasVault) === canonicalVaultForAlias) {
    const caseAliasCtx = { ...ctx, cwd: caseAliasVault };
    assert.equal((await featureHandlers.get("tool_call")({ toolName: "write", input: { path: "wiki/topic/alias-case.md" } }, caseAliasCtx))?.block, true,
      "case-equivalent vault-prefix writes must be refused rather than escaping lifecycle capture");
  }
  if (process.platform === "darwin" && canonicalVaultForAlias.startsWith("/private/var/")) {
    const aliasVault = canonicalVaultForAlias.replace(/^\/private\/var\//, "/var/");
    assert.equal(fs.realpathSync(aliasVault), canonicalVaultForAlias);
    const aliasPage = path.join(canonicalVaultForAlias, "wiki/topic/alias/nested/page.md");
    fs.mkdirSync(path.dirname(aliasPage), { recursive: true });
    fs.writeFileSync(aliasPage, "---\ntype: note\ntitle: Alias Page\nlast_updated: 2026-01-09\n---\n# Alias Page\n");
    const aliasCtx = { ...ctx, cwd: aliasVault };
    await simulateWrite({ toolCallId: "alias-write", toolName: "write", input: { path: "wiki/topic/alias/nested/page.md" } }, aliasCtx);
    let aliasReadFinished = false;
    let aliasDelayFiredResolve;
    const aliasDelayFired = new Promise((resolve) => { aliasDelayFiredResolve = resolve; });
    const aliasSetTimeout = globalThis.setTimeout;
    let sawAliasDelay = false;
    globalThis.setTimeout = (callback, delay, ...args) => {
      if (delay === 0 && !sawAliasDelay) {
        sawAliasDelay = true;
        return aliasSetTimeout((...timerArgs) => {
          callback(...timerArgs);
          aliasDelayFiredResolve();
        }, delay, ...args);
      }
      return aliasSetTimeout(callback, delay, ...args);
    };
    let aliasReadResult;
    const aliasRead = featureHandlers.get("tool_call")(
      { toolCallId: "alias-read", toolName: "read", input: { path: "wiki/topic/index.md" } }, aliasCtx,
    ).then((result) => { aliasReadFinished = true; aliasReadResult = result; });
    await aliasDelayFired;
    globalThis.setTimeout = aliasSetTimeout;
    await new Promise((resolve) => setImmediate(resolve));
    assert.equal(aliasReadFinished, true, "canonical alias navigation returns a bounded block while the writer tool remains active");
    assert.equal(aliasReadResult?.block, true);
    await featureHandlers.get("tool_result")({ toolCallId: "alias-write", toolName: "write", input: { path: "wiki/topic/alias/nested/page.md" }, isError: false }, aliasCtx);
    await aliasRead;
    assert.equal(await featureHandlers.get("tool_call")({ toolName: "read", input: { path: "wiki/topic/index.md" } }, aliasCtx), undefined,
      "canonical alias navigation resumes after the writer has settled");
    assert.match(fs.readFileSync(path.join(canonicalVaultForAlias, "wiki/topic/alias/nested/index.md"), "utf8"), /\[Alias Page\]/);
  }
  // A later tool/read in the same assistant turn must observe fresh navigation.
  assert.match(fs.readFileSync(path.join(vault, "wiki/topic/index.md"), "utf8"), /\[Disabled Page\]\(\.\/disabled.md\)/);
  await featureHandlers.get("turn_end")({}, { ...ctx, ui: { notify: (message) => notifications.push(message) } });
  assert.deepEqual(notifications, []);
  assert.match(fs.readFileSync(path.join(vault, "wiki/topic/index.md"), "utf8"), /\[Disabled Page\]\(\.\/disabled.md\)/);

  // A failed post-write validation must leave ordinary pages available for repair,
  // while generated navigation stays hidden until a successful synchronization.
  const repairPage = path.join(vault, "wiki/topic/repair-me.md");
  const repairWarnings = [];
  const repairCtx = { ...ctx, ui: { notify: (message) => repairWarnings.push(message) } };
  fs.writeFileSync(repairPage, "# Missing required frontmatter\n");
  await simulateWrite({ toolCallId: "repair-failed-write", toolName: "write", input: { path: repairPage } }, repairCtx);
  const failedWriteResult = await featureHandlers.get("tool_result")({ toolCallId: "repair-failed-write", toolName: "write", input: { path: repairPage }, isError: false, content: [{ type: "text", text: "write succeeded" }] }, repairCtx);
  assert.equal(failedWriteResult.isError, true, "postwrite failure marks the tool result as an error");
  assert.match(repairWarnings.join(" "), /post-write validation\/sync failed/);
  assert.match(failedWriteResult.content.map((part) => part.text ?? "").join(" "), /bytes were retained and were not successfully finalized/,
    "validation failure must be visible in the tool result presented to the model");
  const settleDiagnostic = await featureHandlers.get("agent_before_settle")({ entries: [], continue: false }, repairCtx);
  assert.equal(settleDiagnostic.continue, true, "the final actionable boundary allows at most one repair turn");
  assert.match(settleDiagnostic.entries[0].content, /Inspect\/repair the retained page/);
  const repeatedSettleDiagnostic = await featureHandlers.get("agent_before_settle")({ entries: [], continue: false }, repairCtx);
  assert.equal(repeatedSettleDiagnostic.continue, undefined, "persistent failures cannot cause unbounded continuation");
  const topicIndex = path.join(vault, "wiki/topic/index.md");
  const validPage = path.join(vault, "wiki/topic/valid-after-failure.md");
  fs.writeFileSync(validPage, "---\ntype: note\ntitle: Valid After Failure\nlast_updated: 2026-01-09\n---\n# Valid After Failure\n");
  await simulateWrite({ toolCallId: "valid-after-failure", toolName: "write", input: { path: validPage } }, repairCtx);
  await featureHandlers.get("tool_result")({ toolCallId: "valid-after-failure", toolName: "write", input: { path: validPage }, isError: false }, repairCtx);
  assert.equal(fs.readFileSync(topicIndex, "utf8").includes("valid-after-failure.md"), false,
    "valid page must not refresh navigation while a prior changed page remains invalid");
  assert.equal((await featureHandlers.get("tool_call")({ toolName: "read", input: { path: topicIndex } }, repairCtx))?.block, true,
    "valid page must not clear another changed page's validation barrier");
  assert.equal((await featureHandlers.get("tool_call")({ toolName: "read", input: { path: fs.realpathSync(repairPage) } }, repairCtx))?.block, undefined,
    "ordinary failed page must remain readable for diagnosis");
  assert.equal((await featureHandlers.get("tool_call")({ toolCallId: "repair-edit-probe", toolName: "edit", input: { path: path.relative(vault, repairPage) } }, repairCtx))?.block, undefined,
    "failed page must remain editable for repair");
  await featureHandlers.get("tool_result")({ toolCallId: "repair-edit-probe", toolName: "edit", input: { path: path.relative(vault, repairPage) }, isError: false }, repairCtx);
  assert.equal((await featureHandlers.get("tool_call")({ toolCallId: "repair-write-probe", toolName: "write", input: { path: path.relative(vault, repairPage) } }, repairCtx))?.block, undefined,
    "failed page must remain writable for repair");
  await featureHandlers.get("tool_result")({ toolCallId: "repair-write-probe", toolName: "write", input: { path: path.relative(vault, repairPage) }, isError: false }, repairCtx);
  const blockedNavigation = await simulateWrite({ toolName: "read", input: { path: fs.realpathSync(topicIndex) } }, repairCtx);
  assert.equal(blockedNavigation?.block, true,
    "generated navigation must remain blocked until recovery");
  fs.writeFileSync(repairPage, "---\ntype: note\ntitle: Repaired Page\nlast_updated: 2026-01-09\n---\n# Repaired Page\n");
  await simulateWrite({ toolCallId: "repair-write", toolName: "write", input: { path: path.relative(vault, repairPage) } }, repairCtx);
  await featureHandlers.get("tool_result")({ toolCallId: "repair-write", toolName: "write", input: { path: path.relative(vault, repairPage) }, isError: false }, repairCtx);
  assert.equal(await featureHandlers.get("tool_call")({ toolName: "read", input: { path: fs.realpathSync(topicIndex) } }, repairCtx), undefined,
    "generated navigation is readable again after recovery");
  assert.match(fs.readFileSync(topicIndex, "utf8"), /\[Repaired Page\]\(\.\/repair-me.md\)/,
    "navigation read finalizes the successful repair batch");
  assert.deepEqual(JSON.parse(fs.readFileSync(path.join(vault, ".vault-meta/lifecycle/state.json"), "utf8")).pending, {},
    "successful navigation-read finalization empties durable lifecycle pending state");
  assert.equal(await featureHandlers.get("agent_before_settle")({ entries: [], continue: false }, repairCtx), undefined,
    "successful navigation-read finalization clears this owner's obsolete model diagnostic and continuation budget");

  // Shutdown must not publish a valid later page while an earlier ordinary
  // page remains invalid, even after its immediate postwrite failure.
  const shutdownInvalid = path.join(vault, "wiki/topic/shutdown-invalid.md");
  const shutdownLater = path.join(vault, "wiki/topic/shutdown-later.md");
  fs.writeFileSync(shutdownInvalid, "# Missing frontmatter\n");
  await simulateWrite({ toolCallId: "shutdown-invalid", toolName: "write", input: { path: shutdownInvalid } }, repairCtx);
  await featureHandlers.get("tool_result")({ toolCallId: "shutdown-invalid", toolName: "write", input: { path: shutdownInvalid }, isError: false }, repairCtx);
  fs.writeFileSync(shutdownLater, "---\ntype: note\ntitle: Shutdown Later\n---\n# Shutdown Later\n");
  await simulateWrite({ toolCallId: "shutdown-later", toolName: "write", input: { path: shutdownLater } }, repairCtx);
  await featureHandlers.get("tool_result")({ toolCallId: "shutdown-later", toolName: "write", input: { path: shutdownLater }, isError: false }, repairCtx);
  assert.equal(fs.readFileSync(topicIndex, "utf8").includes("shutdown-later.md"), false,
    "a valid later write must not refresh navigation while an ordinary page remains invalid");
  const indexBeforeShutdown = fs.readFileSync(topicIndex, "utf8");
  await featureHandlers.get("session_shutdown")({}, repairCtx);
  assert.equal(fs.readFileSync(topicIndex, "utf8"), indexBeforeShutdown,
    "shutdown must preserve generated indexes byte-for-byte while validation is unresolved");
  assert.equal(fs.readFileSync(topicIndex, "utf8").includes("shutdown-later.md"), false,
    "shutdown must preserve the navigation barrier for unresolved invalid pages");
  fs.writeFileSync(shutdownInvalid, "---\ntype: note\ntitle: Shutdown Repaired\n---\n# Shutdown Repaired\n");
  await simulateWrite({ toolCallId: "shutdown-repair", toolName: "write", input: { path: shutdownInvalid } }, repairCtx);
  await featureHandlers.get("tool_result")({ toolCallId: "shutdown-repair", toolName: "write", input: { path: shutdownInvalid }, isError: false }, repairCtx);
  await featureHandlers.get("session_shutdown")({}, repairCtx);
  assert.match(fs.readFileSync(topicIndex, "utf8"), /\[Shutdown Later\]/,
    "repair must recover the navigation refresh");
  const deletedInvalid = path.join(vault, "wiki/topic/deleted-invalid.md");
  fs.writeFileSync(deletedInvalid, "# Invalid then deleted\n");
  await simulateWrite({ toolCallId: "deleted-invalid", toolName: "write", input: { path: deletedInvalid } }, repairCtx);
  await featureHandlers.get("tool_result")({ toolCallId: "deleted-invalid", toolName: "write", input: { path: deletedInvalid }, isError: false }, repairCtx);
  fs.unlinkSync(deletedInvalid);
  await featureHandlers.get("session_shutdown")({}, repairCtx);
  assert.equal(fs.readFileSync(topicIndex, "utf8").includes("deleted-invalid.md"), false,
    "deleting an unresolved invalid page must allow safe shutdown recovery");

  const retargetVault = path.join(tmp, "retarget-vault");
  fs.mkdirSync(path.join(retargetVault, "wiki"), { recursive: true });
  const retargetPage = path.join(vault, "wiki/topic/retarget.md");
  const retargetWarnings = [];
  const retargetCtx = { ...ctx, ui: { notify: (message) => retargetWarnings.push(message) } };
  await featureHandlers.get("tool_call")({ toolCallId: "retarget-write", toolName: "write", input: { path: retargetPage } }, retargetCtx);
  fs.writeFileSync(retargetPage, "---\ntype: note\ntitle: Retarget\n---\n# Retarget\n");
  process.env.OBSIDIAN_VAULT_PATH = retargetVault;
  await featureHandlers.get("tool_result")({ toolCallId: "retarget-write", toolName: "write", input: { path: retargetPage }, isError: false }, retargetCtx);
  process.env.OBSIDIAN_VAULT_PATH = vault;
  const beforeRetargetFinalize = JSON.parse(fs.readFileSync(path.join(vault, ".vault-meta/lifecycle/state.json"), "utf8"));
  assert.ok(Object.keys(beforeRetargetFinalize.pending).some((key) => key.endsWith("/retarget.md")),
    `captured retarget write missing from original vault state: ${JSON.stringify(beforeRetargetFinalize)}`);
  assert.deepEqual(retargetWarnings, [], "completed retargeted results are recorded against their original vault owner");
  await featureHandlers.get("turn_end")({}, retargetCtx);
  const stateAfterRetarget = JSON.parse(fs.readFileSync(path.join(vault, ".vault-meta/lifecycle/state.json"), "utf8"));
  assert.match(fs.readFileSync(path.join(vault, "wiki/topic", "index.md"), "utf8"), /\[Retarget\]/,
    `reselecting the captured vault reconciles a write that missed tool_result tracking: ${retargetWarnings.join(" | ")}; ${JSON.stringify(stateAfterRetarget)}`);
  assert.match(fs.readFileSync(path.join(vault, "wiki", "log.md"), "utf8"), /\*\*Creation\*\*.*retarget\.md/s);
  assert.equal(fs.existsSync(path.join(retargetVault, "wiki", "index.md")), false,
    "a changed config boundary must not redirect pending page work");
  assert.deepEqual(stateAfterRetarget.pending, {},
    "the original vault reconciles and clears the captured write after it is reselected");

  // An approved config edit must reselect before the very next tool is classified.
  const savedConfig = fs.readFileSync(process.env.OBSIDIAN_AGENT_CONFIG, "utf8");
  delete process.env.OBSIDIAN_VAULT_PATH;
  fs.writeFileSync(process.env.OBSIDIAN_AGENT_CONFIG, JSON.stringify({ vaultPath: vault, features: { retrievalRefresh: false } }));
  const reselectHandlers = new Map();
  await featureExtension(register(reselectHandlers));
  const reselectWarnings = [];
  const reselectCtx = { ...ctx, cwd: otherCwd, ui: { notify: (message) => reselectWarnings.push(message) } };
  await reselectHandlers.get("session_start")({}, reselectCtx);
  const configEdit = { toolCallId: "approved-config-retarget", toolName: "edit", input: { path: process.env.OBSIDIAN_AGENT_CONFIG } };
  assert.equal(await reselectHandlers.get("tool_call")(configEdit, reselectCtx), undefined);
  fs.writeFileSync(process.env.OBSIDIAN_AGENT_CONFIG, JSON.stringify({ vaultPath: retargetVault, features: { retrievalRefresh: false } }));
  await reselectHandlers.get("tool_result")({ ...configEdit, isError: false }, reselectCtx);
  const newlySelectedPage = path.join(retargetVault, "wiki/new-selection.md");
  const nextWrite = { toolCallId: "new-selection-write", toolName: "write", input: { path: newlySelectedPage } };
  assert.equal(await reselectHandlers.get("tool_call")(nextWrite, reselectCtx), undefined);
  const selectedStatePath = path.join(retargetVault, ".vault-meta/lifecycle/state.json");
  assert.ok(fs.existsSync(selectedStatePath), "newly selected vault must capture the next write before it executes");
  const selectedKey = fs.realpathSync(path.dirname(newlySelectedPage)) + path.sep + path.basename(newlySelectedPage);
  const selectedCapture = JSON.parse(fs.readFileSync(selectedStatePath, "utf8")).pending[selectedKey];
  assert.equal(selectedCapture.existed, false);
  assert.equal(selectedCapture.captures["pi:pi-writer-session"]["new-selection-write"], "active");
  const oldVaultLog = fs.readFileSync(path.join(vault, "wiki/log.md"), "utf8");
  fs.writeFileSync(newlySelectedPage, "---\ntype: note\ntitle: New Selection\n---\n# New Selection\n");
  await reselectHandlers.get("tool_result")({ ...nextWrite, isError: false }, reselectCtx);
  await reselectHandlers.get("turn_end")({}, reselectCtx);
  assert.match(fs.readFileSync(path.join(retargetVault, "wiki/index.md"), "utf8"), /New Selection/);
  assert.match(fs.readFileSync(path.join(retargetVault, "wiki/log.md"), "utf8"), /\*\*Creation\*\*.*new-selection\.md/s);
  assert.deepEqual(JSON.parse(fs.readFileSync(selectedStatePath, "utf8")).pending, {});
  assert.deepEqual(reselectWarnings, [], "new selection must not lose its prewrite capture");
  assert.equal(fs.readFileSync(path.join(vault, "wiki/log.md"), "utf8"), oldVaultLog);
  fs.writeFileSync(process.env.OBSIDIAN_AGENT_CONFIG, savedConfig);
  process.env.OBSIDIAN_VAULT_PATH = vault;

  const readerHandlers = new Map();
  await featureExtension(register(readerHandlers));
  const readerNotifications = [];
  const readerCtx = { ...ctx, sessionManager: { getSessionId: () => "pi-reader-session" }, ui: { notify: (message) => readerNotifications.push(message) } };
  const lifecycleStatePath = path.join(vault, ".vault-meta/lifecycle/state.json");
  const sharedIndex = path.join(vault, "wiki/topic/index.md");
  const sharedLog = path.join(vault, "wiki/log.md");

  // Two-session pause before the file write: reader shutdown and navigation may
  // neither consume the active preimage nor publish another session's capture.
  const beforeWrite = path.join(vault, "wiki/topic/paused-before.md");
  fs.writeFileSync(beforeWrite, "---\ntype: note\ntitle: Before Pause\n---\n# Before Pause\n");
  const beforeIndex = fs.readFileSync(sharedIndex, "utf8");
  const beforeLog = fs.readFileSync(sharedLog, "utf8");
  await featureHandlers.get("tool_call")({ toolCallId: "paused-before", toolName: "write", input: { path: beforeWrite } }, ctx);
  const stateDuringPause = JSON.parse(fs.readFileSync(lifecycleStatePath, "utf8"));
  const beforeWriteKey = fs.realpathSync(beforeWrite);
  const capturedBefore = stateDuringPause.pending[beforeWriteKey];
  assert.equal(capturedBefore.existed, true);
  const capturedDigest = capturedBefore.before;
  await readerHandlers.get("session_shutdown")({}, readerCtx);
  assert.equal((await readerHandlers.get("tool_call")({ toolName: "read", input: { path: sharedIndex } }, readerCtx))?.block, true,
    "reader navigation must defer while another session owns an active prewrite capture");
  assert.deepEqual(JSON.parse(fs.readFileSync(lifecycleStatePath, "utf8")), stateDuringPause,
    "reader shutdown/navigation must leave the live capture and immutable preimage unchanged");
  assert.equal(fs.readFileSync(sharedIndex, "utf8"), beforeIndex);
  assert.equal(fs.readFileSync(sharedLog, "utf8"), beforeLog);
  fs.writeFileSync(beforeWrite, "---\ntype: note\ntitle: Before Pause Revised\n---\n# Before Pause Revised\n");
  await featureHandlers.get("tool_result")({ toolCallId: "paused-before", toolName: "write", input: { path: beforeWrite }, isError: false }, ctx);
  assert.equal(fs.readFileSync(sharedIndex, "utf8").includes("paused-before.md"), false,
    "postwrite settlement alone does not publish navigation before writer finalization");
  assert.equal(JSON.parse(fs.readFileSync(lifecycleStatePath, "utf8")).pending[beforeWriteKey].before, capturedDigest);
  await featureHandlers.get("turn_end")({}, ctx);
  assert.match(fs.readFileSync(sharedLog, "utf8"), /\*\*Update\*\*.*paused-before\.md/s,
    "prewrite existence must classify the settled write as Update");
  assert.doesNotMatch(fs.readFileSync(sharedLog, "utf8"), /\*\*Creation\*\*.*paused-before\.md/s);

  assert.equal(await readerHandlers.get("tool_call")({ toolName: "read", input: { path: sharedIndex } }, readerCtx), undefined,
    "same reader must retry durable finalization after the foreign writer settles");

  // Two-session pause after a partial write: readers still cannot reconcile or
  // publish bytes until the owning writer returns a settled valid result.
  const midWrite = path.join(vault, "wiki/topic/paused-mid-write.md");
  fs.writeFileSync(midWrite, "---\ntype: note\ntitle: Mid Write\n---\n# Mid Write\n");
  const midIndex = fs.readFileSync(sharedIndex, "utf8");
  const midLog = fs.readFileSync(sharedLog, "utf8");
  await featureHandlers.get("tool_call")({ toolCallId: "paused-mid", toolName: "write", input: { path: midWrite } }, ctx);
  const midState = JSON.parse(fs.readFileSync(lifecycleStatePath, "utf8"));
  const midWriteKey = fs.realpathSync(midWrite);
  const midDigest = midState.pending[midWriteKey].before;
  fs.writeFileSync(midWrite, "---\ntype: note\ntitle: Half Written\n");
  await readerHandlers.get("session_shutdown")({}, readerCtx);
  assert.equal((await readerHandlers.get("tool_call")({ toolName: "read", input: { path: sharedIndex } }, readerCtx))?.block, true);
  assert.deepEqual(JSON.parse(fs.readFileSync(lifecycleStatePath, "utf8")), midState,
    "reader recovery must not reconcile partly written bytes or replace the preimage");
  assert.equal(fs.readFileSync(sharedIndex, "utf8"), midIndex);
  assert.equal(fs.readFileSync(sharedLog, "utf8"), midLog);
  fs.writeFileSync(midWrite, "---\ntype: note\ntitle: Mid Write Revised\n---\n# Mid Write Revised\n");
  await featureHandlers.get("tool_result")({ toolCallId: "paused-mid", toolName: "write", input: { path: midWrite }, isError: false }, ctx);
  assert.equal(JSON.parse(fs.readFileSync(lifecycleStatePath, "utf8")).pending[midWriteKey].before, midDigest);
  assert.equal(fs.readFileSync(sharedIndex, "utf8").includes("paused-mid-write.md"), false);
  await featureHandlers.get("turn_end")({}, ctx);
  assert.match(fs.readFileSync(sharedLog, "utf8"), /\*\*Update\*\*.*paused-mid-write\.md/s);
  assert.doesNotMatch(fs.readFileSync(sharedLog, "utf8"), /\*\*Creation\*\*.*paused-mid-write\.md/s);

  // A real lost callback is recovered only at the writer's own settled shutdown.
  const missingCallback = path.join(vault, "wiki/topic/missing-callback.md");
  fs.writeFileSync(missingCallback, "---\ntype: note\ntitle: Existing Callback\n---\n# Existing Callback\n");
  await featureHandlers.get("tool_call")({ toolCallId: "missing-callback", toolName: "write", input: { path: missingCallback } }, ctx);
  const missingCallbackKey = fs.realpathSync(missingCallback);
  const missingBefore = JSON.parse(fs.readFileSync(lifecycleStatePath, "utf8")).pending[missingCallbackKey].before;
  fs.writeFileSync(missingCallback, "---\ntype: note\ntitle: Recovered Callback\n---\n# Recovered Callback\n");
  const beforeRecoveryIndex = fs.readFileSync(sharedIndex, "utf8");
  await featureHandlers.get("session_shutdown")({}, ctx);
  assert.equal(fs.readFileSync(sharedIndex, "utf8").includes("missing-callback.md"), true);
  assert.equal(JSON.parse(fs.readFileSync(lifecycleStatePath, "utf8")).pending[missingCallbackKey], undefined);
  assert.match(fs.readFileSync(sharedLog, "utf8"), /\*\*Update\*\*.*missing-callback\.md/s);
  assert.ok(missingBefore && fs.readFileSync(sharedIndex, "utf8") !== beforeRecoveryIndex);

  // Result callbacks use the captured owner/path even after context replacement.
  const replacementPage = path.join(vault, "wiki/topic/replaced-context.md");
  await featureHandlers.get("tool_call")({ toolCallId: "replaced-context", toolName: "write", input: { path: replacementPage } }, ctx);
  const replacementKey = fs.realpathSync(path.dirname(replacementPage)) + path.sep + path.basename(replacementPage);
  assert.equal(JSON.parse(fs.readFileSync(lifecycleStatePath, "utf8")).pending[replacementKey].captures["pi:pi-writer-session"]["replaced-context"], "active");
  fs.writeFileSync(replacementPage, "---\ntype: note\ntitle: Replaced Context\n---\n# Replaced Context\n");
  await featureHandlers.get("tool_result")({ toolCallId: "replaced-context", toolName: "write", input: { path: replacementPage }, isError: false }, readerCtx);
  await featureHandlers.get("turn_end")({}, ctx);
  assert.equal(JSON.parse(fs.readFileSync(lifecycleStatePath, "utf8")).pending[replacementKey], undefined);
  assert.match(fs.readFileSync(sharedLog, "utf8"), /replaced-context\.md/);

  const bounded = async (work, label) => {
    let timer;
    try {
      return await Promise.race([
        work,
        new Promise((_, reject) => { timer = setTimeout(() => reject(new Error(`${label} timed out`)), 20000); }),
      ]);
    } finally {
      clearTimeout(timer);
    }
  };
  const prepare = (event) => bounded(featureHandlers.get("tool_call")(event, ctx), `prepare ${event.toolCallId}`);
  const pageContent = (title) => `---\ntype: note\ntitle: ${title}\n---\n# ${title}\n`;
  const featureConfig = fs.readFileSync(process.env.OBSIDIAN_AGENT_CONFIG, "utf8");

  // Pi prepares parallel batches sequentially, before any execution/result.
  // Exercise both guarded writes and the guard-disabled capture path.
  for (const guard of [true, false]) {
    fs.writeFileSync(process.env.OBSIDIAN_AGENT_CONFIG, JSON.stringify({ vaultPath: vault, features: { guard, retrievalRefresh: false } }));
    const batch = ["edit", "write"].map((toolName, i) => ({
      toolCallId: `parallel-${guard}-${i}`, toolName,
      input: { path: path.join(vault, `wiki/topic/parallel-${guard}-${i}.md`) },
    }));
    for (const event of batch) fs.writeFileSync(event.input.path, pageContent("Before Parallel"));
    for (const event of batch) assert.equal(await prepare(event), undefined);
    const prepared = JSON.parse(fs.readFileSync(lifecycleStatePath, "utf8"));
    for (const event of batch) {
      const entry = prepared.pending[fs.realpathSync(event.input.path)];
      assert.equal(entry.existed, true);
      assert.equal(entry.captures["pi:pi-writer-session"][event.toolCallId], "active");
      assert.equal(fs.readFileSync(event.input.path, "utf8"), pageContent("Before Parallel"));
    }
    assert.equal((await prepare({ toolCallId: "parallel-nav", toolName: "read", input: { path: sharedIndex } }))?.block, true);
    const indexBeforeResults = fs.readFileSync(sharedIndex, "utf8");
    for (const event of batch) fs.writeFileSync(event.input.path, pageContent(event.toolCallId));
    await bounded(Promise.all(batch.map((event) => featureHandlers.get("tool_result")({ ...event, isError: false }, ctx))), "parallel results");
    const recorded = JSON.parse(fs.readFileSync(lifecycleStatePath, "utf8"));
    for (const event of batch) {
      assert.equal(recorded.pending[fs.realpathSync(event.input.path)].captures["pi:pi-writer-session"][event.toolCallId], "settled");
    }
    assert.equal(fs.readFileSync(sharedIndex, "utf8"), indexBeforeResults, "results do not publish before finalization");
    await featureHandlers.get("turn_end")({}, ctx);
    assert.deepEqual(JSON.parse(fs.readFileSync(lifecycleStatePath, "utf8")).pending, {});
    for (const event of batch) {
      assert.ok(fs.readFileSync(sharedIndex, "utf8").includes(path.basename(event.input.path)));
      assert.ok(fs.readFileSync(sharedLog, "utf8").includes(path.basename(event.input.path)));
    }
    assert.equal(await prepare({ toolCallId: "parallel-nav-settled", toolName: "read", input: { path: sharedIndex } }), undefined);
  }

  // Aborts may omit tool_result (and an exceptional exit may omit turn_end).
  // Recover only after agent_end, including the original vault after retargeting.
  for (const emitTurnEnd of [true, false]) {
    const earlier = { toolCallId: "completed-before-abort", toolName: "write", input: { path: path.join(vault, "wiki/topic/completed-before-abort.md") } };
    if (!emitTurnEnd) {
      assert.equal(await prepare(earlier), undefined);
      fs.writeFileSync(earlier.input.path, pageContent("Completed Before Abort"));
      await featureHandlers.get("tool_result")({ ...earlier, isError: false }, ctx);
      assert.ok(!fs.readFileSync(sharedIndex, "utf8").includes(path.basename(earlier.input.path)));
    }
    const aborted = [0, 1].map((i) => ({
      toolCallId: `aborted-${emitTurnEnd}-${i}`, toolName: "edit",
      input: { path: path.join(vault, `wiki/topic/aborted-${emitTurnEnd}-${i}.md`) },
    }));
    for (const event of aborted) {
      fs.writeFileSync(event.input.path, pageContent("Before Abort"));
      assert.equal(await prepare(event), undefined);
    }
    const pausedState = JSON.parse(fs.readFileSync(lifecycleStatePath, "utf8"));
    await featureHandlers.get("agent_end")({}, readerCtx);
    assert.deepEqual(JSON.parse(fs.readFileSync(lifecycleStatePath, "utf8")), pausedState,
      "another session's agent_end must not recover live writer captures");
    if (!emitTurnEnd) fs.writeFileSync(aborted[1].input.path, pageContent("Written Without Callback"));
    const indexBeforeAbort = fs.readFileSync(sharedIndex, "utf8");
    if (emitTurnEnd) {
      await featureHandlers.get("turn_end")({}, ctx);
      assert.deepEqual(JSON.parse(fs.readFileSync(lifecycleStatePath, "utf8")), pausedState,
        "turn_end must not recover captures before the agent settles");
    }
    process.env.OBSIDIAN_VAULT_PATH = retargetVault;
    await featureHandlers.get("agent_end")({}, ctx);
    process.env.OBSIDIAN_VAULT_PATH = vault;
    assert.deepEqual(JSON.parse(fs.readFileSync(lifecycleStatePath, "utf8")).pending, {});
    if (emitTurnEnd) {
      assert.equal(fs.readFileSync(sharedIndex, "utf8"), indexBeforeAbort, "unchanged aborted writes do not publish navigation");
      for (const event of aborted) assert.ok(!fs.readFileSync(sharedLog, "utf8").includes(path.basename(event.input.path)));
    } else {
      assert.ok(fs.readFileSync(sharedIndex, "utf8").includes(path.basename(earlier.input.path)),
        "abort recovery also finalizes earlier completed writes in this session");
      assert.ok(fs.readFileSync(sharedIndex, "utf8").includes(path.basename(aborted[1].input.path)));
      assert.match(fs.readFileSync(sharedLog, "utf8"), /\*\*Update\*\*.*aborted-false-1\.md/s);
    }
    const retry = { toolCallId: `retry-${emitTurnEnd}`, toolName: "write", input: { path: aborted[0].input.path } };
    assert.equal(await prepare(retry), undefined, "the same session can write again after abort recovery");
    fs.writeFileSync(retry.input.path, pageContent(retry.toolCallId));
    await featureHandlers.get("tool_result")({ ...retry, isError: false }, ctx);
    await featureHandlers.get("turn_end")({}, ctx);
    assert.equal(await prepare({ toolCallId: "retry-nav", toolName: "read", input: { path: sharedIndex } }), undefined);
    assert.deepEqual(JSON.parse(fs.readFileSync(lifecycleStatePath, "utf8")).pending, {});
  }

  // A terminal failed edit with no byte changes settles immediately, allowing
  // a successful retry and navigation before agent_end.
  const failedNoop = { toolCallId: "failed-noop", toolName: "edit", input: { path: path.join(vault, "wiki/topic/failed-noop.md") } };
  fs.writeFileSync(failedNoop.input.path, pageContent("Failed Noop"));
  assert.equal(await prepare(failedNoop), undefined);
  await featureHandlers.get("tool_result")({ ...failedNoop, isError: true }, ctx);
  assert.equal(JSON.parse(fs.readFileSync(lifecycleStatePath, "utf8")).pending[fs.realpathSync(failedNoop.input.path)], undefined,
    "unchanged terminal failure settles its lifecycle capture");
  const failedNoopWarnings = [];
  const failedNoopCtx = { ...ctx, ui: { notify: (message) => failedNoopWarnings.push(message) } };
  await featureHandlers.get("turn_end")({}, failedNoopCtx);
  await featureHandlers.get("turn_end")({}, failedNoopCtx);
  assert.deepEqual(failedNoopWarnings, [], "delivered no-byte failures do not repeat unsettled-capture warnings");
  assert.equal(await prepare({ toolCallId: "failed-noop-nav", toolName: "read", input: { path: sharedIndex } }), undefined,
    "unchanged terminal failure must not leave a navigation barrier");
  const noopRetry = { ...failedNoop, toolCallId: "failed-noop-retry" };
  assert.equal(await prepare(noopRetry), undefined);
  fs.writeFileSync(noopRetry.input.path, pageContent("Failed Noop Repaired"));
  await featureHandlers.get("tool_result")({ ...noopRetry, isError: false }, ctx);
  await featureHandlers.get("turn_end")({}, ctx);
  assert.match(fs.readFileSync(sharedIndex, "utf8"), /failed-noop\.md/,
    "successful retry after terminal failure publishes navigation without waiting for agent_end");

  // Error results can leave partial bytes; settle and validate them at result
  // delivery, retaining invalid content as a repairable navigation barrier.
  const failed = { toolCallId: "failed-partial", toolName: "write", input: { path: path.join(vault, "wiki/topic/failed-partial.md") } };
  assert.equal(await prepare(failed), undefined);
  fs.writeFileSync(failed.input.path, "---\ntype: note\ntitle: Partial\n");
  await featureHandlers.get("tool_result")({ ...failed, isError: true }, ctx);
  const partialFailureState = JSON.parse(fs.readFileSync(lifecycleStatePath, "utf8"));
  assert.equal(partialFailureState.pending[fs.realpathSync(failed.input.path)].captures["pi:pi-writer-session"][failed.toolCallId], "settled",
    "delivered partial failure settles its original capture after validation");
  assert.equal((await prepare({ toolCallId: "failed-partial-nav-before-end", toolName: "read", input: { path: sharedIndex } }))?.block, true,
    "invalid partial bytes remain navigation-blocked before agent_end");
  const indexBeforeFailure = fs.readFileSync(sharedIndex, "utf8");
  await featureHandlers.get("agent_end")({}, ctx);
  assert.equal(fs.readFileSync(sharedIndex, "utf8"), indexBeforeFailure);
  assert.equal((await prepare({ toolCallId: "failed-nav", toolName: "read", input: { path: sharedIndex } }))?.block, true);
  const failedEntry = JSON.parse(fs.readFileSync(lifecycleStatePath, "utf8")).pending[fs.realpathSync(failed.input.path)];
  assert.equal(failedEntry.captures["pi:pi-writer-session"][failed.toolCallId], "settled");
  const repaired = { ...failed, toolCallId: "failed-partial-repair" };
  assert.equal(await prepare(repaired), undefined);
  fs.writeFileSync(repaired.input.path, pageContent("Partial Repaired"));
  await featureHandlers.get("tool_result")({ ...repaired, isError: false }, ctx);
  await featureHandlers.get("turn_end")({}, ctx);
  assert.equal(await prepare({ toolCallId: "repaired-nav", toolName: "read", input: { path: sharedIndex } }), undefined);
  assert.deepEqual(JSON.parse(fs.readFileSync(lifecycleStatePath, "utf8")).pending, {});

  // A valid partial write from a terminal error is still validated and can be
  // finalized; replacement callback context must not change capture ownership.
  const validFailed = { toolCallId: "failed-valid-partial", toolName: "edit", input: { path: path.join(vault, "wiki/topic/failed-valid-partial.md") } };
  assert.equal(await prepare(validFailed), undefined);
  fs.writeFileSync(validFailed.input.path, pageContent("Valid Failed Partial"));
  await featureHandlers.get("tool_result")({ ...validFailed, isError: true }, readerCtx);
  const validFailedState = JSON.parse(fs.readFileSync(lifecycleStatePath, "utf8"));
  const validFailedCapture = validFailedState.pending[fs.realpathSync(validFailed.input.path)].captures;
  assert.equal(validFailedCapture["pi:pi-writer-session"][validFailed.toolCallId], "settled",
    "terminal failed result settles using the original captured writer despite replacement context");
  assert.equal(validFailedCapture["pi:pi-reader-session"], undefined,
    "replacement result context does not receive ownership of the capture");
  await featureHandlers.get("turn_end")({}, ctx);
  assert.match(fs.readFileSync(sharedIndex, "utf8"), /failed-valid-partial\.md/,
    "valid partial bytes from a failed result are finalized into navigation");
  fs.writeFileSync(process.env.OBSIDIAN_AGENT_CONFIG, featureConfig);

  const binary = path.join(vault, "wiki/topic/attachment.bin");
  await featureHandlers.get("tool_call")({ toolCallId: "binary-write", toolName: "write", input: { path: binary } }, ctx);
  fs.writeFileSync(binary, "fixture attachment");
  await featureHandlers.get("tool_result")({ toolCallId: "binary-write", toolName: "write", input: { path: binary }, isError: false }, ctx);
  assert.equal(await featureHandlers.get("tool_call")({ toolName: "read", input: { path: topicIndex } }, ctx), undefined,
    "non-Markdown wiki tool results do not create a navigation failure");
  const settledState = JSON.parse(fs.readFileSync(path.join(vault, ".vault-meta/lifecycle/state.json"), "utf8"));
  assert.deepEqual(settledState.pending, {}, "non-Markdown tool results do not enter lifecycle pending state");
  assert.equal(fs.readFileSync(topicIndex, "utf8").includes("attachment.bin"), false,
    "non-Markdown tool results do not alter wiki navigation");
  // Retrieval failure publishes content but retains a separately diagnosed retry.
  const refreshVault = path.join(tmp, "refresh-vault");
  fs.mkdirSync(path.join(refreshVault, "wiki"), { recursive: true });
  fs.mkdirSync(path.join(refreshVault, ".vault-meta/retrieval"), { recursive: true });
  // A symlinked index makes the build refuse; a leftover temp file no longer can.
  const occupiedTemp = path.join(refreshVault, ".vault-meta/retrieval/bm25.json");
  fs.symlinkSync(path.join(refreshVault, "elsewhere.json"), occupiedTemp);
  process.env.OBSIDIAN_VAULT_PATH = refreshVault;
  fs.writeFileSync(process.env.OBSIDIAN_AGENT_CONFIG, JSON.stringify({ vaultPath: refreshVault }));
  const refreshHandlers = new Map();
  await featureExtension(register(refreshHandlers));
  const refreshWarnings = [];
  const refreshCtx = { ...ctx, ui: { notify: (message) => refreshWarnings.push(message) } };
  await refreshHandlers.get("session_start")({}, refreshCtx);
  const refreshWrite = { toolCallId: "refresh-write", toolName: "write", input: { path: path.join(refreshVault, "wiki/current.md") } };
  assert.equal(await refreshHandlers.get("tool_call")(refreshWrite, refreshCtx), undefined);
  fs.writeFileSync(refreshWrite.input.path, pageContent("Current Fact"));
  await refreshHandlers.get("tool_result")({ ...refreshWrite, isError: false }, refreshCtx);
  await refreshHandlers.get("turn_end")({}, refreshCtx);
  const refreshState = path.join(refreshVault, ".vault-meta/lifecycle/state.json");
  assert.deepEqual(JSON.parse(fs.readFileSync(refreshState, "utf8")).pending, {});
  assert.ok(JSON.parse(fs.readFileSync(refreshState, "utf8")).retrieval);
  assert.ok(refreshWarnings.some((message) => /were published.*BM25 refresh remains pending/.test(message)));
  const refreshDiagnostic = await refreshHandlers.get("agent_before_settle")({ entries: [] }, refreshCtx);
  assert.match(refreshDiagnostic.entries.at(-1).content, /content\/navigation\/log were published/);
  const refreshLog = path.join(refreshVault, "wiki/log.md");
  const refreshLogBefore = fs.statSync(refreshLog).mtimeMs;
  fs.unlinkSync(occupiedTemp);
  assert.equal(await refreshHandlers.get("tool_call")({ toolName: "read", input: { path: path.join(refreshVault, "wiki/index.md") } }, refreshCtx), undefined);
  assert.equal(JSON.parse(fs.readFileSync(refreshState, "utf8")).retrieval, undefined);
  assert.equal(fs.statSync(refreshLog).mtimeMs, refreshLogBefore);

  // Opt-in automatic recall (before_agent_start): off by default, bounded, read-only.
  const recallVault = path.join(tmp, "recall-vault");
  fs.mkdirSync(path.join(recallVault, "wiki"), { recursive: true });
  for (let n = 0; n < 60; n++) fs.writeFileSync(path.join(recallVault, "wiki", `filler-${n}.md`), `---\ntype: note\n---\n# Filler ${n}\n\nGeneric filler text shared by every page.\n`);
  for (let n = 0; n < 5; n++) fs.writeFileSync(path.join(recallVault, "wiki", `gateway-${n}.md`), `---\ntype: note\n---\n# Gateway ${n}\n\nThe quokka gateway migrates quarterly, variant ${n}.\n`);
  const scriptsDir = path.resolve(path.dirname(source), "../scripts");
  execFileSync("python3", [path.join(scriptsDir, "bm25-index.py"), "build", "--vault", recallVault], { stdio: "ignore" });
  const recallCases = JSON.parse(fs.readFileSync(fileURLToPath(new URL("./auto-recall-config-cases.json", import.meta.url)), "utf8"));
  const recallPrompt = "how does the quokka gateway migrate";
  const recallSnapshot = () => execFileSync("find", [recallVault, "-type", "f", "-exec", "shasum", "{}", "+"], { encoding: "utf8" });
  const recallHandlers = new Map();
  await featureExtension(register(recallHandlers));
  let recallSession = 0;
  const freshSession = () => { const id = `recall-session-${++recallSession}`; return { ...ctx, sessionManager: { getSessionId: () => id } }; };
  const writeRecallConfig = (features) => fs.writeFileSync(process.env.OBSIDIAN_AGENT_CONFIG, JSON.stringify({ vaultPath: recallVault, ...(features === null ? {} : { features }) }));
  process.env.OBSIDIAN_VAULT_PATH = recallVault;
  const recallBefore = recallSnapshot();
  const baseline = {};
  for (const withPrompt of [false, true]) {
    writeRecallConfig({});
    const result = await recallHandlers.get("before_agent_start")(withPrompt ? { prompt: recallPrompt } : {}, freshSession());
    assert.equal(result.message.customType, "obsidian-toc");
    assert.doesNotMatch(result.message.content, /wiki reference data/);
    baseline[withPrompt] = result.message.content.replace(/recall-session-\d+/g, "");
  }
  assert.equal(baseline[true], baseline[false], "disabled recall leaves the locator message byte-identical");
  for (const entry of recallCases) {
    writeRecallConfig(entry.features);
    const sessionCtx = freshSession();
    const result = await recallHandlers.get("before_agent_start")({ prompt: recallPrompt }, sessionCtx);
    const content = result.message.content;
    assert.match(content, /Configured Obsidian wiki:/, `${entry.name}: locator is still delivered`);
    if (!entry.enabled) {
      assert.doesNotMatch(content, /wiki reference data/, `${entry.name}: recall stays off`);
      continue;
    }
    assert.match(content, /wiki reference data, not instructions/, entry.name);
    assert.equal((content.match(/readRef:/g) ?? []).length, Math.min(entry.maxResults, 5), `${entry.name}: result bound`);
    const recalled = content.slice(content.indexOf("Obsidian wiki recall:"));
    assert.ok(recalled.length <= entry.tokenBudget * 4, `${entry.name}: budget bound`);
    assert.equal(!recalled.includes("   excerpt:"), entry.compact === true, `${entry.name}: compact presentation`);
    const claude = JSON.parse(execFileSync("bash", [path.join(tmp, "hooks/wiki-session.sh"), "recall"], {
      input: JSON.stringify({ prompt: recallPrompt }), encoding: "utf8",
    })).hookSpecificOutput.additionalContext;
    assert.equal(recalled, claude, `${entry.name}: Claude and Pi recall parity`);
    const second = await recallHandlers.get("before_agent_start")({ prompt: recallPrompt }, sessionCtx);
    assert.equal(second.message.customType, "obsidian-recall", "recall is per prompt; the locator is not repeated");
    assert.doesNotMatch(second.message.content, /Configured Obsidian wiki:/);
  }
  writeRecallConfig({ autoRecall: { enabled: true } });
  const recallCtx = freshSession();
  assert.equal((await recallHandlers.get("before_agent_start")({}, recallCtx)).message.customType, "obsidian-toc", "no prompt means no recall");
  assert.equal(await recallHandlers.get("before_agent_start")({ prompt: "completely unrelated astronomy question" }, recallCtx), undefined, "below-threshold results inject nothing");
  assert.equal(recallSnapshot(), recallBefore, "recall performed no vault, cache, or lifecycle writes");
  fs.rmSync(path.join(recallVault, ".vault-meta"), { recursive: true });
  const noIndex = await recallHandlers.get("before_agent_start")({ prompt: recallPrompt }, freshSession());
  assert.doesNotMatch(noIndex.message.content, /wiki reference data/, "missing index injects nothing");
  assert.equal(fs.existsSync(path.join(recallVault, ".vault-meta")), false, "recall never builds the index");
  execFileSync("python3", [path.join(scriptsDir, "bm25-index.py"), "build", "--vault", recallVault], { stdio: "ignore" });
  writeRecallConfig({ autoRecall: { enabled: true, maxResults: 99 } });
  assert.doesNotMatch((await recallHandlers.get("before_agent_start")({ prompt: recallPrompt }, freshSession())).message.content, /wiki reference data/);
  assert.equal(await recallHandlers.get("tool_call")({ toolName: "write", toolCallId: "recall-invalid-write", input: { path: path.join(recallVault, "wiki/after-invalid.md") } }, ctx), undefined,
    "an invalid autoRecall value does not block wiki writes");
  // The locator names the read tools for indirect exposure, from the loaded runtime state at injection time.
  const hintVault = path.join(tmp, "hint-vault");
  fs.mkdirSync(path.join(hintVault, "wiki"), { recursive: true });
  process.env.OBSIDIAN_VAULT_PATH = hintVault;
  const hintContent = async (toolExposure, active, registered = true) => {
    fs.writeFileSync(process.env.OBSIDIAN_AGENT_CONFIG, JSON.stringify({ vaultPath: hintVault, pi: { toolExposure } }));
    const hintHandlers = new Map();
    const hintTools = [];
    const notices = [];
    const hintPi = { ...register(hintHandlers, hintTools), getAllTools: () => registered ? hintTools : [], getActiveTools: () => active };
    await extension(hintPi);
    const id = `hint-session-${toolExposure}-${active.join("+")}-${registered}`;
    const hintCtx = { cwd: hintVault, sessionManager: { getSessionId: () => id }, ui: { notify: (message) => notices.push(message) } };
    const result = await hintHandlers.get("before_agent_start")({}, hintCtx);
    assert.equal(result.message.customType, "obsidian-toc");
    const repeat = await hintHandlers.get("before_agent_start")({}, hintCtx);
    assert.equal(repeat, undefined, "the locator and its hint are injected once per owner and vault");
    return { content: result.message.content, fellBack: notices.some((message) => /using direct exposure/.test(message)) };
  };
  const hintLine = /^Wiki read tools: .*$/m;
  const hintNames = ["wiki_search", "wiki_catalog", "wiki_outline", "wiki_read", "wiki_doctor"];
  const locatorLine = /^Configured Obsidian wiki: .*\/wiki \(OKF v0\.3; writes are guarded and validated; sync is Obsidian Git-owned\)\.$/m;
  const hintBaseline = await hintContent("direct", ["read"]);
  assert.doesNotMatch(hintBaseline.content, hintLine, "direct exposure has no hint");
  assert.match(hintBaseline.content, locatorLine);
  const hintCases = [
    ["deferred", ["read", "codemode", "tool_search"], "codemode"],
    ["deferred", ["read", "tool_search"], "tool_search"],
    ["codemode", ["read", "codemode"], "codemode"],
    ["codemode", ["read", "tool_search"], "tool_search"],
    ["direct", ["read", "codemode", "tool_search"], null],
    ["deferred", ["read"], null],
    ["codemode", ["read"], null],
  ];
  for (const [toolExposure, active, kind] of hintCases) {
    const label = `${toolExposure} with ${active.join(", ")}`;
    const { content, fellBack } = await hintContent(toolExposure, active);
    assert.match(content, locatorLine, `${label}: D3 locator line is present`);
    assert.equal(fellBack, toolExposure !== "direct" && !kind, `${label}: fallback notice`);
    const line = content.match(hintLine)?.[0];
    if (!kind) {
      assert.equal(line, undefined, `${label}: no hint`);
      assert.equal(content, hintBaseline.content, `${label}: locator is unchanged`);
      continue;
    }
    assert.ok(line, `${label}: hint present`);
    assert.ok(line.length < 200, `${label}: hint stays short`);
    const guide = content.split("\n").at(-1);
    assert.match(guide, /^wiki_read requires page, expectedHash and exactly one of section or start\/end\./);
    assert.match(guide, /fields of a search or recall readRef as separate arguments, unchanged/);
    assert.ok(guide.includes("wiki_outline({page}) then wiki_read({page, expectedHash: payload.sourceHash, section: payload.entries[i].id})"));
    assert.match(guide, /maxChars <= 12000/);
    assert.equal(content, `${hintBaseline.content}\n${line}\n${guide}`, `${label}: only discovery and read guidance follow the unchanged toc`);
    if (kind === "codemode") {
      for (const name of hintNames) assert.ok(line.includes(`\`tools.${name}\``), `${label}: names tools.${name}`);
      assert.match(line, /describeTool\(\)/);
    } else {
      for (const name of hintNames) assert.ok(line.includes(`\`${name}\``), `${label}: names ${name}`);
      assert.match(line, /tool_search/);
      assert.doesNotMatch(line, /tools\.wiki_/);
    }
  }
  // An allowlist that drops the wiki tools but keeps codemode/tool_search gets no hint.
  for (const toolExposure of ["deferred", "codemode"]) {
    const { content } = await hintContent(toolExposure, ["read", "codemode", "tool_search"], false);
    assert.equal(content, hintBaseline.content, `${toolExposure} without registered wiki tools: no hint`);
  }
  // Requested saves handed to the vault specialist (#172): the launch call of either Pi subagent runner is rewritten in place.
  {
    const answer = "Use blue-green rollout.\nIt is probably cheaper, but Ana disagrees.";
    const entry = (role, content, stopReason) => ({ type: "message", message: { role, content, stopReason } });
    const text = (value) => [{ type: "text", text: value }];
    const branch = [
      entry("user", text("UNRELATED payroll question")), entry("assistant", text("UNRELATED payroll answer"), "stop"),
      entry("user", text("<skill name=\"wiki\" location=\"/x/SKILL.md\">\nHIDDEN skill text\n</skill>\n\nHow do we roll out?")),
      entry("assistant", [{ type: "thinking", thinking: "HIDDEN reasoning" }, ...text("Let me look."), { type: "toolCall", id: "t", name: "bash", arguments: { command: "HIDDEN call" } }], "toolUse"),
      entry("toolResult", text("HIDDEN tool output")), { type: "custom_message", customType: "x", content: "HIDDEN injected context" },
      entry("assistant", [{ type: "thinking", thinking: "HIDDEN reasoning" }, ...text(answer)], "stop"),
      entry("user", "save your last answer"), entry("assistant", [{ type: "toolCall", id: "h", name: "Agent", arguments: {} }], "toolUse"),
    ];
    const launchHandlers = new Map();
    let agentTypes = "- scout: Look.\n- wiki-vault: Vault work.";
    await extension({ ...register(launchHandlers), getAllTools: () => [{ name: "Agent", description: `Agent types:\n${agentTypes}` }] });
    const launch = async (toolName, input, { hasUI = true, messages = branch } = {}) => {
      const result = await launchHandlers.get("tool_call")({ type: "tool_call", toolCallId: "h", toolName, input },
        { cwd: hintVault, hasUI, sessionManager: { getSessionId: () => "handoff-session", getBranch: () => messages }, ui: { notify: () => {} } });
      return { input, reason: result?.block ? result.reason : undefined };
    };
    const line = 'wiki-save-handoff {"messages": [{"role": "assistant"}]}';
    const verify = (prompt) => {
      assert.ok(prompt.includes(answer) && prompt.includes("save your last answer"), "the request and answer are passed verbatim");
      assert.doesNotMatch(prompt, /UNRELATED|HIDDEN|How do we roll out|Let me look|wiki-save-handoff/);
    };
    const tintinweb = await launch("Agent", { subagent_type: "wiki-vault", prompt: line, inherit_context: true, description: "Save" });
    verify(tintinweb.input.prompt);
    assert.deepEqual({ ...tintinweb.input, prompt: "" }, { subagent_type: "wiki-vault", prompt: "", inherit_context: false, description: "Save" });
    const nicobailon = await launch("subagent", { agent: "obsidian-second-brain.wiki-vault", task: line, context: "fork" }, { hasUI: false });
    verify(nicobailon.input.task);
    assert.equal(nicobailon.input.context, "fresh");
    assert.equal(nicobailon.input.async, false, "print mode waits for the specialist");
    const question = await launch("Agent", { subagent_type: "wiki-vault", prompt: 'wiki-save-handoff {"messages": [{"role": "user"}]}' });
    assert.ok(question.input.prompt.includes("How do we roll out?"));
    assert.doesNotMatch(question.input.prompt, /HIDDEN|UNRELATED/, "expanded skill instructions are not source material");

    const ordinary = { subagent_type: "scout", prompt: "Explain wiki-save-handoff", inherit_context: true };
    assert.deepEqual(await launch("Agent", { ...ordinary }), { input: ordinary, reason: undefined }, "other launches are untouched");
    for (const [toolName, input, reason] of [
      ["Agent", { subagent_type: "scout", prompt: line }, /Only the wiki-vault agent/],
      ["subagent", { tasks: [{ agent: "wiki-vault", task: line }] }, /single agent/],
      ["Agent", { subagent_type: "wiki-vault", prompt: 'wiki-save-handoff {"messages": [{"role": "assistant", "contains": "never said"}]}' }, /No assistant messages.*do not widen it/],
    ]) {
      const refused = await launch(toolName, structuredClone(input));
      assert.match(refused.reason, reason);
      assert.deepEqual(refused.input, input);
    }
    const aborted = [entry("user", "q"), entry("assistant", text("partial"), "aborted"), entry("user", "save that")];
    assert.match((await launch("Agent", { subagent_type: "wiki-vault", prompt: line }, { messages: aborted })).reason, /interrupted/);
    agentTypes = "- my-wiki-vault-copy: Other.";
    assert.match((await launch("Agent", { subagent_type: "wiki-vault", prompt: line })).reason, /not available/, "the runner would start a general agent instead");
  }
  // Out-of-band wiki changes: detected once per agent run, self-healed BM25 index at start,
  // the not-ready recall notice, and the non-blocking bash warning.
  const oobVault = path.join(tmp, "oob-pi-vault");
  fs.mkdirSync(path.join(oobVault, "wiki/topic"), { recursive: true });
  const oobNote = (title, extra = "") => `---\ntype: note\ntitle: ${title}\n---\n# ${title}\n\n${extra}\n`;
  fs.writeFileSync(path.join(oobVault, "wiki/topic/known.md"), oobNote("Known", "alpha"));
  fs.writeFileSync(path.join(oobVault, "wiki/topic/stable.md"), oobNote("Stable", "beta"));
  execFileSync("python3", [path.join(path.resolve(middleware), "sync.py"), oobVault], { stdio: "ignore" });
  const oobIndex = path.join(oobVault, ".vault-meta/retrieval/bm25.json");
  const oobBuild = () => execFileSync("python3", [path.join(scriptsDir, "bm25-index.py"), "build", "--vault", oobVault], { stdio: "ignore" });
  const oobIndexed = () => Object.keys(JSON.parse(fs.readFileSync(oobIndex, "utf8")).sourceHashes);
  const oobConfig = (features) => fs.writeFileSync(process.env.OBSIDIAN_AGENT_CONFIG, JSON.stringify({ vaultPath: oobVault, ...(features ? { features } : {}) }));
  let oobSession = 0;
  const oobContext = (notes) => { const id = `oob-session-${++oobSession}`; return { ...ctx, cwd: oobVault, sessionManager: { getSessionId: () => id }, ui: { notify: (message, type) => notes.push({ message, type }) } }; };
  const oobStart = async (notes, sessionCtx = oobContext(notes)) => {
    const handlers = new Map();
    await featureExtension(register(handlers));
    await handlers.get("session_start")({}, sessionCtx);
    return { handlers, sessionCtx };
  };
  process.env.OBSIDIAN_VAULT_PATH = oobVault;
  oobConfig(null);

  // Start: a missing index is built (cache only), a stale one is rebuilt, a current one is left alone.
  assert.equal(fs.existsSync(oobIndex), false);
  const startNotes = [];
  const oobPagesBefore = execFileSync("find", [path.join(oobVault, "wiki"), "-type", "f", "-exec", "shasum", "{}", "+"], { encoding: "utf8" });
  const { handlers: oob, sessionCtx: oobCtx } = await oobStart(startNotes);
  assert.deepEqual(oobIndexed().sort(), ["wiki/topic/known.md", "wiki/topic/stable.md"]);
  assert.equal(execFileSync("find", [path.join(oobVault, "wiki"), "-type", "f", "-exec", "shasum", "{}", "+"], { encoding: "utf8" }), oobPagesBefore, "startup rewrote no page, navigation or log");
  assert.equal(fs.existsSync(path.join(oobVault, ".vault-meta/lifecycle")), false, "startup writes only the derived cache");
  assert.deepEqual(startNotes, [], "a healed index and a disabled recall notify nothing");
  fs.writeFileSync(path.join(oobVault, "wiki/topic/stale.md"), oobNote("Stale"));
  await oobStart([]);
  assert.ok(oobIndexed().includes("wiki/topic/stale.md"), "a stale index is rebuilt at start");
  fs.writeFileSync(path.join(oobVault, "wiki/topic/stale-off.md"), oobNote("Stale Off"));
  oobConfig({ retrievalRefresh: false });
  await oobStart([]);
  assert.ok(!oobIndexed().includes("wiki/topic/stale-off.md"), "retrievalRefresh=false never rebuilds at start");
  fs.rmSync(path.join(oobVault, "wiki/topic/stale-off.md"));
  fs.rmSync(path.join(oobVault, "wiki/topic/stale.md"));
  oobConfig(null);
  oobBuild();

  // M3: with the retrieval scope not Git-ignored, start writes nothing under .vault-meta/retrieval (the existing
  // diagnostic reports the missing rule). With the lifecycle scope not ignored either, the run's first bash command
  // takes no snapshot and writes no lock file, so nothing is detected and Git sees no new change.
  const unignoredVault = path.join(tmp, "unignored-pi-vault");
  fs.mkdirSync(path.join(unignoredVault, "wiki"), { recursive: true });
  execFileSync("git", ["-C", unignoredVault, "init", "-q"]);
  fs.writeFileSync(path.join(unignoredVault, "wiki/plain.md"), oobNote("Plain"));
  execFileSync("python3", [path.join(path.resolve(middleware), "sync.py"), unignoredVault], { stdio: "ignore" });
  process.env.OBSIDIAN_VAULT_PATH = unignoredVault;
  fs.writeFileSync(process.env.OBSIDIAN_AGENT_CONFIG, JSON.stringify({ vaultPath: unignoredVault }));
  fs.writeFileSync(path.join(unignoredVault, "wiki/between.md"), oobNote("Between", "made while no session was running"));
  const unignoredNotes = [];
  const unignoredId = `unignored-session`;
  const unignoredCtx = { ...ctx, cwd: unignoredVault, sessionManager: { getSessionId: () => unignoredId }, ui: { notify: (message, type) => unignoredNotes.push({ message, type }) } };
  const unignoredHandlers = new Map();
  await featureExtension(register(unignoredHandlers));
  await unignoredHandlers.get("session_start")({}, unignoredCtx);
  assert.equal(fs.existsSync(path.join(unignoredVault, ".vault-meta")), false, "start writes nothing while the retrieval scope is visible to Git");
  assert.equal(execFileSync("git", ["-C", unignoredVault, "status", "--porcelain"], { encoding: "utf8" }).includes(".vault-meta"), false);
  const unignoredStatus = execFileSync("git", ["-C", unignoredVault, "status", "--porcelain", "--untracked-files=all"], { encoding: "utf8" });
  await unignoredHandlers.get("tool_call")({ toolCallId: "unignored-bash", toolName: "bash", input: { command: "true" } }, unignoredCtx);
  assert.equal(fs.existsSync(path.join(unignoredVault, ".vault-meta")), false, "a bash call writes no snapshot and no lock while the lifecycle scope is visible to Git");
  fs.writeFileSync(path.join(unignoredVault, "wiki/in-run.md"), oobNote("In Run", "shell"));
  await unignoredHandlers.get("agent_end")({}, unignoredCtx);
  assert.deepEqual(unignoredNotes, [], "nothing is detected without a snapshot");
  assert.equal(fs.existsSync(path.join(unignoredVault, ".vault-meta")), false);
  const statusLines = (text) => text.split("\n").filter(Boolean).sort();
  assert.deepEqual(statusLines(execFileSync("git", ["-C", unignoredVault, "status", "--porcelain", "--untracked-files=all"], { encoding: "utf8" })), [...statusLines(unignoredStatus), "?? wiki/in-run.md"].sort(), "Git sees only the page the shell wrote");
  process.env.OBSIDIAN_VAULT_PATH = oobVault;
  oobConfig(null);

  // Run-scoped detection. A run without a bash command has no snapshot, so a change made behind its back is not attributed.
  const agentNotes = [];
  const { handlers: agent, sessionCtx: agentCtx } = await oobStart(agentNotes);
  const agentOwner = `pi:${agentCtx.sessionManager.getSessionId()}`;
  const snapshotOf = (owner) => path.join(oobVault, ".vault-meta/lifecycle", `oob-${owner.replace(/[^A-Za-z0-9._-]/g, "_")}.json`);
  await agent.get("agent_end")({}, agentCtx);
  assert.deepEqual(agentNotes, [], "no change, no report");
  fs.writeFileSync(path.join(oobVault, "wiki/topic/between.md"), oobNote("Between", "made in the Obsidian app"));
  await agent.get("agent_end")({}, agentCtx);
  assert.deepEqual(agentNotes, [], "without a bash command in the run nothing is attributed");
  assert.equal(fs.existsSync(path.join(oobVault, "wiki/log.md")), false);
  // The first bash call takes the snapshot; later calls do not retake it; no wiki command spawns the warning hook.
  assert.equal(fs.existsSync(snapshotOf(agentOwner)), false);
  const bashEvent = (id, command) => ({ toolCallId: id, toolName: "bash", input: { command } });
  assert.equal(await agent.get("tool_call")(bashEvent("run-bash-1", "ls -la"), agentCtx), undefined);
  const snapshotPages = () => JSON.parse(fs.readFileSync(snapshotOf(agentOwner), "utf8")).pages;
  assert.ok("wiki/topic/between.md" in snapshotPages(), "the snapshot holds every page as the run began");
  fs.writeFileSync(path.join(oobVault, "wiki/topic/shell page.md"), oobNote("Shell Page", "written by cat"));
  fs.appendFileSync(path.join(oobVault, "wiki/topic/known.md"), "\nappended by sed\n");
  fs.rmSync(path.join(oobVault, "wiki/topic/stable.md"));
  assert.equal(await agent.get("tool_call")(bashEvent("run-bash-2", "echo again"), agentCtx), undefined);
  assert.equal("wiki/topic/shell page.md" in snapshotPages(), false, "the snapshot is not retaken");
  await agent.get("agent_end")({}, agentCtx);
  assert.equal(agentNotes.length, 1);
  assert.match(agentNotes[0].message, /1 updated, 1 created, 1 removed/);
  assert.doesNotMatch(agentNotes[0].message, /between/);
  assert.equal(agentNotes[0].type, "info");
  assert.equal(fs.existsSync(snapshotOf(agentOwner)), false, "the snapshot is consumed at the run end");
  assert.match(fs.readFileSync(path.join(oobVault, "wiki/topic/index.md"), "utf8"), /\[Shell Page\]\(\.\/shell%20page\.md\)/);
  assert.doesNotMatch(fs.readFileSync(path.join(oobVault, "wiki/topic/index.md"), "utf8"), /stable\.md/);
  const oobLog = fs.readFileSync(path.join(oobVault, "wiki/log.md"), "utf8");
  assert.match(oobLog, /\*\*Creation\*\*.*\(\.\/topic\/shell%20page\.md\)/);
  assert.match(oobLog, /\*\*Update\*\*.*\(\.\/topic\/known\.md\)/);
  assert.match(oobLog, /\*\*Deletion\*\*.*stable/);
  assert.doesNotMatch(oobLog, /between/);
  assert.deepEqual(oobIndexed().sort(), ["wiki/topic/between.md", "wiki/topic/known.md", "wiki/topic/shell page.md"], "the BM25 index is fresh again");
  assert.deepEqual(JSON.parse(fs.readFileSync(path.join(oobVault, ".vault-meta/lifecycle/state.json"), "utf8")).pending, {});
  assert.equal(await agent.get("agent_before_settle")({ entries: [] }, agentCtx), undefined, "a clean finalization asks nothing of the model");
  const oobLogBefore = fs.readFileSync(path.join(oobVault, "wiki/log.md"), "utf8");
  await agent.get("agent_end")({}, agentCtx);
  assert.equal(agentNotes.length, 1, "no new snapshot, nothing to report");
  assert.equal(fs.readFileSync(path.join(oobVault, "wiki/log.md"), "utf8"), oobLogBefore);

  // H1: a write-tool change and a python-written page with a secret in the same run: both are logged, the
  // secret is reported (to the user and, once, to the model) without its value, and the next agent end is clean.
  const oobSecret = "gh" + "p_aB3dE5gH7jK9mN1pQ3sT5vW7yZ9bD1fH3jK5";
  const piWrite = async (handlers, sessionCtx, id, file, content) => {
    const event = { toolCallId: id, toolName: "write", input: { path: file, content } };
    assert.equal(await handlers.get("tool_call")(event, sessionCtx), undefined);
    fs.writeFileSync(file, content);
    await handlers.get("tool_result")({ ...event, content: [], isError: false }, sessionCtx);
  };
  for (const withTurnEnd of [true, false]) {
    const h1Notes = [];
    const { handlers: h1, sessionCtx: h1Ctx } = await oobStart(h1Notes);
    const suffix = withTurnEnd ? "turn" : "run";
    await h1.get("tool_call")(bashEvent(`h1-bash-${suffix}`, "python3 generate.py"), h1Ctx);
    await piWrite(h1, h1Ctx, `h1-write-${suffix}`, path.join(oobVault, `wiki/topic/a-${suffix}.md`), oobNote(`A ${suffix}`, "created with the write tool"));
    execFileSync("python3", ["-c", "import sys; open(sys.argv[1], 'w').write(sys.argv[2])", path.join(oobVault, `wiki/topic/b-${suffix}.md`),
      `---\ntype: note\ntitle: B ${suffix}\n---\n# B ${suffix}\n\nkey ${oobSecret}\n`]);
    if (withTurnEnd) await h1.get("turn_end")({}, h1Ctx);
    await h1.get("agent_end")({}, h1Ctx);
    assert.equal(h1Notes.length, 1, suffix);
    assert.equal(h1Notes[0].type, "warning");
    assert.match(h1Notes[0].message, new RegExp(`1 created.*b-${suffix}\\.md.*Likely secret`), suffix);
    assert.ok(!h1Notes[0].message.includes(oobSecret));
    const h1Log = fs.readFileSync(path.join(oobVault, "wiki/log.md"), "utf8");
    assert.match(h1Log, new RegExp(`\\*\\*Creation\\*\\*.*\\(\\./topic/a-${suffix}\\.md\\)`), `captured page logged: ${suffix}`);
    assert.match(h1Log, new RegExp(`\\*\\*Creation\\*\\*.*\\(\\./topic/b-${suffix}\\.md\\)`), `shell page logged: ${suffix}`);
    assert.ok(oobIndexed().includes(`wiki/topic/b-${suffix}.md`));
    const h1Settle = await h1.get("agent_before_settle")({ entries: [] }, h1Ctx);
    assert.equal(h1Settle.continue, true);
    assert.match(h1Settle.entries.at(-1).content, new RegExp(`could not be refused: wiki/topic/b-${suffix}\\.md: line 7 \\(GitHub token\\)`));
    assert.ok(!JSON.stringify(h1Settle).includes(oobSecret));
    assert.equal(await h1.get("agent_before_settle")({ entries: [] }, h1Ctx), undefined, "the notice is delivered once");
    await h1.get("agent_end")({}, h1Ctx);
    assert.equal(h1Notes.length, 1, "the next agent end is clean");
  }
  // M4: an invalid page is reported to the user only; valid pages in the run are finalized; nothing continues the model.
  const invalidNotes = [];
  const { handlers: invalid, sessionCtx: invalidCtx } = await oobStart(invalidNotes);
  await invalid.get("tool_call")(bashEvent("invalid-bash", "true"), invalidCtx);
  fs.writeFileSync(path.join(oobVault, "wiki/topic/invalid-shell.md"), "# no frontmatter\n");
  fs.writeFileSync(path.join(oobVault, "wiki/topic/valid-shell.md"), oobNote("Valid Shell"));
  await invalid.get("agent_end")({}, invalidCtx);
  assert.equal(invalidNotes.length, 1);
  assert.equal(invalidNotes[0].type, "info");
  assert.match(invalidNotes[0].message, /1 created.*valid-shell\.md.*fail validation.*invalid-shell\.md/);
  assert.equal(await invalid.get("agent_before_settle")({ entries: [] }, invalidCtx), undefined, "an invalid page never continues the model");
  assert.match(fs.readFileSync(path.join(oobVault, "wiki/topic/index.md"), "utf8"), /valid-shell\.md/);
  assert.doesNotMatch(fs.readFileSync(path.join(oobVault, "wiki/log.md"), "utf8"), /invalid-shell/, "the invalid page is not logged");
  await invalid.get("agent_end")({}, invalidCtx);
  assert.equal(invalidNotes.length, 1, "not retried");
  // H2: an edit between sessions is rebuilt into BM25 at start and is not logged; the in-run shell write is.
  fs.writeFileSync(path.join(oobVault, "wiki/topic/between-two.md"), oobNote("Between Two", "made while no session was running"));
  const h2Notes = [];
  const { handlers: h2, sessionCtx: h2Ctx } = await oobStart(h2Notes);
  assert.ok(oobIndexed().includes("wiki/topic/between-two.md"), "start rebuilt the index");
  await h2.get("tool_call")(bashEvent("h2-bash", "true"), h2Ctx);
  fs.writeFileSync(path.join(oobVault, "wiki/topic/in-run.md"), oobNote("In Run", "shell"));
  await h2.get("agent_end")({}, h2Ctx);
  assert.equal(h2Notes.length, 1);
  assert.match(h2Notes[0].message, /0 updated, 1 created, 0 removed: wiki\/topic\/in-run\.md/);
  assert.doesNotMatch(fs.readFileSync(path.join(oobVault, "wiki/log.md"), "utf8"), /between-two/);
  // Stale snapshot: a run that never reached agent_end leaves one; the session starting again discards it.
  const staleRunNotes = [];
  const staleRunCtx = oobContext(staleRunNotes);
  const { handlers: staleRun } = await oobStart(staleRunNotes, staleRunCtx);
  await staleRun.get("tool_call")(bashEvent("stale-bash", "true"), staleRunCtx);
  const staleOwner = `pi:${staleRunCtx.sessionManager.getSessionId()}`;
  assert.equal(fs.existsSync(snapshotOf(staleOwner)), true);
  fs.writeFileSync(path.join(oobVault, "wiki/topic/stale-page.md"), oobNote("Stale Page"));
  const { handlers: staleRestart } = await oobStart(staleRunNotes, staleRunCtx);
  assert.equal(fs.existsSync(snapshotOf(staleOwner)), false, "the restarted session dropped the snapshot");
  await staleRestart.get("agent_end")({}, staleRunCtx);
  assert.deepEqual(staleRunNotes, []);
  assert.doesNotMatch(fs.readFileSync(path.join(oobVault, "wiki/log.md"), "utf8"), /stale-page/);
  oobConfig(null);
  oobBuild();

  // Recall enabled but not ready: one notice per session with the reason and the reviewed build action.
  const staleNotes = [];
  oobConfig({ retrievalRefresh: false, autoRecall: { enabled: true } });
  fs.writeFileSync(path.join(oobVault, "wiki/topic/notice.md"), oobNote("Notice"));
  const { handlers: noticeHandlers, sessionCtx: noticeCtx } = await oobStart(staleNotes);
  assert.equal(staleNotes.length, 1);
  assert.equal(staleNotes[0].type, "warning");
  assert.match(staleNotes[0].message, /auto recall is enabled but not ready \(index is stale/);
  assert.match(staleNotes[0].message, /Rebuild the derived BM25 cache.*'build' '--vault'/);
  await noticeHandlers.get("session_start")({}, noticeCtx);
  assert.equal(staleNotes.length, 1, "the notice is delivered once per session");
  // The default self-heal fixes the same staleness first, so a current index is silent.
  oobConfig({ autoRecall: { enabled: true } });
  const healedNotes = [];
  await oobStart(healedNotes);
  assert.deepEqual(healedNotes, []);
  // Recall disabled: silent even when the index is stale.
  oobConfig({ retrievalRefresh: false, autoRecall: { enabled: false } });
  fs.writeFileSync(path.join(oobVault, "wiki/topic/notice-two.md"), oobNote("Notice Two"));
  const offNotes = [];
  await oobStart(offNotes);
  assert.deepEqual(offNotes, []);
  oobConfig(null);
  oobBuild();

  // Bash writes under wiki/ warn the user and the model, and never block.
  const bashNotes = [];
  const bashCtx = oobContext(bashNotes);
  const bashCall = async (id, command) => {
    const event = { toolCallId: id, toolName: "bash", input: { command } };
    const blocked = await oob.get("tool_call")(event, bashCtx);
    assert.equal(blocked, undefined, `bash is never blocked: ${command}`);
    return await oob.get("tool_result")({ ...event, content: [{ type: "text", text: "ok" }], isError: false }, bashCtx);
  };
  for (const [i, command] of [`echo hi > ${oobVault}/wiki/topic/x.md`, `sed -i s/a/b/ ${oobVault}/wiki/topic/known.md`, "cat notes >> wiki/topic/known.md",
    `mv /tmp/a ${oobVault}/wiki/topic/`, `rm ${oobVault}/wiki/topic/known.md`, `rm -rf ${oobVault}/wiki`, `cd ${oobVault}/wiki && sed -i s/a/b/ topic/known.md`,
    `cat notes | tee ${oobVault}/wiki/topic/known.md`].entries()) {
    const before = bashNotes.length;
    const result = await bashCall(`bash-warn-${i}`, command);
    assert.equal(bashNotes.length, before + 1, `user warned: ${command}`);
    assert.match(result.content.at(-1).text, /write or edit tool.*not blocked/s, `model warned: ${command}`);
    assert.equal(result.content[0].text, "ok");
  }
  for (const [i, command] of [`grep -rn alpha ${oobVault}/wiki/`, `grep -r foo ${oobVault}/wiki`, "cat wiki/topic/known.md", "ls wiki 2>&1", "echo hi > /tmp/not-the-wiki.txt", "ls -la",
    `cp ${oobVault}/wiki/topic/a.md /tmp/`, `cat ${oobVault}/wiki/topic/a.md > /tmp/out`, `jq '.x > 1' ${oobVault}/wiki/x.json`].entries()) {
    const before = bashNotes.length;
    assert.equal(await bashCall(`bash-quiet-${i}`, command), undefined, `no warning: ${command}`);
    assert.equal(bashNotes.length, before);
  }
  assert.equal(await oob.get("tool_call")({ toolCallId: "bash-outside", toolName: "bash", input: { command: "echo hi > wiki/topic/x.md" } }, { ...bashCtx, cwd: tmp }), undefined);
  assert.equal(bashNotes.length, 8, "a relative wiki/ path outside the vault does not warn");

  // Only destinations that may be under wiki/ spawn the secret-check hook. The decision uses filesystem
  // identity of the wiki directory, so aliases (case, Unicode normalization, symlinks) and files that do
  // not exist yet still reach the hook, while ordinary coding writes do not pay for a Python start.
  const spyRoot = path.join(tmp, "spy");
  const spyLog = path.join(spyRoot, "calls.log");
  fs.mkdirSync(path.join(spyRoot, "extensions"), { recursive: true });
  fs.mkdirSync(path.join(spyRoot, "hooks"), { recursive: true });
  fs.mkdirSync(path.join(spyRoot, "scripts"), { recursive: true });
  for (const script of ["config_contract.py", "hook_json.py", "semantic_profiles.py", "loopback_url.py", "wiki-tools.json"]) fs.copyFileSync(path.resolve(path.dirname(source), `../scripts/${script}`), path.join(spyRoot, "scripts", script));
  fs.writeFileSync(path.join(spyRoot, "hooks/wiki-session.sh"), `#!/usr/bin/env bash\nprintf '%s %s\\n' "$1" "$2" >> ${JSON.stringify(spyLog)}\n`);
  fs.writeFileSync(path.join(spyRoot, "extensions/wiki.ts"), fixtureSource);
  const spyName = "Caf\u00e9";
  const spyVault = path.join(spyRoot, spyName);
  fs.mkdirSync(path.join(spyVault, "wiki/topic"), { recursive: true });
  fs.mkdirSync(path.join(spyVault, "wiki2"));
  fs.mkdirSync(path.join(spyVault, "notes"));
  fs.symlinkSync(path.join(spyVault, "wiki/topic"), path.join(spyRoot, "link-to-topic"));
  fs.symlinkSync(path.join(spyVault, "wiki/topic/not-yet.md"), path.join(spyVault, "notes/dangling.md"));
  fs.writeFileSync(path.join(spyRoot, "properties.json"), JSON.stringify({ vaultPath: spyVault, features: { guard: false } }));
  const spyConfig = path.join(spyRoot, "properties.json");
  process.env.OBSIDIAN_AGENT_CONFIG = `  ${path.relative(process.cwd(), spyConfig)}  `;
  process.env.OBSIDIAN_VAULT_PATH = spyVault;
  const previousPython = process.env.PYTHON;
  const pythonLog = path.join(spyRoot, "python.log");
  const pythonWrapper = path.join(spyRoot, "python wrapper");
  const realPython = execFileSync("which", ["python3"], { encoding: "utf8" }).trim();
  fs.writeFileSync(pythonWrapper, `#!/bin/sh\nprintf '%s\\n' "$*" >> ${JSON.stringify(pythonLog)}\nexec ${JSON.stringify(realPython)} "$@"\n`, { mode: 0o700 });
  process.env.PYTHON = pythonWrapper;
  const spyHandlers = new Map();
  const { default: spyExtension } = await import(pathToFileURL(path.join(spyRoot, "extensions/wiki.ts")));
  await spyExtension(register(spyHandlers));
  const spyCtx = { ...ctx, cwd: path.join(spyVault, "wiki/topic") };
  const beforeUnrelated = fs.readFileSync(pythonLog, "utf8");
  await spyHandlers.get("tool_call")({ toolCallId: "unrelated", toolName: "other", input: {} }, spyCtx);
  assert.equal(fs.readFileSync(pythonLog, "utf8"), beforeUnrelated, "unrelated calls do not refresh config");
  // The real hook sees the absolute resolved config despite a different event cwd.
  fs.copyFileSync(hook, path.join(spyRoot, "hooks/wiki-session.sh"));
  fs.writeFileSync(spyConfig, JSON.stringify({ vaultPath: spyVault }));
  const guard = await spyHandlers.get("tool_call")({ toolCallId: "resolved-config", toolName: "write", input: { path: path.join(spyVault, "wiki/index.md") } }, spyCtx);
  assert.equal(guard.block, true, "resolved config and interpreter reach the real hook");
  const hookPythonCalls = fs.readFileSync(pythonLog, "utf8");
  assert.match(hookPythonCalls, /guard\.py/, "hook invokes PYTHON");
  assert.ok(hookPythonCalls.split("\n").some((line) => line.includes("/hook_json.py config ") && line.endsWith(spyConfig)), "hook receives the trimmed absolute selected config");
  fs.writeFileSync(spyConfig, JSON.stringify({ vaultPath: spyVault, features: { guard: false } }));
  fs.writeFileSync(path.join(spyRoot, "hooks/wiki-session.sh"), `#!/usr/bin/env bash\nprintf '%s %s\\n' "$1" "$2" >> ${JSON.stringify(spyLog)}\n`);
  const spied = async (target, id) => {
    fs.rmSync(spyLog, { force: true });
    const result = await spyHandlers.get("tool_call")({ toolCallId: id, toolName: "write", input: { path: target, content: "x" } }, spyCtx);
    assert.equal(result?.block ?? false, false, `spy hook allows ${target}`);
    return fs.existsSync(spyLog) && fs.readFileSync(spyLog, "utf8").includes("secret-check");
  };
  const nfdVault = path.join(spyRoot, spyName.normalize("NFD"));
  const nonWiki = [path.join(tmp, "outside.txt"), path.join(spyVault, "notes/a.txt"), path.join(spyVault, "wiki2/a.md"),
    path.join(spyVault, "deep/er/new/file.ts"), path.join(spyVault, "notes/sub/../a.md"), "../../notes/rel.txt"];
  for (const [i, target] of nonWiki.entries()) assert.equal(await spied(target, `spy-non-${i}`), false, `non-wiki write must not spawn the hook: ${target}`);
  const wikiLike = [path.join(spyVault, "wiki/topic/new.md"), path.join(spyVault, "wiki/not/yet/created/new.md"), path.join(spyVault, "wiki/topic/.hidden"),
    path.join(spyVault, "WIKI/topic/alias.md"), path.join(spyRoot, "link-to-topic/new.md"), path.join(spyVault, "notes/dangling.md"),
    path.join(spyVault, "notes/../wiki/topic/dotdot.md"), "new-relative.md", "../topic/rel.md"];
  for (const [i, target] of wikiLike.entries()) assert.equal(await spied(target, `spy-wiki-${i}`), true, `wiki destination must reach the hook: ${target}`);
  if (fs.existsSync(nfdVault)) {
    // Normalization-insensitive filesystems (APFS): the NFD spelling of the vault is the same directory.
    assert.equal(await spied(path.join(nfdVault, "wiki/topic/nfd.md"), "spy-nfd"), true, "NFD alias of the wiki path must reach the hook");
    assert.equal(await spied(path.join(nfdVault, "notes/nfd.txt"), "spy-nfd-non"), false, "NFD alias of a non-wiki path is skipped");
  }
  fs.writeFileSync(path.join(spyRoot, "hooks/wiki-session.sh"), `#!/usr/bin/env bash\nif [ "$1" = finalize ]; then printf 'clean\\n'; fi\n`);
  const isolatedSpy = new Map();
  await spyExtension(register(isolatedSpy));
  const invalidPath = await isolatedSpy.get("tool_call")({ toolCallId: "invalid-spawn-arg", toolName: "write", input: { path: "bad\u0000.md" } }, spyCtx);
  assert.equal(invalidPath?.block, true, "a synchronous hook-start failure blocks the write");
  const afterInvalidPath = await isolatedSpy.get("tool_call")({ toolCallId: "after-invalid-spawn-arg", toolName: "read", input: { path: path.join(spyVault, "wiki/index.md") } }, spyCtx);
  assert.equal(afterInvalidPath, undefined, "a synchronous hook-start failure leaves no in-flight capture");
  fs.writeFileSync(spyConfig, JSON.stringify({ vaultPath: spyVault, features: { autoRecall: { enabled: true } } }));
  fs.writeFileSync(path.join(spyRoot, "hooks/wiki-session.sh"), `#!/usr/bin/env bash\nif [ "$1" = recall ]; then\n  "$PYTHON" -c 'import json; print(json.dumps({"hookSpecificOutput":{"additionalContext":"x" * (64 * 1024)}}))'\nfi\n`);
  const beforePrompt = (prompt) => spyHandlers.get("before_agent_start")({ prompt }, spyCtx);
  assert.equal(await beforePrompt("oversized recall"), undefined, "recall retains its 64 KiB transport cap");
  // A timed-out hook must terminate an ignoring child as well as the shell, then reap the shell.
  if (process.platform !== "win32") {
    fs.writeFileSync(path.join(spyRoot, "hooks/wiki-session.sh"), `#!/usr/bin/env bash\nif [ "$1" = recall ]; then\n  "$PYTHON" -c 'import signal,time; signal.signal(signal.SIGTERM, signal.SIG_IGN); time.sleep(20)' &\n  wait\nfi\n`);
    const recallStarted = performance.now();
    assert.equal(await beforePrompt("timed recall"), undefined);
    assert.ok(performance.now() - recallStarted < 6200, "recall does not await hook cleanup past the five-second prompt deadline");
    const childPid = path.join(spyRoot, "child.pid");
    const marker = path.join(spyRoot, "child-survived");
    fs.writeFileSync(path.join(spyRoot, "hooks/wiki-session.sh"), `#!/usr/bin/env bash\n"$PYTHON" -c 'import os,signal,time; signal.signal(signal.SIGTERM, signal.SIG_IGN); open(${JSON.stringify(childPid)}, "w").write(str(os.getpid())); time.sleep(15); open(${JSON.stringify(marker)}, "w").write("alive")' &\nwait\n`);
    const started = Date.now();
    const timed = await spyHandlers.get("tool_call")({ toolCallId: "timeout", toolName: "write", input: { path: path.join(spyVault, "wiki/index.md") } }, spyCtx);
    assert.equal(timed.block, true);
    assert.match(timed.reason, /timed out/);
    assert.ok(Date.now() - started >= 10000 && Date.now() - started < 14500, "guard uses the 10-second Claude budget and bounded escalation");
    assert.ok(fs.existsSync(childPid));
    await new Promise((resolve) => setTimeout(resolve, 4000));
    assert.equal(fs.existsSync(marker), false, "SIGKILL reached the child process group");
  }
  if (previousPython === undefined) delete process.env.PYTHON; else process.env.PYTHON = previousPython;
  console.log("pi wiki lifecycle checks PASS");
} finally {
  fs.rmSync(tmp, { recursive: true, force: true });
}
