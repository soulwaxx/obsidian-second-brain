// The Pi Roam plugin (docs/roam.md): one worker facet per session. It adapts Roam's harness hooks to the hook protocol
// that Claude Code uses (hooks/hooks.json, hooks/wiki-session.sh), so guard, secret check, capture, validation,
// finalize and recall stay in one place. It holds no wiki logic of its own.
//
// Everything runs on the machine of the Roam server, where the vault is. File hooks therefore apply only while the
// conversation works on that machine. One that works on another machine gets the read tools and is told that it cannot
// write to the wiki; its file tools are neither checked nor blocked.
import { spawn } from "node:child_process";
import { createHash } from "node:crypto";
import { existsSync, readFileSync, statSync } from "node:fs";
import os from "node:os";
import path from "node:path";
import { pluginFile } from "@earendil-works/chord/plugins";
import { type Context, contribute, defineFacet } from "@earendil-works/pi-roam/v1";
import {
	type ConversationId,
	defineExtension,
	defineTool,
	type ExecutionEnv,
	GenerationTask,
	hook,
	NodeExecutionEnv,
	ToolTask,
	type UserMessage,
	WorkerRuntime,
} from "@earendil-works/pi-roam/v1/worker";
import { conversationKey } from "@earendil-works/pi-roam/v1/harness";
import { HarnessPlugins, SessionHarness } from "@earendil-works/pi-roam/v1/worker/harness";
import surface from "../scripts/wiki-tools.json" with { type: "json" };
import { roamPlugin } from "./plugin.ts";

const HOOK = pluginFile("hooks/wiki-session.sh");
const LAUNCHER = pluginFile("scripts/obsidian-second-brain.mjs");
const SKILLS = ["wiki", "wiki-query", "wiki-save", "wiki-ingest", "wiki-research", "wiki-health"];
const MAX_OUTPUT = 1024 * 1024;
// Seconds, as in hooks/hooks.json.
const TIMEOUTS = { start: 10, recall: 5, prewrite: 10, "finalize-read": 30, "bash-pre": 10, postwrite: 15, stop: 60 };
type HookName = keyof typeof TIMEOUTS;
type Json = Record<string, unknown>;

/**
 * A path from the server's environment as one absolute path, so that the programs started here, which run in other
 * directories, mean the same file; "" when blank.
 */
function selectedPath(value: string | undefined): string {
	const text = value?.trim() ?? "";
	if (!text) return "";
	return path.resolve(text === "~" || text.startsWith("~/") ? os.homedir() + text.slice(1) : text);
}

/** The selected profile; blank is unset. The hook and the launcher apply the rule of scripts/config_contract.py. */
const profileName = () => (process.env.OBSIDIAN_AGENT_PROFILE?.trim() ? process.env.OBSIDIAN_AGENT_PROFILE : undefined);

/** The config file whose changes matter here; a value that is not a profile name names no file. */
function configFile(): string {
	const directory = path.join(os.homedir(), ".config/obsidian-second-brain");
	const profile = profileName();
	if (profile === undefined) return selectedPath(process.env.OBSIDIAN_AGENT_CONFIG) || path.join(directory, "properties.json");
	if (!/^[a-z0-9][a-z0-9_-]{0,63}$/.test(profile)) return os.devNull;
	return path.join(directory, profile === "default" ? "properties.json" : `profiles/${profile}.json`);
}

/**
 * Run a program with `input` on stdin, bounded in time and output; its process group ends with it. `grace` is for the
 * launcher of the read tools: it runs Python in another process group, which it can end after SIGTERM, not SIGKILL.
 */
