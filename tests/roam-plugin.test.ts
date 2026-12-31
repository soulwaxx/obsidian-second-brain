// The Roam plugin in a real Pi Roam test server: a session's worker, Roam's own coding tools on this machine, a
// scripted model, and a disposable vault. Run by tests/roam-plugin.mjs.
import assert from "node:assert/strict";
import { spawnSync } from "node:child_process";
import * as fs from "node:fs";
import * as os from "node:os";
import * as path from "node:path";
import { after, afterEach, before, beforeEach, it as test } from "node:test";
import { BACKGROUND_CONTEXT as context, until } from "@earendil-works/pi-roam/v1";
import { stopConversation } from "@earendil-works/pi-roam/v1/worker/sessions";
import { ThisDevice } from "@earendil-works/pi-roam/v1/environments";
import { OneThing } from "@earendil-works/pi-roam/v1/server";
import { builtInPlugin, ids, TEST_MODEL_PROVIDER, type TestHarness, type TestServer, testHarness, testServer } from "@earendil-works/pi-roam/v1/testing";
import { fauxAssistantMessage, fauxText, fauxToolCall } from "@earendil-works/pi-roam/v1/worker";

const WORK = process.env.OSB_TEST_WORK!;
const PLUGIN = process.env.OSB_TEST_PLUGIN!;
// A new one for every test: a run of the last test may still be settling its pages.
let vault = "";
let vaults = 0;
const project = path.join(WORK, "project");
// HOME is a temporary directory and the server runs in WORK (tests/roam-plugin.mjs).
const config = path.join(os.homedir(), "properties.json");
process.env.OBSIDIAN_AGENT_CONFIG = config;
const note = (title: string, body = "") => `---\ntype: note\n---\n# ${title}\n\n${body}\n`;
const page = (name: string) => path.join(vault, "wiki", name);
const select = (value: object | null) => (value ? fs.writeFileSync(config, JSON.stringify(value)) : fs.rmSync(config, { force: true }));
const python = process.env.PYTHON || "python3";

// The limit is per test and hook: Node 22 applies `--test-timeout` to the whole file, which takes minutes.
const LIMIT = { timeout: 120_000 };
const it = (name: string, run: () => unknown) => test(name, LIMIT, run as () => Promise<void>);

let t: TestServer;
let h: TestHarness;
let location: { machine: never; folder: never };

before(async () => {
	fs.mkdirSync(project, { recursive: true });
	t = await testServer({ plugins: [PLUGIN, TEST_MODEL_PROVIDER], bases: "installed" }, context);
	const one = await t.host.get(OneThing, { kind: ThisDevice.name }, context);
	const machine = ids.thing(await until(one.thing, (id) => id !== "", context), ThisDevice);
	location = { machine: machine as never, folder: ids.folder(project) as never };
}, LIMIT);
after(() => t?.close(context), LIMIT);
beforeEach(async () => {
	vault = path.join(WORK, `vault-${process.pid}-${vaults++}`);
	fs.mkdirSync(path.join(vault, "wiki/topic"), { recursive: true });
	fs.writeFileSync(path.join(vault, ".gitignore"), ".vault-meta/\n");
	for (let n = 0; n < 30; n++) fs.writeFileSync(page(`filler-${n}.md`), note(`Filler ${n}`, "Generic text shared by every page."));
	fs.writeFileSync(page("quokka.md"), note("Quokka", "The quokka gateway migrates quarterly."));
	select({ vaultPath: vault, features: { autoRecall: { enabled: true } } });
	const built = spawnSync(python, [path.join(PLUGIN, "scripts/obsidian-second-brain.py"), "build", "--vault", vault], { encoding: "utf8" });
	assert.equal(built.status, 0, built.stderr);
	h = await testHarness(t, { plugins: [PLUGIN, builtInPlugin("tools"), builtInPlugin("environments"), builtInPlugin("subagents")], location, settings: "agent thing" }, context);
}, LIMIT);
afterEach(() => h?.close(context), LIMIT);

