#!/usr/bin/env node
import { spawn } from "node:child_process";
import { readFileSync, realpathSync, statSync } from "node:fs";
import os from "node:os";
import { fileURLToPath } from "node:url";
import path from "node:path";

const script = fileURLToPath(new URL("./obsidian-second-brain.py", import.meta.url));
const bridge = fileURLToPath(new URL("./pi_wiki_tools.py", import.meta.url));
const args = process.argv.slice(2);
const native = args[0] === "--pi-tool" || args[0] === "--mcp-tool-read" || args[0] === "--mcp-tool-all";
const { names: profileOptions, rest: commandArgs } = splitProfile(args);
const mcp = commandArgs[0] === "mcp";
const target = native ? bridge : script;
const home = (value) => (value === "~" ? os.homedir() : value?.startsWith("~/") ? path.join(os.homedir(), value.slice(2)) : value);
const selectedConfig = (given) => path.resolve(home(given?.trim()) || path.join(os.homedir(), ".config/obsidian-second-brain/properties.json"));
// The profile a --profile option or OBSIDIAN_AGENT_PROFILE names (blank is unset), its file, and the config this
// process reads. config_contract.py owns the rule and refuses every contradiction; no file for a name that is not one.
const PROFILE_NAME = /^[a-z0-9][a-z0-9_-]{0,63}$/;
const selectedProfile = () => profileOptions[0] ?? (process.env.OBSIDIAN_AGENT_PROFILE?.trim() ? process.env.OBSIDIAN_AGENT_PROFILE : undefined);
const profileFile = (name) => (name === "default" ? selectedConfig("")
  : PROFILE_NAME.test(name) ? path.join(os.homedir(), ".config/obsidian-second-brain/profiles", `${name}.json`) : os.devNull);
const activeConfig = (given) => (selectedProfile() === undefined ? selectedConfig(given) : profileFile(selectedProfile()));
if (mcp) selectProfileForServer();
const explicit = explicitPython();
const { python, refusal } = await selectPython();
// Children get the choice in PYTHON; the marker keeps one that runs this launcher from reading it as the user's own.
if (explicit) delete process.env.OSB_CHOSEN_PYTHON;
else Object.assign(process.env, { PYTHON: python, OSB_CHOSEN_PYTHON: python });
const childArgs = native ? ["-B", target, ...args.slice(1)] : ["-B", target, ...args];
const MAX_STDOUT = 256 * 1024;
const MAX_STDERR = 8 * 1024;
const MAX_RESULT = 64 * 1024;
// Batch and recall operations read their JSON parameters from stdin (never argv). Once an apply has saved its journal the
// bridge prints this marker on stderr and the 30 s deadline stops, so the publication is not killed mid-way;
// cancellation or EOF still terminates it, and `batch-recover` or `batch-rollback` continues from the journal.
const STDIN_OPERATIONS = new Set(["recall", "batch-inspect", "batch-apply", "batch-recover", "batch-rollback"]);
const JOURNAL_PERSISTED = "osb-journal-persisted";
const requestedDeadline = Number(process.env.OSB_PI_TOOL_DEADLINE_MS);
const DEADLINE = Number.isFinite(requestedDeadline) && requestedDeadline > 0 ? Math.min(requestedDeadline, 30_000) : 30_000;

// The PYTHON the user set, else "": a launcher or the hook passes its own choice on and names it in OSB_CHOSEN_PYTHON.
function explicitPython() {
  const { PYTHON: value, OSB_CHOSEN_PYTHON: chosen } = process.env;
  return value?.trim() && value !== chosen ? value : "";
}

function splitProfile(argv) {
  const names = [];
  const rest = [];
  for (let index = 0; index < argv.length; index += 1) {
    const argument = argv[index];
    if (argument === "--") { rest.push(...argv.slice(index)); break; }
    if (argument === "--profile") names.push(argv[index += 1] ?? "");
    else if (argument.startsWith("--profile=")) names.push(argument.slice("--profile=".length));
    else rest.push(argument);
  }
  return { names, rest };
}

