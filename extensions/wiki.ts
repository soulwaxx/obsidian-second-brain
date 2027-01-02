import type { ExtensionAPI } from "@earendil-works/pi-coding-agent";
import { Type } from "typebox";
import { execFile, spawn, type ChildProcessWithoutNullStreams } from "node:child_process";
import { createHash } from "node:crypto";
import * as fs from "node:fs";
import * as os from "node:os";
import * as path from "node:path";
import { promisify } from "node:util";
import { fileURLToPath } from "node:url";

// A selected profile (blank is unset) names its own config file. scripts/config_contract.py owns the rule and
// refuses what disagrees with it; a value that is not a profile name names no file.
const profileName = process.env.OBSIDIAN_AGENT_PROFILE?.trim() ? process.env.OBSIDIAN_AGENT_PROFILE : undefined;
const userConfig = resolveHome(process.env.OBSIDIAN_AGENT_CONFIG?.trim());
const configDirectory = path.join(os.homedir(), ".config/obsidian-second-brain");
const configPath = profileName === undefined ? path.resolve(userConfig || path.join(configDirectory, "properties.json"))
	: !/^[a-z0-9][a-z0-9_-]{0,63}$/.test(profileName) ? os.devNull
	: path.join(configDirectory, profileName === "default" ? "properties.json" : `profiles/${profileName}.json`);
type Config = { vaultPath?: string | null; features?: { guard?: boolean | null; retrievalRefresh?: boolean | null } };
const readGuide = "wiki_read requires page, expectedHash and exactly one of section or start/end. Pass the fields of a search or recall readRef as separate arguments, unchanged (there is no readRef argument), or call wiki_outline({page}) then wiki_read({page, expectedHash: payload.sourceHash, section: payload.entries[i].id}) using the outline payload. maxChars <= 12000.";

type PiToolSettings = { toolExposure: "direct" | "codemode" | "deferred"; skillExposure?: "all" | "reduced"; error: string | null };
type PiDoctorSettings = PiToolSettings & { runtimeToolExposure?: PiToolSettings["toolExposure"]; runtimeFallback?: "indirect-tools-inactive" | null };
type SemanticSettings = { enabled: boolean; refresh: boolean; valid: boolean; error: string | null };
type ConfigResult = { config: Config | null; error: string | null; autoRecall: { enabled: boolean }; semantic?: SemanticSettings; pi: PiToolSettings; state?: { agreement: string | null } };
let config: Config = {};
let configError: string | null = null;
const CONFIG_OUTPUT = { encoding: "utf8", maxBuffer: Infinity } as const; // the helper repeats the config
let vaultUnknown = false; // the config is invalid (not only its vault's state layout) and names no usable vault
// features.autoRecall as normalized by scripts/config_contract.py (the one shared reader).
let autoRecallEnabled = false;
// features.semantic as normalized by the same helper: background refresh needs a valid enabled+refresh value.
let semanticRefresh = false;
let semanticError: string | null = null;
let knownVault: string | null = null;
const REPO = path.resolve(path.dirname(fileURLToPath(import.meta.url)), "..");
const CONFIG_HELPER = path.join(REPO, "scripts/config_contract.py");
const SEMANTIC_REFRESH = path.join(REPO, "scripts/semantic_refresh.py");
const WIKI_TOOLS = path.join(REPO, "scripts/wiki-tools.json");
const execFileAsync = promisify(execFile);
const TOOL_OUTPUT = Type.Object({
	operation: Type.Union([Type.Literal("search"), Type.Literal("outline"), Type.Literal("read"), Type.Literal("catalog"), Type.Literal("doctor")]),
	ok: Type.Boolean(),
	payload: Type.Optional(Type.Record(Type.String(), Type.Unknown())),
	code: Type.Optional(Type.String()),
	message: Type.Optional(Type.String()),
	processStatus: Type.Optional(Type.Object({ code: Type.Union([Type.Integer(), Type.Null()]), signal: Type.Union([Type.String(), Type.Null()]) }, { additionalProperties: false })),
}, { additionalProperties: false });

async function runNativeTool(operation: string, params: Record<string, unknown>, signal: AbortSignal | undefined, cwd: string) {
	const failure = (code: string, message: string) => ({ operation, ok: false, code, message });
	const validResult = (value: unknown): value is Record<string, unknown> => {
		if (!value || typeof value !== "object" || Array.isArray(value)) return false;
		const result = value as Record<string, unknown>;
		if (Object.keys(result).some((key) => !["operation", "ok", "payload", "code", "message", "processStatus"].includes(key))) return false;
		if (result.operation !== operation || typeof result.ok !== "boolean") return false;
		if (Object.hasOwn(result, "payload") && (!result.payload || typeof result.payload !== "object" || Array.isArray(result.payload))) return false;
		if (Object.hasOwn(result, "code") && (typeof result.code !== "string" || !/^[a-z][a-z0-9-]{0,63}$/.test(result.code))) return false;
		if (Object.hasOwn(result, "message") && (typeof result.message !== "string" || result.message.length > 1000)) return false;
		if (Object.hasOwn(result, "processStatus")) {
			const status = result.processStatus as Record<string, unknown> | null;
			if (!status || typeof status !== "object" || Array.isArray(status)
				|| Object.keys(status).some((key) => key !== "code" && key !== "signal")
				|| !(status.code === null || Number.isInteger(status.code))
				|| !(status.signal === null || typeof status.signal === "string")) return false;
		}
		return true;
	};
	if (signal?.aborted) return failure("aborted", "Wiki operation was cancelled");
	const launcher = path.join(REPO, "scripts/obsidian-second-brain.mjs");
	// In standalone Bun builds, execPath is the Pi binary, not a Node interpreter.
	const node = process.env.OSB_NODE || (process.versions.bun ? "node" : process.execPath);
	return await new Promise<Record<string, unknown>>((resolve) => {
		let child: ReturnType<typeof spawn>;
		try {
			child = spawn(node, [launcher, "--pi-tool", operation, JSON.stringify(params)], {
				cwd,
				stdio: ["ignore", "pipe", "ignore"],
				detached: process.platform !== "win32",
				env: { ...process.env, PYTHONDONTWRITEBYTECODE: "1" },
			});
		} catch {
			resolve(failure("process-start", "Unable to start the packaged wiki tool"));
			return;
		}
		let output = Buffer.alloc(0);
		let failureCode: string | null = null;
		let stopTimer: NodeJS.Timeout | undefined;
		let watchdog: NodeJS.Timeout | undefined;
		let settled = false;
		const signalLauncher = (name: NodeJS.Signals) => {
			try { if (child.pid && process.platform !== "win32") process.kill(-child.pid, name); else child.kill(name); } catch { /* already exited */ }
		};
		const stop = (code: string) => {
			if (failureCode) return;
			failureCode = code;
			signalLauncher("SIGTERM");
			stopTimer = setTimeout(() => signalLauncher("SIGKILL"), 1500);
		};
		const onAbort = () => stop("aborted");
		child.once("error", () => { failureCode ??= "process-start"; });
		child.stdout.on("data", (chunk: Buffer) => {
			if (failureCode) return;
			if (output.length + chunk.length > 64 * 1024 + 1) {
				stop("output-limit");
				return;
			}
			output = Buffer.concat([output, chunk]);
		});
		const finish = (result: Record<string, unknown>) => {
			if (settled) return;
			settled = true;
			if (watchdog) clearTimeout(watchdog);
			if (stopTimer) clearTimeout(stopTimer);
			signal?.removeEventListener("abort", onAbort);
			resolve(result);
		};
		child.once("close", () => {
			if (failureCode) {
				const message = failureCode === "aborted" ? "Wiki operation was cancelled"
					: failureCode === "timeout" ? "Wiki operation exceeded the 30-second deadline"
					: failureCode === "output-limit" ? "Tool result exceeded 64 KiB; request fewer results or a smaller read"
					: "Unable to complete the packaged wiki tool process";
				return finish(failure(failureCode, message));
			}
			try {
				if (output.length > 64 * 1024 && output[output.length - 1] !== 10) return finish(failure("output-limit", "Tool result exceeded 64 KiB; request fewer results or a smaller read"));
				const result: unknown = JSON.parse(output.toString("utf8").trim());
				finish(validResult(result) ? result : failure("invalid-process-output", "Packaged wiki tool returned an invalid result envelope"));
			} catch { finish(failure("invalid-process-output", "Packaged wiki tool returned invalid structured output")); }
		});
		if (signal?.aborted) onAbort();
		else signal?.addEventListener("abort", onAbort, { once: true });
		watchdog = setTimeout(() => stop("timeout"), 31_000);
	});
}