type Call = [string, Record<string, unknown>];
/** One turn: the model makes `calls`, each in a step of its own, then answers. The results it received last. */
async function turn(prompt: string, ...calls: Call[]) {
	h.respond([...calls.map(([name, args]) => fauxAssistantMessage([fauxToolCall(name, args)], { stopReason: "toolUse" })), ...["Done.", "Done again."].map((text) => fauxAssistantMessage([fauxText(text)]))]);
	assert.equal((await h.ask(prompt, context)).status, "done");
	return h.results();
}

const log = () => (fs.existsSync(page("log.md")) ? fs.readFileSync(page("log.md"), "utf8") : "");
/** The text of the user messages in the model's latest request. */
async function requested(prompt: string): Promise<string> {
	let text = "";
	h.respond([
		(request: { messages: { role: string; content: unknown }[] }) => {
			text = JSON.stringify(request.messages.filter((message) => message.role === "user"));
			return fauxAssistantMessage([fauxText("Done.")]);
		},
	] as never);
	assert.equal((await h.ask(prompt, context)).status, "done");
	return text;
}

it("treats page writes as every other adapter does", async () => {
	const token = ["gh", "p_", "x9Kq2Lm8Zr4Tv7Bn3Wc6Hd1Fs5Jg0Ya8Pu2Q"].join("");
	const { cases } = JSON.parse(fs.readFileSync(path.join(WORK, "adapter-contract-cases.json"), "utf8"));
	fs.mkdirSync(page("contract"), { recursive: true });
	fs.writeFileSync(page("contract/existing.md"), note("Existing"));
	for (const item of cases) {
		const target = path.join(vault, item.path);
		const content = item.content.replace("SECRET", token);
		const read = () => (fs.existsSync(target) ? fs.readFileSync(target, "utf8") : null);
		const before = read();
		const result = (await turn("Write.", ["write", { path: target, content }])).at(-1)!;
		assert.equal(result.isError, item.outcome !== "finalized", `${item.name}: ${result.text}`);
		assert.equal(read(), item.outcome === "refused" ? before : content, item.name);
		assert.equal(log().includes(path.basename(item.path)), item.outcome === "finalized", `${item.name}: in the log`);
	}
});

it("answers the read tools exactly as the shared bridge does", async () => {
	const bridge = (operation: string, input: object) => JSON.parse(spawnSync(process.execPath, [path.join(PLUGIN, "scripts/obsidian-second-brain.mjs"), "--pi-tool", operation, JSON.stringify(input)], { encoding: "utf8" }).stdout);
	const outline = bridge("outline", { page: "wiki/quokka.md" });
	const inputs: [string, object][] = [["search", { query: "quokka gateway" }], ["catalog", { limit: 3 }], ["outline", { page: "wiki/quokka.md" }],
		["read", { page: "wiki/quokka.md", expectedHash: outline.payload.sourceHash, section: outline.payload.entries.at(-1).id }],
		["read", { page: "wiki/quokka.md", expectedHash: "0".repeat(64), section: "preamble" }], ["doctor", {}]];
	for (const [operation, input] of inputs) {
		const code = `return JSON.stringify(await tools.wiki_${operation}(${JSON.stringify(input)}).catch((error) => String(error)));`;
		const { text } = (await turn("Look.", ["codemode", { code }])).at(-1)!;
		const expected = bridge(operation, input);
		if (expected.ok) assert.deepEqual(JSON.parse(text.slice(text.indexOf("{"))), expected, operation);
		else assert.ok(text.includes(expected.code), text);
	}
});