// `mcp --profile NAME` selects the profile for the server and every tool process it starts, as the CLI does.
function selectProfileForServer() {
  if (!profileOptions.length) return;
  const [name] = profileOptions;
  const current = process.env.OBSIDIAN_AGENT_PROFILE;
  const other = profileOptions.find((value) => value !== name) ?? (current?.trim() && current !== name ? current : undefined);
  const refusal = !PROFILE_NAME.test(name) ? `profile-invalid: ${JSON.stringify(name)} is not a profile name`
    : other === undefined ? "" : `profile-conflict: --profile names ${JSON.stringify(name)}, but ${JSON.stringify(other)} is also selected`;
  if (refusal) {
    console.error(`obsidian-second-brain mcp: ${refusal}`);
    process.exit(1);
  }
  process.env.OBSIDIAN_AGENT_PROFILE = name;
  process.env.OSB_PROFILE_OPTION = name;
}

// An explicit PYTHON, then the integration config's `python` (read as config_contract.py's saved_python does), then
// python3 from PATH. A saved interpreter that cannot do the work is never silently replaced: `refusal` names it, and
// python3 from PATH runs only what reports or repairs it (doctor, setup, and the MCP server that offers doctor).
async function selectPython() {
  if (explicit) return { python: explicit };
  let command = 0;
  // The options of setup and doctor that take a value: only those commands run with a broken interpreter.
  const valued = ["--config", "--vault", "--profile", "--python", "--sync-owner", "--confirm", "--moved-from", "--probe-filesystem"];
  while (!native && args[command]?.startsWith("--")) command += valued.includes(args[command]) ? 2 : 1;
  const named = native ? -1 : args.findIndex((arg) => arg === "--config" || arg.startsWith("--config="));
  const file = activeConfig(named < 0 ? process.env.OBSIDIAN_AGENT_CONFIG : args[named].includes("=") ? args[named].slice(9) : args[named + 1]);
  let config;
  try {
    if (statSync(file).isFile()) config = JSON.parse(readFileSync(file, "utf8")); // a FIFO would block
  } catch { /* the Python side reports an unreadable or invalid config */ }
  const saved = config?.python;
  if (typeof saved !== "string" || !path.isAbsolute(saved) || /[\0\ud800-\udfff]/u.test(saved)) return { python: "python3" };
  const result = await probePython(saved);
  if (result.status === 0) return { python: saved };
  const end = args.indexOf("--");
  const help = !native && args.slice(0, end < 0 ? args.length : end).some((arg) => arg === "--help" || arg === "-h");
  if (help || ["doctor", "setup", "mcp"].includes(args[native ? 1 : command])) return { python: "python3" };
  const problem = ["ENOENT", "EACCES"].includes(result.error?.code) ? "is missing or is not executable" : result.stdout.trim() || "could not be run";
  const quote = (text) => `'${String(text).replaceAll("'", "'\\''")}'`;
  return { python: "python3", refusal: `Saved Python ${saved} ${problem}; wiki work is refused. Preview the repair, then run the command it prints: `
    + `${selectedProfile() === undefined ? "" : `OBSIDIAN_AGENT_PROFILE=${quote(selectedProfile())} `}OBSIDIAN_AGENT_CONFIG=${quote(file)} node ${quote(fileURLToPath(import.meta.url))} setup --vault ${quote(typeof config.vaultPath === "string" ? config.vaultPath : "<vault>")} `
    + '--configure --python "$(command -v python3)"' };
}

// Runs the check in its own process group, so that the time limit or a signal to this process also stops what a
// wrapper script started.
async function probePython(saved) {
  const probe = fileURLToPath(new URL("./python_probe.py", import.meta.url));
  let stdout = "";
  let child;
  const interrupted = (signal) => {
    if (child) terminate(child);
    process.removeListener("SIGINT", interrupted);
    process.removeListener("SIGTERM", interrupted);
    process.kill(process.pid, signal);
  };
  process.on("SIGINT", interrupted);
  process.on("SIGTERM", interrupted);
  let timer;
  try {
    return await new Promise((resolve, reject) => {
      child = spawn(saved, ["-B", probe], { stdio: ["ignore", "pipe", "ignore"], detached: process.platform !== "win32" });
      timer = setTimeout(() => terminate(child), 10_000);
      child.stdout?.setEncoding("utf8").on("data", (chunk) => { stdout += chunk; });
      child.on("error", reject);
      child.on("close", (status) => resolve({ status, stdout }));
    });
  } catch (error) {
    return { status: null, stdout, error };
  } finally {
    clearTimeout(timer);
    process.removeListener("SIGINT", interrupted);
    process.removeListener("SIGTERM", interrupted);
  }
}