function run(command: string, args: string[], input: string, seconds: number, cwd: string, signal?: AbortSignal, grace = false) {
	return new Promise<{ output: string; error?: string }>((resolve) => {
		let output = "";
		let errors = "";
		let failure = "";
		const child = spawn(command, args, {
			cwd,
			detached: true,
			stdio: ["pipe", "pipe", "pipe"],
			env: {
				...process.env,
				PYTHONDONTWRITEBYTECODE: "1",
				// With a profile, only the user's own value: the rule refuses one that names another file.
				OBSIDIAN_AGENT_CONFIG: profileName() === undefined ? configFile() : selectedPath(process.env.OBSIDIAN_AGENT_CONFIG),
				OBSIDIAN_VAULT_PATH: selectedPath(process.env.OBSIDIAN_VAULT_PATH),
			},
		});
		let escalation: NodeJS.Timeout | undefined;
		const end = (name: NodeJS.Signals) => {
			try {
				if (child.pid) process.kill(-child.pid, name);
			} catch {
				// already exited
			}
		};
		const stop = (reason: string) => {
			failure ||= reason;
			if (!grace) return end("SIGKILL");
			if (escalation) return;
			end("SIGTERM");
			escalation = setTimeout(() => end("SIGKILL"), 1500); // as long as extensions/wiki.ts waits
		};
		const cancel = () => stop("cancelled");
		const timer = setTimeout(() => stop(`timed out after ${seconds} seconds`), seconds * 1000);
		if (signal?.aborted) cancel();
		signal?.addEventListener("abort", cancel, { once: true });
		child.stdout.setEncoding("utf8").on("data", (chunk: string) => {
			if (escalation) return; // what a stopped launcher still writes is no result
			output += chunk;
			if (output.length > MAX_OUTPUT) stop("too much output");
		});
		child.stderr.setEncoding("utf8").on("data", (chunk: string) => {
			if (errors.length < 8192) errors += chunk;
		});
		child.stdin.on("error", () => {});
		child.on("error", (error) => {
			failure ||= error.message;
		});
		child.on("close", (code) => {
			clearTimeout(timer);
			if (escalation) {
				clearTimeout(escalation);
				end("SIGKILL"); // whatever of its group outlived it
			}
			signal?.removeEventListener("abort", cancel);
			if (!failure && code !== 0) failure = errors.trim() || output.trim() || `exit code ${code}`;
			resolve(failure ? { output, error: failure } : { output });
		});
		child.stdin.end(input);
	});
}

/** One lifecycle hook with the event Claude Code would send; its JSON answer, or its text. */
async function lifecycle(name: HookName, event: Json, cwd = os.homedir()) {
	const args = name === "start" ? [HOOK, name, "--hook-input"] : [HOOK, name];
	const { output, error } = await run("bash", args, JSON.stringify(event), TIMEOUTS[name], existsSync(cwd) ? cwd : os.homedir());
	let answer: Json = {};
	try {
		const parsed: unknown = JSON.parse(output);
		if (parsed && typeof parsed === "object") answer = parsed as Json;
	} catch {
		// Status words such as "synced" are no JSON.
	}
	return { output: output.trim(), error, answer, specific: (answer.hookSpecificOutput ?? {}) as Json };
}

/** Changes when the selected configuration does; undefined while nothing is configured, which turns the hooks off. */
function configStamp(): string | undefined {
	const override = process.env.OBSIDIAN_VAULT_PATH?.trim() ?? "";
	try {
		const { mtimeMs, size } = statSync(configFile());
		return `${override}:${mtimeMs}:${size}`;
	} catch (error) {
		// Only an absent file is "not configured": the hook judges one that cannot be reached.
		const { code } = error as NodeJS.ErrnoException;
		// A selected profile is configured even without its file: the hook refuses writes until it exists.
		return code === "ENOENT" && profileName() === undefined ? override || undefined : `${override}:${code}`;
	}
}

/** The server's machine, also when Roam reaches it through its own daemon as a remote one (`node:local`). */
const isLocal = (env: ExecutionEnv | undefined) => env instanceof NodeExecutionEnv || env?.id === "node:local";

/** The skills as Pi lists them. Roam has no list for skills that a plugin brings. */
function skillsText(): string {
	const escape = (text: string) => text.replaceAll("&", "&amp;").replaceAll("<", "&lt;").replaceAll(">", "&gt;");
	const entries = SKILLS.map((name) => {
		const file = pluginFile(`skills/${name}/SKILL.md`);
		const head = readFileSync(file, "utf8").split("\n---")[0];
		const description = /^description:\s*[|>]?-?\s*([\s\S]*?)(?=\n\S|$(?![\s\S]))/m.exec(head)?.[1].replace(/\s+/g, " ").trim();
		return `<skill><name>${name}</name><description>${escape(description ?? "")}</description><location>${escape(file)}</location></skill>`;
	});
	return `Wiki skills. Read a skill's file with the read tool when the task matches its description.\n${entries.join("\n")}`;
}