/**
 * The user's PYTHON, else the config's `python` (read as config_contract.py's saved_python does), else python3 from
 * PATH. A PYTHON that OSB_CHOSEN_PYTHON names is a launcher's or hook's own choice, not the user's.
 */
function pythonInterpreter(file = configPath): { python: string; saved?: boolean; broken?: boolean } {
	const { PYTHON: given, OSB_CHOSEN_PYTHON: chosen } = process.env;
	if (given?.trim() && given !== chosen) return { python: given };
	let saved: unknown;
	try {
		if (fs.statSync(file).isFile()) saved = JSON.parse(fs.readFileSync(file, "utf8"))?.python; // a FIFO would block
	} catch { /* config_contract.py reports an unreadable or invalid config */ }
	if (typeof saved !== "string" || !path.isAbsolute(saved) || /[\0\ud800-\udfff]/u.test(saved)) return { python: "python3" };
	try {
		fs.accessSync(saved, fs.constants.X_OK);
		if (fs.statSync(saved).isFile()) return { python: saved, saved: true };
	} catch { /* missing or not executable */ }
	// The hook refuses page writes and names the repair; python3 from PATH still reads the config.
	return { python: "python3", broken: true };
}

/** config_contract.py only needs the stdlib, so python3 from PATH still answers when the saved interpreter fails to. */
async function configHelper(...args: string[]): Promise<string> {
	const { python, saved } = pythonInterpreter();
	const run = async (executable: string, limit = {}) =>
		(await execFileAsync(executable, [CONFIG_HELPER, configPath, ...args], { ...CONFIG_OUTPUT, ...limit })).stdout;
	// The saved interpreter may never exit, and Pi waits for this call while it loads. The limit kills only the
	// interpreter: what a hanging wrapper script started stays until it ends. In a process group of its own the
	// check would instead outlive a Pi that is closed meanwhile.
	return saved ? run(python, { timeout: 5_000, killSignal: "SIGKILL" }).catch(() => run("python3")) : run(python);
}

async function selectedConfigRepairTarget(rawPath: unknown, cwd: string): Promise<boolean> {
	// A state-layout disagreement is repaired by the reviewed setup that doctor names, never by editing the config.
	if (typeof rawPath !== "string" || !configError || configError.startsWith("state-layout-")) return false;
	try {
		const stdout = await configHelper("--repair-target", rawPath, "--cwd", cwd);
		return (JSON.parse(stdout) as { repairTarget?: boolean }).repairTarget === true;
	} catch {
		return false;
	}
}

/** An invalid config without a usable vaultPath leaves the vault unknown: config_contract.py judges the write, and a check that fails refuses. */
async function unknownVaultRefuses(rawPath: unknown, cwd: string): Promise<boolean> {
	if (typeof rawPath !== "string") return false;
	try {
		const stdout = await configHelper(`--unknown-vault-write=${rawPath}`, "--cwd", cwd);
		return (JSON.parse(stdout) as { refused?: boolean }).refused !== false;
	} catch {
		return true;
	}
}

function configDiagnosticKey(): string {
	let configState = "unavailable";
	try {
		const stat = fs.lstatSync(configPath);
		configState = stat.isFile()
			? createHash("sha256").update(fs.readFileSync(configPath)).digest("hex")
			: `${stat.mode}:${stat.size}:${stat.mtimeMs}`;
	} catch {
		// The diagnostic itself still identifies load failures; missing/unreadable
		// selected configs share a key until their state changes.
	}
	return createHash("sha256").update(JSON.stringify([configError, knownVault, configState])).digest("hex");
}

async function readConfig(): Promise<ConfigResult> {
	return JSON.parse(await configHelper()) as ConfigResult;
}

async function refreshConfig(): Promise<void> {
	const invocationOverride = resolveHome(process.env.OBSIDIAN_VAULT_PATH?.trim());
	try {
		const result = await readConfig();
		autoRecallEnabled = !result.error && result.autoRecall?.enabled === true;
		semanticRefresh = !result.error && result.semantic?.valid === true && result.semantic.enabled === true && result.semantic.refresh === true;
		semanticError = result.semantic?.error ?? null;
		// A sync.owner that disagrees with the vault's state layout (scripts/config_contract.py state_report) is
		// reported like a config error, so every write path that already refuses on an invalid config refuses on it.
		const stateProblem = result.error ? null : (result.state?.agreement ?? null);
		let selected: string | null;
		if (!result.error && !stateProblem) {
			config = result.config ?? {};
			selected = invocationOverride ?? resolveHome(config.vaultPath);
			knownVault = vaultDirectory(selected);
			configError = null;
		} else {
			configError = result.error ?? stateProblem;
			const possible = result.config?.vaultPath;
			// A refused profile selection names no vault, so a vault pin must not stand in for the profile's.
			selected = profileName !== undefined && configError?.startsWith("profile-") ? null
				: invocationOverride ?? resolveHome(typeof possible === "string" ? possible : null);
			knownVault = vaultDirectory(selected ?? knownVault);
		}
		// A remembered vault stays protected, but the broken config may by now mean another one.
		vaultUnknown = Boolean(result.error) && (!selected || !knownVault);
	} catch (err) {
		autoRecallEnabled = false;
		semanticRefresh = false;
		semanticError = null;
		configError = `cannot load ${configPath}: ${(err as Error).message}`;
		knownVault = vaultDirectory((profileName === undefined ? invocationOverride : null) ?? knownVault);
		vaultUnknown = !knownVault && configExists();
	}
}

/** Without a profile, only ENOENT means not configured: any other failure leaves a config that this process cannot judge. */
function configExists(): boolean {
	if (profileName !== undefined) return true; // selected, so a missing file is an error rather than no setup
	try {
		fs.statSync(configPath);
		return true;
	} catch (err) {
		return (err as NodeJS.ErrnoException).code !== "ENOENT";
	}
}

function resolveHome(p: string | undefined | null): string | null {
	if (!p) return null;
	if (p === "~") return os.homedir();
	if (p.startsWith("~/")) return path.join(os.homedir(), p.slice(2));
	return p;
}

function canonicalDirectory(p: string | null): string | null {
	if (!p) return null;
	try {
		return fs.realpathSync(p);
	} catch {
		return null;
	}
}

/** Like the hook's `cd`: a file is no vault. */
function vaultDirectory(p: string | null): string | null {
	const real = canonicalDirectory(p);
	return real && fs.statSync(real, { throwIfNoEntry: false })?.isDirectory() ? real : null;
}

const HOOK = path.join(REPO, "hooks/wiki-session.sh");

// Where the vault's run snapshots live. Mirrors skills/wiki/scripts/okf_mw/state_layout.py: the layout is external
// exactly when <state home>/obsidian-second-brain/vaults/<id>/vault.json exists, with <id> the first 16 hex digits of
// the SHA-256 of the vault's real path and <state home> $XDG_STATE_HOME (when absolute) or ~/.local/state; otherwise
// it is <vault>/.vault-meta/lifecycle. tests/state-layout-ts.mjs pins vectors shared with the Python resolver.
// Unsupported: a Linux vault path that is not valid UTF-8. Python hashes its raw bytes (surrogateescape) while Node
// decodes the path to a string with replacement characters, so the two would pick different state ids there.
function stateLifecycleDir(vault: string): string {
	let real = vault;
	try { real = fs.realpathSync(vault); } catch { /* a vault that does not exist yet has the default layout */ }
	const id = createHash("sha256").update(Buffer.from(real, "utf8")).digest("hex").slice(0, 16);
	const configured = process.env.XDG_STATE_HOME;
	const base = configured && path.isAbsolute(configured) ? configured : path.join(os.homedir(), ".local", "state");
	const root = path.join(base, "obsidian-second-brain", "vaults", id);
	try {
		// A symlinked or non-directory component below the state home is an unsafe state root: Python's tolerant
		// resolver (used by the hook and the write paths) reads it as "no marker", and so does this.
		for (const component of [path.dirname(path.dirname(root)), path.dirname(root), root]) {
			const info = fs.lstatSync(component);
			if (info.isSymbolicLink() || !info.isDirectory()) throw new Error("unsafe state root");
		}
		fs.lstatSync(path.join(root, "vault.json"));
		return path.join(root, "lifecycle");
	} catch {
		return path.join(vault, ".vault-meta", "lifecycle");
	}
}