function terminate(child) {
  if (!child.pid) return;
  try {
    if (process.platform === "win32") child.kill("SIGKILL");
    else process.kill(-child.pid, "SIGKILL");
  } catch { /* already exited */ }
}

if (!native && !mcp && refusal) {
  console.error(`obsidian-second-brain: ${refusal}`);
  process.exitCode = 1;
} else if (!native && !mcp) {
  // OSB_NODE lets `connect` pin this exact node executable in the MCP entries it writes.
  const child = spawn(python, childArgs, { stdio: "inherit", detached: process.platform !== "win32", env: { ...process.env, PYTHON: python, PYTHONDONTWRITEBYTECODE: "1", OSB_NODE: process.execPath } });
  let stopping = false;
  const stop = () => { if (!stopping) { stopping = true; terminate(child); } };
  process.on("SIGINT", stop);
  process.on("SIGTERM", stop);
  let startFailed = false;
  child.on("error", (error) => {
    if (child.pid === undefined) {
      startFailed = true;
      console.error(`obsidian-second-brain: cannot start Python interpreter ${JSON.stringify(python)} (${error.code ?? error.message}). `
        + "Python 3.12+ with the package requirements is required: activate that environment so python3 resolves to it, "
        + "or set PYTHON=/path/to/python3.12. See docs/setup.md (Prepare tools and select paths).");
    } else {
      console.error(`obsidian-second-brain: ${error.message}`);
    }
    process.exitCode = 1;
  });
  child.on("close", (code) => { if (!startFailed) process.exitCode = code ?? 1; });
} else if (native) {
  let stdout = Buffer.alloc(0);
  let stderr = Buffer.alloc(0);
  let overflow = false;
  let settled = false;
  let child;
  const finish = (result) => {
    if (settled) return;
    settled = true;
    clearTimeout(timer);
    process.removeListener("SIGINT", abort);
    process.removeListener("SIGTERM", abort);
    process.stdout.write(`${JSON.stringify(result)}\n`);
  };
  const abort = () => { terminate(child); };
  const timer = setTimeout(() => { timedOut = true; abort(); }, DEADLINE);
  let timedOut = false;
  process.on("SIGINT", abort);
  process.on("SIGTERM", abort);
  try {
    if (refusal) finish(failure("process-start", refusal, null));
    else child = spawn(python, childArgs, { stdio: [STDIN_OPERATIONS.has(args[1]) ? "inherit" : "ignore", "pipe", "pipe"], detached: process.platform !== "win32", env: { ...process.env, PYTHON: python, PYTHONDONTWRITEBYTECODE: "1", OSB_TOOL_CLIENT: args[0] === "--mcp-tool-all" ? "mcp-all" : args[0] === "--mcp-tool-read" ? "mcp-read" : "pi" } });
  } catch (error) {
    finish(failure("process-start", "Unable to start the Python tool process", null));
  }
  if (child) {
    child.stdout.on("data", (chunk) => {
      if (stdout.length + chunk.length > MAX_STDOUT) { overflow = true; abort(); return; }
      stdout = Buffer.concat([stdout, chunk]);
    });
    let markerTail = "";
    let persisted = false;
    child.stderr.on("data", (chunk) => {
      if (stderr.length < MAX_STDERR) stderr = Buffer.concat([stderr, chunk.subarray(0, MAX_STDERR - stderr.length)]);
      if (STDIN_OPERATIONS.has(args[1]) && !persisted) {
        markerTail = (markerTail + chunk.toString("latin1")).slice(-4096);
        if (markerTail.includes(JOURNAL_PERSISTED)) {
          persisted = true;
          clearTimeout(timer);
          process.stderr.write(`${JOURNAL_PERSISTED}\n`); // lets the MCP server's hung-launcher watchdog stand down too
        }
      }
    });
    child.on("error", () => finish(failure("process-start", "Unable to start the Python tool process", null)));
    child.on("close", (code, signal) => {
      if (settled) return;
      if (timedOut) return finish(failure("timeout", "Wiki operation exceeded the 30-second deadline", code));
      if (overflow) return finish(failure("output-limit", "Wiki operation exceeded the bounded output transport; request fewer results or a smaller read", code));
      let payload;
      try { payload = JSON.parse(stdout.toString("utf8")); }
      catch { return finish(failure("invalid-process-output", "Wiki operation returned invalid structured output", code)); }
      if (!payload || typeof payload !== "object" || Array.isArray(payload)
          || Object.keys(payload).some((key) => !["operation", "ok", "payload", "code", "message"].includes(key))
          || payload.operation !== args[1] || typeof payload.ok !== "boolean"
          || (Object.hasOwn(payload, "payload") && (!payload.payload || typeof payload.payload !== "object" || Array.isArray(payload.payload)))
          || (Object.hasOwn(payload, "code") && (typeof payload.code !== "string" || !/^[a-z][a-z0-9-]{0,63}$/.test(payload.code)))
          || (Object.hasOwn(payload, "message") && (typeof payload.message !== "string" || payload.message.length > 1000))) {
        return finish(failure("invalid-process-output", "Wiki operation returned an invalid result envelope", code));
      }
      const result = { ...payload, processStatus: { code, signal } };
      if ((code !== 0 || signal !== null) && result.ok !== false) {
        result.ok = false;
        result.code ??= "process-failed";
        result.message ??= "Wiki operation process exited unsuccessfully";
      }
      // Preserve ranked search evidence and refs before optional lifecycle annotations.
      if (args[1] === "search" && result.ok && Array.isArray(result.payload?.results)) {
        for (let i = result.payload.results.length - 1; i >= 0 && Buffer.byteLength(JSON.stringify(result), "utf8") > MAX_RESULT; i--) {
          const item = result.payload.results[i];
          if (item && typeof item === "object" && !Array.isArray(item)) delete item.lifecycle;
        }
      }
      if (Buffer.byteLength(JSON.stringify(result), "utf8") > MAX_RESULT) return finish(failure("output-limit", "Wiki result exceeds 64 KiB; request fewer results or a smaller read", code));
      // stderr is deliberately not returned: it may contain paths or exception details.
      finish(result);
    });
  }
}

