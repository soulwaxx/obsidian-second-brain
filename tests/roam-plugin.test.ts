// The Roam plugin in a real Pi Roam test server: a session's worker, Roam's own coding tools on this machine, a
// scripted model, and a disposable vault. Run by tests/roam-plugin.mjs.
import assert from "node:assert/strict";
import { spawnSync } from "node:child_process";
import * as fs from "node:fs";
import * as path from "node:path";
import { after, afterEach, before, beforeEach, it } from "node:test";
import { BACKGROUND_CONTEXT as context, until } from "@earendil-works/pi-roam/v1";
import { ThisDevice } from "@earendil-works/pi-roam/v1/environments";
import { OneThing } from "@earendil-works/pi-roam/v1/server";
import { builtInPlugin, ids, TEST_MODEL_PROVIDER, type TestHarness, type TestServer, testHarness, testServer } from "@earendil-works/pi-roam/v1/testing";
import { fauxAssistantMessage, fauxText, fauxToolCall } from "@earendil-works/pi-roam/v1/worker";

const WORK = process.env.OSB_TEST_WORK!;
const PLUGIN = process.env.OSB_TEST_PLUGIN!;
const vault = path.join(WORK, "vault");
const project = path.join(WORK, "project");
const config = path.join(WORK, "properties.json");
process.env.OBSIDIAN_AGENT_CONFIG = config;
const note = (title: string, body = "") => `---\ntype: note\n---\n# ${title}\n\n${body}\n`;
const page = (name: string) => path.join(vault, "wiki", name);
const select = (value: object | null) => (value ? fs.writeFileSync(config, JSON.stringify(value)) : fs.rmSync(config, { force: true }));
const python = process.env.PYTHON || "python3";

let t: TestServer;
let h: TestHarness;
let location: { machine: never; folder: never };

before(async () => {
	fs.mkdirSync(project);
	t = await testServer({ plugins: [PLUGIN, TEST_MODEL_PROVIDER], bases: "installed" }, context);
	const one = await t.host.get(OneThing, { kind: ThisDevice.name }, context);
	const machine = ids.thing(await until(one.thing, (id) => id !== "", context), ThisDevice);
	location = { machine: machine as never, folder: ids.folder(project) as never };
});
after(() => t?.close(context));
beforeEach(async () => {
	fs.rmSync(vault, { recursive: true, force: true });
	fs.mkdirSync(path.join(vault, "wiki/topic"), { recursive: true });
	fs.writeFileSync(path.join(vault, ".gitignore"), ".vault-meta/\n");
	for (let n = 0; n < 30; n++) fs.writeFileSync(page(`filler-${n}.md`), note(`Filler ${n}`, "Generic text shared by every page."));
	fs.writeFileSync(page("quokka.md"), note("Quokka", "The quokka gateway migrates quarterly."));
	select({ vaultPath: vault, features: { autoRecall: { enabled: true } } });
	const built = spawnSync(python, [path.join(PLUGIN, "scripts/obsidian-second-brain.py"), "build", "--vault", vault], { encoding: "utf8" });
	assert.equal(built.status, 0, built.stderr);
	h = await testHarness(t, { plugins: [PLUGIN, builtInPlugin("tools"), builtInPlugin("environments")], location }, context);
});
afterEach(() => h?.close(context));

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
	assert.match(section, /Configured Obsidian wiki: .*\/vault\/wiki \(OKF v0\.3; writes are guarded and validated/);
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

it("settles the pages of a run that failed before it answered", async () => {
	// The model has no answer after the write, so the run ends without one and `onYield` never runs.
	h.respond([fauxAssistantMessage([fauxToolCall("write", { path: page("cut.md"), content: note("Cut") })], { stopReason: "toolUse" })]);
	assert.equal((await h.ask("Save.", context)).status, "unanswered");
	for (let tries = 0; tries < 200 && !/cut\.md/.test(log()); tries++) await new Promise((resolve) => setTimeout(resolve, 50));
	assert.match(log(), /cut\.md/);
});

it("refuses writes when the checks cannot run", async () => {
	const saved = process.env.PYTHON;
	process.env.PYTHON = path.join(WORK, "missing-python");
	try {
		const [refused] = await turn("Write.", ["write", { path: page("unchecked.md"), content: note("Unchecked") }]);
		assert.ok(refused.isError);
		assert.match(refused.text, /checks could not run/);
		assert.equal(fs.existsSync(page("unchecked.md")), false);
	} finally {
		if (saved === undefined) delete process.env.PYTHON;
		else process.env.PYTHON = saved;
	}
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
