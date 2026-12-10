# Review Obsidian link compatibility

Use the package-owned report below for an explicitly requested audit. OKF lint keeps its bundle-version-specific resolution rules. A successful OKF check does not prove that native Obsidian selects the same file.

Set `PLUGIN_DIR` to the active package root and `VAULT` to the selected vault root. Use the [package-relative launcher procedure](../skills/wiki/references/focused-workflows.md#run-the-package-cli) to locate the active package. Keep review artifacts outside the vault:

```sh
REVIEW_DIR="$(mktemp -d)"
```

## Run a read-only compatibility report

```sh
python3 "$PLUGIN_DIR/scripts/obsidian_compat.py" \
  --vault "$VAULT" --json > "$REVIEW_DIR/compatibility.json"
```

The report separates authored pages, generated navigation, and lifecycle history. It identifies leading-slash destinations, folder-only navigation, and bare relative paths shadowed by vault-root files. Sparse-page output is diagnostic; it does not authorize adding relationships or enriching archives.

The report uses filesystem resolution unless you supply reviewed native evidence. Its default output says the app was not queried. It never opens Obsidian, invokes a model, or contacts a network service.

Optional native evidence has this shape:

```json
{
  "vault": "/absolute/path/to/vault",
  "links": [
    {
      "source": "wiki/topic.md",
      "destination": "./sources/analysis.md",
      "source_hash": "SHA256_OF_CURRENT_SOURCE_BYTES",
      "resolved_path": "wiki/sources/analysis.md"
    }
  ]
}
```

Use `null` for a link that the native resolver reports as unresolved. Supply observations from a read-only resolver query in the running app, rather than copying the filesystem result and labeling it native:

```sh
python3 "$PLUGIN_DIR/scripts/obsidian_compat.py" \
  --vault "$VAULT" --native-evidence "$REVIEW_DIR/native-evidence.json" \
  --json > "$REVIEW_DIR/compatibility-with-native-evidence.json"
```

Evidence must match the vault, discovered source/destination, and current source hash. Stale or conflicting observations are refused. Unmatched links retain the filesystem-fallback label; an explicit native failure remains `native-unresolved`.

The report sets `native_graph_complete: false`. Its parser-discovered links cannot certify the complete native graph. Reference-style links, HTML anchors, unsupported syntax, and non-Markdown files require separate review. When Obsidian is unavailable, report native verification as unverified, not passed.

Use the report to review individual authored destinations before any guarded page edit. Do not edit generated navigation or lifecycle history; the report cannot change them.