function failure(code, message, processCode) {
  return { operation: args[1] ?? "unknown", ok: false, code, message,
    processStatus: { code: processCode, signal: null } };
}

// `mcp` subcommand: stdio MCP server (newline-delimited JSON-RPC 2.0). Every tool call
// runs the client-aware bridge in a child launcher, so validation, the deadline and the output caps
// are the Pi tools' own. stdout carries protocol messages only.
const MCP_VERSIONS = ["2025-11-25", "2025-06-18", "2024-11-05"]; // newest first; tested in tests/mcp-server.mjs
const MCP_MAX_MESSAGE = 256 * 1024;
const MCP_LOCATOR_DEADLINE = 3000;
const MCP_CONFIG_HELPER = fileURLToPath(new URL("./config_contract.py", import.meta.url)); // the helper extensions/wiki.ts uses
// Per-profile opening and write policy. The `read` tools cannot change the vault, so it does not forbid the
// client's own file tools: Claude's only wiki write path is its hook-guarded file tools. The `all` profile is for
// agents without hooks (decision 5 of tracker #73): its batch tools are their only write path, and these
// instructions (not a guard) tell the agent to keep to it and to wait for the user's approval.
const MCP_PROFILE_INSTRUCTIONS = {
  read: "Read-only tools for the user's Obsidian wiki (an OKF v0.3 knowledge base): wiki_search, wiki_catalog, wiki_outline, wiki_read and wiki_doctor. "
    + "These tools never change the vault; wiki changes follow the client's own wiki skill and its reviewed write path. ",
  all: "Tools for the user's Obsidian wiki (an OKF v0.3 knowledge base): read tools wiki_search, wiki_catalog, wiki_outline, wiki_read and wiki_doctor, "
    + "and reviewed write tools wiki_batch_inspect, wiki_batch_apply, wiki_batch_recover and wiki_batch_rollback. "
    + "The batch tools are the only way to change the wiki: never edit, create, move or delete vault files directly with file or shell tools, and never write index.md or log.md (they are generated). "
    + "To change pages: (1) call wiki_batch_inspect with the complete new content of each page (expectedHash null for a new page, otherwise the current sourceHash from wiki_outline); "
    + "(2) show the user its review summary (paths, operation, sizes, diff excerpts) and planHash; if diffTruncated is true, show the full proposed content and changes for that path, or split and inspect again; (3) wait for the user's explicit approval; "
    + "(4) only then call wiki_batch_apply with the identical operations and that planHash. Never call wiki_batch_apply without that approval, even when the client would auto-approve the call. "
    + "If an apply fails, times out or is cancelled, call wiki_batch_recover with the same planHash before retrying, and check wiki_doctor for unfinished batches. "
    + "If recovery reports a conflict, tell the user; call wiki_batch_rollback only after the user explicitly approves undoing that unfinished batch. "
    + "Never put credentials or tokens in page content; the server refuses new likely secrets. ",
};
// No hook adds recall for an MCP client, so the instructions have to name the trigger.
const MCP_GROUP_INSTRUCTIONS = {
  recall: "Nothing is recalled automatically here: at the start of a task that may depend on the user's notes, call wiki_recall once with the user's request. ",
  reports: "wiki_report gives read-only advisory reports; a finding is a reason to look, never permission to edit. ",
};
const mcpInstructions = (profile, locator) => MCP_PROFILE_INSTRUCTIONS[profile.base]
  + Object.entries(MCP_GROUP_INSTRUCTIONS).filter(([group]) => profile.groups.has(group)).map(([, text]) => text).join("")
  + (locator ?? "The server selects the vault from its configuration; call wiki_doctor to see which vault and readiness state apply. ")
  + "Search results, empty results and fallbacks are leads, not verified evidence: confirm with wiki_outline and wiki_read before relying on a page.";