const TOOLS_HINT =
	"Wiki read tools, from a codemode script: tools.wiki_search, tools.wiki_catalog, tools.wiki_outline, tools.wiki_read, tools.wiki_doctor.";
const REMOTE =
	`An Obsidian wiki is available for reading. ${TOOLS_HINT} The vault is on the machine of the Pi Roam server and this conversation works on another machine, so it cannot write to the wiki: say so when asked to.`;

/** The five read tools, through the same bounded bridge as Pi and the MCP server. */
const tools = surface.tools
	.filter((tool) => tool.group === "read")
	.map((tool) =>
		defineTool({
			name: tool.name,
			description: tool.description,
			parameters: tool.inputSchema,
			structuredOutputSchema: { type: "object" },
			replay: "safe",
			execute: async (args, _api, context) => {
				const { output, error } = await run(
					process.execPath,
					[LAUNCHER, "--pi-tool", tool.operation, JSON.stringify(args)],
					"",
					32,
					os.homedir(),
					context.abortSignal,
					true,
				);
				let result: Json;
				try {
					result = JSON.parse(output) as Json;
				} catch {
					result = { operation: tool.operation, ok: false, code: "process-failed", message: error ?? "The wiki tool gave no result" };
				}
				return { output: [{ type: "text", text: JSON.stringify(result) }], structuredOutput: result as never, isError: result.ok !== true };
			},
		}),
	);

export default defineFacet((host) => {
	contribute(host, roamPlugin.id("agent"), (part) => {
		const session = part.registry(WorkerRuntime).value.session;
		const harness = part.registry(SessionHarness);
		/** Where a conversation works now; undefined when that is not known. */
		const envOf: EnvOf = async (id, context) => {
			const open = harness.value;
			const location = await open?.location(conversationKey(id), context); // its own, or its owner's for a subagent
			return location && (await open?.env(location, context));
		};
		part.contribute(HarnessPlugins, [wiki(session, envOf)]);
	});
});

type EnvOf = (id: ConversationId, context: Context) => Promise<ExecutionEnv | undefined>;

/** What one conversation holds between hooks. A restarted worker starts empty; pending pages are on disk. */
type Conversation = {
	started?: { stamp: string; text: string };
	/** Whether a run is under way whose pages are not settled yet; undefined until this worker has seen a run. */
	running?: boolean;
	/** The last user message seen, and the recall given for each message, so earlier requests keep the same text. */
	prompt?: string;
	recalls: Map<string, string>;
	/** Calls whose write passed the checks and waits for its result, with the path that was checked. */
	writes: Map<string, string>;
	warnings: Map<string, string>;
	/** What the agent was told when its run went on after a failed finalize: once per prompt, and no prompt itself. */
	continued?: string;
};

