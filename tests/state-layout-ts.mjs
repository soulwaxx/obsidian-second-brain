// extensions/wiki.ts re-implements the state-layout rule (realpath -> sha256[:16] -> marker exists?) that
// skills/wiki/scripts/okf_mw/state_layout.py defines; both must pick the same lifecycle directory for the same vault.
import assert from "node:assert/strict";
import * as fs from "node:fs";
import * as os from "node:os";
import * as path from "node:path";
import { execFileSync } from "node:child_process";
import { pathToFileURL } from "node:url";

const root = path.resolve(path.dirname(new URL(import.meta.url).pathname), "..");
const tmp = fs.realpathSync(fs.mkdtempSync(path.join(os.tmpdir(), "state-layout-ts-")));
try {
  const importLine = 'import type { ExtensionAPI } from "@earendil-works/pi-coding-agent";';
  const typeImport = 'import { Type } from "typebox";';
  const typeStub = `const Type = new Proxy({}, { get: () => (...args) => ({ args }) });`;
  const text = fs.readFileSync(path.join(root, "extensions/wiki.ts"), "utf8");
  assert.ok(text.includes(importLine) && text.includes(typeImport));
  fs.mkdirSync(path.join(tmp, "extensions"));
  fs.writeFileSync(path.join(tmp, "extensions/wiki.ts"),
    text.replace(importLine, "type ExtensionAPI = unknown;").replace(typeImport, typeStub) + "\nexport { stateLifecycleDir };\n");
  process.env.OBSIDIAN_AGENT_CONFIG = path.join(tmp, "properties.json");
  const { stateLifecycleDir } = await import(pathToFileURL(path.join(tmp, "extensions/wiki.ts")));

  const python = process.env.PYTHON || "python3";
  const pythonLifecycle = (vault, env) => execFileSync(python, ["-c",
    "import sys; sys.path.insert(0, sys.argv[1]); import state_layout as s; print(s.resolve(sys.argv[2]).lifecycle)",
    path.join(root, "skills/wiki/scripts/okf_mw"), vault], { env, encoding: "utf8" }).trim();
  const pythonId = (vault, env) => execFileSync(python, ["-c",
    "import sys; sys.path.insert(0, sys.argv[1]); import state_layout as s; print(s.state_id(sys.argv[2]))",
    path.join(root, "skills/wiki/scripts/okf_mw"), vault], { env, encoding: "utf8" }).trim();

  const home = path.join(tmp, "home");
  const xdg = path.join(tmp, "xdg state");
  fs.mkdirSync(home);
  const vaults = [path.join(tmp, "plain"), path.join(tmp, "My Drive", "Caf\u00e9 vault"), path.join(tmp, "\u65e5\u672c \u8a9e", "v")];
  for (const vault of vaults) fs.mkdirSync(vault, { recursive: true });
  fs.symlinkSync(vaults[1], path.join(tmp, "alias"));
  vaults.push(path.join(tmp, "alias"));
  vaults.push(vaults[0] + path.sep); // a trailing slash names the same vault (and the same id) as without it
  // A symlinked XDG_STATE_HOME itself is followed by both sides (Python takes its realpath, Node's lstat of the marker
  // follows every non-final component), so both find the marker behind it.
  fs.mkdirSync(path.join(tmp, "xdg real"));
  fs.symlinkSync(path.join(tmp, "xdg real"), path.join(tmp, "xdg link"));

  for (const [label, xdgValue] of [["XDG_STATE_HOME", xdg], ["HOME fallback", undefined], ["relative XDG ignored", "relative/state"],
                                   ["symlinked XDG_STATE_HOME", path.join(tmp, "xdg link")]]) {
    const env = { ...process.env, HOME: home };
    delete env.XDG_STATE_HOME;
    if (xdgValue !== undefined) env.XDG_STATE_HOME = xdgValue;
    const previous = { HOME: process.env.HOME, XDG_STATE_HOME: process.env.XDG_STATE_HOME };
    process.env.HOME = home;
    if (xdgValue === undefined) delete process.env.XDG_STATE_HOME; else process.env.XDG_STATE_HOME = xdgValue;
    try {
      for (const vault of vaults) {
        const real = fs.realpathSync(vault);
        // Without a marker both choose <vault>/.vault-meta/lifecycle, spelled exactly as given.
        assert.equal(stateLifecycleDir(vault), pythonLifecycle(vault, env), `${label}: default layout of ${vault}`);
        assert.equal(stateLifecycleDir(vault), path.join(vault, ".vault-meta", "lifecycle"));
        // With a marker (any content: Python is the validator) both choose the external lifecycle directory.
        const id = pythonId(vault, env);
        const base = xdgValue !== undefined && path.isAbsolute(xdgValue) ? xdgValue : path.join(home, ".local", "state");
        const stateRoot = path.join(base, "obsidian-second-brain", "vaults", id);
        fs.mkdirSync(path.join(stateRoot, "lifecycle"), { recursive: true });
        fs.writeFileSync(path.join(stateRoot, "vault.json"), JSON.stringify({ schemaVersion: 1, vault: real, syncOwner: "external" }));
        try {
          assert.equal(fs.realpathSync(stateLifecycleDir(vault)), fs.realpathSync(pythonLifecycle(vault, env)), `${label}: external layout of ${vault}`);
          assert.equal(fs.realpathSync(stateLifecycleDir(vault)), fs.realpathSync(path.join(stateRoot, "lifecycle")));
        } finally {
          fs.rmSync(path.join(stateRoot, "vault.json"));
        }
      }
    } finally {
      for (const [key, value] of Object.entries(previous)) if (value === undefined) delete process.env[key]; else process.env[key] = value;
    }
  }
  // A symlinked or non-directory component BELOW the state home is an unsafe state root. Python's strict resolver refuses it
  // (state-layout-unsafe, for external/none); its tolerant resolver, which the hook and every write path use after the
  // agreement check, and the TypeScript side both read it as "no marker", so they pick the same default directory.
  const pythonTolerant = (vault, env) => execFileSync(python, ["-c",
    "import sys; sys.path.insert(0, sys.argv[1]); import state_layout as s; print(s.resolve(sys.argv[2], tolerate_unsafe_root=True).lifecycle)",
    path.join(root, "skills/wiki/scripts/okf_mw"), vault], { env, encoding: "utf8" }).trim();
  const unsafeXdg = path.join(tmp, "xdg unsafe");
  const unsafeEnv = { ...process.env, HOME: home, XDG_STATE_HOME: unsafeXdg };
  const unsafePrevious = { HOME: process.env.HOME, XDG_STATE_HOME: process.env.XDG_STATE_HOME };
  process.env.HOME = home;
  process.env.XDG_STATE_HOME = unsafeXdg;
  try {
    for (const vault of vaults) {
      const id = pythonId(vault, unsafeEnv);
      const real = fs.realpathSync(vault);
      fs.rmSync(unsafeXdg, { recursive: true, force: true });
      const behind = path.join(tmp, "behind app", "vaults", id);
      fs.mkdirSync(path.join(behind, "lifecycle"), { recursive: true });
      fs.writeFileSync(path.join(behind, "vault.json"), JSON.stringify({ schemaVersion: 1, vault: real, syncOwner: "external" }));
      fs.mkdirSync(unsafeXdg);
      fs.symlinkSync(path.join(tmp, "behind app"), path.join(unsafeXdg, "obsidian-second-brain"));
      assert.throws(() => execFileSync(python, ["-c",
        "import sys; sys.path.insert(0, sys.argv[1]); import state_layout as s; s.resolve(sys.argv[2])",
        path.join(root, "skills/wiki/scripts/okf_mw"), vault], { env: unsafeEnv, stdio: "pipe" }), /state-layout-unsafe/);
      assert.equal(stateLifecycleDir(vault), pythonTolerant(vault, unsafeEnv), `unsafe state root: ${vault}`);
      assert.equal(stateLifecycleDir(vault), path.join(vault, ".vault-meta", "lifecycle"));
    }
  } finally {
    for (const [key, value] of Object.entries(unsafePrevious)) if (value === undefined) delete process.env[key]; else process.env[key] = value;
  }
  console.log("state layout Python/TypeScript vectors PASS");
} finally {
  fs.rmSync(tmp, { recursive: true, force: true });
}