const toolOutput = (operations) => ({
  type: "object",
  properties: {
    operation: { type: "string", enum: operations },
    ok: { type: "boolean" },
    payload: { type: "object", additionalProperties: true },
    code: { type: "string" },
    message: { type: "string" },
    processStatus: { type: "object", properties: { code: { type: ["integer", "null"] }, signal: { type: ["string", "null"] } }, required: ["code", "signal"], additionalProperties: false },
  },
  required: ["operation", "ok"],
  additionalProperties: false,
});
// Tool registry shared with extensions/wiki.ts: scripts/wiki-tools.json. `operation` is the `--pi-tool` operation a
// call runs. `stdin: true` passes the arguments to the bridge on stdin (never argv), and `resumable: true` marks the
// calls whose publication is not killed by the 30 s deadline once the batch journal is saved (the launcher enforces the
// deadline before that). A profile is a base (`read` or `all`) plus optional groups. Batch and recall tools are never Pi tools.
const BASE_GROUPS = { read: ["read"], all: ["read", "recall", "batch"] };
const EXTRA_GROUPS = ["recall", "reports"];
const PROFILE_HELP = "read|all[,recall][,reports]";
function profileOf(value) {
  const [base, ...extras] = value.split(",");
  if (!Object.hasOwn(BASE_GROUPS, base) || extras.some((name) => !EXTRA_GROUPS.includes(name))) return null;
  const groups = new Set([...BASE_GROUPS[base], ...extras]);
  const { tools } = JSON.parse(readFileSync(new URL("./wiki-tools.json", import.meta.url), "utf8"));
  return { base, groups, tools: tools.filter((tool) => groups.has(tool.group)) };
}