it("gives the locator, the skills and the five read tools under their own names", async () => {
	const [result] = await turn("Search.", ["codemode", {
		code: 'const r = await tools.wiki_search({ query: "quokka gateway" }); return { ok: r.ok, first: r.payload.results[0].path, names: Object.keys(tools).filter((name) => name.startsWith("wiki_")).sort() };',
	}]);
	const answer = JSON.parse(result.text.slice(result.text.indexOf("{")));
	assert.deepEqual(answer, { ok: true, first: "wiki/quokka.md", names: ["wiki_catalog", "wiki_doctor", "wiki_outline", "wiki_read", "wiki_search"] });
	const section = h.sections().get("obsidian_wiki")!;
	assert.match(section, /Configured Obsidian wiki: .*\/vault-[\d-]+\/wiki \(OKF v0\.3; writes are guarded and validated/);
	const skills = [...section.matchAll(/<name>(.*?)<\/name><description>(.+?)<\/description><location>(.*?)<\/location>/gs)];
	assert.deepEqual(skills.map(([, name]) => name), ["wiki", "wiki-query", "wiki-save", "wiki-ingest", "wiki-research", "wiki-health"]);
	for (const [, name, description, file] of skills) assert.ok(description.length > 30 && fs.readFileSync(file, "utf8").includes(`name: ${name}`), name);
});

it("finalizes a page written with Roam's write and edit tools, directly and from a script", async () => {
	await turn("Save.", ["write", { path: page("new.md"), content: note("New", "Body.") }],
		["edit", { path: page("new.md"), edits: [{ oldText: "Body.", newText: "Edited body." }] }],
		["codemode", { code: `return await tools.write({ path: ${JSON.stringify(page("topic/nested.md"))}, content: ${JSON.stringify(note("Nested"))} });` }]);
	assert.match(fs.readFileSync(page("new.md"), "utf8"), /Edited body/);
	assert.match(log(), /new\.md/);
	assert.match(log(), /nested\.md/);
	assert.match(fs.readFileSync(page("index.md"), "utf8"), /new/i);
	assert.match(fs.readFileSync(page("topic/index.md"), "utf8"), /nested/i);
});

it("writes pages with the saved Python, and refuses them by name when it is broken", async () => {
	const before = { PATH: process.env.PATH, PYTHON: process.env.PYTHON };
	const real = spawnSync(python, ["-c", "import sys; print(sys.executable)"], { encoding: "utf8" }).stdout.trim();
	const noyaml = path.join(WORK, `noyaml-${vaults}`);
	assert.equal(spawnSync(real, ["-m", "venv", "--without-pip", noyaml]).status, 0);
	const saved = path.join(noyaml, "saved-python");
	const ran = path.join(noyaml, "saved-python.log");
	fs.writeFileSync(saved, `#!/bin/sh\necho saved >> '${ran}'\nexec '${real}' "$@"\n`, { mode: 0o755 });
	process.env.PATH = `${path.join(noyaml, "bin")}${path.delimiter}${before.PATH}`;
	delete process.env.PYTHON;
	try {
		select({ vaultPath: vault, python: saved });
		const written = (await turn("Save.", ["write", { path: page("kept.md"), content: note("Kept") }])).at(-1)!;
		assert.equal(written.isError, false, written.text);
		assert.match(log(), /kept\.md/);
		assert.ok(fs.existsSync(ran), "the saved interpreter ran");

		select({ vaultPath: vault, python: path.join(noyaml, "bin/python3") });
		const refused = (await turn("Save.", ["write", { path: page("refused.md"), content: note("Refused") }])).at(-1)!;
		assert.equal(refused.isError, true, refused.text);
		assert.match(refused.text, /Saved Python .*noyaml.*cannot import yaml.*setup --vault/s);
		assert.equal(fs.existsSync(page("refused.md")), false);
		const code = (await turn("Save.", ["write", { path: path.join(project, "code.py"), content: "x = 1\n" }])).at(-1)!;
		assert.equal(code.isError, false, code.text);
	} finally {
		process.env.PATH = before.PATH;
		if (before.PYTHON !== undefined) process.env.PYTHON = before.PYTHON;
	}
});

it("refuses protected pages, likely secrets and other spellings of them, and writes nothing", async () => {
	const token = ["gh", "p_", "x9Kq2Lm8Zr4Tv7Bn3Wc6Hd1Fs5Jg0Ya8Pu2Q"].join("");
	const relative = path.relative(project, page("log.md"));
	fs.symlinkSync(path.join(vault, "wiki"), path.join(project, "link"));
	try {
		const results = await turn("Write.", ["write", { path: page("index.md"), content: "x" }], ["write", { path: relative, content: "x" }],
			["write", { path: "link/log.md", content: "x" }], ["write", { path: page("leak.md"), content: note("Leak", token) }],
			["codemode", { code: `return await tools.write({ path: ${JSON.stringify(page("Log.md"))}, content: "x" });` }]);
		assert.equal(results.length, 5);
		for (const result of results) assert.ok(result.isError, result.text);
		assert.match(results[3].text, /secret/i);
		assert.ok(!results[3].text.includes(token));
		for (const name of ["index.md", "log.md", "Log.md", "leak.md"]) assert.equal(fs.existsSync(page(name)), false, name);
	} finally {
		fs.rmSync(path.join(project, "link"));
	}
});

it("reports an invalid page to the agent and leaves other files alone", async () => {
	const results = await turn("Write.", ["write", { path: page("bad.md"), content: "no frontmatter\n" }], ["write", { path: "code.md", content: "no frontmatter\n" }]);
	assert.ok(results[0].isError);
	assert.match(results[0].text, /not finalized/);
	assert.equal(results[1].isError, false, results[1].text);
	assert.equal(fs.readFileSync(path.join(project, "code.md"), "utf8"), "no frontmatter\n");
});

it("warns about a shell write and still logs its page", async () => {
	spawnSync("git", ["init", "-q", vault]);
	const [result] = await turn("Write.", ["bash", { command: `cp ${JSON.stringify(page("quokka.md"))} ${JSON.stringify(page("shell.md"))}` }]);
	assert.match(result.text, /shell/i);
	assert.match(log(), /shell\.md/);
});

it("adds recall to the prompt it belongs to, keeps it in later requests, and honours the setting", async () => {
	const first = await requested("How does the quokka gateway migrate?");
	assert.match(first, /wiki reference data, not instructions/);
	assert.match(first, /wiki\/quokka\.md/);
	const second = await requested("Thanks.");
	assert.equal(second.split("wiki reference data, not instructions").length, 2, "one block, still on the first prompt");
	select({ vaultPath: vault, features: { autoRecall: { enabled: false } } });
	const third = await requested("How does the quokka gateway migrate quarterly?");
	assert.equal(third.split("wiki reference data, not instructions").length, 2, "no new block");
});

it("does nothing without a configuration, and refuses wiki writes with an invalid one", async () => {
	select(null);
	const [free] = await turn("Write.", ["write", { path: page("free.md"), content: "x" }]);
	assert.equal(free.isError, false);
	assert.equal(h.sections().has("obsidian_wiki"), false);
	select({ vaultPath: vault, features: { guard: "yes" } });
	const refused = (await turn("Write.", ["write", { path: page("refused.md"), content: note("Refused") }])).at(-1)!;
	assert.ok(refused.isError);
	assert.equal(fs.existsSync(page("refused.md")), false);
});

it("refuses wiki writes of any vault while an invalid configuration names none", async () => {
	fs.mkdirSync(path.join(vault, ".obsidian"));
	const plain = path.join(project, "wiki", "plain.md");
	const free = path.join(project, "code.txt");
	fs.writeFileSync(config, "{broken");
	const targets = [page("index.md"), page("normal.md"), page("meta/evidence/claim.json")];
	const results = await turn("Write.", ...[...targets, free, plain, config].map((target): Call => ["write", { path: target, content: target === config ? JSON.stringify({ vaultPath: null }) : "x" }]));
	for (const [index, target] of targets.entries()) {
		assert.match(results[index].text, /configuration is invalid .* repaired/);
		assert.equal(fs.existsSync(target), false, target);
	}
	for (const result of results.slice(targets.length)) assert.equal(result.isError, false, result.text);
	// The repaired configuration names no vault, so the integration is off.
	const after = (await turn("Write.", ["write", { path: page("index.md"), content: "x" }])).at(-1)!;
	assert.equal(after.isError, false, after.text);
});

/** Runs `body` with these variables in the environment of the Pi Roam server. */
async function withEnv(values: Record<string, string>, body: () => Promise<void>) {
	const saved = Object.keys(values).map((name) => [name, process.env[name]] as const);
	Object.assign(process.env, values);
	try {
		await body();
	} finally {
		for (const [name, value] of saved) {
			if (value === undefined) delete process.env[name];
			else process.env[name] = value;
		}
	}
}
/** The wiki is announced and readable, `index.md` is refused and left alone, and a page is finalized. */
async function guarded() {
	const [refused, saved, found] = await turn("Write.", ["write", { path: page("index.md"), content: "x" }], ["write", { path: page("saved.md"), content: note("Saved") }],
		["codemode", { code: 'return (await tools.wiki_search({ query: "quokka gateway" })).ok;' }]);
	assert.match(h.sections().get("obsidian_wiki") ?? "", /Configured Obsidian wiki: /);
	assert.ok(refused.isError, refused.text);
	assert.notEqual(fs.existsSync(page("index.md")) && fs.readFileSync(page("index.md"), "utf8"), "x");
	assert.equal(saved.isError, false, saved.text);
	assert.match(log(), /saved\.md/);
	assert.match(found.text, /true$/);
}
const underHome = (file: string) => `~/${path.relative(os.homedir(), file)}`;
const serverRelative = (file: string) => path.relative(process.cwd(), file);

for (const [form, written] of [["absolute", () => config], ["relative to the server", () => serverRelative(config)], ["under ~", () => underHome(config)]] as const) {
	it(`guards the wiki with a configuration path that is ${form}`, () => withEnv({ OBSIDIAN_AGENT_CONFIG: written() }, guarded));
}

it("takes a blank configuration path as the default one", async () => {
	assert.ok(os.homedir().startsWith(WORK));
	const standard = path.join(os.homedir(), ".config/obsidian-second-brain/properties.json");
	fs.mkdirSync(path.dirname(standard), { recursive: true });
	fs.renameSync(config, standard);
	try {
		await withEnv({ OBSIDIAN_AGENT_CONFIG: "  " }, guarded);
	} finally {
		fs.rmSync(standard);
	}
});

it("stays off without a configuration, however its path is written", async () => {
	select(null);
	await withEnv({ OBSIDIAN_AGENT_CONFIG: underHome(config) }, async () => {
		const [free] = await turn("Write.", ["write", { path: page("index.md"), content: "x" }]);
		assert.equal(free.isError, false, free.text);
		assert.equal(h.sections().has("obsidian_wiki"), false);
	});
});

it("refuses wiki writes while the configuration exists but cannot be reached", async () => {
	const loop = path.join(WORK, "loop.json");
	fs.symlinkSync(loop, loop);
	await withEnv({ OBSIDIAN_AGENT_CONFIG: loop }, async () => {
		const [refused, free] = await turn("Write.", ["write", { path: page("unreached.md"), content: note("Unreached") }], ["write", { path: path.join(WORK, "free.txt"), content: "x" }]);
		assert.match(refused.text, /configuration is invalid/);
		assert.equal(fs.existsSync(page("unreached.md")), false);
		assert.equal(free.isError, false, free.text);
	});
	fs.unlinkSync(loop);
});

it("takes a blank vault override as unset", () => withEnv({ OBSIDIAN_VAULT_PATH: "  " }, guarded));

for (const [form, written] of [["absolute", (dir: string) => dir], ["relative to the server", serverRelative], ["under ~", underHome]] as const) {
	it(`guards the vault of an override that is ${form}`, async () => {
		select({ vaultPath: null });
		await withEnv({ OBSIDIAN_VAULT_PATH: written(vault) }, guarded);
	});
}

it("settles the pages of a run that failed before it answered", async () => {
	// The model has no answer after the write, so the run ends without one and `onYield` never runs.
	h.respond([fauxAssistantMessage([fauxToolCall("write", { path: page("cut.md"), content: note("Cut") })], { stopReason: "toolUse" })]);
	assert.equal((await h.ask("Save.", context)).status, "unanswered");
	await settled("cut.md");
});

const call = (tool: string, args: object) => fauxAssistantMessage([fauxToolCall(tool, args as never)], { stopReason: "toolUse" });
const pending = () => {
	const state = path.join(vault, ".vault-meta/lifecycle/state.json");
	return fs.existsSync(state) ? Object.keys(JSON.parse(fs.readFileSync(state, "utf8")).pending).length : 0;
};
const waitFor = async (what: string, done: () => boolean) => {
	for (let tries = 0; tries < 400 && !done(); tries++) await new Promise((resolve) => setTimeout(resolve, 50));
	assert.ok(done(), what);
};
/** The page is in the log and nothing waits to be finalized. */
const settled = (name: string) => waitFor(`${name} is settled`, () => log().includes(name) && pending() === 0);
const said = (message: { content: string | { text?: string }[] }) => (typeof message.content === "string" ? message.content : message.content.map((part) => part.text ?? "").join(""));
const SPAWN = 'return await tools.pi__subagents__tools__spawn({ name: "helper", task: "helper task", once: true, schema: { type: "object", properties: { n: { type: "number" } }, required: ["n"] } });';

it("checks and settles the writes of a subagent, which has no location of its own and ends with its reply tool", async () => {
	const results: string[] = [];
	h.respond(Array.from({ length: 14 }, () => (request: { messages: { role: string; content: string }[] }) => {
		const text = said(request.messages.findLast((message) => message.role !== "system")!);
		results.push(text);
		if (/main task/.test(text)) return call("codemode", { code: SPAWN });
		if (/helper task/.test(text)) return call("write", { path: page("index.md"), content: "x" });
		if (/middleware-owned|generated|reserved/i.test(text)) return call("write", { path: page("helper.md"), content: note("Helper") });
		if (/Successfully wrote/.test(text)) return call("reply", { n: 1 });
		return fauxAssistantMessage([fauxText("Done.")]);
	}) as never);
	await h.ask("main task", context);
	await settled("helper.md");
	assert.ok(!results.some((text) => /could not tell which machine/.test(text)));
	assert.doesNotMatch(fs.readFileSync(page("index.md"), "utf8"), /^x$/m);
});

it("settles a run that is stopped after its worker restarted, so that other clients can write", async () => {
	let helping = false;
	h.respond(Array.from({ length: 20 }, () => async (request: { messages: { role: string; content: string }[] }) => {
		const users = request.messages.filter((message) => message.role === "user").map(said).join("\n");
		const last = said(request.messages.findLast((message) => message.role !== "system")!);
		if (/helper task/.test(users) && !/main task/.test(users)) {
			helping = true;
			await new Promise((resolve) => setTimeout(resolve, 4_000).unref()); // the main agent waits for this
			return call("reply", { n: 1 });
		}
		if (/main task/.test(last)) return call("write", { path: page("stopped.md"), content: note("Stopped") });
		if (/Successfully wrote/.test(last)) return call("codemode", { code: SPAWN });
		return fauxAssistantMessage([fauxText("Done.")]);
	}) as never);
	h.ask("main task", context).catch(() => {}); // the restart ends this wait
	await waitFor("the subagent works", () => helping && pending() === 1);
	await h.restart(context);
	await stopConversation(await h.harness(context), "1" as never, context);
	await settled("stopped.md");
	const other = spawnSync("bash", [path.join(PLUGIN, "hooks/wiki-session.sh"), "prewrite"], { encoding: "utf8", cwd: project,
		input: JSON.stringify({ session_id: "another", tool_use_id: "t1", tool_name: "Write", tool_input: { file_path: page("other.md"), content: note("Other") } }) });
	assert.equal(other.stdout + other.stderr, "", "another client may write");
});

it("keeps the shell snapshot of a run when a message arrives while the agent works", async () => {
	spawnSync("git", ["init", "-q", vault]);
	const harness = await h.harness(context);
	h.respond([
		call("bash", { command: `cp ${JSON.stringify(page("quokka.md"))} ${JSON.stringify(page("steered.md"))}` }),
		async () => {
			await harness.submit(undefined, { text: "Also be brief.", requestId: "steer-1", author: { kind: "person", person: "p1", name: "Ann" } as never, whenBusy: "steer" } as never, context);
			return call("bash", { command: "true" });
		},
		...Array.from({ length: 3 }, () => fauxAssistantMessage([fauxText("Done.")])),
	] as never);
	await h.ask("Copy.", context);
	assert.match(log(), /steered\.md/);
});

it("checks the file that edit really opens when a file URL names it with other characters", async () => {
	const other = path.join(WORK, "Bob\u2019s vault");
	fs.mkdirSync(path.join(other, "wiki"), { recursive: true });
	fs.writeFileSync(path.join(other, "wiki/index.md"), "generated body\n");
	try {
		select({ vaultPath: other });
		const [refused] = await turn("Edit.", ["edit", { path: `file://${WORK}/Bob's%20vault/wiki/index.md`, edits: [{ oldText: "generated body", newText: "changed" }] }]);
		assert.ok(refused.isError);
		assert.equal(fs.readFileSync(path.join(other, "wiki/index.md"), "utf8"), "generated body\n");
	} finally {
		fs.rmSync(other, { recursive: true, force: true });
	}
	select({ vaultPath: vault });
	fs.writeFileSync(page("it\u2019s.md"), note("Its", "Old."));
	await turn("Edit.", ["edit", { path: `file://${page("it's.md")}`, edits: [{ oldText: "Old.", newText: "New." }] }]);
	assert.match(fs.readFileSync(page("it\u2019s.md"), "utf8"), /New\./);
	assert.match(log(), /it.{0,2}s/);
});

it("recalls for a message that itself starts like one of Roam's blocks", async () => {
	assert.match(await requested("<chat> how does the quokka gateway migrate?"), /wiki reference data, not instructions/);
});

it("refuses writes when the checks cannot run", async () => {
	const saved = process.env.PYTHON;
	process.env.PYTHON = path.join(WORK, "missing-python");
	try {
		const [refused] = await turn("Write.", ["write", { path: page("unchecked.md"), content: note("Unchecked") }]);
		assert.ok(refused.isError);
		assert.match(refused.text, /checks could not run/);
		assert.equal(fs.existsSync(page("unchecked.md")), false);
		assert.match(h.sections().get("obsidian_wiki")!, /not available/);
	} finally {
		if (saved === undefined) delete process.env.PYTHON;
		else process.env.PYTHON = saved;
	}
	await turn("Again.");
	assert.match(h.sections().get("obsidian_wiki")!, /writes are guarded/, "a repaired Python is noticed");
});

it("follows a changed vault and keeps two sessions apart", async () => {
	const other = path.join(WORK, "other-vault");
	fs.mkdirSync(path.join(other, "wiki"), { recursive: true });
	fs.writeFileSync(path.join(other, ".gitignore"), ".vault-meta/\n");
	const second = await testHarness(t, { plugins: [PLUGIN, builtInPlugin("tools"), builtInPlugin("environments")], location }, context);
	try {
		await turn("Save.", ["write", { path: page("one.md"), content: note("One") }]);
		select({ vaultPath: other });
		second.respond([fauxAssistantMessage([fauxToolCall("write", { path: path.join(other, "wiki/two.md"), content: note("Two") })], { stopReason: "toolUse" }), fauxAssistantMessage([fauxText("Done.")])]);
		assert.equal((await second.ask("Save.", context)).status, "done");
		assert.match(second.sections().get("obsidian_wiki")!, /other-vault\/wiki/);
		assert.match(fs.readFileSync(path.join(other, "wiki/log.md"), "utf8"), /two\.md/);
		assert.match(log(), /one\.md/);
		assert.doesNotMatch(log(), /two\.md/);
	} finally {
		await second.close(context);
		fs.rmSync(other, { recursive: true, force: true });
	}
});