function wiki(session: string, envOf: EnvOf) {
	const conversations = new Map<string, Conversation>();
	const of = (id: ConversationId) => {
		const key = String(id);
		let found = conversations.get(key);
		if (!found) {
			found = { recalls: new Map(), writes: new Map(), warnings: new Map() };
			conversations.set(key, found);
		}
		return found;
	};
	// Each conversation owns its captures, so a subagent never settles another agent's pages.
	const sessionId = (id: ConversationId) => `roam-${session}-${String(id)}`;

	async function locator(id: ConversationId): Promise<string | undefined> {
		const stamp = configStamp();
		if (stamp === undefined) return undefined;
		const conversation = of(id);
		if (conversation.started?.stamp !== stamp) {
			// `compact`: a worker can restart in the middle of a run, whose page snapshot must survive. A new prompt
			// drops a snapshot that an interrupted run left behind.
			const { output, error } = await lifecycle("start", { session_id: sessionId(id), source: "compact" });
			if (error && !output) return `The Obsidian wiki is not available: ${error}`; // tried again at the next request
			conversation.started = { stamp, text: output };
		}
		return conversation.started.text || undefined;
	}

	/** Finalize the pages of a run. The text to continue with when the agent still has to act. */
	async function settle(id: ConversationId): Promise<string | undefined> {
		const conversation = of(id);
		conversation.running = false;
		conversation.writes.clear();
		conversation.warnings.clear();
		if (configStamp() === undefined) return undefined;
		const { error, answer, specific } = await lifecycle("stop", {
			session_id: sessionId(id),
			hook_event_name: "Stop",
			stop_hook_active: conversation.continued !== undefined,
		});
		if (typeof answer.systemMessage === "string") console.warn(`obsidian wiki: ${answer.systemMessage}`);
		if (error) return `Obsidian wiki finalization failed: ${error}. Pending wiki changes are kept; tell the user.`;
		if (answer.decision === "block") return String(answer.reason);
		return typeof specific.additionalContext === "string" ? specific.additionalContext : undefined;
	}

	return defineExtension({
		name: roamPlugin.id("wiki"),
		tools,
		sections: [
			{
				key: "obsidian_wiki",
				render: async ({ conversationId, env, shown }) => {
					if (configStamp() === undefined) return undefined;
					if (env === undefined) return shown.obsidian_wiki; // its machine is still loading
					if (!isLocal(env)) return REMOTE;
					const text = await locator(conversationId);
					return text && `${text}\n${TOOLS_HINT}\n\n${skillsText()}`;
				},
			},
		],
		hooks: [
			hook(GenerationTask, {
				beforeRequest: async ({ messages }, api) => {
					if (configStamp() === undefined) return undefined;
					const conversation = of(api.conversationId);
					const starts = !conversation.running;
					conversation.running = true;
					const last = messages.findLast((message) => message.role === "user");
					if (last === undefined) return undefined;
					const textsOf = ({ content }: UserMessage) => (typeof content === "string" ? [content] : content.flatMap((part) => (part.type === "text" ? [part.text] : [])));
					// Messages placed together have one timestamp, so their text is part of what tells them apart.
					const keyOf = (message: UserMessage) => createHash("sha256").update(JSON.stringify([message.timestamp, textsOf(message)])).digest("hex");
					const texts = textsOf(last);
					if (conversation.prompt !== keyOf(last) && (conversation.continued === undefined || !texts.includes(conversation.continued))) {
						conversation.prompt = keyOf(last);
						conversation.continued = undefined;
						// Roam puts who sent a message first, then the chat before it, if any, then what was said.
						const said = /^\s*<sender\b/.test(texts[0] ?? "") ? texts.slice(1) : texts;
						const prompt = (said.length > 1 && /^\s*<chat\b/.test(said[0]) ? said.slice(1) : said).join("\n");
						// With a session ID the hook also drops the page snapshot of an interrupted run. A message sent while the
						// agent works belongs to the run under way, whose snapshot must stay.
						const { specific } = await lifecycle("recall", { prompt, ...(starts ? { session_id: sessionId(api.conversationId) } : {}) });
						if (typeof specific.additionalContext === "string") conversation.recalls.set(keyOf(last), specific.additionalContext);
						if (conversation.recalls.size > 50) conversation.recalls.delete(conversation.recalls.keys().next().value!);
					}
					if (conversation.recalls.size === 0) return undefined;
					return {
						messages: messages.map((message) => {
							const recall = message.role === "user" ? conversation.recalls.get(keyOf(message)) : undefined;
							if (recall === undefined || message.role !== "user") return message;
							const content = typeof message.content === "string" ? [{ type: "text" as const, text: message.content }] : message.content;
							return { ...message, content: [...content, { type: "text" as const, text: recall }] };
						}),
					};
				},
				onYield: async (_answer, api) => {
					const conversation = of(api.conversationId);
					const text = await settle(api.conversationId);
					if (text === undefined || conversation.continued !== undefined) return undefined;
					conversation.continued = text;
					return { kind: "continue", continue: text };
				},
				// Some runs end without `onYield`: a failed or stopped one, a subagent that ends with its `reply` tool, or one
				// whose `onYield` another plugin answered first. Nobody is left to repair a page then.
				onRunEnd: async (_end, api) => {
					if (of(api.conversationId).running === false) return; // settled in `onYield`
					const problem = await settle(api.conversationId);
					if (problem !== undefined) console.warn(`obsidian wiki: ${problem}`);
				},
			}),
			hook(ToolTask, {
				beforeTool: async (call, api, context) => {
					if (!["write", "edit", "read", "bash"].includes(call.name) || configStamp() === undefined) return undefined;
					const writes = call.name === "write" || call.name === "edit";
					const env = await envOf(api.conversationId, context);
					// Never let a write pass because the machine is unknown.
					if (env === undefined) return writes ? { block: "The Obsidian wiki checks could not tell which machine this is." } : undefined;
					if (!isLocal(env)) return undefined;
					const conversation = of(api.conversationId);
					const event = { session_id: sessionId(api.conversationId), tool_use_id: call.id, cwd: env.cwd };
					if (call.name === "bash") {
						const { specific } = await lifecycle("bash-pre", { ...event, tool_name: "Bash", tool_input: { command: call.arguments.command } }, env.cwd);
						if (typeof specific.additionalContext === "string") conversation.warnings.set(call.id, specific.additionalContext);
						return undefined;
					}
					if (typeof call.arguments.path !== "string") return undefined; // the tool refuses it
					const target = await resolved(env, call.arguments.path, !writes || call.name === "edit", context);
					if (target === undefined) return { block: "The Obsidian wiki checks could not resolve this path." };
					if (call.name === "read") {
						if (path.basename(target).toLowerCase() !== "index.md") return undefined;
						const { error, specific } = await lifecycle("finalize-read", { ...event, tool_name: "Read", tool_input: { file_path: target } }, env.cwd);
						if (error) return { block: `Wiki navigation could not be checked: ${error}` };
						return denied(specific);
					}
					const { error, specific } = await lifecycle("prewrite", writeEvent(event, call, target), env.cwd);
					if (error) return { block: `The Obsidian wiki checks could not run, so nothing was written: ${error}` };
					const refusal = denied(specific);
					if (refusal) return refusal;
					conversation.writes.set(call.id, target);
					// The tool must open exactly the file that was checked, whatever other spellings it would try. Without such a
					// file `edit` fails on the path as given.
					return call.name === "write" || existsSync(target) ? { arguments: { ...call.arguments, path: target } } : undefined;
				},
				afterTool: async (call, result, api, context) => {
					const conversation = of(api.conversationId);
					const warning = conversation.warnings.get(call.id);
					if (warning !== undefined) {
						conversation.warnings.delete(call.id);
						return { ...result, output: [...(result.output ?? []), { type: "text", text: warning }] };
					}
					const target = conversation.writes.get(call.id);
					if (target === undefined) return undefined;
					conversation.writes.delete(call.id);
					const event = { session_id: sessionId(api.conversationId), tool_use_id: call.id };
					const { error, specific } = await lifecycle("postwrite", writeEvent(event, call, target));
					const problem = error ? `Obsidian wiki validation could not run: ${error}` : specific.additionalContext;
					if (typeof problem !== "string") return undefined;
					return { ...result, isError: true, output: [...(result.output ?? []), { type: "text", text: problem }] };
				},
			}),
		],
	});
}