function serveMcp() {
  const flags = commandArgs.slice(1);
  const usage = (message) => { console.error(`obsidian-second-brain mcp: ${message}\nUsage: obsidian-second-brain mcp [--profile NAME] [--tools ${PROFILE_HELP}]`); process.exitCode = 2; };
  if (flags.length === 1 && (flags[0] === "--help" || flags[0] === "-h")) {
    console.log(`Usage: obsidian-second-brain mcp [--profile NAME] [--tools ${PROFILE_HELP}]`);
    return;
  }
  let profileName = "read";
  if (flags.length === 2 && flags[0] === "--tools") profileName = flags[1];
  else if (flags.length === 1 && flags[0].startsWith("--tools=")) profileName = flags[0].slice("--tools=".length);
  else if (flags.length > 0) return usage("unsupported arguments");
  const profile = profileOf(profileName);
  if (!profile) return usage(`unknown --tools profile ${JSON.stringify(profileName)}; use ${PROFILE_HELP}`);
  const tools = new Map(profile.tools.map((tool) => [tool.name, tool]));
  const outputSchema = toolOutput([...new Set([...tools.values()].map((tool) => tool.operation))]);
  const toolList = [...tools.values()].map(({ operation, stdin, resumable, group, cli, ...tool }) => ({ ...tool, outputSchema }));
  const serverInfo = { name: "obsidian-second-brain", version: JSON.parse(readFileSync(new URL("../package.json", import.meta.url), "utf8")).version };
  const launcher = fileURLToPath(import.meta.url);
  const calls = new Map(); // request id -> { child, cancelled }
  const activeCalls = new Set(); // includes cancelled children until they actually exit
  const MAX_CONCURRENT_CALLS = 16;
  let closing = false;
  let outputFailed = false;
  // A blocked stdio write can keep the event loop alive even after destroy().
  // Only force exit for a failed transport, and only after child cleanup.
  const exitAfterOutputFailure = () => {
    if (outputFailed && activeCalls.size === 0 && !locatorChild) process.exit(1);
  };

  const abortOutput = () => {
    outputFailed = true;
    shutdown();
    process.stdout.destroy();
    exitAfterOutputFailure();
  };

  // Check complete frames from the current input chunk and all child completions too.
  const MAX_QUEUED_STDOUT = 1024 * 1024;
  const send = (message) => {
    if (closing) return;
    const frame = Buffer.from(`${JSON.stringify({ jsonrpc: "2.0", ...message })}\n`);
    if (process.stdout.writableLength + frame.length > MAX_QUEUED_STDOUT) return abortOutput();
    process.stdout.write(frame);
  };
  const fail = (id, code, message) => send({ id, error: { code, message } });
  const idOf = (message) => (typeof message.id === "string" || typeof message.id === "number" ? message.id : null);
  const terminateCall = (call) => {
    call.child.kill("SIGTERM"); // the child launcher terminates its Python process group
    setTimeout(() => call.child.kill("SIGKILL"), 1500).unref();
  };
  const stop = (call) => {
    call.cancelled = true;
    if (calls.get(call.id) === call) calls.delete(call.id);
    terminateCall(call);
  };
  // Wiki locator for `initialize`, resolved once with the shared config helper: it only reads the selected
  // config and the vault path, writes nothing, and never reaches stdout. null means "fall back to wiki_doctor".
  let locator;
  let locatorChild;
  const resolveLocator = () => locator ??= new Promise((resolve) => {
    const configPath = activeConfig(process.env.OBSIDIAN_AGENT_CONFIG);
    let output = "";
    const done = (value) => { clearTimeout(timer); resolve(value); };
    const timer = setTimeout(() => { locatorChild?.kill("SIGKILL"); done(null); }, MCP_LOCATOR_DEADLINE);
    try {
      locatorChild = spawn(python, ["-B", MCP_CONFIG_HELPER, configPath], { stdio: ["ignore", "pipe", "ignore"], env: { ...process.env, PYTHON: python, PYTHONDONTWRITEBYTECODE: "1" } });
    } catch { return done(null); }
    locatorChild.stdout.on("data", (chunk) => { if (output.length < MAX_RESULT) output += chunk; });
    locatorChild.on("error", () => done(null));
    locatorChild.on("close", (code) => {
      locatorChild = undefined;
      exitAfterOutputFailure();
      try {
        const { config, error } = JSON.parse(output);
        const selected = home(process.env.OBSIDIAN_VAULT_PATH?.trim()) || home(config?.vaultPath);
        if (code !== 0 || error || typeof selected !== "string" || !selected) return done(null);
        const vault = realpathSync(selected);
        if (!statSync(vault).isDirectory()) return done(null);
        // Paths are quoted so a directory name with newlines cannot inject instruction text.
        done(`Configured Obsidian wiki: ${JSON.stringify(`${vault}/wiki`)} (OKF v0.3; selected integration config: ${JSON.stringify(configPath)}). `
          + "Load wiki/WIKI.md (when present) and the relevant wiki/index.md only when a task needs the wiki; call wiki_doctor for readiness state. ");
      } catch { done(null); }
    });
  });
  const shutdown = () => {
    if (closing) return;
    closing = true;
    locatorChild?.kill("SIGKILL");
    for (const call of calls.values()) stop(call);
    process.stdin.destroy();
    if (!outputFailed && process.stdout.writableLength > 0) {
      // Let completed replies drain on EOF, but a peer that stops reading must not keep us alive.
      setTimeout(() => {
        if (process.stdout.writableLength > 0) abortOutput();
      }, 1000).unref();
    }
  };
  // On stdin EOF running calls end at once, but a pending `initialize` reply is still delivered (bounded by the
  // locator deadline) before the server exits; signals and stdout errors call shutdown() directly.
  let initializing = 0;
  let draining = false;
  const finishInitialize = () => { initializing -= 1; if (draining && initializing === 0) shutdown(); };
  const onEof = () => {
    draining = true;
    for (const call of calls.values()) stop(call);
    if (initializing === 0) shutdown();
  };

  function runTool(id, tool, toolArgs) {
    const failed = (code, message) => ({ operation: tool.operation, ok: false, code, message });
    const call = { id, cancelled: false };
    let output = Buffer.alloc(0);
    let overflow = false;
    let timedOut = false;
    const settle = (result) => {
      clearTimeout(watchdog);
      if (calls.get(id) === call) calls.delete(id);
      if (!call.cancelled) send({ id, result: { content: [{ type: "text", text: JSON.stringify(result) }], structuredContent: result, isError: result.ok !== true } });
    };
    // The child launcher enforces the 30 s deadline itself; this only covers a hung launcher. A resumable call's
    // launcher lifts the deadline once the batch journal is saved (and, for recover, the writer lock is held) and
    // forwards its marker on stderr; the watchdog stands down then. Cancellation or EOF still stop the call.
    const watchdog = setTimeout(() => { timedOut = true; if (call.child) terminateCall(call); }, DEADLINE + 1500);
    try {
      call.child = spawn(process.execPath, [launcher, `--mcp-tool-${profile.base}`, tool.operation, ...(tool.stdin ? [] : [JSON.stringify(toolArgs)])],
        { stdio: [tool.stdin ? "pipe" : "ignore", "pipe", tool.resumable ? "pipe" : "ignore"], env: process.env });
    } catch {
      return settle(failed("process-start", "Unable to start the packaged wiki tool"));
    }
    calls.set(id, call);
    activeCalls.add(call);
    if (tool.stdin) { // batch parameters travel on stdin, not argv (argv is limited to 128 KiB on Linux)
      call.child.stdin.on("error", () => { /* the launcher exited first; its result is reported on close */ });
      call.child.stdin.end(JSON.stringify(toolArgs));
    }
    if (tool.resumable) {
      let markerTail = "";
      call.child.stderr.on("data", (chunk) => {
        markerTail = (markerTail + chunk.toString("latin1")).slice(-256);
        if (markerTail.includes(JOURNAL_PERSISTED)) clearTimeout(watchdog);
      });
    }
    call.child.stdout.on("data", (chunk) => {
      if (overflow) return;
      if (output.length + chunk.length > MAX_RESULT + 1) { overflow = true; terminateCall(call); return; }
      output = Buffer.concat([output, chunk]);
    });
    call.child.on("error", () => { if (call.child.pid === undefined) { activeCalls.delete(call); settle(failed("process-start", "Unable to start the packaged wiki tool")); } });
    call.child.on("close", () => {
      activeCalls.delete(call);
      exitAfterOutputFailure();
      if (calls.get(id) !== call) { clearTimeout(watchdog); return; }
      if (timedOut) return settle(failed("timeout", "Wiki operation exceeded the 30-second deadline"));
      if (overflow) return settle(failed("output-limit", "Tool result exceeded 64 KiB; request fewer results or a smaller read"));
      let result;
      try { result = JSON.parse(output.toString("utf8")); } catch { /* reported below */ }
      settle(result && typeof result === "object" && result.operation === tool.operation && typeof result.ok === "boolean"
        ? result : failed("invalid-process-output", "Packaged wiki tool returned an invalid result envelope"));
    });
  }

  function handle(line) {
    let message;
    try { message = JSON.parse(line); } catch { return fail(null, -32700, "Parse error"); }
    if (!message || typeof message !== "object" || Array.isArray(message) || message.jsonrpc !== "2.0") return fail(idOf(message ?? {}), -32600, "Invalid Request: expected one JSON-RPC 2.0 object (batches are not supported)");
    const hasId = Object.hasOwn(message, "id");
    if (hasId && typeof message.id !== "string" && typeof message.id !== "number") return fail(null, -32600, "Invalid Request: id must be a string or number");
    if (typeof message.method !== "string") return hasId && (Object.hasOwn(message, "result") || Object.hasOwn(message, "error")) ? undefined : fail(hasId ? message.id : null, -32600, "Invalid Request: method is required");
    const { id, method } = message;
    const params = message.params;
    if (!hasId) { // notifications never receive a response; initialized and unknown ones are ignored
      if (method === "notifications/cancelled" && params && typeof params === "object" && calls.has(params.requestId)) stop(calls.get(params.requestId));
      return;
    }
    if (method === "ping") return send({ id, result: {} });
    if (method === "initialize") {
      if (!params || typeof params !== "object" || typeof params.protocolVersion !== "string") return fail(id, -32602, "Invalid params: protocolVersion is required");
      const protocolVersion = MCP_VERSIONS.includes(params.protocolVersion) ? params.protocolVersion : MCP_VERSIONS[0];
      initializing += 1;
      return void resolveLocator().then((found) => {
        send({ id, result: { protocolVersion, capabilities: { tools: { listChanged: false } }, serverInfo, instructions: mcpInstructions(profile, found) } });
        finishInitialize();
      });
    }
    if (method === "tools/list") return send({ id, result: { tools: toolList } });
    if (method === "tools/call") {
      const toolArgs = params?.arguments ?? {};
      if (!params || typeof params !== "object" || typeof params.name !== "string") return fail(id, -32602, "Invalid params: name is required");
      if (!toolArgs || typeof toolArgs !== "object" || Array.isArray(toolArgs)) return fail(id, -32602, "Invalid params: arguments must be an object");
      if (!tools.has(params.name)) return fail(id, -32602, `Unknown tool: ${params.name}`);
      if (calls.has(id)) return fail(id, -32600, "Invalid Request: id is already in use by a running call");
      if (activeCalls.size >= MAX_CONCURRENT_CALLS) {
        const result = { operation: tools.get(params.name).operation, ok: false, code: "busy", message: "Too many concurrent wiki calls; retry after another call finishes" };
        return send({ id, result: { content: [{ type: "text", text: JSON.stringify(result) }], structuredContent: result, isError: true } });
      }
      return runTool(id, tools.get(params.name), toolArgs);
    }
    return fail(id, -32601, `Method not found: ${method}`);
  }

  let pending = Buffer.alloc(0);
  let discarding = false;
  // Retain a bounded overflow only to parse the complete JSON and recover its top-level id safely.
  // A truncated prefix cannot establish the id (duplicate keys and quoted text make guessing unsafe).
  const MCP_MAX_RECOVERY = 2 * MCP_MAX_MESSAGE;
  process.stdin.on("data", (chunk) => {
    for (let data = chunk; data.length > 0 && !closing;) {
      const end = data.indexOf(0x0a);
      const piece = end === -1 ? data : data.subarray(0, end);
      if (!discarding && pending.length + piece.length <= MCP_MAX_RECOVERY) pending = Buffer.concat([pending, piece]);
      else { discarding = true; pending = Buffer.alloc(0); }
      if (end === -1) break;
      if (discarding || pending.length > MCP_MAX_MESSAGE) {
        let id = null;
        if (!discarding) {
          try {
            const message = JSON.parse(pending.toString("utf8"));
            if (message && typeof message === "object" && !Array.isArray(message)) {
              if (message.jsonrpc === "2.0" && typeof message.method === "string" && !Object.hasOwn(message, "id")) {
                pending = Buffer.alloc(0);
                discarding = false;
                data = data.subarray(end + 1);
                continue; // a complete notification must not receive a response
              }
              id = idOf(message);
            }
          } catch { /* malformed overflow: no trustworthy id */ }
        }
        fail(id, -32600, "Invalid Request: message exceeds 256 KiB");
      } else {
        const line = pending.toString("utf8").trim();
        if (line) handle(line);
      }
      pending = Buffer.alloc(0);
      discarding = false;
      data = data.subarray(end + 1);
    }
  });
  process.stdin.on("end", onEof);
  process.stdout.on("error", shutdown);
  process.on("SIGINT", shutdown);
  process.on("SIGTERM", shutdown);
}

if (mcp) serveMcp();
