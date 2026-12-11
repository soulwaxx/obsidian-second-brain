# Package-relative launcher

## Run the package CLI

Claude Code, Pi, and omp only, and only when the read tools are not listed (or
for an operation they do not cover). An MCP-only agent, or any copied install
without a package root, has no launcher: skip this section and use the `wiki_*`
tools.

An npm `obsidian-second-brain` bin on `PATH` may belong to a different installed
copy or version than the package the client loaded, so do not use it for agent
work. Always invoke the currently loaded package's shipped Node launcher; do not
install another copy or guess an npm cache path. Command examples written as
`obsidian-second-brain <command>` show the CLI arguments; run them through this
launcher.

In Claude Code, the loaded skill context supplies its absolute base directory.
Use that exact active skill directory (not a variable in the Bash environment):

```sh
SKILL_DIR="/absolute/installed/package/skills/wiki-health"
PACKAGE_ROOT="$(cd -P -- "$SKILL_DIR/../.." && pwd)"
node "$PACKAGE_ROOT/scripts/obsidian-second-brain.mjs" doctor --json
```

In Pi, use the absolute path Pi reports for the currently loaded skill's
`SKILL.md` (replace the example path below with that exact path):

```sh
SKILL_FILE="/absolute/installed/package/skills/wiki-query/SKILL.md"
PACKAGE_ROOT="$(cd -P -- "$(dirname -- "$SKILL_FILE")/../.." && pwd)"
node "$PACKAGE_ROOT/scripts/obsidian-second-brain.mjs" doctor --json
```

Each shipped skill is directly under `<package-root>/skills/`; moving up two
levels from its skill directory yields the active package root. This keeps
invocation bound to the version the client loaded and works independently of
caller cwd and selected vault. Quote the resolved absolute paths as shown.
Replace `doctor --json` with `search "query terms" --json` when needed.
Doctor's `readiness.nextActions` argv already uses this package root and the
running interpreter; show it to the user rather than executing it. Never
rely on a plugin-root environment variable in ordinary Bash, install a global CLI, add a vault
wrapper/copy, or change package versions merely to query.