const denied = (specific: Json) =>
	specific.permissionDecision === "deny" ? { block: String(specific.permissionDecisionReason) } : undefined;

const writeEvent = (event: Json, call: { name: string; arguments: Json }, target: string): Json => ({
	...event,
	tool_name: call.name === "write" ? "Write" : "Edit",
	tool_input: { ...call.arguments, file_path: target },
});

/**
 * The absolute path a file tool will open. `read` and `edit` also try the spellings macOS gives names that models type
 * otherwise (a narrow space before AM/PM, decomposed accents, a curly apostrophe), so the same ones are tried here.
 */
async function resolved(env: ExecutionEnv, given: string, existing: boolean, context: Context): Promise<string | undefined> {
	const absolute = async (spelling: string) => {
		const result = await env.absolutePath(spelling, context);
		return result.ok ? result.value : undefined;
	};
	const written = await absolute(given);
	if (!existing || written === undefined || existsSync(written)) return written;
	const base = given.startsWith("file://") ? written : given; // the tools vary the decoded path of a URL
	const forms = (name: string) => {
		const decomposed = name.normalize("NFD");
		return [name, name.replace(/ (AM|PM)\./gi, "\u202F$1."), decomposed, name.replace(/'/g, "\u2019"), decomposed.replace(/'/g, "\u2019")];
	};
	for (const spelling of new Set([...forms(base), ...forms(base.replace(/[\u00A0\u2000-\u200A\u202F\u205F\u3000]/g, " "))])) {
		const candidate = await absolute(spelling);
		if (candidate !== undefined && existsSync(candidate)) return candidate;
	}
	return written;
}