function canonicalPath(p: string, cwd: string): string | null {
	try {
		return fs.realpathSync(path.resolve(cwd, p));
	} catch {
		return null;
	}
}

// Pi 1.11 writes literal names. Only reads/edits try alternative spellings,
// and only for the supplied path (not the cwd or the expanded home directory).
// Keep symlinks and traversal visible to the guard.
function toolPath(raw: string, cwd: string, existing: boolean, literal: boolean): string {
	const spaces = /[\u00A0\u2000-\u200A\u202F\u205F\u3000]/g;
	const spelling = literal ? raw : raw.replace(spaces, " ").replace(/^@/, "");
	const url = spelling.startsWith("file://");
	const written = url ? fileURLToPath(spelling) : spelling;
	const expand = (value: string) => url ? value : resolveHome(value) ?? value;
	if (!existing) return expand(written);
	const variants = (value: string) => {
		const nfd = value.normalize("NFD");
		return [value, value.replace(/ (AM|PM)\./gi, "\u202F$1."), nfd, value.replace(/'/g, "\u2019"), nfd.replace(/'/g, "\u2019")];
	};
	const names = variants(written);
	if (literal) names.push(...variants(written.replace(spaces, " ")));
	for (const name of new Set(names)) {
		const candidate = expand(name);
		try {
			fs.lstatSync(path.resolve(cwd, candidate));
			return candidate;
		} catch (error) {
			if ((error as NodeJS.ErrnoException).code !== "ENOENT") return candidate;
		}
	}
	return expand(written);
}

function canonicalReadPath(p: string, cwd: string): string {
	const target = path.resolve(cwd, p);
	return canonicalPath(target, cwd) ?? path.join(canonicalDirectory(path.dirname(target)) ?? path.dirname(target), path.basename(target));
}

function canonicalPotentialPath(target: string): string {
	let existing = target;
	const missing: string[] = [];
	while (!fs.existsSync(existing)) {
		const parent = path.dirname(existing);
		if (parent === existing) return target;
		missing.unshift(path.basename(existing));
		existing = parent;
	}
	const canonical = canonicalDirectory(existing);
	return canonical ? path.join(canonical, ...missing) : target;
}

function wikiWriteCandidate(rawPath: unknown, cwd: string): string | null {
	if (typeof rawPath !== "string" || !knownVault) return null;
	const target = canonicalPotentialPath(path.resolve(cwd, rawPath));
	const wiki = path.join(knownVault, "wiki") + path.sep;
	if (!target.startsWith(wiki) || !target.toLowerCase().endsWith(".md")) return null;
	const name = path.basename(target).toLowerCase();
	if (name === "index.md" || name === "log.md" || name === "_plan.md") return null;
	return target;
}

// Whether the secret check must run for this write destination. Names are never compared as
// strings (JS lowercasing, Python casefolding, and filesystem Unicode normalization disagree). The
// nearest existing ancestor of the destination is resolved through symlinks, and the destination
// is a wiki path when that real path or any of its ancestors is the wiki directory by (device,
// inode). That covers symlinks, case and normalization aliases, and files not yet created.
// Anything that cannot be resolved cleanly (a dangling symlink, an unreadable entry) is sent to
// the hook, as is a missing wiki/ and a case-different spelling of wiki/ (the guard's policy on
// case-sensitive filesystems).
function mayBeWikiTarget(vault: string, target: string): boolean {
	const wikiDir = path.join(vault, "wiki");
	let wiki: fs.BigIntStats;
	try { wiki = fs.statSync(wikiDir, { bigint: true }); } catch { return true; }
	const lowered = target.toLowerCase();
	if (lowered === wikiDir.toLowerCase() || lowered.startsWith(wikiDir.toLowerCase() + path.sep)) return true;
	let existing = target;
	for (;;) {
		try {
			fs.statSync(existing);
			break;
		} catch {
			// Missing is fine (the write creates it); a dangling symlink or unreadable entry is not.
			try { fs.lstatSync(existing); return true; } catch { /* not present */ }
		}
		const parent = path.dirname(existing);
		if (parent === existing) return false;
		existing = parent;
	}
	try {
		for (let current = fs.realpathSync(existing); ; current = path.dirname(current)) {
			const stat = fs.statSync(current, { bigint: true });
			if (stat.dev === wiki.dev && stat.ino === wiki.ino) return true;
			if (path.dirname(current) === current) return false;
		}
	} catch { return true; }
}

function isNavigationPath(target: string, vault: string): boolean {
	if (path.basename(target).toLowerCase() !== "index.md") return false;
	const wiki = path.join(vault, "wiki");
	try {
		const canonicalWiki = fs.realpathSync(wiki);
		const parent = fs.realpathSync(path.dirname(target));
		const wikiPrefix = canonicalWiki + path.sep;
		const relative = parent.toLowerCase() === canonicalWiki.toLowerCase()
			? ""
			: parent.toLowerCase().startsWith(wikiPrefix.toLowerCase()) ? parent.slice(wikiPrefix.length) : null;
		if (relative === null) return false;
		const expectedParent = path.join(canonicalWiki, relative);
		const parentStat = fs.statSync(parent);
		const expectedStat = fs.statSync(expectedParent);
		if (!parentStat.isDirectory() || parentStat.dev !== expectedStat.dev || parentStat.ino !== expectedStat.ino) return false;
		return !fs.existsSync(target) || fs.statSync(target).isFile();
	} catch { return false; }
}

function touchedWikiPath(rawPath: unknown, cwd: string): string | null {
	if (typeof rawPath !== "string" || !knownVault || !rawPath.toLowerCase().endsWith(".md")) return null;
	const target = canonicalPath(rawPath, cwd);
	const wiki = path.join(knownVault, "wiki") + path.sep;
	if (!target || !target.startsWith(wiki)) return null;
	try {
		if (!fs.statSync(target).isFile()) return null;
	} catch {
		return null;
	}
	const name = path.basename(target).toLowerCase();
	if (name === "index.md" || name === "log.md" || name === "_plan.md") return null;
	return target;
}

