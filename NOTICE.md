# License and attribution

## obsidian-second-brain

Copyright (c) 2026 soulwaxx and obsidian-second-brain contributors.

This project is distributed under the [MIT License](LICENSE). The project
notice covers original contributions and modifications, not ownership of
the upstream work. This is an independent project, not an official release
of claude-obsidian.

## Adapted material

[AgriciDaniel/claude-obsidian](https://github.com/AgriciDaniel/claude-obsidian)

Copyright (c) 2026 AgriciDaniel (AI Marketing Hub)

[MIT License — original notice and terms](skills/wiki/scripts/okf_mw/LICENSE-claude-obsidian)

The [wiki skill](skills/wiki/SKILL.md), its references and the OKF middleware
include material adapted for this project's Markdown format, validation rules
and shared agent lifecycle. In particular, [lint.py](skills/wiki/scripts/okf_mw/lint.py)
adapts the [v2.0.0 lint engine](https://github.com/AgriciDaniel/claude-obsidian/blob/v2.0.0/claude_obsidian/lint_engine.py)
and backports dot-directory pruning from v2.2.0. These version references
apply to the linter, not to the whole skill.

[Upstream's attribution](https://github.com/AgriciDaniel/claude-obsidian/blob/v2.0.0/ATTRIBUTION.md)
credits Andrej Karpathy's LLM Wiki pattern as design inspiration. This is
a design credit, not a claim that his code is bundled here. The community
plugin binaries and GPL-licensed ITS CSS snippets listed there are not
distributed with this project.

## Format specification

The wiki implements rules from the [Open Knowledge Format project](https://github.com/open-knowledge-format/open-knowledge-format),
including the [OKF v0.3 specification](https://github.com/open-knowledge-format/open-knowledge-format/blob/dfef2d1572aba0f9a1b7d305f6cf02836b62cce1/SPEC.md).
References such as “OKF §6” identify the source of format requirements, not
package-specific validation or migration policy. The upstream repository is
licensed under [Apache 2.0](https://github.com/open-knowledge-format/open-knowledge-format/blob/dfef2d1572aba0f9a1b7d305f6cf02836b62cce1/LICENSE.md).
This credit is for the specification; it does not change this project's MIT license.

## Redistribution

Include the applicable copyright and permission notices in copies or
substantial portions of the software. The root [LICENSE](LICENSE) includes
both notices and the MIT terms. The portable [skill license](skills/wiki/references/license.md)
carries the same text so that `connect` can copy it with the wiki references
without installing the middleware.

Separately installed dependencies, clients and optional plugins retain their
own licenses. References to their APIs describe interoperability.