// Match Claude's hook budgets; Pi's internal guard/capture operations use the corresponding write budget.
const HOOK_TIMEOUTS: Record<string, number> = {
	start: 10_000, "recall-notice": 10_000, recall: 5_000, "bash-pre": 10_000,
	snapshot: 10_000, "snapshot-discard": 10_000, guard: 10_000, "secret-check": 10_000,
	"prewrite-capture": 10_000, postwrite: 15_000, finalize: 30_000, detect: 60_000, stop: 60_000,
};
async function runHook(sub: string, cwd: string, args: string[] = [], vaultOverride = knownVault, stdin?: string): Promise<{ output: string; error?: string; retrievalPending?: boolean }> {
	if (!HOOK) return { output: "", error: "hook is not configured" };
	if (!fs.existsSync(HOOK)) return { output: "", error: `hook is missing at ${HOOK}` };
	// With a profile the hook applies the same rule to the user's own variables. A vault this session wrote before
	// its profile moved to another one is finalized as under any config file: by that file and a vault pin.
	const selection = profileName === undefined ? { OBSIDIAN_AGENT_CONFIG: configPath }
		: !configError && vaultOverride && vaultOverride !== knownVault ? { OBSIDIAN_AGENT_PROFILE: "", OBSIDIAN_AGENT_CONFIG: configPath }
		: { OBSIDIAN_AGENT_CONFIG: userConfig ? path.resolve(userConfig) : "" };
	return await new Promise((resolve) => {
		let child: ChildProcessWithoutNullStreams;
		try {
			child = spawn("bash", [HOOK, sub, ...args], {
				cwd, detached: process.platform !== "win32", stdio: ["pipe", "pipe", "pipe"],
				env: { ...process.env, ...selection, OBSIDIAN_VAULT_PATH: vaultOverride ?? "" },
			});
		} catch {
			resolve({ output: "", error: `unable to start hook ${sub}` });
			return;
		}
		const isRecall = sub === "recall";
		const outputLimit = isRecall ? 64 * 1024 : 1024 * 1024;
		const stdout: Buffer[] = [], stderr: Buffer[] = [];
		let outputBytes = 0, failure = "";
		let killTimer: NodeJS.Timeout | undefined;
		const signal = (name: NodeJS.Signals) => {
			try { if (child.pid && process.platform !== "win32") process.kill(-child.pid, name); else child.kill(name); } catch { /* already exited */ }
		};
		const stop = (reason: string) => {
			if (failure) return;
			failure = reason;
			signal("SIGTERM");
			killTimer = setTimeout(() => signal("SIGKILL"), 1500);
			// Recall is read-only and must not keep the prompt waiting for cleanup.
			if (isRecall) resolve({ output: "", error: failure });
		};
		const timeout = setTimeout(() => stop(`hook ${sub} timed out`), HOOK_TIMEOUTS[sub] ?? 15_000);
		child.on("error", (err) => { failure ||= err.message; });
		for (const [stream, chunks] of [[child.stdout, stdout], [child.stderr, stderr]] as const) {
			stream.on("data", (chunk: Buffer) => {
				if (failure) return;
				outputBytes += chunk.length;
				if (outputBytes > outputLimit) stop("hook output exceeded limit");
				else chunks.push(chunk);
			});
		}
		child.stdin.on("error", () => { /* early hook exit */ });
		child.stdin.end(stdin);
		child.once("close", (code) => {
			clearTimeout(timeout);
			if (killTimer) { clearTimeout(killTimer); signal("SIGKILL"); }
			const output = Buffer.concat(stdout).toString("utf8").trim();
			if (failure || code !== 0) return resolve({ output, error: failure || [output, Buffer.concat(stderr).toString("utf8").trim()].filter(Boolean).join(" ") || `hook exited with code ${code}` });
			resolve(output === "synced-retrieval-pending" ? { output: "synced", retrievalPending: true } : { output });
		});
	});
}

// Opt-in (features.semantic.enabled and .refresh) background incremental semantic build. `start` only spawns a
// low-priority worker in its own session, with no stdio tied to Pi, and this function never awaits it, so a turn
// or a hook can never wait for a build. The worker checks the loopback endpoint, the model identity and the
// Git-ignored cache scope itself and takes a per-vault lock. Throttled so a burst of finalizes starts one process.
const SEMANTIC_REFRESH_INTERVAL_MS = 30_000;
const semanticRefreshStarted = new Map<string, number>();
function startSemanticRefresh(vault: string | null): void {
	const { python, broken } = pythonInterpreter();
	if (!vault || !semanticRefresh || configError || broken || !fs.existsSync(SEMANTIC_REFRESH)) return;
	const now = Date.now();
	if (now - (semanticRefreshStarted.get(vault) ?? 0) < SEMANTIC_REFRESH_INTERVAL_MS) return;
	semanticRefreshStarted.set(vault, now);
	try {
		const child = spawn(python, [SEMANTIC_REFRESH, "start", "--vault", vault, "--config", configPath], {
			detached: process.platform !== "win32",
			stdio: "ignore",
			env: { ...process.env, PYTHONDONTWRITEBYTECODE: "1" },
		});
		child.once("error", () => { /* the refresh is optional */ });
		child.unref();
	} catch { /* the refresh is optional */ }
}

// Recall is best effort, using the same bounded process-group cleanup as other hooks.
async function runRecall(prompt: string, cwd: string, vault: string): Promise<string> {
	const result = await runHook("recall", cwd, [], vault, JSON.stringify({ prompt }));
	if (result.error) return "";
	try {
		const context = (JSON.parse(result.output) as { hookSpecificOutput?: { additionalContext?: unknown } }).hookSpecificOutput?.additionalContext;
		return typeof context === "string" ? context : "";
	} catch { return ""; }
}

// pi.skillExposure "reduced": these package skills stay out of the model's skill list; /skill:<name> still loads them.
const EXPLICIT_ONLY_SKILLS = ["wiki", "wiki-health", "wiki-ingest", "wiki-research"];
type PromptSkill = { name: string; filePath: string; disableModelInvocation?: boolean };

function hideExplicitOnlySkills(skills: PromptSkill[] | undefined): void {
	const real = (file: string) => { try { return fs.realpathSync(file); } catch { return path.resolve(file); } };
	// Pi loads portable copies in ~/.agents/skills ahead of the package's own. Another skill with the same name is not ours.
	const roots = [path.join(REPO, "skills"), path.join(os.homedir(), ".agents/skills")];
	for (const skill of skills ?? []) {
		if (EXPLICIT_ONLY_SKILLS.includes(skill.name) && roots.some((root) => real(path.join(root, skill.name, "SKILL.md")) === real(skill.filePath))) {
			// Pi passes per-run copies, so its /skill commands and the skill files are unaffected.
			skill.disableModelInvocation = true;
		}
	}
}

// Handing a requested save to the wiki-vault specialist: the model launches it with a `wiki-save-handoff {...}` line and
// scripts/save_handoff.py replaces that line with the selected messages, so the model neither retypes them nor forwards
// the rest of the conversation. Works with the launch tools of @tintinweb/pi-subagents and nicobailon's pi-subagents.
const HANDOFF = "wiki-save-handoff";
const LAUNCHERS: Record<string, { agent: string; task: string; own: Record<string, unknown>; foreground: Record<string, unknown> }> = {
	Agent: { agent: "subagent_type", task: "prompt", own: { inherit_context: false }, foreground: { run_in_background: false } },
	subagent: { agent: "agent", task: "task", own: { context: "fresh" }, foreground: { async: false } },
};
type BranchEntry = { type: string; message?: { role: string; content?: unknown; stopReason?: string } };

// User and assistant text only: no reasoning, tool calls, tool results, injected messages or expanded skill instructions.
function sessionMessages(branch: BranchEntry[]) {
	return branch.flatMap(({ type, message }) => {
		if (type !== "message" || (message?.role !== "user" && message?.role !== "assistant")) return [];
		const parts = (typeof message.content === "string" ? [{ type: "text", text: message.content }] : message.content ?? []) as Array<{ type: string; text?: string }>;
		let text = parts.filter((part) => part.type === "text").map((part) => part.text ?? "").join("\n");
		if (message.role === "user") {
			const skill = text.match(/^<skill name="[^"]+" location="[^"]+">\n[\s\S]*?\n<\/skill>(?:\n\n([\s\S]+))?$/);
			if (skill) text = skill[1] ?? "";
		}
		return [{ role: message.role, text, images: parts.filter((part) => part.type === "image").length,
			progress: message.stopReason === "toolUse", incomplete: ["error", "aborted", "length"].includes(message.stopReason ?? "") }];
	});
}

// Rewrites a handoff launch in place. Returns why it must not start, or null.
async function expandHandoff(pi: ExtensionAPI, toolName: string, input: Record<string, unknown>, ctx: { hasUI: boolean; sessionManager: { getBranch(): unknown[] } }): Promise<string | null> {
	const launcher = LAUNCHERS[toolName];
	const isHandoff = (value: unknown) => typeof value === "string" && value.trimStart().startsWith(HANDOFF);
	const prompt = input[launcher.task];
	if (!isHandoff(prompt)) {
		const tasks = Array.isArray(input.tasks) ? input.tasks as Array<{ task?: unknown }> : [];
		return tasks.some((task) => isHandoff(task?.task)) ? "Launch a wiki save handoff as a single agent, not in a task list." : null;
	}
	const agent = String(input[launcher.agent] ?? "").toLowerCase();
	if (agent !== "wiki-vault" && agent !== "obsidian-second-brain.wiki-vault") return "Only the wiki-vault agent accepts a wiki save handoff.";
	// @tintinweb/pi-subagents starts a general agent when the type is unknown, so check that its tool lists the specialist.
	if (toolName === "Agent" && !/(?<![\w.-])wiki-vault(?![\w-])/.test(pi.getAllTools().find((tool) => tool.name === toolName)?.description ?? "")) {
		return "The wiki-vault agent is not available. Save it in this session with the wiki-save skill.";
	}
	try {
		const child = execFileAsync(pythonInterpreter().python, [path.join(REPO, "scripts/save_handoff.py"), "pi"], { timeout: 10_000, killSignal: "SIGKILL", maxBuffer: 64 * 1024 * 1024 });
		child.child.stdin?.on("error", () => {}); // A process that failed to start is reported by the promise.
		child.child.stdin?.end(JSON.stringify({ prompt, messages: sessionMessages(ctx.sessionManager.getBranch() as BranchEntry[]) }));
		const result = JSON.parse((await child).stdout) as { prompt?: string; refused?: string };
		if (!result.prompt) return `${result.refused} Correct the selection or ask the user which message to save; do not widen it.`;
		// The conversation is never inherited. A print-mode process could exit before a background specialist finishes.
		Object.assign(input, { [launcher.task]: result.prompt }, launcher.own, ctx.hasUI ? {} : launcher.foreground);
		return null;
	} catch {
		return "The selected messages could not be read. Save it in this session with the wiki-save skill.";
	}
}

export default async function (pi: ExtensionAPI) {
	// Pi provides the SDK through its extension loader, including standalone.
	// Compatible hosts without the Pi SDK use the earlier file-tool contract.
	const version = await import("@earendil-works/pi-coding-agent").then((sdk) => sdk.VERSION, (error) => {
		if (error.code === "ERR_MODULE_NOT_FOUND" || error.code === "MODULE_NOT_FOUND") return undefined;
		throw error;
	});
	const [major, minor] = (version ?? "0.0").split(".").map(Number);
	const literalPaths = major > 1 || (major === 1 && minor >= 11);
	// Register at load time so the initial Pi loadout and subagent runner see the tools.
	// If the shared config helper fails, the usual lifecycle diagnostic reports it.
	const settings = (await readConfig().catch(() => null))?.pi;
	let exposure = settings?.toolExposure ?? "direct";
	const reduceSkills = settings?.skillExposure === "reduced";
	let fallback = false;
	const registerDirect: Array<() => void> = [];
	const common = { namespace: { name: "obsidian-wiki", description: "Read-only tools for locating and inspecting pages in the selected Obsidian wiki." }, annotations: { readOnlyHint: true, destructiveHint: false, idempotentHint: true, openWorldHint: false }, outputSchema: TOOL_OUTPUT };
	const registerWikiTool = (name: string, label: string, description: string, parameters: ReturnType<typeof Type.Object>, operation: string) => {
		const definition = { ...common, name, label, description, parameters,
			execute: async (_id, params, signal, _onUpdate, ctx) => {
				const result = await runNativeTool(operation, params as Record<string, unknown>, signal, ctx.cwd);
				if (operation === "doctor" && result.payload && typeof result.payload === "object" && "pi" in result.payload) {
					// The CLI knows the current file, not this session's loaded exposure/fallback.
					const payload = result.payload as { pi: PiDoctorSettings };
					payload.pi = { ...payload.pi, runtimeToolExposure: exposure, runtimeFallback: fallback ? "indirect-tools-inactive" : null };
				}
				return { content: [{ type: "text", text: JSON.stringify(result) }], details: undefined, structuredContent: result, isError: result.ok !== true };
			},
		} satisfies Parameters<ExtensionAPI["registerTool"]>[0];
		pi.registerTool(exposure === "direct" ? definition : { ...definition, exposure });
		if (exposure !== "direct") registerDirect.push(() => pi.registerTool(definition));
	};
	// The MCP server lists the same `read` tools from this file (scripts/obsidian-second-brain.mjs).
	const { tools } = JSON.parse(fs.readFileSync(WIKI_TOOLS, "utf8")) as { tools: Array<{ name: string; title: string; description: string; operation: string; group: string; inputSchema: object }> };
	for (const tool of tools) {
		if (tool.group === "read") registerWikiTool(tool.name, tool.title, tool.description, Type.Unsafe(tool.inputSchema) as unknown as ReturnType<typeof Type.Object>, tool.operation);
	}
	let toc = "";
	let locatorVault: string | null = null;
	const injectedLocators = new Map<string, string>();
	// The run's page-hash snapshot (scripts/wiki_lifecycle.py snapshot_name; the hook uses the same rule).
	const snapshotPath = (vault: string, owner: string) => path.join(stateLifecycleDir(vault), `oob-${owner.replace(/[^A-Za-z0-9._-]/g, "_")}.json`);
	function reportRetrievalPending(ctx: { ui: { notify(message: string, type: "warning"): void } }, key: string) {
		const message = "Wiki content/navigation/log were published, but BM25 refresh remains pending. A durable retrieval-only retry is retained; do not claim search freshness. Manual semantic builds remain separate.";
		pendingModelDiagnostics.set(key, message);
		ctx.ui.notify(message, "warning");
	}
	const touchedByVault = new Map<string, Set<string>>();
	const pendingWikiWrites = new Map<string, { owner: string; toolId: string; vault: string; path: string }>();
	const ownedVaultsBySession = new Map<string, Set<string>>();
	const pendingKey = (owner: string, toolId: string) => JSON.stringify([owner, toolId]);
	const sessionQueuePrefix = (owner: string) => JSON.stringify([owner]).slice(0, -1) + ",";
	const sessionIdentity = (ctx: { sessionManager?: { getSessionId?: () => string } }) => {
		const id = ctx.sessionManager?.getSessionId?.() ?? "";
		return id ? `pi:${id}` : "";
	};
	const rememberVault = (owner: string, vault: string) => {
		if (!owner) return;
		const vaults = ownedVaultsBySession.get(owner) ?? new Set<string>();
		vaults.add(vault);
		ownedVaultsBySession.set(owner, vaults);
	};
	const postwriteQueues = new Map<string, Promise<void>>();
	const pendingSyncFailures = new Map<string, string>();
	const pendingModelDiagnostics = new Map<string, string>();
	const diagnosticContinuations = new Set<string>();
	const ownerVaultKey = (owner: string, vault: string) => JSON.stringify([owner, vault]);
	let lastConfigDiagnostic: string | null = null;
	const notifiedRecallNotReady = new Set<string>();
	// Out-of-band detection (run-scoped): the model-visible secret notice waiting for agent_before_settle.
	const outOfBandNotices = new Map<string, string>();
	const bashWarnings = new Map<string, string>();

	pi.on("session_start", async (_event, ctx) => {
		await refreshConfig();
		if (configError) ctx.ui.notify(`obsidian configuration needs repair: ${configError}`, "warning");
		if (settings?.error) ctx.ui.notify(`obsidian configuration: ${settings.error}`, "warning");
		if (semanticError) ctx.ui.notify(`obsidian configuration: ${semanticError}`, "warning");
		if (!knownVault) return;
		rememberVault(sessionIdentity(ctx), knownVault);
		// A run that never ended (crash) left its snapshot behind; this session must not report that run's changes.
		const startOwner = sessionIdentity(ctx);
		if (startOwner && !configError && fs.existsSync(snapshotPath(knownVault, startOwner))) await runHook("snapshot-discard", ctx.cwd, ["--owner", startOwner], knownVault);
		if (locatorVault !== knownVault) {
			// The start hook also rebuilds a missing or stale BM25 index (retrievalRefresh); its
			// not-ready recall notice is delivered below as a user notification instead.
			const result = await runHook("start", ctx.cwd, ["--no-recall-notice"], knownVault);
			locatorVault = knownVault;
			toc = result.output.trim();
			if (result.error) ctx.ui.notify(`obsidian start hook failed: ${result.error}`, "warning");
		}
		startSemanticRefresh(knownVault);
		// Once per session, and only with recall enabled: a disabled recall adds no work here.
		const owner = sessionIdentity(ctx);
		if (autoRecallEnabled && !configError && owner && !notifiedRecallNotReady.has(owner)) {
			notifiedRecallNotReady.add(owner);
			const notice = await runHook("recall-notice", ctx.cwd, [], knownVault);
			if (notice.output && !notice.error) ctx.ui.notify(notice.output, "warning");
		}
	});

	pi.on("before_agent_start", async (event, ctx) => {
		// The vault specialist reads the `wiki` skill from its own list, so it keeps the full one.
		if (reduceSkills && !event.systemPrompt?.includes('<active_agent name="wiki-vault"/>')) hideExplicitOnlySkills(event.systemPromptOptions?.skills);
		// Check the actual loadout after other extensions and subagent scoping have run.
		// Pi's allowlist/exclusions can drop the wiki tools while codemode or tool_search stays active.
		const wikiRegistered = exposure !== "direct" && pi.getAllTools().some((tool) => tool.namespace?.name === common.namespace.name);
		if (wikiRegistered) {
			const active = pi.getActiveTools();
			if (!active.includes("codemode") && !active.includes("tool_search")) {
				exposure = "direct";
				fallback = true;
				// Pi still applies the session's allowlist and exclusions to re-registered tools.
				for (const register of registerDirect) register();
				ctx.ui.notify("obsidian wiki tools are using direct exposure: neither codemode nor tool_search is active", "warning");
			}
		}
		await refreshConfig();
		const refusedProfile = profileName !== undefined && configError?.startsWith("profile-");
		if (configError && (knownVault || refusedProfile)) {
			const diagnostic = configDiagnosticKey();
			if (diagnostic === lastConfigDiagnostic) return;
			lastConfigDiagnostic = diagnostic;
			const repair = configError.startsWith("state-layout-")
				? `The vault state layout and sync.owner disagree: do not edit ${configPath} or remove sync.owner to clear it. Run obsidian-second-brain doctor and follow its reviewed next action (for example the reviewed \`setup --vault <vault> --configure --sync-owner <owner>\` preview, applied only by its plan hash). If the selected config already says obsidian-git, \`--sync-owner obsidian-git\` completes the switch back; the owner the marker records keeps the external layout.`
				: configError.includes("preview its removal with:")
				? `Do not edit ${configPath} by hand. Run the preview command in the error, show the user its changes, and apply it with \`--apply --confirm <planHash>\` only after they approve.`
				: refusedProfile
				? `Fix the profile selection or the selected profile file, then revalidate in this session. Do not use another profile or config instead.`
				: `Propose the exact minimal changes to ${configPath}, preserving unrelated fields. Ask the user to approve those exact changes before editing; after approval edit only this selected config, then revalidate it in this session. Do not reset settings.`;
			return { message: { customType: "obsidian-config-diagnostic", content: `Obsidian wiki integration is fail-closed: ${configError}. Do not resume wiki writes. ${repair}`, display: false } };
		}
		if (!configError) lastConfigDiagnostic = null;
		if (!knownVault) return;
		if (locatorVault !== knownVault) {
			const result = await runHook("start", ctx.cwd, [], knownVault);
			locatorVault = knownVault;
			toc = result.output.trim();
			if (result.error) ctx.ui.notify(`obsidian start hook failed: ${result.error}`, "warning");
		}
		const owner = sessionIdentity(ctx);
		let locator = "";
		if (owner && toc.length > 0 && injectedLocators.get(owner) !== knownVault) {
			injectedLocators.set(owner, knownVault);
			// Computed from the loaded state: the direct fallback above already set exposure to "direct".
			const active = exposure !== "direct" && wikiRegistered ? pi.getActiveTools() : [];
			const hint = active.includes("codemode")
				? "Wiki read tools: from codemode call `tools.wiki_search`, `tools.wiki_catalog`, `tools.wiki_outline`, `tools.wiki_read`, `tools.wiki_doctor`; use `describeTool()` for parameters."
				: active.includes("tool_search")
					? "Wiki read tools: `wiki_search`, `wiki_catalog`, `wiki_outline`, `wiki_read`, `wiki_doctor`; load them with `tool_search` (query \"wiki search\")."
					: "";
			locator = "Obsidian wiki locator (load wiki/WIKI.md when present and relevant wiki/index.md only when this task needs the wiki):\n\n" + toc + (hint ? `\n${hint}\n${readGuide}` : "");
		}
		const prompt = "prompt" in event ? event.prompt : undefined;
		const recall = autoRecallEnabled && typeof prompt === "string" && prompt.trim() ? await runRecall(prompt, ctx.cwd, knownVault) : "";
		if (!locator && !recall) return;
		return { message: { customType: locator ? "obsidian-toc" : "obsidian-recall", content: [locator, recall].filter(Boolean).join("\n\n"), display: false } };
	});

	pi.on("session_compact", (_event, ctx) => {
		const owner = sessionIdentity(ctx);
		if (!owner) return;
		injectedLocators.delete(owner);
	});

	// Non-blocking: a shell command that writes under the selected wiki/ bypasses the guard, the secret
	// check and lifecycle capture. Warn the user now and the model with the tool result; never block.
	async function warnBashWikiWrite(toolCallId: string, command: unknown, ctx: { cwd: string; ui: { notify(message: string, type: "warning"): void } }, vault: string) {
		if (typeof command !== "string" || !/wiki/i.test(command)) return;
		const result = await runHook("bash-pre", ctx.cwd, [], vault, JSON.stringify({ tool_name: "Bash", tool_input: { command }, cwd: ctx.cwd }));
		try {
			const context = (JSON.parse(result.output) as { hookSpecificOutput?: { additionalContext?: unknown } }).hookSpecificOutput?.additionalContext;
			if (typeof context !== "string" || !context) return;
			bashWarnings.set(toolCallId, context);
			ctx.ui.notify(context, "warning");
		} catch { /* no warning */ }
	}

	pi.on("tool_call", async (event, ctx) => {
		if (Object.hasOwn(LAUNCHERS, event.toolName)) {
			const refused = await expandHandoff(pi, event.toolName, event.input as Record<string, unknown>, ctx);
			return refused ? { block: true, reason: `No agent was started. ${refused}` } : undefined;
		}
		if (!["bash", "read", "write", "edit"].includes(event.toolName)) return;
		const owner = sessionIdentity(ctx);
		await refreshConfig();
		if (event.toolName === "bash" && knownVault) {
			// First shell command of this run: remember every page's hash so run-end detection can tell which
			// pages a shell command changed. Later commands only test for the file.
			if (owner && !configError && !fs.existsSync(snapshotPath(knownVault, owner))) await runHook("snapshot", ctx.cwd, ["--owner", owner], knownVault);
			await warnBashWikiWrite(event.toolCallId, event.input.command, ctx, knownVault);
		}
		const isWrite = event.toolName === "write" || event.toolName === "edit";
		const isRead = event.toolName === "read";
		let inputPath = event.input.path;
		if ((isWrite || isRead) && typeof inputPath === "string") {
			try { inputPath = toolPath(inputPath, ctx.cwd, isRead || (event.toolName === "edit" && literalPaths), literalPaths); }
			catch { return { block: true, reason: "Obsidian cannot safely resolve this file-tool path" }; }
		}
		const eventVault = knownVault;
		if (eventVault) rememberVault(owner, eventVault);
		const readPath = typeof inputPath === "string" && eventVault
			? canonicalReadPath(inputPath, ctx.cwd)
			: null;
		const isNavigationRead = Boolean(isRead && readPath && eventVault && isNavigationPath(readPath, eventVault));
		let pendingId: string | undefined;
		let candidate: string | null = null;
		if (isNavigationRead && eventVault) {
			if (!owner) return { block: true, reason: "Obsidian reader session identity is unavailable; refusing to reconcile writer captures" };
			// Let concurrently dispatched nested tool hooks register pending writes.
			await new Promise<void>((resolve) => setTimeout(resolve, 0));
			if ([...pendingWikiWrites.values()].some((entry) => entry.vault === eventVault)) {
				return { block: true, reason: "wiki tool write is still in flight; retry navigation after its writer settles" };
			}
			const finalized = await runHook("finalize", ctx.cwd, ["--owner", owner], eventVault);
			if (finalized.error || (finalized.output !== "synced" && finalized.output !== "clean")) {
				const reason = finalized.error ?? `Unexpected finalization result: ${finalized.output}`;
				pendingSyncFailures.set(eventVault, reason);
				return { block: true, reason };
			}
			pendingSyncFailures.delete(eventVault);
			touchedByVault.delete(eventVault);
			const diagnosticKey = ownerVaultKey(owner, eventVault);
			pendingModelDiagnostics.delete(diagnosticKey);
			diagnosticContinuations.delete(diagnosticKey);
			if (finalized.retrievalPending) reportRetrievalPending(ctx, diagnosticKey);
		}
		if (isWrite && eventVault) {
			candidate = wikiWriteCandidate(inputPath, ctx.cwd);
			if (candidate) {
				if (!owner || typeof event.toolCallId !== "string" || !event.toolCallId) {
					return { block: true, reason: "Obsidian writer session/tool identity is unavailable; refusing an untracked wiki write" };
				}
				pendingId = pendingKey(owner, event.toolCallId);
				pendingWikiWrites.set(pendingId, { owner, toolId: event.toolCallId, vault: eventVault, path: candidate });
				// Pi prepares all calls before executing a parallel batch. Never wait
				// here for another call's result; lifecycle hooks lock their own state.
			}
		}
		await refreshConfig();
		if (configError && isWrite && eventVault && await selectedConfigRepairTarget(inputPath, ctx.cwd)) return;
		if (pendingId && eventVault !== knownVault) {
			pendingWikiWrites.delete(pendingId);
			return { block: true, reason: "Obsidian vault boundary changed during write; retry after revalidation" };
		}
		if (!isWrite) return;
		if (vaultUnknown && await unknownVaultRefuses(inputPath, ctx.cwd)) {
			if (pendingId) pendingWikiWrites.delete(pendingId);
			return { block: true, reason: `Obsidian configuration needs repair: ${configError}` };
		}
		if (!knownVault) return;
		const rawPath = inputPath;
		if (typeof rawPath !== "string" || !rawPath) {
			if (pendingId) pendingWikiWrites.delete(pendingId);
			return { block: true, reason: "obsidian write path is missing" };
		}
		if (configError) {
			const target = canonicalPotentialPath(path.resolve(ctx.cwd, rawPath));
			if (target.startsWith(path.join(knownVault, "wiki") + path.sep)
				&& !(await selectedConfigRepairTarget(rawPath, ctx.cwd))) {
				if (pendingId) pendingWikiWrites.delete(pendingId);
				return { block: true, reason: `Obsidian configuration needs repair: ${configError}` };
			}
		}
		// Refuse likely secrets before any bytes change. This is separate from the
		// guard feature: pages and ledger JSON under wiki/ are scanned either way.
		// Only destinations that may be under wiki/ spawn the hook (it decides membership);
		// mayBeWikiTarget compares filesystem identity, never name strings.
		if (!configError && (!eventVault || mayBeWikiTarget(eventVault, path.resolve(ctx.cwd, rawPath)))) {
			const scanned = await runHook("secret-check", ctx.cwd, [rawPath], eventVault, JSON.stringify(event.input));
			if (scanned.error) {
				if (pendingId) pendingWikiWrites.delete(pendingId);
				return { block: true, reason: scanned.error };
			}
		}
		if (!configError && config.features?.guard === false) {
			if (candidate) {
				const captured = await runHook("prewrite-capture", ctx.cwd, [rawPath, "--owner", owner, "--tool", event.toolCallId], eventVault);
				if (captured.error) {
					pendingWikiWrites.delete(pendingId!);
					return { block: true, reason: captured.error };
				}
			}
			return;
		}
		const result = await runHook("guard", ctx.cwd, [rawPath]);
		if (result.error) {
			if (pendingId) pendingWikiWrites.delete(pendingId);
			return { block: true, reason: result.error };
		}
		if (candidate) {
			const captured = await runHook("prewrite-capture", ctx.cwd, [rawPath, "--owner", owner, "--tool", event.toolCallId], eventVault);
			if (captured.error) {
				if (pendingId) pendingWikiWrites.delete(pendingId);
				return { block: true, reason: captured.error };
			}
		}
	});

	pi.on("tool_result", async (event, ctx) => {
		const bashWarning = bashWarnings.get(event.toolCallId);
		if (bashWarning !== undefined) {
			bashWarnings.delete(event.toolCallId);
			return { content: [...(event.content ?? []), { type: "text", text: `\n\n${bashWarning}` }] };
		}
		const currentOwner = sessionIdentity(ctx);
		const captured = [...pendingWikiWrites.entries()].filter(([, entry]) => entry.toolId === event.toolCallId);
		const pendingId = captured.length === 1 ? captured[0][0] : pendingKey(currentOwner, event.toolCallId);
		const pending = pendingWikiWrites.get(pendingId);
		const eventVault = pending?.vault ?? knownVault;
		if (event.isError && !pending) return;
		// A delivered result is terminal, even when the tool reports failure. Run
		// it through postwrite with its captured identity so partial bytes are
		// validated and unchanged failures settle as no-ops.
		if ((event.toolName !== "write" && event.toolName !== "edit") || !eventVault) {
			if (pending) pendingWikiWrites.delete(pendingId);
			return;
		}
		const touchedPath = pending?.path ?? touchedWikiPath(typeof event.input.path === "string" ? toolPath(event.input.path, ctx.cwd, event.toolName === "edit" && literalPaths, literalPaths) : event.input.path, ctx.cwd) ?? null;
		if (!touchedPath) {
			if (pending) pendingWikiWrites.delete(pendingId);
			return;
		}
		const touched = touchedByVault.get(eventVault) ?? new Set<string>();
		touched.add(touchedPath);
		touchedByVault.set(eventVault, touched);
		await refreshConfig();
		if (configError) {
			const reason = configError ?? "vault boundary changed";
			pendingSyncFailures.set(eventVault, reason);
			pendingModelDiagnostics.set(ownerVaultKey(pending?.owner ?? currentOwner, eventVault), `Post-write synchronization is blocked for ${touchedPath}; bytes were retained: ${reason}`);
			ctx.ui.notify(`obsidian post-write sync failed; path retained for retry: ${reason}`, "warning");
			return { isError: true, content: [...(event.content ?? []), { type: "text", text: `\n\nObsidian could not validate/finalize ${touchedPath} because its configuration needs repair. The written bytes were retained; do not assume successful finalization. Details: ${reason}` }] };
		}
		try {
			const queueKey = JSON.stringify([pending?.owner ?? currentOwner, eventVault]);
			const queue = postwriteQueues.get(queueKey) ?? Promise.resolve();
			const queued = queue.then(() => {
				return touched.size > 0
					? runHook("postwrite", ctx.cwd, [touchedPath, "--owner", pending?.owner ?? currentOwner, "--tool", pending?.toolId ?? event.toolCallId], eventVault)
					: { output: "clean" };
			});
			postwriteQueues.set(queueKey, queued.then(() => undefined, () => undefined));
			const result = await queued;
			if (result.error || (result.output !== "pending" && result.output !== "clean")) {
				const reason = result.error ?? `Unexpected post-write result: ${result.output}`;
				pendingSyncFailures.set(eventVault, reason);
				pendingModelDiagnostics.set(ownerVaultKey(pending?.owner ?? currentOwner, eventVault), `Post-write validation/sync failed for ${touchedPath}; bytes were retained for repair: ${reason}`);
				ctx.ui.notify(`obsidian post-write validation/sync failed; path retained for retry: ${reason}`, "warning");
				return { isError: true, content: [...(event.content ?? []), { type: "text", text: `\n\nObsidian wiki validation/finalization failed for ${touchedPath}. The written bytes were retained and were not successfully finalized. Repair the page and retry; do not assume it is published in navigation. Details: ${reason}` }] };
			} else {
				pendingSyncFailures.delete(eventVault);
			}
		} finally {
			if (pending) pendingWikiWrites.delete(pendingId);
		}
	});

	pi.on("turn_end", async (_event, ctx) => {
		const owner = sessionIdentity(ctx);
		if (!owner) {
			ctx.ui.notify("obsidian wiki finalization skipped because the writer session identity is unavailable", "warning");
			return;
		}
		await Promise.all([...postwriteQueues.entries()]
			.filter(([key]) => key.startsWith(sessionQueuePrefix(owner)))
			.map(([, queue]) => queue));
		await refreshConfig();
		if (configError || !knownVault) return;
		if ([...pendingWikiWrites.values()].some((entry) => entry.owner === owner && entry.vault === knownVault)) {
			ctx.ui.notify("obsidian turn ended with an unsettled wiki tool capture; dependent navigation remains blocked until agent-end recovery", "warning");
			return;
		}
		const touched = touchedByVault.get(knownVault);
		if (!touched || touched.size === 0) return;
		const pending = [...touched];
		const result = await runHook("finalize", ctx.cwd, ["--owner", owner], knownVault);
		if (result.error) {
			pendingModelDiagnostics.set(ownerVaultKey(owner, knownVault), `Wiki finalization failed; touched paths were retained: ${result.error}`);
			ctx.ui.notify(`obsidian wiki finalization failed; touched paths retained: ${result.error}`, "warning");
			return;
		}
		if (result.output !== "synced" && result.output !== "clean") {
			const reason = `Unexpected finalization result: ${result.output}`;
			pendingModelDiagnostics.set(ownerVaultKey(owner, knownVault), `Wiki finalization failed; touched paths were retained: ${reason}`);
			ctx.ui.notify("obsidian did not settle touched paths; changes retained", "warning");
			return;
		}
		pendingSyncFailures.delete(knownVault);
		const diagnosticKey = ownerVaultKey(owner, knownVault);
		pendingModelDiagnostics.delete(diagnosticKey);
		diagnosticContinuations.delete(diagnosticKey);
		if (result.retrievalPending) reportRetrievalPending(ctx, diagnosticKey);
		startSemanticRefresh(knownVault);
		for (const touchedPath of pending) touched.delete(touchedPath);
		if (touched.size === 0) touchedByVault.delete(knownVault);
	});

	pi.on("agent_before_settle", (event, ctx) => {
		const owner = sessionIdentity(ctx);
		if (!owner) return;
		const vault = knownVault;
		if (!vault) return;
		const key = ownerVaultKey(owner, vault);
		const diagnostic = pendingModelDiagnostics.get(key);
		const outOfBand = outOfBandNotices.get(key);
		outOfBandNotices.delete(key);
		if (!diagnostic && !outOfBand) return;
		const shouldContinue = Boolean(outOfBand) || (diagnostic !== undefined && !diagnosticContinuations.has(key));
		if (diagnostic) diagnosticContinuations.add(key);
		return {
			entries: [...event.entries,
				...(outOfBand ? [{ type: "custom_message", customType: "obsidian-out-of-band", content: `Action required: ${outOfBand}`, display: false }] : []),
				...(diagnostic ? [{
					type: "custom_message",
					customType: "obsidian-finalization-diagnostic",
					content: `Action required before considering wiki work complete: ${diagnostic}. Inspect/repair the retained page when needed, or explain the unresolved retrieval degradation. Report content publication and retrieval freshness separately.`,
					display: false,
				}] : [])],
			...(shouldContinue ? { continue: true } : {}),
		};
	});

	pi.on("agent_end", async (_event, ctx) => {
		const owner = sessionIdentity(ctx);
		if (!owner) return;
		// Unlike tool_call or an abort signal, agent_end runs after all tool
		// executions/results have settled, so missing callbacks are recoverable.
		await Promise.all([...postwriteQueues.entries()]
			.filter(([key]) => key.startsWith(sessionQueuePrefix(owner)))
			.map(([, queue]) => queue));
		const vaults = new Set<string>();
		for (const [key, entry] of pendingWikiWrites) {
			if (entry.owner === owner) {
				vaults.add(entry.vault);
				pendingWikiWrites.delete(key);
			}
		}
		// A profile may have moved since these writes: runHook needs the vault it selects now to tell them apart.
		if (profileName !== undefined) await refreshConfig();
		for (const vault of vaults) {
			const result = await runHook("finalize", ctx.cwd, ["--recover-owner", owner], vault);
			if (result.error || (result.output !== "synced" && result.output !== "clean")) {
				const reason = result.error ?? `Unexpected recovery result: ${result.output}`;
				pendingSyncFailures.set(vault, reason);
				pendingModelDiagnostics.set(ownerVaultKey(owner, vault), `Agent-end recovery failed; captured changes were retained: ${reason}`);
				ctx.ui.notify(`obsidian agent-end recovery failed; changes retained: ${reason}`, "warning");
			} else {
				pendingSyncFailures.delete(vault);
				const diagnosticKey = ownerVaultKey(owner, vault);
				pendingModelDiagnostics.delete(diagnosticKey);
				diagnosticContinuations.delete(diagnosticKey);
				if (result.retrievalPending) reportRetrievalPending(ctx, diagnosticKey);
				touchedByVault.delete(vault);
				startSemanticRefresh(vault);
			}
		}
		// Pages a shell command changed during this run (a snapshot exists only if the run used bash): one locked
		// finalize publishes them with any captured pages, then the snapshot is gone. Edits made between
		// sessions (Obsidian, Git sync) are never logged here.
		await refreshConfig();
		if (configError || !knownVault || !fs.existsSync(snapshotPath(knownVault, owner))) return;
		const detected = await runHook("detect", ctx.cwd, ["--owner", owner], knownVault);
		const key = ownerVaultKey(owner, knownVault);
		let report: { status?: string; summary?: string | null; modelNotice?: string | null } = {};
		try { report = detected.error ? {} : JSON.parse(detected.output); } catch { /* unreadable result: reported below */ }
		if (detected.error || (report.status !== "synced" && report.status !== "clean" && report.status !== "synced-retrieval-pending")) {
			const reason = detected.error ?? `Unexpected detection result: ${detected.output}`;
			pendingSyncFailures.set(knownVault, reason);
			pendingModelDiagnostics.set(key, `Agent-end detection of shell-written wiki changes failed; changes were retained: ${reason}`);
			ctx.ui.notify(`obsidian agent-end detection failed; changes retained: ${reason}`, "warning");
			return;
		}
		pendingSyncFailures.delete(knownVault);
		pendingModelDiagnostics.delete(key);
		diagnosticContinuations.delete(key);
		touchedByVault.delete(knownVault);
		if (report.summary) {
			ctx.ui.notify(report.summary, report.modelNotice ? "warning" : "info");
			if (report.status === "synced-retrieval-pending") pendingModelDiagnostics.set(key, "Wiki content/navigation/log were published, but BM25 refresh remains pending. A durable retrieval-only retry is retained; do not claim search freshness.");
		} else if (report.status === "synced-retrieval-pending") reportRetrievalPending(ctx, key);
		if (report.modelNotice) outOfBandNotices.set(key, report.modelNotice);
		startSemanticRefresh(knownVault);
	});

	pi.on("session_shutdown", async (_event, ctx) => {
		const owner = sessionIdentity(ctx);
		if (!owner) {
			ctx.ui.notify("obsidian shutdown recovery skipped because the writer session identity is unavailable", "warning");
			return;
		}
		// Pi emits shutdown after abort/idle settlement; wait for postwrite
		// callback queues, then recover only this session's captures that lack a result.
		await Promise.all([...postwriteQueues.entries()]
			.filter(([key]) => key.startsWith(sessionQueuePrefix(owner)))
			.map(([, queue]) => queue));
		for (const [key, entry] of pendingWikiWrites) {
			if (entry.owner === owner) {
				pendingWikiWrites.delete(key);
			}
		}
		await refreshConfig();
		const vaults = ownedVaultsBySession.get(owner) ?? new Set(knownVault ? [knownVault] : []);
		for (const vault of vaults) {
			const unsettled = touchedByVault.get(vault)?.size ?? 0;
			if (unsettled > 0) {
				ctx.ui.notify(`obsidian shutdown with ${unsettled} unsettled touched path(s)`, "warning");
			}
			const result = await runHook("stop", ctx.cwd, ["--recover-owner", owner], vault);
			if (result.retrievalPending) reportRetrievalPending(ctx, ownerVaultKey(owner, vault));
			if (result.error) ctx.ui.notify(`obsidian convergence check failed: ${result.error}`, "warning");
		}
		ownedVaultsBySession.delete(owner);
	});
}
